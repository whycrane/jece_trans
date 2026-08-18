"""Build a locked PDF DocumentIR from one complete-document MinerU parse."""
from __future__ import annotations

import asyncio
import re
import shutil
from dataclasses import dataclass
from pathlib import Path

import fitz

from core.document_ir import BlockIR, DocumentIR, FallbackEvent, PageIR
from core.document_quality import requires_chinese
from core.mineru_client import parse_document, safe_exception_detail
from core.native_pdf_reconciliation import reconcile_native_pdf_text
from core.translation_scope import (
    IMAGE_ONLY_SKIPPED_PAGE,
    apply_page_translation_dispositions,
)


PDF_MINERU_PIPELINE_VERSION = "mineru-full-document+native-text+text-only:3"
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
            effort="medium",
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
    await _report(progress, "校验原生文字层…", 0, total)
    native_stats = await asyncio.to_thread(
        reconcile_native_pdf_text,
        ir,
        source,
        cancelled=cancelled,
    )
    ir.stage_versions["native_text_stats"] = (
        f"pages={native_stats.pages_with_native_text};"
        f"chars={native_stats.native_text_chars};"
        f"corrected={native_stats.corrected_blocks};"
        f"conflicts={native_stats.protected_token_conflicts}"
    )
    await _report(progress, "校验原生文字层…", total, total)
    promoted_asset_refs = _promote_mineru_assets(ir, parser_dir, root)
    await asyncio.to_thread(
        _classify_and_fill_pages,
        ir,
        source,
        root,
        cancelled=cancelled,
    )
    apply_page_translation_dispositions(ir, requires_translation=requires_chinese)
    await asyncio.to_thread(
        _replace_image_only_pages,
        ir,
        source,
        root,
        promoted_asset_refs=promoted_asset_refs,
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


def _promote_mineru_assets(
    ir: DocumentIR,
    parser_dir: Path,
    out_dir: Path,
) -> set[str]:
    """Copy trusted normalized MinerU assets into the parse cache asset root."""
    target_root = out_dir / "assets"
    promoted_refs: set[str] = set()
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
        promoted_refs.add(block.asset_ref)
    return promoted_refs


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
            _append_failed_page(
                ir,
                document,
                page_number,
                root,
                cancelled=cancelled,
            )
    finally:
        document.close()


def _block_has_usable_content(block: BlockIR, root: Path) -> bool:
    if block.asset_ref and _trusted_asset_is_file(root, block.asset_ref):
        return True

    structured = block.structured_content or {}
    values: list[object] = []
    if block.type in {"title", "paragraph"}:
        values.append(block.source_content)
    elif block.type == "equation":
        values.extend([
            block.source_content,
            structured.get("formula") or "",
            structured.get("latex") or "",
        ])
    elif block.type == "list":
        values.extend(structured.get("items") or [])
    elif block.type == "table":
        rows = structured.get("rows") or []
        values.extend(cell for row in rows for cell in row)
        values.extend(structured.get("caption") or [])
        values.extend(structured.get("footnote") or [])
        if not rows:
            values.append(_HTML_TAG_RE.sub("", str(structured.get("html") or "")))
    elif block.type in {"figure", "chart", "drawing"}:
        values.extend(structured.get("caption") or [])
        values.extend(structured.get("footnote") or [])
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
    *,
    cancelled=lambda: False,
) -> None:
    asset_ref = _render_original_page_preview(
        document,
        page_number,
        root,
        preview_kind="failed",
        cancelled=cancelled,
    )

    warning = f"第{page_number + 1}页未提取到有效内容，当前显示原始页面，未翻译"
    page_ir = ir.pages[page_number]
    page_ir.parse_status = "failed"
    page_ir.warnings = _unique_strings([*page_ir.warnings, warning])
    orders = [block.order for block in ir.blocks if block.page == page_number]
    ir.blocks = [block for block in ir.blocks if block.page != page_number]
    ir.blocks.append(BlockIR(
        id=f"p{page_number}-pdf-page-fallback",
        type="figure",
        page=page_number,
        order=max(orders, default=-1) + 1,
        bbox=[0, 0, 1000, 1000],
        source="pdf_page_fallback",
        structured_content={"unparsed_page": True, "caption": []},
        asset_ref=asset_ref,
        warnings=[warning],
        confidence_level="failed",
        coordinate_space="normalized",
    ))


def _replace_image_only_pages(
    ir: DocumentIR,
    source: Path,
    root: Path,
    *,
    promoted_asset_refs: set[str] | None = None,
    cancelled=lambda: False,
) -> None:
    skipped_pages = [
        page
        for page in ir.pages
        if (
            page.translation_disposition == IMAGE_ONLY_SKIPPED_PAGE
            and page.parse_status != "failed"
        )
    ]
    if not skipped_pages:
        return

    _raise_if_cancelled(cancelled)
    warning = "本页仅包含图片内容，按当前文本翻译模式未翻译"
    previews: list[BlockIR] = []
    document = fitz.open(source)
    try:
        for page_ir in skipped_pages:
            asset_ref = _render_original_page_preview(
                document,
                page_ir.index,
                root,
                preview_kind="image_only",
                cancelled=cancelled,
            )
            previews.append(BlockIR(
                id=f"p{page_ir.index}-pdf-page-scope-skip",
                type="figure",
                page=page_ir.index,
                order=0,
                bbox=[0, 0, 1000, 1000],
                source="pdf_page_scope_skip",
                structured_content={"image_only_page": True, "caption": []},
                asset_ref=asset_ref,
                warnings=[warning],
                confidence_level="high",
                coordinate_space="normalized",
            ))
    finally:
        document.close()

    _raise_if_cancelled(cancelled)
    skipped_page_numbers = {page.index for page in skipped_pages}
    removed_blocks = [
        block for block in ir.blocks if block.page in skipped_page_numbers
    ]
    retained_blocks = [
        block for block in ir.blocks if block.page not in skipped_page_numbers
    ]
    ir.blocks = [*retained_blocks, *previews]
    _delete_unreferenced_promoted_assets(
        root,
        removed_blocks,
        ir.blocks,
        promoted_asset_refs or set(),
    )
    for page_ir in skipped_pages:
        page_ir.warnings = _unique_strings([*page_ir.warnings, warning])


def _render_original_page_preview(
    document: fitz.Document,
    page_number: int,
    root: Path,
    *,
    preview_kind: str,
    cancelled=lambda: False,
) -> str:
    _raise_if_cancelled(cancelled)
    if not 0 <= page_number < document.page_count:
        raise IndexError(f"PDF页码超出范围：{page_number}")
    prefixes = {
        "failed": "unparsed-page",
        "image_only": "image-only-page",
    }
    try:
        prefix = prefixes[preview_kind]
    except KeyError as error:
        raise ValueError(f"未知原页预览类型：{preview_kind}") from error

    assets = root / "assets"
    previews = assets / "page-previews"
    if assets.is_symlink() or previews.is_symlink():
        raise ValueError("原页预览目录不可使用符号链接")
    previews.mkdir(parents=True, exist_ok=True)
    try:
        previews.resolve().relative_to(root.resolve())
    except ValueError as error:
        raise ValueError("原页预览目录必须位于任务输出目录内") from error

    name = f"{prefix}-{page_number + 1:04d}.png"
    target = previews / name
    if target.is_symlink():
        raise ValueError("原页预览文件不可使用符号链接")
    pixmap = document[page_number].get_pixmap(
        matrix=fitz.Matrix(_RENDER_DPI / 72, _RENDER_DPI / 72),
        alpha=False,
    )
    _raise_if_cancelled(cancelled)
    pixmap.save(target)
    _raise_if_cancelled(cancelled)
    asset_ref = f"assets/page-previews/{name}"
    if not _trusted_asset_is_file(root, asset_ref):
        raise OSError("原页预览未写入可信任务目录")
    return asset_ref


def _delete_unreferenced_promoted_assets(
    root: Path,
    removed_blocks: list[BlockIR],
    retained_blocks: list[BlockIR],
    promoted_asset_refs: set[str],
) -> None:
    removed_refs = {
        block.asset_ref
        for block in removed_blocks
        if block.source == "mineru" and block.asset_ref in promoted_asset_refs
    }
    retained_refs = {
        block.asset_ref for block in retained_blocks if block.asset_ref
    }
    for asset_ref in removed_refs - retained_refs:
        if not _trusted_asset_is_file(root, asset_ref):
            continue
        target = (root / asset_ref).resolve(strict=True)
        try:
            target.relative_to(root.resolve())
        except ValueError:
            continue
        target.unlink()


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
