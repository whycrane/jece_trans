"""Deterministic PDF inspection used before any model request."""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path

import fitz

from core.document_ir import PageProfile


_FORMULA_RE = re.compile(r"(?:[=∑√±≤≥]|\b(?:sin|cos|log|exp)\s*\()")
_SIGNALS = {
    "oversized",
    "ruled_table",
    "dense_lines",
    "formula_like",
    "multi_column",
    "low_text",
}


@dataclass(frozen=True)
class PreflightResult:
    page_count: int
    pages: list[PageProfile]
    source_sha256: str
    dimensions: list[dict]


def inspect_pdf(path: Path) -> PreflightResult:
    """Inspect PDF geometry and text without calling an OCR or language model."""
    source = Path(path)
    digest = _sha256(source)
    profiles: list[PageProfile] = []
    dimensions: list[dict] = []
    try:
        pdf = fitz.open(source)
    except Exception as error:
        raise ValueError("无法打开该 PDF：文件可能已损坏。") from error
    try:
        if pdf.needs_pass:
            raise ValueError("该 PDF 受密码保护，请先解密后再上传。")
        for index, page in enumerate(pdf):
            text = page.get_text("text") or ""
            text_chars = len(text.strip())
            image_ratio = _image_coverage(page)
            signals = _page_signals(page, text)
            replacement_ratio = text.count("�") / max(1, len(text))
            if text_chars < 20 and image_ratio >= 0.60:
                kind = "scan"
            elif "oversized" in signals or "dense_lines" in signals:
                kind = "drawing"
            elif replacement_ratio > 0.05 or image_ratio >= 0.20:
                kind = "mixed"
            else:
                kind = "native_text"
            profiles.append(PageProfile(index, kind, text_chars, image_ratio, signals))
            dimensions.append({
                "page": index,
                "width": float(page.rect.width),
                "height": float(page.rect.height),
                "rotation": int(page.rotation),
            })
    finally:
        pdf.close()
    return PreflightResult(len(profiles), profiles, digest, dimensions)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _image_coverage(page: fitz.Page) -> float:
    rectangles: list[fitz.Rect] = []
    seen: set[int] = set()
    for image in page.get_images(full=True):
        xref = int(image[0])
        if xref in seen:
            continue
        seen.add(xref)
        for rect in page.get_image_rects(xref):
            clipped = fitz.Rect(rect) & page.rect
            if not clipped.is_empty:
                rectangles.append(clipped)
    page_area = max(1.0, page.rect.width * page.rect.height)
    return min(1.0, _union_area(rectangles) / page_area)


def _union_area(rectangles: list[fitz.Rect]) -> float:
    xs = sorted({value for rect in rectangles for value in (rect.x0, rect.x1)})
    area = 0.0
    for left, right in zip(xs, xs[1:]):
        if right <= left:
            continue
        spans = sorted(
            (rect.y0, rect.y1)
            for rect in rectangles
            if rect.x0 < right and rect.x1 > left
        )
        covered = 0.0
        start = end = None
        for low, high in spans:
            if start is None:
                start, end = low, high
            elif low <= end:
                end = max(end, high)
            else:
                covered += end - start
                start, end = low, high
        if start is not None:
            covered += end - start
        area += (right - left) * covered
    return area


def _page_signals(page: fitz.Page, text: str) -> list[str]:
    signals: list[str] = []
    if page.rect.width > 1200 or page.rect.height > 1200:
        signals.append("oversized")
    horizontal = vertical = segments = 0
    for drawing in page.get_drawings():
        for item in drawing.get("items", []):
            kind = item[0]
            if kind == "l":
                first, second = item[1], item[2]
                segments += 1
                if abs(first.y - second.y) <= 1:
                    horizontal += 1
                if abs(first.x - second.x) <= 1:
                    vertical += 1
            elif kind == "re":
                segments += 4
                horizontal += 2
                vertical += 2
    if horizontal >= 2 and vertical >= 2:
        signals.append("ruled_table")
    if segments >= 200:
        signals.append("dense_lines")
    if _FORMULA_RE.search(text):
        signals.append("formula_like")
    blocks = [block for block in page.get_text("blocks") if str(block[4]).strip()]
    left = any(block[0] < page.rect.width * 0.35 for block in blocks)
    right = any(block[0] > page.rect.width * 0.50 for block in blocks)
    if len(blocks) >= 4 and left and right:
        signals.append("multi_column")
    if len(text.strip()) < 20:
        signals.append("low_text")
    return [signal for signal in signals if signal in _SIGNALS]
