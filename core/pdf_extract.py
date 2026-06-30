from __future__ import annotations

from pathlib import Path

import fitz

from core.pdf_models import RawTextBlock, rect_of


def open_pdf_or_error(src: Path) -> fitz.Document:
    try:
        pdf = fitz.open(src)
    except Exception as e:
        raise ValueError("无法打开该 PDF：文件可能被加密或已损坏，请使用解密后的 PDF 重新上传。") from e
    if pdf.needs_pass:
        pdf.close()
        raise ValueError("该 PDF 受密码保护，请先解密后再上传。")
    return pdf


def extract_pdf_structure(src: Path) -> tuple[list[RawTextBlock], list[dict], list[dict], list[dict]]:
    pdf = open_pdf_or_error(src)
    try:
        page_dims = [{"w": p.rect.width, "h": p.rect.height} for p in pdf]
        text_blocks: list[RawTextBlock] = []
        tables: list[dict] = []
        figures: list[dict] = []
        for pno, page in enumerate(pdf):
            table_rects = []
            try:
                found = page.find_tables(strategy="lines_strict").tables
            except Exception:
                found = []
            for table in found:
                rows = _clean_rows(table.extract())
                if not rows:
                    continue
                bbox = list(table.bbox)
                region = fitz.Rect(bbox)
                png = page.get_pixmap(matrix=fitz.Matrix(2.0, 2.0), clip=region).tobytes("png")
                tables.append({"type": "table", "rows": rows, "png": png, "rect": rect_of(pno, bbox), "_bbox": region})
                table_rects.append(region)

            page_chars = 0
            page_has_large_image = False
            for block in page.get_text("dict")["blocks"]:
                bbox = list(block["bbox"])
                if block.get("type") != 0:
                    ib = fitz.Rect(bbox)
                    if ib.width >= 80 and ib.height >= 80:
                        page_has_large_image = True
                        png = page.get_pixmap(matrix=fitz.Matrix(2.0, 2.0), clip=ib).tobytes("png")
                        figures.append({"type": "figure", "rect": rect_of(pno, bbox), "png": png, "text": "", "zh": ""})
                    continue
                bb = fitz.Rect(bbox)
                center = fitz.Point((bb.x0 + bb.x1) / 2, (bb.y0 + bb.y1) / 2)
                if any(r.contains(center) for r in table_rects):
                    continue
                spans = [s for line in block["lines"] for s in line["spans"]]
                text = " ".join(" ".join(s["text"].split()) for s in spans).strip()
                if not text:
                    continue
                text_blocks.append({"page": pno, "bbox": bbox, "text": text, "size": spans[0]["size"] if spans else 10.0})
                page_chars += len(text)

            if page_chars < 20 and page_has_large_image and not any(f["rect"]["page"] == pno for f in figures):
                png = page.get_pixmap(matrix=fitz.Matrix(2.0, 2.0)).tobytes("png")
                figures.append({"type": "figure", "rect": rect_of(pno, list(page.rect)), "png": png, "text": "", "zh": ""})
        return text_blocks, tables, figures, page_dims
    finally:
        pdf.close()


def _clean_rows(rows: list) -> list:
    rows = [[(c or "").strip() for c in row] for row in rows]
    rows = [r for r in rows if any(r)]
    if not rows:
        return []
    ncol = max(len(r) for r in rows)
    keep = [c for c in range(ncol) if any(c < len(r) and r[c] for r in rows)]
    return [[r[c] if c < len(r) else "" for c in keep] for r in rows]
