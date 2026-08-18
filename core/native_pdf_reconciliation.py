"""Conservatively reconcile MinerU prose with a PDF's native text layer.

MinerU remains the whole-document structure parser.  For digitally generated PDFs,
PyMuPDF supplies a second, local text witness so punctuation, ligatures, engineering
identifiers, and selectable prose do not need to be inferred from layout parsing.
Only high-similarity, geometry-compatible matches are allowed to replace MinerU
prose; tables, equations, figures, and unmatched content remain MinerU-authoritative.
"""
from __future__ import annotations

import asyncio
import difflib
import re
import unicodedata
from dataclasses import dataclass
from pathlib import Path

import fitz

from core.document_fusion import extract_protected_tokens
from core.document_ir import BlockCandidate, DocumentIR, PageProfile


NATIVE_RECONCILIATION_VERSION = "pymupdf-native-reconcile:1"
_TEXT_TYPES = {"title", "paragraph"}
_SENTENCE_HYPHEN = re.compile(r"[A-Za-z]-$")


@dataclass(frozen=True)
class _NativeBlock:
    page: int
    bbox: tuple[float, float, float, float]
    text: str


@dataclass(frozen=True)
class NativeReconciliationStats:
    pages_with_native_text: int
    native_text_chars: int
    corrected_blocks: int
    protected_token_conflicts: int

    def to_dict(self) -> dict[str, int]:
        return {
            "pages_with_native_text": self.pages_with_native_text,
            "native_text_chars": self.native_text_chars,
            "corrected_blocks": self.corrected_blocks,
            "protected_token_conflicts": self.protected_token_conflicts,
        }


def reconcile_native_pdf_text(
    ir: DocumentIR,
    source: Path,
    *,
    cancelled=lambda: False,
) -> NativeReconciliationStats:
    """Use trustworthy selectable PDF text to correct matching MinerU prose blocks."""
    document = fitz.open(source)
    try:
        native_by_page: dict[int, list[_NativeBlock]] = {}
        profiles: list[PageProfile] = []
        total_chars = 0
        pages_with_text = 0
        for page_number, page in enumerate(document):
            _raise_if_cancelled(cancelled)
            blocks, image_area = _native_page_blocks(page, page_number)
            native_by_page[page_number] = blocks
            text_chars = sum(len(block.text) for block in blocks)
            total_chars += text_chars
            if text_chars:
                pages_with_text += 1
            page_area = max(1.0, float(page.rect.width * page.rect.height))
            image_ratio = min(1.0, image_area / page_area)
            kind, signals = _profile_page(text_chars, image_ratio)
            profiles.append(PageProfile(
                page=page_number,
                kind=kind,
                text_chars=text_chars,
                image_ratio=round(image_ratio, 4),
                signals=signals,
            ))

        corrected = 0
        token_conflicts = 0
        for block in ir.blocks:
            _raise_if_cancelled(cancelled)
            if block.type not in _TEXT_TYPES or not block.source_content.strip():
                continue
            matched = _best_native_match(block, native_by_page.get(block.page, []), document)
            if matched is None:
                continue
            similarity, candidate = matched
            source_tokens = extract_protected_tokens(block.source_content)
            native_tokens = extract_protected_tokens(candidate.text)
            if source_tokens != native_tokens:
                token_conflicts += 1
                continue
            block.candidates.append(BlockCandidate(
                service="pymupdf_native",
                content=candidate.text,
                bbox=_normalized_bbox(candidate.bbox, document[block.page].rect),
            ))
            if similarity >= 0.88 and _canonical(candidate.text) != _canonical(block.source_content):
                block.source_content = candidate.text
                corrected += 1

        ir.page_profiles = profiles
        ir.stage_versions["native_text"] = NATIVE_RECONCILIATION_VERSION
        return NativeReconciliationStats(
            pages_with_native_text=pages_with_text,
            native_text_chars=total_chars,
            corrected_blocks=corrected,
            protected_token_conflicts=token_conflicts,
        )
    finally:
        document.close()


def _native_page_blocks(
    page: fitz.Page,
    page_number: int,
) -> tuple[list[_NativeBlock], float]:
    try:
        raw_blocks = page.get_text("dict", sort=True).get("blocks") or []
    except TypeError:  # Older PyMuPDF versions do not expose the sort keyword.
        raw_blocks = page.get_text("dict").get("blocks") or []
    blocks: list[_NativeBlock] = []
    image_area = 0.0
    for raw in raw_blocks:
        bbox = tuple(float(value) for value in (raw.get("bbox") or [0, 0, 0, 0])[:4])
        if raw.get("type") != 0:
            image_area += _rect_area(bbox)
            continue
        lines = []
        for line in raw.get("lines") or []:
            text = "".join(str(span.get("text") or "") for span in line.get("spans") or [])
            text = " ".join(text.split())
            if text:
                lines.append(text)
        text = _join_lines(lines)
        if _reliable_text(text):
            blocks.append(_NativeBlock(page_number, bbox, text))
    return blocks, image_area


def _join_lines(lines: list[str]) -> str:
    result = ""
    for line in lines:
        if not result:
            result = line
        elif _SENTENCE_HYPHEN.search(result) and line[:1].islower():
            result = result[:-1] + line
        else:
            result += " " + line
    return " ".join(result.split())


def _best_native_match(block, candidates: list[_NativeBlock], document: fitz.Document):
    if not candidates or block.page < 0 or block.page >= document.page_count:
        return None
    page_rect = document[block.page].rect
    mineru_bbox = _pdf_bbox(block.bbox, page_rect, block.coordinate_space)
    source = block.source_content
    best: tuple[float, float, _NativeBlock] | None = None
    for candidate in candidates:
        similarity = _similarity(source, candidate.text)
        overlap = _iou(mineru_bbox, candidate.bbox)
        if similarity < 0.72 and not (similarity >= 0.52 and overlap >= 0.45):
            continue
        score = similarity + overlap * 0.18
        if best is None or score > best[0]:
            best = (score, similarity, candidate)
    return (best[1], best[2]) if best is not None else None


def _profile_page(text_chars: int, image_ratio: float) -> tuple[str, list[str]]:
    signals: list[str] = []
    if text_chars >= 200:
        signals.append("原生文字层充足")
    elif text_chars:
        signals.append("原生文字层稀疏")
    else:
        signals.append("无可用原生文字层")
    if image_ratio >= 0.65:
        signals.append("图片占比较高")
    elif image_ratio >= 0.20:
        signals.append("包含较多图片")
    if text_chars >= 200 and image_ratio < 0.65:
        return "native_text", signals
    if text_chars >= 40:
        return "mixed", signals
    if image_ratio >= 0.40:
        return "image_heavy", signals
    return "sparse", signals


def _reliable_text(value: str) -> bool:
    text = str(value or "").strip()
    if not text or "\ufffd" in text:
        return False
    printable = sum(character.isprintable() for character in text) / len(text)
    alphanumeric = sum(character.isalnum() for character in text) / len(text)
    return printable >= 0.96 and alphanumeric >= 0.18


def _canonical(value: str) -> str:
    text = unicodedata.normalize("NFKC", str(value or "")).casefold()
    text = text.replace("ﬁ", "fi").replace("ﬂ", "fl")
    return " ".join(re.sub(r"\s+", " ", text).split())


def _similarity(left: str, right: str) -> float:
    return difflib.SequenceMatcher(None, _canonical(left), _canonical(right)).ratio()


def _pdf_bbox(values, page_rect: fitz.Rect, coordinate_space: str):
    bbox = tuple(float(value) for value in (values or [0, 0, 0, 0])[:4])
    if coordinate_space == "normalized":
        return (
            bbox[0] / 1000 * page_rect.width,
            bbox[1] / 1000 * page_rect.height,
            bbox[2] / 1000 * page_rect.width,
            bbox[3] / 1000 * page_rect.height,
        )
    return bbox


def _normalized_bbox(values, page_rect: fitz.Rect) -> list[float]:
    x0, y0, x1, y1 = values
    if page_rect.width <= 0 or page_rect.height <= 0:
        return []
    return [
        x0 / page_rect.width * 1000,
        y0 / page_rect.height * 1000,
        x1 / page_rect.width * 1000,
        y1 / page_rect.height * 1000,
    ]


def _rect_area(values) -> float:
    x0, y0, x1, y1 = values
    return max(0.0, x1 - x0) * max(0.0, y1 - y0)


def _iou(left, right) -> float:
    lx0, ly0, lx1, ly1 = left
    rx0, ry0, rx1, ry1 = right
    intersection = max(0.0, min(lx1, rx1) - max(lx0, rx0)) * max(
        0.0, min(ly1, ry1) - max(ly0, ry0)
    )
    union = _rect_area(left) + _rect_area(right) - intersection
    return intersection / union if union > 0 else 0.0


def _raise_if_cancelled(cancelled) -> None:
    if cancelled():
        raise asyncio.CancelledError
