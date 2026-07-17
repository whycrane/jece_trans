"""Build a locked PDF DocumentIR with MinerU and page-scoped visual fallback."""
from __future__ import annotations

import asyncio
import re
import shutil
from pathlib import Path

import fitz

from core.document_ir import BlockIR, DocumentIR, FallbackEvent, PageIR
from core.document_preflight import PreflightResult, inspect_pdf
from core.llm_client import llm
from core.mineru_client import parse_document, safe_exception_detail


Progress = callable
MINERU_VLM_PIPELINE_VERSION = "mineru-vlm-fast:1"
# Compatibility for workers and cached task records created before the fast-path rename.
FOUR_MODEL_PIPELINE_VERSION = MINERU_VLM_PIPELINE_VERSION
_RENDER_DPI = 300
_HTML_TAG_RE = re.compile(r"<[^>]+>")


async def build_document_ir(
    src: Path,
    out_dir: Path,
    source_hash: str,
    cfg: dict,
    progress=None,
    cancelled=lambda: False,
) -> DocumentIR:
    """Parse a PDF once with MinerU and visually recover only unusable pages."""
    source = Path(src)
    root = Path(out_dir)
    await _report(progress, "解析文档…", 0, 1)
    preflight = await asyncio.to_thread(inspect_pdf, source)
    if cancelled():
        raise asyncio.CancelledError

    total = max(1, preflight.page_count)
    await _report(progress, "使用MinerU解析文档…", 0, total)
    parser_dir = root / "mineru"
    mineru_failed = False
    try:
        ir = await parse_document(
            source, parser_dir, source_hash, cfg, cancelled=cancelled,
        )
    except asyncio.CancelledError:
        raise
    except Exception as error:
        mineru_failed = True
        ir = _empty_ir(preflight, source_hash)
        message = (
            "MinerU调用失败，已使用多模态翻译模型整页读图："
            f"{safe_exception_detail(error)}"
        )
        _add_fallback(
            ir,
            "MinerU",
            "PDF 结构解析",
            "多模态模型整页读图",
            message,
        )
        ir.warnings.append(message)
        await _report(progress, "MinerU调用失败，使用多模态模型整页读图…", 0, total)

    if cancelled():
        raise asyncio.CancelledError
    _align_ir_to_pdf(ir, preflight)
    if not mineru_failed:
        _promote_mineru_assets(ir, parser_dir, root)

    missing = _missing_pages(ir, preflight.page_count)
    if missing:
        await _fill_pages_with_multimodal(
            ir,
            source,
            missing,
            cfg,
            progress=progress,
            cancelled=cancelled,
            whole_document=mineru_failed,
        )

    still_missing = _missing_pages(ir, preflight.page_count)
    if still_missing:
        pages = "、".join(str(page + 1) for page in still_missing[:20])
        suffix = "等页面" if len(still_missing) > 20 else "页"
        raise RuntimeError(
            f"MinerU 与多模态翻译模型均未取得完整页面内容（第{pages}{suffix}）"
        )
    if cancelled():
        raise asyncio.CancelledError

    ir.blocks.sort(key=lambda block: (block.page, block.order, block.id))
    for order, block in enumerate(ir.blocks):
        block.order = order
        block.locked = True
        if not block.final_source:
            block.final_source = block.source
    ir.parser_name = "mineru-vlm-fast"
    ir.source_hash = source_hash
    ir.stage_versions.update({"parser": MINERU_VLM_PIPELINE_VERSION})
    ir.save(root / "locked_english_ir.json")
    ir.save(root / "document_ir.json")
    await _report(progress, "解析文档…", preflight.page_count, total)
    return ir


def _empty_ir(preflight: PreflightResult, source_hash: str) -> DocumentIR:
    return DocumentIR(
        parser_name="mineru-vlm-fast",
        parser_version="translation-model-page-vision",
        source_hash=source_hash,
        page_count=preflight.page_count,
        pages=_preflight_pages(preflight),
        blocks=[],
        page_profiles=list(preflight.pages),
    )


def _preflight_pages(preflight: PreflightResult) -> list[PageIR]:
    dimensions = {
        int(item.get("page", index)): item
        for index, item in enumerate(preflight.dimensions)
        if isinstance(item, dict)
    }
    return [
        PageIR(
            index=page,
            width=float(dimensions.get(page, {}).get("width") or 0),
            height=float(dimensions.get(page, {}).get("height") or 0),
        )
        for page in range(preflight.page_count)
    ]


def _align_ir_to_pdf(ir: DocumentIR, preflight: PreflightResult) -> None:
    """Use the source PDF as page authority while retaining MinerU geometry."""
    existing = {page.index: page for page in ir.pages if 0 <= page.index < preflight.page_count}
    fallback = {page.index: page for page in _preflight_pages(preflight)}
    ir.pages = [existing.get(index) or fallback[index] for index in range(preflight.page_count)]
    invalid = [block for block in ir.blocks if not 0 <= block.page < preflight.page_count]
    if invalid:
        ir.warnings.append("MinerU返回了超出PDF页数的内容块，已忽略")
        ir.blocks = [block for block in ir.blocks if 0 <= block.page < preflight.page_count]
    ir.page_count = preflight.page_count
    ir.page_profiles = list(preflight.pages)


def _promote_mineru_assets(ir: DocumentIR, parser_dir: Path, out_dir: Path) -> None:
    """Move normalized MinerU image assets to the parse cache's shared asset root."""
    target_root = out_dir / "assets"
    for block in ir.blocks:
        ref = Path(block.asset_ref or "")
        if not ref.parts:
            continue
        if ref.is_absolute() or any(part == ".." for part in ref.parts):
            block.warnings.append("MinerU图片资源引用无效")
            block.asset_ref = ""
            continue
        candidates = (parser_dir / "mineru" / ref, parser_dir / ref)
        source = next((candidate for candidate in candidates if candidate.is_file()), None)
        if source is None:
            block.warnings.append("MinerU图片资源缺失")
            continue
        target = target_root / ref.name
        target.parent.mkdir(parents=True, exist_ok=True)
        if not target.exists():
            shutil.copy2(source, target)
        block.asset_ref = f"assets/{target.name}"


def _missing_pages(ir: DocumentIR, page_count: int) -> list[int]:
    return [page for page in range(page_count) if not _page_has_usable_content(ir, page)]


def _page_has_usable_content(ir: DocumentIR, page: int) -> bool:
    for block in ir.blocks:
        if block.page != page:
            continue
        values: list[object] = [block.source_content]
        structured = block.structured_content or {}
        values.extend(structured.get("items") or [])
        values.extend(cell for row in structured.get("rows") or [] for cell in row)
        values.extend(structured.get("caption") or [])
        values.extend(structured.get("footnote") or [])
        values.append(structured.get("analysis") or "")
        values.extend(
            label.get("text", "") if isinstance(label, dict) else label
            for label in structured.get("labels") or []
        )
        if not (structured.get("rows") or []):
            values.append(_HTML_TAG_RE.sub("", str(structured.get("html") or "")))
        if any(_is_usable_text(value) for value in values):
            return True
    return False


def _is_usable_text(value: object) -> bool:
    text = " ".join(str(value or "").split())
    if not text or text.count("�") >= max(2, len(text) // 5):
        return False
    return any(character.isalnum() for character in text)


async def _fill_pages_with_multimodal(
    ir: DocumentIR,
    src: Path,
    pages: list[int],
    cfg: dict,
    *,
    progress=None,
    cancelled=lambda: False,
    whole_document: bool = False,
) -> None:
    if not pages:
        return
    document = fitz.open(src)
    try:
        for index, page_number in enumerate(pages):
            if cancelled():
                raise asyncio.CancelledError
            page = document[page_number]
            image = page.get_pixmap(
                matrix=fitz.Matrix(_RENDER_DPI / 72, _RENDER_DPI / 72),
                alpha=False,
            ).tobytes("png")
            try:
                text = str(await llm.vision_extract(image, cfg) or "").strip()
            except asyncio.CancelledError:
                raise
            except Exception as error:
                message = (
                    f"多模态翻译模型第{page_number + 1}页读图失败："
                    f"{safe_exception_detail(error)}"
                )
                _add_fallback(
                    ir,
                    "多模态翻译模型",
                    "页面读图",
                    "任务失败",
                    message,
                    page=page_number,
                )
                ir.warnings.append(message)
            else:
                if _is_usable_text(text):
                    ir.blocks.append(BlockIR(
                        id=f"p{page_number}-translation-model-fallback",
                        type="paragraph",
                        page=page_number,
                        order=20_000 + page_number,
                        bbox=[0, 0, 1000, 1000],
                        source="translation_model",
                        source_content=text,
                        confidence=None,
                        coordinate_space="normalized",
                        warnings=["该页由多模态翻译模型读图兜底，需抽样复核"],
                    ))
                    _add_fallback(
                        ir,
                        "MinerU",
                        "整页解析失败" if whole_document else "页面缺字",
                        "多模态模型读图",
                        "MinerU页面缺少可用文字，已使用多模态翻译模型读图",
                        page=page_number,
                    )
                else:
                    message = f"多模态翻译模型第{page_number + 1}页读图未返回可用内容"
                    _add_fallback(
                        ir,
                        "多模态翻译模型",
                        "页面读图",
                        "任务失败",
                        message,
                        page=page_number,
                    )
                    ir.warnings.append(message)
            stage = (
                "MinerU调用失败，使用多模态模型整页读图…"
                if whole_document
                else "MinerU页面缺字，使用多模态模型补齐…"
            )
            await _report(progress, stage, index + 1, len(pages))
    finally:
        document.close()


def _add_fallback(
    ir: DocumentIR,
    service: str,
    capability: str,
    fallback: str,
    message: str,
    *,
    page: int | None = None,
    block_id: str = "",
) -> None:
    ir.fallback_events.append(FallbackEvent(
        service=service,
        capability=capability,
        fallback=fallback,
        message=str(message)[:500],
        page=page,
        block_id=block_id,
    ))


async def _report(callback, stage: str, done: int, total: int) -> None:
    if callback is None:
        return
    value = callback(stage, done, total)
    if asyncio.iscoroutine(value):
        await value
