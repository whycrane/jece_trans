from __future__ import annotations

import re
from collections import defaultdict

from core.pdf_models import RawTextBlock

TITLE_BLOCK_STRONG_RE = re.compile(
    r"\b(DWG|DRAWING|TITLE|DRAWN|CHECKED|APPROVED|PROJECT|CLIENT)\b",
    re.IGNORECASE,
)


def normalize_artifact_text(text: str) -> str:
    value = re.sub(r"\b\d+\b", "<n>", text.lower())
    value = re.sub(r"\s+", " ", value).strip()
    return value


def looks_like_title_block(text: str) -> bool:
    return bool(TITLE_BLOCK_STRONG_RE.search(text or ""))


def is_top_or_bottom_band(block: RawTextBlock, page_height: float, band_ratio: float = 0.10) -> bool:
    y0, y1 = block["bbox"][1], block["bbox"][3]
    band = page_height * band_ratio
    return y1 <= band or y0 >= page_height - band


def artifact_key(block: RawTextBlock, page_height: float) -> tuple[str, str, int]:
    y0 = block["bbox"][1]
    band = "top" if y0 < page_height / 2 else "bottom"
    x_bucket = int(block["bbox"][0] // 24)
    return (band, normalize_artifact_text(block["text"]), x_bucket)


def mark_repeated_artifacts(
    blocks: list[RawTextBlock],
    page_dims: list[dict],
    min_pages: int = 2,
) -> tuple[list[RawTextBlock], list[RawTextBlock]]:
    candidates: list[tuple[RawTextBlock, tuple[str, str, int]]] = []
    for block in blocks:
        page_height = page_dims[block["page"]]["h"]
        if is_top_or_bottom_band(block, page_height):
            candidates.append((block, artifact_key(block, page_height)))

    pages_by_key: dict[tuple[str, str, int], set[int]] = defaultdict(set)
    for block, key in candidates:
        pages_by_key[key].add(block["page"])

    repeated_ids = {
        id(block)
        for block, key in candidates
        if len(pages_by_key[key]) >= min_pages
    }

    body: list[RawTextBlock] = []
    artifacts: list[RawTextBlock] = []
    for block in blocks:
        if id(block) in repeated_ids and not looks_like_title_block(block["text"]):
            artifacts.append(block)
        else:
            body.append(block)
    return body, artifacts
