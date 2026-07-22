"""Build a locked PDF DocumentIR from one complete-document MinerU parse."""
from __future__ import annotations

import asyncio
import re
import shutil
from dataclasses import dataclass
from pathlib import Path

import fitz

from core.document_ir import BlockIR, DocumentIR, FallbackEvent, PageIR
from core.mineru_client import parse_document, safe_exception_detail


PDF_MINERU_PIPELINE_VERSION = "mineru-full-document:1"
# Compatibility for workers and cached task records that still import the old name.
FOUR_MODEL_PIPELINE_VERSION = PDF_MINERU_PIPELINE_VERSION
_RENDER_DPI = 150
_HTML_TAG_RE = re.compile(r"<[^>]+>")


@dataclass(frozen=True)
class _PdfMetadata:
    page_count: int
    pages: list[PageIR]


async def build_document_ir(
    src: Path,
    out_dir: Path,
    source_hash: str,
    cfg: dict,
    progress=None,
    cancelled=lambda: False,
) -> DocumentIR:
    """Parse every PDF once through MinerU and preserve failed pages as images."""
    source = Path(src)
    root = Path(out_dir)
    root.mkdir(parents=True, exist_ok=True)

    await _report(progress, "准备解析…", 0, 1)
    metadata = await asyncio.to_thread(_read_pdf_metadata, source)
    if cancelled():
        raise asyncio.CancelledError
    await _report(progress, "准备解析…", 1, 1)

    total = max(1, metadata.page_count)
    parser_dir = root / "mineru-request"
    await _report(progress, "MinerU整篇解析…", 0, total)
    try:
        ir = await parse_document(
            source,
            parser_dir,
            source_hash,
            cfg,
            effort="high",
            cancelled=cancelled,
        )
    except asyncio.CancelledError:
        raise
    except Exception as error:
        ir = _empty_ir(metadata, source_hash)
        message = f"MinerU整篇解析失败：{safe_exception_detail(error)}"
        ir.warnings.append(message)
        _add_fallback(
            ir,
            service="MinerU",
            capability="整篇PDF解析",
            fallback="显示PDF原页",
            message=message,
        )
    await _report(progress, "MinerU整篇解析…", total, total)

    if cancelled():
        raise asyncio.CancelledError
    await _report(progress, "整理页码与图片…", 0, metadata.page_count)
    _align_ir_to_pdf(ir, metadata)
    _promote_mineru_assets(ir, parser_dir, root)
    await asyncio.to_thread(
        _classify_and_fill_pages,
        ir,
        source,
        root,
        cancelled=cancelled,
    )
    _raise_if_cancelled(cancelled)
    for done in range(1, metadata.page_count + 1):
        _raise_if_cancelled(cancelled)
        await _report(progress, "整理页码与图片…", done, metadata.page_count)
        _raise_if_cancelled(cancelled)

    _raise_if_cancelled(cancelled)
    ir.blocks.sort(key=lambda block: (block.page, block.order, block.id))
    _raise_if_cancelled(cancelled)
    for block in ir.blocks:
        block.locked = True
        if not block.final_source:
            block.final_source = block.source
    ir.parser_name = "mineru-full-document"
    ir.parser_version = PDF_MINERU_PIPELINE_VERSION
    ir.source_hash = source_hash
    ir.stage_versions.update({"parser": PDF_MINERU_PIPELINE_VERSION})
    _save_ir_outputs(ir, root, cancelled)
    return ir


def _read_pdf_metadata(source: Path) -> _PdfMetadata:
    """Read only source page count and dimensions; never inspect page content."""
    document = fitz.open(source)
    try:
        if document.needs_pass:
            raise ValueError("该 PDF 受密码保护，请先解密后再上传。")
        pages = [
            PageIR(index, float(page.rect.width), float(page.rect.height))
            for index, page in enumerate(document)
        ]
        return _PdfMetadata(page_count=len(pages), pages=pages)
    finally:
        document.close()


def _empty_ir(metadata: _PdfMetadata, source_hash: str) -> DocumentIR:
    return DocumentIR(
        parser_name="mineru-full-document",
        parser_version=PDF_MINERU_PIPELINE_VERSION,
        source_hash=source_hash,
        page_count=metadata.page_count,
        pages=_source_pages(metadata),
        blocks=[],
    )


def _source_pages(metadata: _PdfMetadata) -> list[PageIR]:
    return [
        PageIR(
            index=page.index,
            width=page.width,
            height=page.height,
        )
        for page in metadata.pages
    ]


def _align_ir_to_pdf(ir: DocumentIR, metadata: _PdfMetadata) -> None:
    """Make source-PDF page indices and dimensions authoritative."""
    returned_pages = {
        page.index: page for page in ir.pages if 0 <= page.index < metadata.page_count
    }
    pages = _source_pages(metadata)
    for page in pages:
        returned = returned_pages.get(page.index)
        if returned is not None:
            page.parse_status = returned.parse_status
            page.warnings = list(returned.warnings)
    ir.pages = pages

    invalid = [block for block in ir.blocks if not 0 <= block.page < metadata.page_count]
    if invalid:
        ir.warnings.append("MinerU返回了超出PDF页数的内容块，已忽略")
        ir.blocks = [
            block for block in ir.blocks if 0 <= block.page < metadata.page_count
        ]
    ir.page_count = metadata.page_count
    ir.page_profiles = []


def _promote_mineru_assets(ir: DocumentIR, parser_dir: Path, out_dir: Path) -> None:
    """Copy trusted normalized MinerU assets into the parse cache asset root."""
    target_root = out_dir / "assets"
    for block in ir.blocks:
        if block.source != "mineru" or not block.asset_ref:
            continue
        ref = Path(block.asset_ref)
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


def _classify_and_fill_pages(
    ir: DocumentIR,
    source: Path,
    root: Path,
    *,
    cancelled=lambda: False,
) -> None:
    failed_pages: list[int] = []
    for page in ir.pages:
        if cancelled():
            raise asyncio.CancelledError
        blocks = [block for block in ir.blocks if block.page == page.index]
        warnings = list(page.warnings)
        for block in blocks:
            warnings.extend(block.warnings)
        page.warnings = _unique_strings(warnings)
        usable = any(_block_has_usable_content(block, root) for block in blocks)
        if not usable:
            page.parse_status = "failed"
            failed_pages.append(page.index)
        elif page.warnings:
            page.parse_status = "partial"
        else:
            page.parse_status = "parsed"

    if not failed_pages:
        return
    document = fitz.open(source)
    try:
        for page_number in failed_pages:
            if cancelled():
                raise asyncio.CancelledError
            _append_failed_page(ir, document, page_number, root)
    finally:
        document.close()


def _block_has_usable_content(block: BlockIR, root: Path) -> bool:
    if block.asset_ref and _trusted_asset_is_file(root, block.asset_ref):
        return True

    structured = block.structured_content or {}
    values: list[object] = [block.source_content]
    values.extend(structured.get("items") or [])
    values.extend(cell for row in structured.get("rows") or [] for cell in row)
    values.extend(structured.get("caption") or [])
    values.extend(structured.get("footnote") or [])
    values.append(structured.get("formula") or "")
    values.append(structured.get("latex") or "")
    values.append(structured.get("analysis") or "")
    if not (structured.get("rows") or []):
        values.append(_HTML_TAG_RE.sub("", str(structured.get("html") or "")))
    return any(_is_usable_text(value) for value in values)


def _trusted_asset_is_file(root: Path, asset_ref: str) -> bool:
    ref = Path(asset_ref)
    if ref.is_absolute() or not ref.parts or ".." in ref.parts:
        return False
    asset_root = root.resolve()
    candidate = root
    for part in ref.parts:
        candidate = candidate / part
        if candidate.is_symlink():
            return False
    try:
        target = candidate.resolve(strict=True)
        target.relative_to(asset_root)
    except (OSError, ValueError):
        return False
    return target.is_file()


def _append_failed_page(
    ir: DocumentIR,
    document: fitz.Document,
    page_number: int,
    root: Path,
) -> None:
    assets = root / "assets"
    assets.mkdir(parents=True, exist_ok=True)
    name = f"unparsed-page-{page_number + 1:04d}.png"
    target = assets / name
    page = document[page_number]
    page.get_pixmap(
        matrix=fitz.Matrix(_RENDER_DPI / 72, _RENDER_DPI / 72),
        alpha=False,
    ).save(target)

    warning = f"第{page_number + 1}页未提取到有效内容，当前显示原始页面，未翻译"
    page_ir = ir.pages[page_number]
    page_ir.parse_status = "failed"
    page_ir.warnings = _unique_strings([*page_ir.warnings, warning])
    orders = [block.order for block in ir.blocks if block.page == page_number]
    ir.blocks.append(BlockIR(
        id=f"p{page_number}-pdf-page-fallback",
        type="figure",
        page=page_number,
        order=max(orders, default=-1) + 1,
        bbox=[0, 0, 1000, 1000],
        source="pdf_page_fallback",
        structured_content={"unparsed_page": True, "caption": []},
        asset_ref=f"assets/{name}",
        warnings=[warning],
        confidence_level="failed",
        coordinate_space="normalized",
    ))


def _is_usable_text(value: object) -> bool:
    text = " ".join(str(value or "").split())
    if not text or text.count("�") >= max(2, len(text) // 5):
        return False
    return any(character.isalnum() for character in text)


def _unique_strings(values: list[object]) -> list[str]:
    result: list[str] = []
    for value in values:
        text = str(value)
        if text and text not in result:
            result.append(text)
    return result


def _add_fallback(
    ir: DocumentIR,
    service: str,
    capability: str,
    fallback: str,
    message: str,
) -> None:
    ir.fallback_events.append(FallbackEvent(
        service=service,
        capability=capability,
        fallback=fallback,
        message=str(message)[:500],
    ))


def _raise_if_cancelled(cancelled) -> None:
    if cancelled():
        raise asyncio.CancelledError


def _save_ir_outputs(ir: DocumentIR, root: Path, cancelled) -> None:
    locked = root / "locked_english_ir.json"
    document = root / "document_ir.json"
    locked_temp = root / ".locked_english_ir.json.tmp"
    document_temp = root / ".document_ir.json.tmp"
    try:
        _raise_if_cancelled(cancelled)
        ir.save(locked_temp)
        _raise_if_cancelled(cancelled)
        ir.save(document_temp)
        _raise_if_cancelled(cancelled)
        locked_temp.replace(locked)
        document_temp.replace(document)
    finally:
        locked_temp.unlink(missing_ok=True)
        document_temp.unlink(missing_ok=True)


async def _report(callback, stage: str, done: int, total: int) -> None:
    if callback is None:
        return
    value = callback(stage, done, total)
    if asyncio.iscoroutine(value):
        await value
