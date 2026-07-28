"""Deterministic publication checks for translated DocumentIR artifacts."""
from __future__ import annotations

import re
from pathlib import Path

from core.document_fusion import extract_protected_tokens
from core.document_ir import DocumentIR
from core.translation_scope import translation_units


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
    units, slots = translation_units(ir)
    for unit_id, source in units.items():
        slot = slots[unit_id]
        block = slot[0]
        yield unit_id, source, _slot_translation(slot), block


def _slot_translation(slot: tuple) -> str:
    block, kind, *indexes = slot
    if kind == "text":
        return str(block.translation or "")
    if kind == "list":
        translated = block.structured_content.get("translated_items")
        return str(_at(translated, indexes[0]) or "")
    if kind == "cell":
        translated = block.structured_content.get("translated_rows")
        target_row = _at(translated, indexes[0], default=[])
        return str(_at(target_row, indexes[1]) or "")
    if kind == "caption":
        translated = block.structured_content.get("translated_caption")
        return str(_at(translated, indexes[0]) or "")
    if kind == "footnote":
        translated = block.structured_content.get("translated_footnote")
        return str(_at(translated, indexes[0]) or "")
    return ""


def _at(values, index: int, default=""):
    return values[index] if isinstance(values, list) and index < len(values) else default
