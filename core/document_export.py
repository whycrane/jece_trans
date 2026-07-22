"""Render translated DocumentIR into complete, reusable document formats."""
from __future__ import annotations

import html
import json
import shutil
from dataclasses import dataclass
from pathlib import Path

from docx import Document
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Inches

from core.document_ir import DocumentIR
from core.document_images import _resolve_asset, original_image_name_map


CSS = """
@page { size: A4; margin: 18mm 16mm; @bottom-center { content: counter(page); } }
body { font-family: "Noto Sans CJK SC", "Microsoft YaHei", sans-serif; color:#18202a; line-height:1.65; font-size:10.5pt; }
h1,h2,h3 { page-break-after:avoid; color:#13263b; }
h1 { font-size:20pt; } h2 { font-size:16pt; } h3 { font-size:13pt; }
p { orphans:3; widows:3; text-align:justify; }
table { width:100%; border-collapse:collapse; font-size:8.5pt; page-break-inside:auto; }
tr { page-break-inside:avoid; } th,td { border:0.5pt solid #8593a3; padding:4px; vertical-align:top; }
figure { margin:12px 0; page-break-inside:avoid; } img { max-width:100%; height:auto; }
.warning { color:#9b5c00; font-size:8pt; } .formula { font-family:serif; white-space:pre-wrap; }
"""


def render_html(ir: DocumentIR, *, base_dir: Path) -> str:
    parts = ["<!doctype html><html><head><meta charset='utf-8'><style>", CSS, "</style></head><body>"]
    for block in ir.blocks:
        zh = block.translation or block.source_content
        if block.type == "title":
            level = min(3, max(1, int(block.structured_content.get("level") or 1)))
            parts.append(f"<h{level}>{html.escape(str(zh))}</h{level}>")
        elif block.type == "paragraph":
            parts.append(f"<p>{html.escape(str(zh))}</p>")
        elif block.type == "list":
            values = block.structured_content.get("translated_items") or block.structured_content.get("items") or []
            parts.append("<ul>" + "".join(f"<li>{html.escape(str(x))}</li>" for x in values) + "</ul>")
        elif block.type == "table":
            captions = block.structured_content.get("translated_caption") or block.structured_content.get("caption") or []
            if captions:
                parts.append("".join(f"<h3>{html.escape(str(x))}</h3>" for x in captions))
            try:
                asset = _resolve_asset(base_dir, block.asset_ref) if block.asset_ref else None
            except (ValueError, OSError):
                asset = None
            if asset and asset.exists():
                parts.append(f"<figure><img src='{asset.resolve().as_uri()}' alt='原始表格图片'></figure>")
            rows = block.structured_content.get("translated_rows") or block.structured_content.get("rows") or []
            if rows:
                parts.append("<table>" + "".join("<tr>" + "".join(f"<td>{html.escape(str(c))}</td>" for c in row) + "</tr>" for row in rows) + "</table>")
            footnotes = block.structured_content.get("translated_footnote") or block.structured_content.get("footnote") or []
            if footnotes:
                parts.append("".join(f"<p>{html.escape(str(x))}</p>" for x in footnotes))
        elif block.type == "equation":
            parts.append(f"<div class='formula'>{html.escape(str(zh))}</div>")
        elif block.type in {"figure", "chart", "drawing"}:
            try:
                asset = _resolve_asset(base_dir, block.asset_ref) if block.asset_ref else None
            except (ValueError, OSError):
                asset = None
            unparsed_page = bool(block.structured_content.get("unparsed_page"))
            messages = _export_warnings(ir, block) if unparsed_page else []
            parts.append("<figure>")
            if messages:
                parts.append(f"<div class='warning'>需复核：{html.escape('；'.join(messages))}</div>")
            if asset and asset.exists():
                parts.append(f"<img src='{asset.resolve().as_uri()}'>")
            captions = [] if unparsed_page else _structured_values(
                block, "translated_caption", "caption"
            )
            if captions:
                parts.append("".join(f"<figcaption>{html.escape(str(x))}</figcaption>" for x in captions))
            footnotes = [] if unparsed_page else _structured_values(
                block, "translated_footnote", "footnote"
            )
            if footnotes:
                parts.append("".join(f"<figcaption class='footnote'>{html.escape(str(x))}</figcaption>" for x in footnotes))
            labels = [] if unparsed_page else block.structured_content.get("translated_labels") or []
            originals = block.structured_content.get("labels") or []
            if labels:
                parts.append("<table><tr><th>原文标注</th><th>中文</th></tr>")
                for idx, value in enumerate(labels):
                    original = originals[idx].get("text", "") if idx < len(originals) and isinstance(originals[idx], dict) else ""
                    parts.append(f"<tr><td>{html.escape(str(original))}</td><td>{html.escape(str(value))}</td></tr>")
                parts.append("</table>")
            analysis = None if unparsed_page else block.structured_content.get("translated_analysis") or block.structured_content.get("analysis")
            if analysis:
                parts.append(f"<figcaption>{html.escape(str(analysis))}</figcaption>")
            parts.append("</figure>")
        messages = [] if block.structured_content.get("unparsed_page") else _export_warnings(ir, block)
        if messages:
            parts.append(f"<div class='warning'>需复核：{html.escape('；'.join(messages))}</div>")
    parts.append("</body></html>")
    return "".join(parts)


@dataclass(frozen=True)
class FixedLayoutResult:
    path: Path
    shortened_blocks: list[str]


def export_reader_pdf(ir: DocumentIR, dst: Path, *, base_dir: Path) -> Path:
    dst.parent.mkdir(parents=True, exist_ok=True)
    try:
        from weasyprint import HTML
        HTML(string=render_html(ir, base_dir=base_dir), base_url=str(base_dir)).write_pdf(dst)
    except (ImportError, OSError):
        _export_reader_pdf_fitz(ir, dst, base_dir=base_dir)
    return dst


def export_pdf(ir: DocumentIR, base_dir: Path, dst: Path) -> Path:
    """Backward-compatible name for the full reflowed reader PDF."""
    return export_reader_pdf(ir, dst, base_dir=base_dir)


def export_editable_docx(ir: DocumentIR, dst: Path, *, base_dir: Path) -> Path:
    document = Document()
    for block in sorted(ir.blocks, key=lambda item: (item.page, item.order)):
        anchor = _append_docx_block(document, block, base_dir)
        messages = _export_warnings(ir, block)
        if block.translation_status not in {"pending", "translated", "not_required"}:
            messages.append(f"翻译状态：{block.translation_status}")
        if messages and anchor is not None:
            document.add_comment(anchor, text="；".join(dict.fromkeys(messages)), author="JCEC工译", initials="JCEC")
    document.core_properties.comments = "由JCEC工译生成；服务地址和密钥未写入文档"
    dst.parent.mkdir(parents=True, exist_ok=True)
    document.save(dst)
    return dst


def _append_docx_block(document: Document, block, base_dir: Path):
    if block.type == "title":
        level = min(9, max(1, int(block.structured_content.get("level") or 1)))
        paragraph = document.add_heading(str(block.translation or block.source_content), level=level)
        return paragraph.runs[0] if paragraph.runs else paragraph.add_run("")
    if block.type == "paragraph":
        paragraph = document.add_paragraph(str(block.translation or block.source_content))
        return paragraph.runs[0] if paragraph.runs else paragraph.add_run("")
    if block.type == "list":
        values = block.structured_content.get("translated_items") or block.structured_content.get("items") or []
        first = None
        for value in values:
            paragraph = document.add_paragraph(str(value), style="List Bullet")
            first = first or (paragraph.runs[0] if paragraph.runs else paragraph.add_run(""))
        return first
    if block.type == "table":
        anchor = None
        try:
            asset = _resolve_asset(base_dir, block.asset_ref) if block.asset_ref else Path("")
        except (ValueError, OSError):
            asset = Path("")
        if block.asset_ref:
            paragraph = document.add_paragraph()
            if asset.is_file():
                anchor = paragraph.add_run()
                anchor.add_picture(str(asset), width=Inches(6.2))
            else:
                anchor = paragraph.add_run("[原始表格图片资源不可用]")
        captions = _structured_values(block, "translated_caption", "caption")
        for caption in captions:
            document.add_paragraph(str(caption), style="Caption")
        rows = block.structured_content.get("translated_rows") or block.structured_content.get("rows") or []
        if not rows:
            return anchor or document.add_paragraph("").add_run("")
        width = max((len(row) for row in rows), default=1)
        table = document.add_table(rows=len(rows), cols=max(1, width))
        table.style = "Table Grid"
        for ri, row in enumerate(rows):
            for ci, value in enumerate(row):
                table.cell(ri, ci).text = str(value)
        return table.cell(0, 0).paragraphs[0].runs[0]
    if block.type == "equation":
        paragraph = document.add_paragraph()
        latex = str(block.translation or block.structured_content.get("latex") or block.source_content)
        _append_editable_equation(paragraph, latex)
        return paragraph.runs[0] if paragraph.runs else paragraph.add_run(latex)
    if block.type in {"figure", "chart", "drawing"}:
        paragraph = document.add_paragraph()
        try:
            asset = _resolve_asset(base_dir, block.asset_ref) if block.asset_ref else Path("")
        except (ValueError, OSError):
            asset = Path("")
        if asset.is_file():
            run = paragraph.add_run()
            run.add_picture(str(asset), width=Inches(6.2))
            anchor = run
        else:
            anchor = paragraph.add_run("[原图资源不可用]")
        unparsed_page = bool(block.structured_content.get("unparsed_page"))
        captions = [] if unparsed_page else _structured_values(block, "translated_caption", "caption")
        if captions:
            document.add_paragraph(" ".join(str(value) for value in captions), style="Caption")
        footnotes = [] if unparsed_page else _structured_values(block, "translated_footnote", "footnote")
        for footnote in footnotes:
            document.add_paragraph(str(footnote), style="Caption")
        labels = [] if unparsed_page else block.structured_content.get("translated_labels") or []
        originals = block.structured_content.get("labels") or []
        if labels:
            table = document.add_table(rows=len(labels) + 1, cols=2)
            table.style = "Table Grid"
            table.cell(0, 0).text, table.cell(0, 1).text = "原文标注", "中文"
            for index, value in enumerate(labels, start=1):
                raw = originals[index - 1] if index - 1 < len(originals) else ""
                source = raw.get("text", "") if isinstance(raw, dict) else raw
                table.cell(index, 0).text = str(source)
                table.cell(index, 1).text = str(value)
        return anchor
    paragraph = document.add_paragraph(str(block.translation or block.source_content))
    return paragraph.runs[0] if paragraph.runs else paragraph.add_run("")


def _append_editable_equation(paragraph, text: str) -> None:
    """Write a simple editable OMML math run; complex source remains as editable text."""
    math = OxmlElement("m:oMath")
    run = OxmlElement("m:r")
    value = OxmlElement("m:t")
    value.set(qn("xml:space"), "preserve")
    value.text = text
    run.append(value)
    math.append(run)
    paragraph._p.append(math)


def export_bilingual_web(ir: DocumentIR, dst_dir: Path, *, base_dir: Path) -> Path:
    dst_dir.mkdir(parents=True, exist_ok=True)
    static = Path(__file__).parents[1] / "web" / "static"
    web_ir = _copy_web_assets(ir, dst_dir, base_dir)
    payload = json.dumps(web_ir.to_dict(), ensure_ascii=False).replace("</", "<\\/")
    shell = (static / "offline_reader.html").read_text(encoding="utf-8")
    (dst_dir / "index.html").write_text(
        shell.replace("__DOCUMENT_PAYLOAD__", payload), encoding="utf-8",
    )
    shutil.copy2(static / "offline_reader.js", dst_dir / "offline_reader.js")
    shutil.copy2(static / "formula_renderer.js", dst_dir / "formula_renderer.js")
    shutil.copy2(static / "offline_reader.css", dst_dir / "offline_reader.css")
    return dst_dir / "index.html"


def _copy_web_assets(ir: DocumentIR, dst_dir: Path, base_dir: Path) -> DocumentIR:
    web_ir = DocumentIR.from_dict(ir.to_dict())
    names = original_image_name_map(ir)
    assets = dst_dir / "assets"
    for block in web_ir.blocks:
        if not block.asset_ref:
            continue
        block.structured_content.pop("translated_asset_ref", None)
        try:
            source = _resolve_asset(base_dir, block.asset_ref)
        except (ValueError, OSError):
            source = None
        name = names.get(block.id, "")
        if source is None or not source.is_file() or not name:
            block.asset_ref = ""
            message = "原始图片资源不可用，已省略图片预览"
            if message not in block.warnings:
                block.warnings.append(message)
            continue
        target = assets / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)
        block.asset_ref = f"assets/{name}"
    return web_ir


def export_fixed_layout_pdf(ir: DocumentIR, source: Path, dst: Path) -> FixedLayoutResult:
    from core.doc_translator import export_ir_layout_pdf

    failed_pages = {
        block.page for block in ir.blocks
        if block.type in {"figure", "chart", "drawing"}
        and block.structured_content.get("unparsed_page")
    }
    render_ir = DocumentIR.from_dict(ir.to_dict())
    render_ir.blocks = [block for block in render_ir.blocks if block.page not in failed_pages]
    path, shortened = export_ir_layout_pdf(render_ir, source, dst)
    return FixedLayoutResult(path, shortened)


def _export_reader_pdf_fitz(ir: DocumentIR, dst: Path, *, base_dir: Path) -> None:
    """Dependency-light reflow fallback used when Pango/WeasyPrint is unavailable."""
    import fitz

    pdf = fitz.open()
    page = None
    y = 0.0
    width, height, margin = 595.0, 842.0, 44.0

    def ensure_page(required: float = 24.0):
        nonlocal page, y
        if page is None or y + required > height - margin:
            page = pdf.new_page(width=width, height=height)
            y = margin
        return page

    def add_text(value: str, size: float = 10.5, gap: float = 8.0, color=(0.08, 0.12, 0.18)):
        nonlocal y
        value = str(value or "").strip()
        if not value:
            return
        lines = _wrap_pdf_text(value, width - 2 * margin, size)
        line_height = size * 1.55
        for line in lines:
            ensure_page(line_height)
            page.insert_text(
                fitz.Point(margin, y + size), line,
                fontname="china-s", fontsize=size, color=color,
            )
            y += line_height
        y += gap

    try:
        for block in sorted(ir.blocks, key=lambda item: (item.page, item.order)):
            if block.type == "title":
                level = min(3, max(1, int(block.structured_content.get("level") or 1)))
                add_text(block.translation or block.source_content, {1: 18, 2: 15, 3: 12.5}[level], 12)
            elif block.type == "paragraph":
                add_text(block.translation or block.source_content)
            elif block.type == "list":
                values = block.structured_content.get("translated_items") or block.structured_content.get("items") or []
                for value in values:
                    add_text(f"• {value}", 10.5, 2)
                y += 6
            elif block.type == "table":
                try:
                    asset = _resolve_asset(base_dir, block.asset_ref) if block.asset_ref else Path("")
                except (ValueError, OSError):
                    asset = Path("")
                if asset.is_file():
                    pix = fitz.Pixmap(str(asset))
                    draw_width = min(width - 2 * margin, float(pix.width))
                    draw_height = draw_width * pix.height / max(1, pix.width)
                    height_limit = height - 2 * margin
                    if draw_height > height_limit:
                        draw_height = height_limit
                        draw_width = draw_height * pix.width / max(1, pix.height)
                    ensure_page(draw_height + 12)
                    page.insert_image(
                        fitz.Rect(margin, y, margin + draw_width, y + draw_height),
                        pixmap=pix,
                    )
                    y += draw_height + 8
                captions = _structured_values(block, "translated_caption", "caption")
                for caption in captions:
                    add_text(caption, 9, 3, color=(0.25, 0.31, 0.4))
                rows = block.structured_content.get("translated_rows") or block.structured_content.get("rows") or []
                for row in rows:
                    add_text("  │  ".join(str(value) for value in row), 8.5, 2)
                footnotes = _structured_values(block, "translated_footnote", "footnote")
                for footnote in footnotes:
                    add_text(footnote, 8.5, 3, color=(0.35, 0.39, 0.45))
                y += 7
            elif block.type == "equation":
                add_text(block.translation or block.structured_content.get("latex") or block.source_content, 11, 10)
            elif block.type in {"figure", "chart", "drawing"}:
                unparsed_page = bool(block.structured_content.get("unparsed_page"))
                if unparsed_page:
                    page, y = None, 0.0
                    ensure_page()
                    messages = _export_warnings(ir, block)
                    if messages:
                        add_text("需复核：" + "；".join(messages), 8, 6, color=(0.62, 0.32, 0))
                try:
                    asset = _resolve_asset(base_dir, block.asset_ref) if block.asset_ref else Path("")
                except (ValueError, OSError):
                    asset = Path("")
                if asset.is_file():
                    pix = fitz.Pixmap(str(asset))
                    draw_width = min(width - 2 * margin, float(pix.width))
                    draw_height = draw_width * pix.height / max(1, pix.width)
                    height_limit = (height - margin - y - 12) if unparsed_page else (height - 2 * margin)
                    if draw_height > height_limit:
                        draw_height = height_limit
                        draw_width = draw_height * pix.width / max(1, pix.height)
                    ensure_page(draw_height + 12)
                    page.insert_image(fitz.Rect(margin, y, margin + draw_width, y + draw_height), pixmap=pix)
                    y += draw_height + 8
                captions = [] if unparsed_page else _structured_values(block, "translated_caption", "caption")
                for caption in captions:
                    add_text(caption, 9, 3, color=(0.25, 0.31, 0.4))
                footnotes = [] if unparsed_page else _structured_values(block, "translated_footnote", "footnote")
                for footnote in footnotes:
                    add_text(footnote, 8.5, 3, color=(0.35, 0.39, 0.45))
                labels = [] if unparsed_page else block.structured_content.get("translated_labels") or []
                originals = block.structured_content.get("labels") or []
                for index, value in enumerate(labels):
                    raw = originals[index] if index < len(originals) else ""
                    source = raw.get("text", "") if isinstance(raw, dict) else raw
                    add_text(f"{source}  →  {value}", 8.5, 2)
            messages = [] if block.structured_content.get("unparsed_page") else _export_warnings(ir, block)
            if messages:
                add_text("需复核：" + "；".join(messages), 8, 6, color=(0.62, 0.32, 0))
        if pdf.page_count == 0:
            ensure_page()
        pdf.save(dst, garbage=3, deflate=True)
    finally:
        pdf.close()


def _wrap_pdf_text(text: str, width: float, size: float) -> list[str]:
    import fitz

    font = fitz.Font("china-s")
    lines: list[str] = []
    current = ""
    for char in text:
        if char == "\n":
            lines.append(current)
            current = ""
        elif current and font.text_length(current + char, fontsize=size) > width:
            lines.append(current)
            current = char
        else:
            current += char
    if current or not lines:
        lines.append(current)
    return lines


def _structured_values(block, translated_key: str, source_key: str) -> list:
    values = block.structured_content.get(translated_key) or block.structured_content.get(source_key) or []
    return list(values) if isinstance(values, (list, tuple)) else [values]


def _export_warnings(ir: DocumentIR, block) -> list[str]:
    values = list(block.warnings)
    if block.structured_content.get("unparsed_page"):
        page = next((page for page in ir.pages if page.index == block.page), None)
        values = [*((page.warnings if page else []) or []), *values]
    return list(dict.fromkeys(str(value) for value in values if str(value)))
