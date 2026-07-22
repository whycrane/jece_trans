"""PDF-only plain-text translation for page-aligned DocumentIR units."""
from __future__ import annotations

import asyncio
import hashlib
import re
from copy import deepcopy
from pathlib import Path

import config_store
from config import settings
from core.document_ir import BlockIR, DocumentIR
from core.document_quality import is_real_chinese, requires_chinese
from core.glossary import build_glossary_prompt, load_glossary
from core.llm_client import llm
from core.model_profiles import role_limit
from core.text_protection import protect, restore
from core.versioned_translation import assign_translation, translation_units


_SENTENCE_BREAK = re.compile(r"(?<=[.!?;。！？；])\s+")
_CONTEXT_PREFIX = "以下同页上下文只用于消歧，不要写入译文："
_FALLBACK_WARNING = "翻译失败，已保留原文"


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
            chunks.extend(segment[index:index + maximum] for index in range(0, len(segment), maximum))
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
        )
        for unit_id, source in units.items()
    ]
    results = await asyncio.gather(*tasks, return_exceptions=True)

    failed_units: list[dict] = []
    untranslated_units: list[str] = []
    total = len(units)
    for done, ((unit_id, source), result) in enumerate(zip(units.items(), results), start=1):
        if cancelled():
            raise asyncio.CancelledError
        if isinstance(result, asyncio.CancelledError):
            raise result
        if isinstance(result, BaseException):
            assign_translation(slots[unit_id], source, [_FALLBACK_WARNING])
            failed_units.append({"id": unit_id, "issues": ["translation_failed"]})
            untranslated_units.append(unit_id)
        else:
            assign_translation(slots[unit_id], result, [])
        if progress:
            progress_result = progress("文本翻译…", done, total)
            if hasattr(progress_result, "__await__"):
                await progress_result

    if failed_units:
        output.warnings.append(
            f"{len(failed_units)}个内容单元翻译失败，已保留原文"
        )
    return output, {
        "total": total,
        "failed": len(failed_units),
        "failed_units": failed_units,
        "untranslated": len(untranslated_units),
        "untranslated_units": untranslated_units,
        "partial_delivery": bool(untranslated_units),
        "test_only": bool(runtime_cfg.get("use_mock")),
    }


async def _translate_one(
    unit_id: str,
    source: str,
    slot: tuple,
    ir: DocumentIR,
    glossary_prompt: str,
    cfg: dict,
    raw_dir: Path | None,
) -> str:
    block = slot[0]
    if block.structured_content.get("unparsed_page"):
        return source
    if not requires_chinese(source):
        return source

    context = page_context(ir, block)
    translated_chunks: list[str] = []
    for chunk_index, chunk in enumerate(split_source(source, settings.doc_chunk_chars)):
        protected = protect(chunk)
        raw_cb = None
        if raw_dir is not None:
            digest = hashlib.sha256(unit_id.encode("utf-8")).hexdigest()[:16]
            raw_path = raw_dir / f"translation-{digest}-{chunk_index:03d}.txt"
            raw_cb = lambda raw, path=raw_path: path.write_text(str(raw), encoding="utf-8")
        async with role_limit("translation_model", cfg):
            translated = await llm.translate_text(
                protected.text,
                glossary_prompt + context,
                cfg=cfg,
                raw_cb=raw_cb,
            )
        restored, missing = restore(translated, protected.tokens)
        if missing:
            raise ValueError("protected tokens missing")
        translated_chunks.append(restored.strip())

    result = " ".join(part for part in translated_chunks if part)
    if not is_real_chinese(source, result):
        raise ValueError("translation is not valid Chinese")
    return result
