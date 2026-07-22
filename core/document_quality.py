"""Deterministic publication checks for translated DocumentIR artifacts."""
from __future__ import annotations

import re
from pathlib import Path

from core.document_fusion import extract_protected_tokens
from core.document_ir import BlockIR, DocumentIR


_CJK = re.compile(r"[\u3400-\u9fff]")
_ENGLISH_WORD = re.compile(r"[A-Za-z]{2,}")
_PLACEHOLDER = re.compile(r"⟦KEEP_\d{4}⟧")


class PublicationBlocked(RuntimeError):
    pass


def requires_chinese(source: str) -> bool:
    value = str(source or "")
    for token in extract_protected_tokens(value):
        value = value.replace(token, " ")
    return bool(_ENGLISH_WORD.search(value))


def _has_english_residue(value: str) -> bool:
    cleaned = _PLACEHOLDER.sub(" ", str(value or ""))
    for token in extract_protected_tokens(cleaned):
        cleaned = cleaned.replace(token, " ")
    return bool(_ENGLISH_WORD.search(cleaned))


def is_real_chinese(source: str, translated: str) -> bool:
    source_value = " ".join(str(source or "").split())
    translated_value = " ".join(str(translated or "").split())
    if not requires_chinese(source_value):
        return bool(translated_value and translated_value == source_value)
    if _has_english_residue(translated_value):
        return False
    if len(source_value) >= 40 and len(translated_value) < max(2, len(source_value) // 10):
        return False
    return bool(
        translated_value
        and translated_value != source_value
        and _CJK.search(translated_value)
    )


def evaluate_release(
    ir: DocumentIR,
    *,
    required_artifacts: dict[str, Path],
    stage_timings_ms: dict | None = None,
    model_versions: dict | None = None,
    allow_incomplete_translation: bool = False,
) -> dict:
    units = list(_translated_units(ir))
    missing_chinese: list[str] = []
    token_mismatches: list[str] = []
    unlocked: list[str] = []
    translated_count = 0
    for unit_id, source, translated, block in units:
        if not block.locked:
            unlocked.append(unit_id)
        if is_real_chinese(source, translated):
            translated_count += 1
        else:
            missing_chinese.append(unit_id)
        if extract_protected_tokens(source) != extract_protected_tokens(translated):
            token_mismatches.append(unit_id)
    if unlocked:
        raise PublicationBlocked(f"英文中间稿尚未锁定：{','.join(unlocked[:10])}")
    if missing_chinese and not allow_incomplete_translation:
        raise PublicationBlocked(
            f"仍有内容未得到真实中文译文：{','.join(missing_chinese[:10])}"
        )
    if token_mismatches and not allow_incomplete_translation:
        raise PublicationBlocked(
            "位号、数字、单位或标准号校验失败：" + ",".join(token_mismatches[:10])
        )
    missing_artifacts = [
        role for role, path in required_artifacts.items() if not _artifact_ready(Path(path))
    ]
    if missing_artifacts:
        raise PublicationBlocked("结果文件缺失或不可读取：" + "、".join(missing_artifacts))
    fallback_pages = {
        event.page for event in ir.fallback_events if event.page is not None
    }
    low_pages = {
        block.page for block in ir.blocks if block.confidence_level == "low"
    }
    open_conflict_pages = {
        block.page
        for conflict in ir.conflicts
        if conflict.status == "open"
        for block in ir.blocks
        if block.id == conflict.block_id
    }
    risk_pages = sorted(fallback_pages | low_pages | open_conflict_pages)
    if missing_chinese or token_mismatches:
        quality_level = "可用，需复核未译内容"
    elif open_conflict_pages:
        quality_level = "存在风险"
    elif risk_pages or ir.fallback_events:
        quality_level = "可用，建议抽查"
    else:
        quality_level = "可靠"
    total = len(units)
    return {
        "status": "pass",
        "quality_level": quality_level,
        "translated_blocks": translated_count,
        "translation_coverage": translated_count / total if total else 1.0,
        "untranslated_blocks": missing_chinese,
        "partial_delivery": bool(missing_chinese),
        "protected_token_retention": (
            1.0 - (len(token_mismatches) / total if total else 0.0)
        ),
        "protected_token_mismatches": token_mismatches,
        "fallback_count": len(ir.fallback_events),
        "conflict_count": len(ir.conflicts),
        "adjudicated_count": sum(
            block.final_source.startswith("qwen_adjudicated:") for block in ir.blocks
        ),
        "risk_pages": [page + 1 for page in risk_pages],
        "required_artifacts": {
            role: "ready" for role in sorted(required_artifacts)
        },
        "stage_timings_ms": dict(stage_timings_ms or {}),
        "model_versions": dict(model_versions or {}),
    }


def _artifact_ready(path: Path) -> bool:
    if path.is_file():
        try:
            return path.stat().st_size > 0
        except OSError:
            return False
    if path.is_dir():
        try:
            return any(item.is_file() and item.stat().st_size > 0 for item in path.rglob("*"))
        except OSError:
            return False
    return False


def _translated_units(ir: DocumentIR):
    for block in ir.blocks:
        if block.type in {"title", "paragraph", "equation"} and block.source_content.strip():
            yield block.id, block.source_content, str(block.translation or ""), block
        elif block.type == "list":
            sources = block.structured_content.get("items") or []
            translated = block.structured_content.get("translated_items") or []
            for index, source in enumerate(sources):
                if str(source).strip():
                    yield f"{block.id}:list:{index}", str(source), _at(translated, index), block
        elif block.type == "table":
            sources = block.structured_content.get("rows") or []
            translated = block.structured_content.get("translated_rows") or []
            for row_index, row in enumerate(sources):
                for column_index, source in enumerate(row):
                    if str(source).strip():
                        target_row = _at(translated, row_index, default=[])
                        yield (
                            f"{block.id}:cell:{row_index}:{column_index}",
                            str(source),
                            _at(target_row, column_index),
                            block,
                        )
        elif block.type in {"figure", "chart", "drawing"}:
            captions = block.structured_content.get("caption") or []
            translated_captions = block.structured_content.get("translated_caption") or []
            for index, source in enumerate(captions):
                if str(source).strip():
                    yield (
                        f"{block.id}:caption:{index}",
                        str(source),
                        _at(translated_captions, index),
                        block,
                    )
            footnotes = block.structured_content.get("footnote") or []
            translated_footnotes = block.structured_content.get("translated_footnote") or []
            for index, source in enumerate(footnotes):
                if str(source).strip():
                    yield (
                        f"{block.id}:footnote:{index}",
                        str(source),
                        _at(translated_footnotes, index),
                        block,
                    )
            labels = block.structured_content.get("labels") or []
            translated = block.structured_content.get("translated_labels") or []
            for index, label in enumerate(labels):
                source = label.get("text") if isinstance(label, dict) else str(label)
                if str(source).strip():
                    yield f"{block.id}:label:{index}", str(source), _at(translated, index), block


def _at(values, index: int, default=""):
    return values[index] if isinstance(values, list) and index < len(values) else default
