"""PDF-only plain-text translation for page-aligned DocumentIR units."""
from __future__ import annotations

import asyncio
import hashlib
import re
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path

import config_store
from config import settings
from core.document_ir import BlockIR, DocumentIR
from core.document_quality import is_real_chinese, requires_chinese
from core.glossary import build_glossary_prompt, load_glossary
from core.llm_client import llm
from core.model_profiles import role_limit
from core.text_protection import PLACEHOLDER_PATTERN, placeholder_sequence, protect, restore
from core.versioned_translation import assign_translation, translation_units


_SENTENCE_BREAK = re.compile(r"(?<=[.!?;。！？；])\s+")
_CONTEXT_PREFIX = "以下同页上下文只用于消歧，不要写入译文："
_FALLBACK_WARNING = "翻译失败，已保留原文"


@dataclass(frozen=True)
class _TranslationResult:
    """One PDF translation unit, classified for safe partial delivery."""

    text: str
    issues: tuple[str, ...] = ()
    failed: bool = False
    failure_reason: str = ""


def split_source(source: str, limit: int) -> list[str]:
    """Split one unit at sentence boundaries without crossing its boundary."""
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
    """Hard-split text while treating engineering placeholders as atomic."""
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


def page_context(ir: DocumentIR, block: BlockIR, limit: int = 200) -> str:
    """Return nearest same-page prose around a block for disambiguation only."""
    maximum = max(1, int(limit))
    ordered = sorted(ir.blocks, key=lambda item: (item.page, item.order, item.id))
    position = next(
        (
            index
            for index, candidate in enumerate(ordered)
            if candidate is block or candidate.id == block.id
        ),
        None,
    )
    if position is None:
        return ""

    previous = next(
        (
            candidate.source_content.strip()
            for candidate in reversed(ordered[:position])
            if candidate.page == block.page
            and candidate.type in {"title", "paragraph"}
            and candidate.source_content.strip()
        ),
        "",
    )
    following = next(
        (
            candidate.source_content.strip()
            for candidate in ordered[position + 1:]
            if candidate.page == block.page
            and candidate.type in {"title", "paragraph"}
            and candidate.source_content.strip()
        ),
        "",
    )
    pieces = []
    if previous:
        pieces.append(f"上文：{previous[-maximum:]}")
    if following:
        pieces.append(f"下文：{following[:maximum]}")
    if not pieces:
        return ""
    return _CONTEXT_PREFIX + "\n" + "\n".join(pieces) + "\n"


async def translate_pdf_ir(
    ir: DocumentIR,
    progress=None,
    cancelled=lambda: False,
    raw_dir: Path | None = None,
    *,
    cfg: dict | None = None,
    glossary: dict | None = None,
) -> tuple[DocumentIR, dict]:
    """Translate each PDF IR unit independently through ``translate_text`` only."""
    runtime_cfg = deepcopy(cfg if cfg is not None else config_store.get())
    runtime_glossary = deepcopy(glossary if glossary is not None else load_glossary())
    output = deepcopy(ir)
    units, slots = translation_units(output)
    glossary_prompt = build_glossary_prompt(list(units.values()), runtime_glossary)
    if raw_dir is not None:
        raw_dir = Path(raw_dir)
        raw_dir.mkdir(parents=True, exist_ok=True)

    if cancelled():
        raise asyncio.CancelledError
    tasks = [
        _translate_one(
            unit_id,
            source,
            slots[unit_id],
            output,
            glossary_prompt,
            runtime_cfg,
            raw_dir,
            cancelled,
        )
        for unit_id, source in units.items()
    ]
    results = await asyncio.gather(*tasks, return_exceptions=True)

    failed_units: list[dict] = []
    untranslated_units: list[str] = []
    review_units: list[dict] = []
    total = len(units)
    for done, ((unit_id, source), result) in enumerate(zip(units.items(), results), start=1):
        if cancelled():
            raise asyncio.CancelledError
        if isinstance(result, asyncio.CancelledError):
            raise result
        if isinstance(result, BaseException):
            result = _failed_result(source, result)
        if result.failed:
            assign_translation(slots[unit_id], source, [_FALLBACK_WARNING])
            failure = {"id": unit_id, "issues": ["translation_failed"]}
            if result.failure_reason:
                failure["reason"] = result.failure_reason
            failed_units.append(failure)
            untranslated_units.append(unit_id)
        else:
            issues = list(result.issues)
            assign_translation(slots[unit_id], result.text, issues)
            if issues:
                review_units.append({"id": unit_id, "issues": issues})
        if progress:
            progress_result = progress("文本翻译…", done, total)
            if hasattr(progress_result, "__await__"):
                await progress_result
            _raise_if_cancelled(cancelled)

    if failed_units:
        output.warnings.append(
            f"{len(failed_units)}个内容单元翻译失败，已保留原文"
        )
    stats = {
        "total": total,
        "failed": len(failed_units),
        "failed_units": failed_units,
        "untranslated": len(untranslated_units),
        "untranslated_units": untranslated_units,
        "review_units": review_units,
        "partial_delivery": bool(untranslated_units),
        "test_only": bool(runtime_cfg.get("use_mock")),
    }
    _raise_if_cancelled(cancelled)
    return output, stats


async def _translate_one(
    unit_id: str,
    source: str,
    slot: tuple,
    ir: DocumentIR,
    glossary_prompt: str,
    cfg: dict,
    raw_dir: Path | None,
    cancelled,
) -> _TranslationResult:
    block = slot[0]
    _raise_if_cancelled(cancelled)
    if block.structured_content.get("unparsed_page"):
        _raise_if_cancelled(cancelled)
        return _TranslationResult(source)
    if not requires_chinese(source):
        _raise_if_cancelled(cancelled)
        return _TranslationResult(source)

    context = page_context(ir, block)
    protected = protect(source)
    translated_chunks: list[str] = []
    empty_chunks = False
    try:
        for chunk_index, chunk in enumerate(split_source(protected.text, settings.doc_chunk_chars)):
            _raise_if_cancelled(cancelled)
            raw_cb = None
            if raw_dir is not None:
                digest = hashlib.sha256(unit_id.encode("utf-8")).hexdigest()[:16]
                raw_path = raw_dir / f"translation-{digest}-{chunk_index:03d}.txt"
                raw_cb = lambda raw, path=raw_path: path.write_text(str(raw), encoding="utf-8")
            async with role_limit("translation_model", cfg):
                _raise_if_cancelled(cancelled)
                translated = await llm.translate_text(
                    chunk,
                    glossary_prompt + context,
                    cfg=cfg,
                    raw_cb=raw_cb,
                )
                _raise_if_cancelled(cancelled)
            _raise_if_cancelled(cancelled)
            value = str(translated or "").strip()
            empty_chunks = empty_chunks or not value
            if value:
                translated_chunks.append(value)
    except asyncio.CancelledError:
        raise
    except Exception as error:
        return _failed_result(source, error)

    protected_result = " ".join(part for part in translated_chunks if part)
    if not protected_result:
        return _failed_result(source, ValueError("empty model response"))
    issues: list[str] = []
    if placeholder_sequence(protected_result) != tuple(protected.tokens):
        issues.append("protected_token_sequence_changed")
    result, missing = restore(protected_result, protected.tokens)
    if missing:
        issues.append("protected_tokens_missing")
    if empty_chunks:
        issues.append("translation_chunk_empty")
    if not is_real_chinese(source, result):
        issues.append("translation_not_chinese")
    _raise_if_cancelled(cancelled)
    return _TranslationResult(result, tuple(issues))


def _failed_result(source: str, error: BaseException) -> _TranslationResult:
    return _TranslationResult(
        source,
        failed=True,
        failure_reason=_safe_failure_reason(error),
    )


def _safe_failure_reason(error: BaseException) -> str:
    """Keep task diagnostics useful without persisting service response details."""
    name = type(error).__name__ or "Exception"
    status = getattr(error, "status_code", None)
    if isinstance(status, int) and 400 <= status <= 599:
        return f"translation_model:{name}:http_{status}"
    return f"translation_model:{name}"


def _raise_if_cancelled(cancelled) -> None:
    if cancelled():
        raise asyncio.CancelledError
