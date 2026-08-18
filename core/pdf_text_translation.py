"""Context-aware PDF translation for page-aligned DocumentIR units.

The parser keeps physical page/block boundaries for evidence and rendering, while
this module builds semantic batches across those boundaries.  Adjacent fragments,
including likely cross-page continuations, are translated together with section,
row/column, and task-level terminology context.  Stable IDs remain authoritative,
so no model response can shift source and translation alignment.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import re
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path

import config_store
from config import settings
from core.document_ir import BlockIR, DocumentIR
from core.document_quality import requires_chinese
from core.glossary import load_glossary
from core.llm_client import llm
from core.model_profiles import role_limit
from core.text_protection import PLACEHOLDER_PATTERN, placeholder_sequence, protect, restore
from core.translation_quality import validate_translation
from core.versioned_translation import (
    assign_translation,
    build_task_translation_context,
    translation_units,
)


_SENTENCE_BREAK = re.compile(r"(?<=[.!?;。！？；])\s+")
_SENTENCE_END = re.compile(r"[.!?;:。！？；：][\"')\]]?$")
_CJK = re.compile(r"[\u3400-\u9fff]")
_CONTEXT_PREFIX = "以下上下文只用于消歧，不要写入译文："
_FALLBACK_WARNING = "翻译失败，已保留原文"
_CRITICAL_ISSUES = {
    "empty",
    "same_as_source",
    "numbers_changed",
    "tags_changed",
    "protected_tokens_missing",
    "protected_token_sequence_changed",
    "translation_not_chinese",
}


@dataclass(frozen=True)
class _TranslationResult:
    text: str
    issues: tuple[str, ...] = ()
    failed: bool = False
    failure_reason: str = ""


def split_source(source: str, limit: int) -> list[str]:
    """Split an oversized unit without crossing protected engineering tokens."""
    maximum = max(1, int(limit))
    segments = [part.strip() for part in _SENTENCE_BREAK.split(str(source or "")) if part.strip()]
    chunks: list[str] = []
    current = ""
    for segment in segments:
        if len(segment) > maximum:
            if current:
                chunks.append(current)
                current = ""
            chunks.extend(_hard_split(segment, maximum))
            continue
        candidate = f"{current} {segment}" if current else segment
        if current and len(candidate) > maximum:
            chunks.append(current)
            current = segment
        else:
            current = candidate
    if current:
        chunks.append(current)
    return chunks


def _hard_split(value: str, limit: int) -> list[str]:
    pieces: list[tuple[str, bool]] = []
    position = 0
    for match in PLACEHOLDER_PATTERN.finditer(value):
        if match.start() > position:
            pieces.append((value[position:match.start()], False))
        pieces.append((match.group(0), True))
        position = match.end()
    if position < len(value):
        pieces.append((value[position:], False))

    chunks: list[str] = []
    current = ""
    for piece, atomic in pieces:
        if atomic:
            if current and len(current) + len(piece) > limit:
                if current.strip():
                    chunks.append(current.strip())
                current = ""
            if len(piece) > limit:
                chunks.append(piece)
            else:
                current += piece
            continue
        remaining = piece
        while remaining:
            capacity = limit - len(current)
            if capacity <= 0:
                if current.strip():
                    chunks.append(current.strip())
                current = ""
                capacity = limit
            current += remaining[:capacity]
            remaining = remaining[capacity:]
            if len(current) >= limit:
                if current.strip():
                    chunks.append(current.strip())
                current = ""
    if current.strip():
        chunks.append(current.strip())
    return chunks


def page_context(ir: DocumentIR, block: BlockIR, limit: int = 240) -> str:
    """Compatibility helper returning section and neighboring prose context."""
    contexts = _unit_contexts(ir, {block.id: (block, "text")}, limit=limit)
    value = contexts.get(block.id, "")
    return f"{_CONTEXT_PREFIX}\n{value}\n" if value else ""


async def translate_pdf_ir(
    ir: DocumentIR,
    progress=None,
    cancelled=lambda: False,
    raw_dir: Path | None = None,
    *,
    cfg: dict | None = None,
    glossary: dict | None = None,
) -> tuple[DocumentIR, dict]:
    """Translate PDF units in stable-ID semantic batches with deterministic QA."""
    runtime_cfg = deepcopy(cfg if cfg is not None else config_store.get())
    runtime_glossary = deepcopy(glossary if glossary is not None else load_glossary())
    output = deepcopy(ir)
    units, slots = translation_units(output)
    if raw_dir is not None:
        raw_dir = Path(raw_dir)
        raw_dir.mkdir(parents=True, exist_ok=True)
        _write_cross_page_diagnostics(raw_dir, output)

    _raise_if_cancelled(cancelled)
    task_prompt, context_stats = await build_task_translation_context(
        units, runtime_glossary, runtime_cfg
    )
    contexts = _unit_contexts(output, slots)
    protected = {unit_id: protect(source) for unit_id, source in units.items()}
    translatable = {
        unit_id: item for unit_id, item in protected.items()
        if requires_chinese(units[unit_id])
        and not slots[unit_id][0].structured_content.get("unparsed_page")
    }
    groups, cross_page_groups = _semantic_groups(output, translatable, slots)
    batches = _pack_groups(groups, translatable, contexts, settings.doc_chunk_chars)

    got: dict[str, str] = {}
    completed = 0
    progress_lock = asyncio.Lock()

    async def run_batch(batch_no: int, keys: list[str]) -> dict[str, str]:
        nonlocal completed
        _raise_if_cancelled(cancelled)
        payload = {key: translatable[key].text for key in keys}
        prompt = task_prompt + _context_prompt(keys, contexts)
        try:
            async with role_limit("translation_model", runtime_cfg):
                _raise_if_cancelled(cancelled)
                raw_cb = None
                if raw_dir is not None:
                    raw_path = raw_dir / f"translation-batch-{batch_no:04d}.txt"
                    raw_cb = lambda raw, path=raw_path: path.write_text(
                        str(raw), encoding="utf-8"
                    )
                result = await llm.translate_batch(
                    payload, prompt, cfg=runtime_cfg, raw_cb=raw_cb
                )
                _raise_if_cancelled(cancelled)
        except asyncio.CancelledError:
            raise
        except Exception:
            result = {}
        async with progress_lock:
            completed += len(keys)
            await _report(progress, "文本批量翻译…", completed, max(1, len(translatable)))
            _raise_if_cancelled(cancelled)
        return {key: str(result.get(key) or "").strip() for key in keys}

    batch_results = await asyncio.gather(
        *(run_batch(index, batch) for index, batch in enumerate(batches)),
        return_exceptions=True,
    )
    for result in batch_results:
        if isinstance(result, asyncio.CancelledError):
            raise result
        if isinstance(result, dict):
            got.update({key: value for key, value in result.items() if value})

    failed_units: list[dict] = []
    untranslated_units: list[str] = []
    review_units: list[dict] = []
    repaired_units: list[str] = []
    total = len(units)

    for done, (unit_id, source) in enumerate(units.items(), start=1):
        _raise_if_cancelled(cancelled)
        block = slots[unit_id][0]
        if block.structured_content.get("unparsed_page") or not requires_chinese(source):
            assign_translation(slots[unit_id], source, [])
            await _report(progress, "文本翻译与质量检查…", done, max(1, total))
            continue

        candidate = got.get(unit_id, "")
        if not candidate:
            candidate, fallback_reason = await _translate_one_text(
                unit_id,
                protected[unit_id].text,
                task_prompt + _context_prompt([unit_id], contexts),
                runtime_cfg,
                raw_dir,
                cancelled,
            )
        else:
            fallback_reason = ""
        result = _classify_candidate(source, candidate, protected[unit_id].tokens, block)
        if result.failed and fallback_reason and result.failure_reason == "translation_model:empty_response":
            result = _TranslationResult(
                result.text,
                result.issues,
                failed=True,
                failure_reason=fallback_reason,
            )

        if result.issues and _needs_repair(result):
            repaired = await _repair_translation(
                unit_id,
                source,
                candidate,
                result.issues,
                protected[unit_id],
                task_prompt + _context_prompt([unit_id], contexts),
                runtime_cfg,
                raw_dir,
                cancelled,
            )
            repaired_result = _classify_candidate(
                source, repaired, protected[unit_id].tokens, block
            ) if repaired else None
            if repaired_result is not None and _result_score(repaired_result) < _result_score(result):
                result = repaired_result
                repaired_units.append(unit_id)

        if result.failed:
            assign_translation(slots[unit_id], source, [_FALLBACK_WARNING])
            failure = {"id": unit_id, "issues": list(result.issues) or ["translation_failed"]}
            if result.failure_reason:
                failure["reason"] = result.failure_reason
            failed_units.append(failure)
            untranslated_units.append(unit_id)
        else:
            issues = list(result.issues)
            assign_translation(slots[unit_id], result.text, issues)
            if issues:
                review_units.append({"id": unit_id, "issues": issues})
        await _report(progress, "文本翻译与质量检查…", done, max(1, total))
        _raise_if_cancelled(cancelled)

    if failed_units:
        output.warnings.append(f"{len(failed_units)}个内容单元未得到可靠译文，已保留原文")
    stats = {
        "total": total,
        "failed": len(failed_units),
        "failed_units": failed_units,
        "untranslated": len(untranslated_units),
        "untranslated_units": untranslated_units,
        "review_units": review_units,
        "repaired_units": repaired_units,
        "batch_count": len(batches),
        "cross_page_groups": cross_page_groups,
        "partial_delivery": bool(untranslated_units),
        "test_only": bool(runtime_cfg.get("use_mock")),
        **context_stats,
    }
    _raise_if_cancelled(cancelled)
    return output, stats


async def _translate_one_text(
    unit_id: str,
    protected_source: str,
    prompt: str,
    cfg: dict,
    raw_dir: Path | None,
    cancelled,
) -> tuple[str, str]:
    chunks = split_source(protected_source, settings.doc_chunk_chars)
    translated_chunks: list[str] = []
    try:
        for chunk_index, chunk in enumerate(chunks):
            _raise_if_cancelled(cancelled)
            raw_cb = None
            if raw_dir is not None:
                digest = hashlib.sha256(unit_id.encode("utf-8")).hexdigest()[:16]
                raw_path = raw_dir / f"translation-fallback-{digest}-{chunk_index:03d}.txt"
                raw_cb = lambda raw, path=raw_path: path.write_text(str(raw), encoding="utf-8")
            async with role_limit("translation_model", cfg):
                _raise_if_cancelled(cancelled)
                translated = await llm.translate_text(
                    chunk, prompt, cfg=cfg, raw_cb=raw_cb
                )
                _raise_if_cancelled(cancelled)
            value = str(translated or "").strip()
            if value:
                translated_chunks.append(value)
    except asyncio.CancelledError:
        raise
    except Exception as error:
        return "", _safe_failure_reason(error)
    return " ".join(translated_chunks).strip(), ""


async def _repair_translation(
    unit_id: str,
    source: str,
    draft: str,
    issues: tuple[str, ...],
    protected_source,
    context: str,
    cfg: dict,
    raw_dir: Path | None,
    cancelled,
) -> str:
    issue_text = "、".join(issues)
    prompt = (
        context
        + "以下是同一内容单元的质量修复要求。请重新翻译待译英文，不要复制问题初译；"
        + f"初译问题：{issue_text}。初译仅供定位问题：{draft[:800]}\n"
    )
    digest = hashlib.sha256(unit_id.encode("utf-8")).hexdigest()[:16]
    raw_cb = None
    if raw_dir is not None:
        raw_path = raw_dir / f"translation-repair-{digest}.txt"
        raw_cb = lambda raw, path=raw_path: path.write_text(str(raw), encoding="utf-8")
    try:
        async with role_limit("translation_model", cfg):
            _raise_if_cancelled(cancelled)
            value = await llm.translate_text(
                protected_source.text,
                prompt,
                cfg=cfg,
                raw_cb=raw_cb,
            )
            _raise_if_cancelled(cancelled)
        return str(value or "").strip()
    except asyncio.CancelledError:
        raise
    except Exception:
        return ""


def _classify_candidate(
    source: str,
    candidate: str,
    tokens: dict[str, str],
    block: BlockIR,
) -> _TranslationResult:
    value = str(candidate or "").strip()
    if not value:
        return _TranslationResult(
            source,
            ("translation_failed",),
            failed=True,
            failure_reason="translation_model:empty_response",
        )
    issues: list[str] = []
    if placeholder_sequence(value) != tuple(tokens):
        issues.append("protected_token_sequence_changed")
    restored, missing = restore(value, tokens)
    if missing:
        issues.append("protected_tokens_missing")
    issues.extend(validate_translation(source, restored))
    if not _contains_usable_chinese(source, restored):
        issues.append("translation_not_chinese")
    if block.type == "equation":
        issues = [issue for issue in issues if issue != "english_residue"]
    issues = list(dict.fromkeys(issues))
    critical = any(issue in _CRITICAL_ISSUES for issue in issues)
    if critical:
        return _TranslationResult(
            source,
            tuple(issues),
            failed=True,
            failure_reason="translation_model:quality_gate",
        )
    return _TranslationResult(restored, tuple(issues))


def _needs_repair(result: _TranslationResult) -> bool:
    if not result.issues or result.failure_reason == "translation_model:empty_response":
        return False
    return bool(
        set(result.issues) & (_CRITICAL_ISSUES | {"length_ratio"})
        or any(issue.startswith("term:") for issue in result.issues)
    )


def _contains_usable_chinese(source: str, translated: str) -> bool:
    source_value = " ".join(str(source or "").split())
    translated_value = " ".join(str(translated or "").split())
    if not translated_value or translated_value == source_value or not _CJK.search(translated_value):
        return False
    if len(source_value) >= 40 and len(translated_value) < max(2, len(source_value) // 10):
        return False
    return True


def _result_score(result: _TranslationResult) -> tuple[int, int]:
    return (1 if result.failed else 0, len(result.issues))


def _unit_contexts(
    ir: DocumentIR,
    slots: dict[str, tuple],
    *,
    limit: int = 240,
) -> dict[str, str]:
    allowed_pages = {slot[0].page for slot in slots.values()}
    ordered = sorted(
        (block for block in ir.blocks if block.page in allowed_pages),
        key=lambda block: (block.page, block.order, block.id),
    )
    position = {id(block): index for index, block in enumerate(ordered)}
    sections: dict[int, str] = {}
    current_section = ""
    for block in ordered:
        if block.type == "title" and block.source_content.strip():
            current_section = block.source_content.strip()
        sections[id(block)] = current_section

    result: dict[str, str] = {}
    for unit_id, slot in slots.items():
        block, kind, *indexes = slot
        pieces: list[str] = []
        section = sections.get(id(block), "")
        if section and section != block.source_content.strip():
            pieces.append(f"章节：{section[:limit]}")
        if kind == "cell":
            rows = block.structured_content.get("rows") or []
            row_index, column_index = indexes
            captions = block.structured_content.get("caption") or []
            if captions:
                pieces.append("表格标题：" + " ".join(str(value) for value in captions)[:limit])
            if rows and column_index < len(rows[0]):
                pieces.append(f"列标题：{str(rows[0][column_index])[:limit]}")
            if row_index < len(rows) and rows[row_index]:
                pieces.append("当前行：" + " | ".join(str(value) for value in rows[row_index])[:limit * 2])
                if row_index > 0 and rows[row_index][0]:
                    pieces.append(f"行标题：{str(rows[row_index][0])[:limit]}")
        else:
            index = position.get(id(block))
            if index is not None:
                previous = _nearest_prose(ordered, index, -1)
                following = _nearest_prose(ordered, index, 1)
                if previous is not None:
                    label = "跨页上文" if _cross_page_continuation(previous, block) else "上文"
                    pieces.append(f"{label}：{previous.source_content[-limit:]}")
                if following is not None:
                    label = "跨页下文" if _cross_page_continuation(block, following) else "下文"
                    pieces.append(f"{label}：{following.source_content[:limit]}")
        result[unit_id] = "\n".join(pieces)
    return result


def _nearest_prose(ordered: list[BlockIR], index: int, direction: int) -> BlockIR | None:
    cursor = index + direction
    while 0 <= cursor < len(ordered):
        candidate = ordered[cursor]
        if candidate.type in {"title", "paragraph"} and candidate.source_content.strip():
            return candidate
        if abs(candidate.page - ordered[index].page) > 1:
            return None
        cursor += direction
    return None


def _cross_page_continuation(left: BlockIR, right: BlockIR) -> bool:
    return _cross_page_continuation_reason(left, right) == "adjacent_pages_open_sentence_geometry"


def _cross_page_continuation_reason(left: BlockIR, right: BlockIR) -> str:
    if left.type != "paragraph" or right.type != "paragraph":
        return "not_paragraph_pair"
    if right.page != left.page + 1:
        return "not_adjacent_pages"
    left_text = left.source_content.strip()
    right_text = right.source_content.strip()
    if not left_text or not right_text:
        return "missing_text"
    if _SENTENCE_END.search(left_text):
        return "sentence_ended"
    if len(left.bbox) < 4 or len(right.bbox) < 4:
        return (
            "adjacent_pages_open_sentence_geometry"
            if right_text[:1].islower() else "geometry_or_case_mismatch"
        )
    near_bottom = left.bbox[3] >= 780
    near_top = right.bbox[1] <= 240
    same_column = abs(left.bbox[0] - right.bbox[0]) <= 90
    plausible_start = right_text[:1].islower() or left_text.endswith("-")
    return (
        "adjacent_pages_open_sentence_geometry"
        if near_bottom and near_top and same_column and plausible_start
        else "geometry_or_case_mismatch"
    )


def cross_page_candidates(ir: DocumentIR) -> list[dict[str, object]]:
    """Describe every consecutive prose pair considered for cross-page grouping."""
    prose = [
        block for block in sorted(ir.blocks, key=lambda block: (block.page, block.order, block.id))
        if block.type == "paragraph" and block.source_content.strip()
    ]
    return [
        {
            "left_id": left.id,
            "right_id": right.id,
            "left_page": left.page + 1,
            "right_page": right.page + 1,
            "accepted": _cross_page_continuation(left, right),
            "reason": _cross_page_continuation_reason(left, right),
            "left_text": left.source_content.strip()[:800],
            "right_text": right.source_content.strip()[:800],
        }
        for left, right in zip(prose, prose[1:])
    ]


def _write_cross_page_diagnostics(raw_dir: Path, ir: DocumentIR) -> None:
    destination = raw_dir / "cross_page_candidates.json"
    temporary = raw_dir / ".cross_page_candidates.json.tmp"
    try:
        temporary.write_text(
            json.dumps(
                {"schema_version": 1, "candidates": cross_page_candidates(ir)},
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        temporary.replace(destination)
    finally:
        temporary.unlink(missing_ok=True)


def _semantic_groups(
    ir: DocumentIR,
    units: dict[str, object],
    slots: dict[str, tuple],
) -> tuple[list[list[str]], int]:
    del ir  # The slots already retain the ordered physical block references.
    groups: list[list[str]] = []
    cross_page_groups = 0
    previous_key = ""
    for key in units:
        slot = slots[key]
        block, kind, *indexes = slot
        if groups and kind == "cell":
            previous_slot = slots[groups[-1][-1]]
            previous_block, previous_kind, *previous_indexes = previous_slot
            if (
                previous_kind == "cell"
                and previous_block is block
                and previous_indexes[0] == indexes[0]
            ):
                groups[-1].append(key)
                previous_key = key
                continue
        if groups and kind == "text" and previous_key:
            previous_slot = slots[previous_key]
            previous_block, previous_kind, *_ = previous_slot
            if previous_kind == "text" and _cross_page_continuation(previous_block, block):
                groups[-1].append(key)
                cross_page_groups += 1
                previous_key = key
                continue
        groups.append([key])
        previous_key = key
    return groups, cross_page_groups


def _pack_groups(
    groups: list[list[str]],
    protected: dict[str, object],
    contexts: dict[str, str],
    limit: int,
) -> list[list[str]]:
    maximum = max(512, int(limit))
    batches: list[list[str]] = []
    current: list[str] = []
    size = 0
    for group in groups:
        weight = sum(
            len(protected[key].text) + len(contexts.get(key, "")) + len(key) + 24
            for key in group
        )
        if current and size + weight > maximum:
            batches.append(current)
            current, size = [], 0
        current.extend(group)
        size += weight
    if current:
        batches.append(current)
    return batches


def _context_prompt(keys: list[str], contexts: dict[str, str]) -> str:
    rows = [f"- {key}:\n{contexts[key]}" for key in keys if contexts.get(key)]
    if not rows:
        return ""
    return (
        f"{_CONTEXT_PREFIX}\n"
        "若标注为跨页上下文，应保证相邻 ID 的中文前后连贯，但每个 ID 的返回键必须保持独立。\n"
        + "\n".join(rows)
        + "\n"
    )


async def _report(callback, stage: str, done: int, total: int) -> None:
    if callback is None:
        return
    value = callback(stage, done, total)
    if hasattr(value, "__await__"):
        await value


def _safe_failure_reason(error: BaseException) -> str:
    name = type(error).__name__ or "Exception"
    status = getattr(error, "status_code", None)
    if isinstance(status, int) and 400 <= status <= 599:
        return f"translation_model:{name}:http_{status}"
    return f"translation_model:{name}"


def _raise_if_cancelled(cancelled) -> None:
    if cancelled():
        raise asyncio.CancelledError
