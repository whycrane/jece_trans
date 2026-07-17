"""Parse once, selectively enhance visual regions, and persist DocumentIR."""
from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path

import fitz

from core.document_ir import BlockIR, DocumentIR, FallbackEvent, PageIR
from core.document_adjudication import adjudicate_document, assert_lockable
from core.document_fusion import fuse_primary_sources
from core.document_preflight import inspect_pdf
from core.document_sources import collect_primary_sources
from core.llm_client import llm
from core.mineru_client import parse_document
from core.model_profiles import get_profile
from core.ocr_adapters import paddle_region, unlimited_pages, vision_review
from core.pdf_classify import mark_repeated_artifacts
from core.pdf_extract import extract_pdf_structure
from core.pdf_group import group_body_paragraphs


Progress = callable
FOUR_MODEL_PIPELINE_VERSION = "four-model-fusion:1"


async def build_document_ir(
    src: Path, out_dir: Path, source_hash: str, cfg: dict,
    progress=None, cancelled=lambda: False,
) -> DocumentIR:
    await _report(progress, "分析文档…", 0, 1)
    preflight = await asyncio.to_thread(inspect_pdf, src)
    await _report(progress, "分析文档…", 1, 1)
    if cancelled():
        raise asyncio.CancelledError

    await _report(
        progress,
        "MinerU与Unlimited-OCR并行解析…",
        0,
        preflight.page_count,
    )
    sources = await collect_primary_sources(
        src,
        out_dir,
        source_hash,
        cfg,
        preflight.pages,
        progress=progress,
        cancelled=cancelled,
    )
    native = await asyncio.to_thread(_legacy_ir, src, source_hash)
    structural = sources.mineru or native
    ir = fuse_primary_sources(
        structural,
        sources.unlimited,
        preflight.pages,
        native=native if sources.mineru is not None else None,
    )
    ir.source_hash = source_hash
    ir.fallback_events.extend(sources.failures)
    for event in sources.failures:
        ir.warnings.append(event.message)
        await _report(progress, event.message, 0, max(1, preflight.page_count))
    await _fill_scan_pages(ir, src, out_dir, cfg, progress, cancelled)
    await _enhance_visuals(ir, src, out_dir, cfg, progress, cancelled)
    await _report(
        progress,
        "检查解析分歧…",
        preflight.page_count,
        preflight.page_count,
    )
    ir = await adjudicate_document(
        ir,
        src,
        out_dir,
        cfg,
        progress=progress,
        cancelled=cancelled,
    )
    ir.save(Path(out_dir) / "prelock_english_ir.json")
    assert_lockable(ir)
    ir.blocks.sort(key=lambda b: (b.page, b.order))
    for order, block in enumerate(ir.blocks):
        block.order = order
    ir.stage_versions.update({
        "preflight": "1",
        "primary_sources": "1",
        "fusion": "1",
        "adjudication": "1",
    })
    ir.save(out_dir / "locked_english_ir.json")
    ir.save(out_dir / "document_ir.json")
    return ir


def _legacy_ir(src: Path, source_hash: str) -> DocumentIR:
    text_blocks, tables, figures, dims = extract_pdf_structure(src)
    body, _ = mark_repeated_artifacts(text_blocks, dims)
    paragraphs = group_body_paragraphs(body, dims)
    blocks: list[BlockIR] = []
    order = 0
    for item in sorted(paragraphs + tables + figures, key=_legacy_key):
        typ = item["type"]
        if typ == "text":
            rect = item["rects"][0]
            bbox = [rect["x"], rect["y"], rect["x"] + rect["w"], rect["y"] + rect["h"]]
            page = rect["page"]
            block = BlockIR(f"p{page}-b{order}", "paragraph", page, order, bbox,
                            source="native", source_content=item.get("text", ""),
                            coordinate_space="native")
        else:
            rect = item["rect"]
            bbox = [rect["x"], rect["y"], rect["x"] + rect["w"], rect["y"] + rect["h"]]
            structured = {"rows": item.get("rows", [])} if typ == "table" else {}
            block = BlockIR(f"p{rect['page']}-b{order}", "table" if typ == "table" else "figure",
                            rect["page"], order, bbox, source="native", structured_content=structured,
                            coordinate_space="native")
        blocks.append(block)
        order += 1
    pages = [PageIR(i, d["w"], d["h"]) for i, d in enumerate(dims)]
    return DocumentIR("pymupdf-fallback", fitz.VersionBind, source_hash, len(pages), pages, blocks)


def _legacy_key(item: dict):
    rect = item.get("rect") or (item.get("rects") or [{}])[0]
    return (rect.get("page", 0), rect.get("y", 0), rect.get("x", 0))


def _table_needs_enhancement(block: BlockIR) -> bool:
    html = str(block.structured_content.get("html") or "")
    rows = block.structured_content.get("rows") or []
    if block.confidence is not None and block.confidence < 0.65:
        return True
    if not rows:
        return True
    widths = {len(row) for row in rows}
    cells = [str(cell).strip() for row in rows for cell in row]
    return len(widths) != 1 or (cells and sum(not cell for cell in cells) / len(cells) > 0.7) or "<table" not in html.lower()


def _clip_for_block(page: fitz.Page, bbox: list[float], *, normalized: bool = True) -> fitz.Rect:
    x0, y0, x1, y1 = bbox
    if normalized:
        x0, x1 = x0 / 1000 * page.rect.width, x1 / 1000 * page.rect.width
        y0, y1 = y0 / 1000 * page.rect.height, y1 / 1000 * page.rect.height
    return fitz.Rect(x0, y0, x1, y1) & page.rect


async def _enhance_visuals(ir, src, out_dir, cfg, progress, cancelled):
    targets = [b for b in ir.blocks if b.type in {"figure", "chart", "drawing"} or (b.type == "table" and _table_needs_enhancement(b))]
    if not targets:
        return
    if not get_profile("paddle_ocr_vl", cfg).get("enabled"):
        return
    assets = out_dir / "assets"
    assets.mkdir(parents=True, exist_ok=True)
    pdf = fitz.open(src)
    try:
        for idx, block in enumerate(targets):
            if cancelled():
                raise asyncio.CancelledError
            if block.page >= len(pdf):
                block.warnings.append("页面索引超出PDF范围")
                continue
            clip = _clip_for_block(
                pdf[block.page], block.bbox,
                normalized=block.coordinate_space == "normalized",
            )
            if clip.is_empty:
                block.warnings.append("视觉区域坐标无效")
                continue
            png = pdf[block.page].get_pixmap(matrix=fitz.Matrix(3, 3), clip=clip).tobytes("png")
            asset_name = hashlib.sha256(png).hexdigest() + ".png"
            (assets / asset_name).write_bytes(png)
            block.asset_ref = f"assets/{asset_name}"
            task = "table" if block.type == "table" else "chart" if block.type == "chart" else "spotting"
            try:
                result = await paddle_region(png, task, cfg)
                raw_dir = out_dir / "raw_responses"
                raw_dir.mkdir(parents=True, exist_ok=True)
                (raw_dir / f"{block.id}-{task}.json").write_text(
                    json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
                )
                data = result.get("data") or {}
                if task == "table" and isinstance(data, dict) and data.get("rows"):
                    original_rows = block.structured_content.get("rows") or []
                    if original_rows and original_rows != data["rows"]:
                        block.structured_content["mineru_rows"] = original_rows
                        block.warnings.append("MinerU与PaddleOCR-VL表格结构冲突，已采用区域识别结果")
                    block.structured_content["rows"] = data["rows"]
                    block.source = "paddle"
                elif isinstance(data, dict) and data.get("labels"):
                    block.structured_content["labels"] = data["labels"]
                    if data.get("summary"):
                        block.structured_content["analysis"] = data["summary"]
                    block.source = "paddle"
                    if block.type in {"chart", "drawing"}:
                        try:
                            reviewed = await vision_review(png, data, cfg)
                            if reviewed:
                                (raw_dir / f"{block.id}-vision-review.json").write_text(
                                    json.dumps(reviewed, ensure_ascii=False, indent=2), encoding="utf-8"
                                )
                            if reviewed.get("summary"):
                                block.structured_content["analysis"] = reviewed["summary"]
                            block.warnings.extend(str(x) for x in reviewed.get("warnings", []) if x)
                        except Exception as review_err:
                            message = f"视觉复核调用失败，已保留PaddleOCR-VL识别结果：{review_err}"
                            block.warnings.append(message)
                            _add_fallback(
                                ir, "通用视觉模型", "图表复核", "保留PaddleOCR-VL识别结果",
                                message, page=block.page, block_id=block.id,
                            )
                            await _report(progress, "视觉复核调用失败，保留现有识别结果…", idx, len(targets))
                elif result.get("raw"):
                    block.warnings.append("PaddleOCR-VL返回内容无法结构化")
            except Exception as err:
                message = f"PaddleOCR-VL调用失败，已保留原解析结构：{err}"
                block.warnings.append(message)
                _add_fallback(
                    ir, "PaddleOCR-VL", task, "保留MinerU/PyMuPDF原解析结构",
                    message, page=block.page, block_id=block.id,
                )
                await _report(progress, "PaddleOCR-VL调用失败，使用原解析结构兜底…", idx, len(targets))
            await _report(progress, "识别表格与图片…", idx + 1, len(targets))
    finally:
        pdf.close()


def _page_has_text(ir: DocumentIR, page: int) -> bool:
    parts = []
    for block in ir.blocks:
        if block.page != page:
            continue
        parts.append(block.source_content)
        parts.extend(str(x) for x in block.structured_content.get("items") or [])
        parts.extend(str(cell) for row in block.structured_content.get("rows") or [] for cell in row)
        parts.extend(str(x.get("text", "")) for x in block.structured_content.get("labels") or [] if isinstance(x, dict))
    text = "".join(parts)
    return len(text.strip()) >= 20 and text.count("�") < max(2, len(text) // 20)


async def _fill_scan_pages(ir, src, out_dir, cfg, progress, cancelled):
    missing = [p for p in range(ir.page_count) if not _page_has_text(ir, p)]
    if not missing:
        return
    groups: list[list[int]] = []
    for page in missing:
        if not groups or page != groups[-1][-1] + 1 or len(groups[-1]) >= 8:
            groups.append([page])
        else:
            groups[-1].append(page)
    pdf = fitz.open(src)
    unlimited_enabled = get_profile("unlimited_ocr", cfg).get("enabled")
    try:
        for idx, group in enumerate(groups):
            if cancelled():
                raise asyncio.CancelledError
            images = [pdf[p].get_pixmap(matrix=fitz.Matrix(300 / 72, 300 / 72)).tobytes("png") for p in group]
            try:
                if not unlimited_enabled:
                    await _general_vision_scan(ir, group, images, cfg)
                    await _report(progress, "使用通用视觉模型识别扫描页面…", idx + 1, len(groups))
                    continue
                result = await unlimited_pages(images, cfg)
                raw_dir = out_dir / "raw_responses"
                raw_dir.mkdir(parents=True, exist_ok=True)
                (raw_dir / f"pages-{group[0] + 1}-{group[-1] + 1}-unlimited.json").write_text(
                    json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
                )
                text = (result.get("text") or "").strip()
                if text:
                    # Unlimited's long response does not guarantee stable per-page delimiters.
                    # Preserve the group on its first page and flag it for review.
                    ir.blocks.append(BlockIR(
                        id=f"p{group[0]}-unlimited", type="paragraph", page=group[0], order=10_000 + group[0],
                        bbox=[0, 0, 1000, 1000], source="unlimited", source_content=text,
                        confidence=None, coordinate_space="normalized",
                        warnings=["扫描页OCR结果覆盖连续页面，需抽样复核"] if len(group) > 1 else [],
                    ))
            except Exception as err:
                message = f"Unlimited-OCR调用失败，已使用通用视觉模型兜底解析：{err}"
                ir.warnings.append(message)
                _add_fallback(
                    ir, "Unlimited-OCR", "扫描页解析", "通用视觉模型",
                    message, page=group[0],
                )
                await _report(progress, "Unlimited-OCR调用失败，使用通用视觉模型兜底解析…", idx, len(groups))
                try:
                    await _general_vision_scan(ir, group, images, cfg)
                except Exception as fallback_err:
                    failed = f"通用视觉兜底也调用失败，已保留原始页面供人工复核：{fallback_err}"
                    ir.warnings.append(failed)
                    _add_fallback(
                        ir, "通用视觉模型", "扫描页兜底解析", "保留原始页面供人工复核",
                        failed, page=group[0],
                    )
            await _report(progress, "识别扫描页面…", idx + 1, len(groups))
    finally:
        pdf.close()


async def _general_vision_scan(ir: DocumentIR, pages: list[int], images: list[bytes], cfg: dict) -> None:
    for page, image in zip(pages, images):
        text = (await llm.vision_extract(image, cfg)).strip()
        if not text:
            raise RuntimeError("通用视觉模型未配置或返回为空")
        ir.blocks.append(BlockIR(
            id=f"p{page}-vision-fallback", type="paragraph", page=page,
            order=20_000 + page, bbox=[0, 0, 1000, 1000], source="vision",
            source_content=text, confidence=None, coordinate_space="normalized",
            warnings=["扫描页由通用视觉模型兜底识别，需抽样复核"],
        ))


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


async def _report(cb, stage, done, total):
    if not cb:
        return
    value = cb(stage, done, total)
    if asyncio.iscoroutine(value):
        await value
