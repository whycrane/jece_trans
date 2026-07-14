"""Render a translated DocumentIR as a complete reflowed Chinese PDF."""
from __future__ import annotations

import html
from pathlib import Path

from core.document_ir import DocumentIR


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
            rows = block.structured_content.get("translated_rows") or block.structured_content.get("rows") or []
            if rows:
                parts.append("<table>" + "".join("<tr>" + "".join(f"<td>{html.escape(str(c))}</td>" for c in row) + "</tr>" for row in rows) + "</table>")
        elif block.type == "equation":
            parts.append(f"<div class='formula'>{html.escape(str(zh))}</div>")
        elif block.type in {"figure", "chart", "drawing"}:
            asset = base_dir / block.asset_ref if block.asset_ref else None
            parts.append("<figure>")
            if asset and asset.exists():
                parts.append(f"<img src='{asset.resolve().as_uri()}'>")
            captions = block.structured_content.get("translated_caption") or block.structured_content.get("caption") or []
            if captions:
                parts.append("".join(f"<figcaption>{html.escape(str(x))}</figcaption>" for x in captions))
            labels = block.structured_content.get("translated_labels") or []
            originals = block.structured_content.get("labels") or []
            if labels:
                parts.append("<table><tr><th>原文标注</th><th>中文</th></tr>")
                for idx, value in enumerate(labels):
                    original = originals[idx].get("text", "") if idx < len(originals) and isinstance(originals[idx], dict) else ""
                    parts.append(f"<tr><td>{html.escape(str(original))}</td><td>{html.escape(str(value))}</td></tr>")
                parts.append("</table>")
            analysis = block.structured_content.get("translated_analysis") or block.structured_content.get("analysis")
            if analysis:
                parts.append(f"<figcaption>{html.escape(str(analysis))}</figcaption>")
            parts.append("</figure>")
        if block.warnings:
            parts.append(f"<div class='warning'>需复核：{html.escape('；'.join(block.warnings))}</div>")
    parts.append("</body></html>")
    return "".join(parts)


def export_pdf(ir: DocumentIR, base_dir: Path, dst: Path) -> Path:
    from weasyprint import HTML

    dst.parent.mkdir(parents=True, exist_ok=True)
    HTML(string=render_html(ir, base_dir=base_dir), base_url=str(base_dir)).write_pdf(dst)
    return dst
