"""Deterministic alignment and conflict classification for primary OCR evidence."""
from __future__ import annotations

import copy
import difflib
import re
import unicodedata

from core.document_ir import (
    BlockCandidate,
    BlockIR,
    ConflictRecord,
    DocumentIR,
    PageIR,
    PageProfile,
)


_PROTECTED_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:GB|HG|SH|API|ASME|ISO)\s*\d+(?:[-.]\d+)*(?![A-Za-z0-9])"
    r"|(?<![A-Za-z0-9])[A-Z]{1,6}-\d{2,6}[A-Z]?(?![A-Za-z0-9])"
    r"|(?<![A-Za-z0-9.])[-+]?\d+(?:\.\d+)?(?![A-Za-z0-9.])"
    r"|(?<![A-Za-z0-9])(?:m3/h|m³/h|Nm3/h|MPa|kPa|Pa|bar|psi|mm|cm|kg|t/h|°C|K|V|A|Hz)(?![A-Za-z0-9])",
    re.IGNORECASE,
)


def extract_protected_tokens(text: str) -> list[str]:
    return [match.group(0) for match in _PROTECTED_RE.finditer(str(text or ""))]


def fuse_primary_sources(
    mineru: DocumentIR | None,
    unlimited_groups: list[dict],
    preflight_pages: list[PageProfile],
    *,
    native: DocumentIR | None = None,
) -> DocumentIR:
    base = copy.deepcopy(mineru) if mineru is not None else _geometry_fallback(
        unlimited_groups, preflight_pages
    )
    base.parser_name = "four-model-fusion"
    base.page_profiles = list(preflight_pages)
    base.conflicts = []
    matched_chunks: set[tuple[int, int]] = set()
    for block in base.blocks:
        original_service = (
            "pymupdf"
            if mineru is not None and mineru.parser_name.startswith("pymupdf")
            else "mineru" if mineru is not None else "unlimited_ocr"
        )
        original = BlockCandidate(
            original_service,
            _block_text(block),
            list(block.bbox),
            dict(block.structured_content),
        )
        block.candidates = [original]
        native_candidate = _best_native_candidate(block, native)
        if native_candidate is not None:
            block.candidates.append(native_candidate)
        best = _best_unlimited_candidate(block, unlimited_groups)
        if best is not None and mineru is not None:
            group_index, chunk_index, candidate, score = best
            if score >= 0.20:
                block.candidates.append(candidate)
                matched_chunks.add((group_index, chunk_index))
        conflict = _classify_conflict(block)
        if conflict is None:
            similarity = _candidate_similarity(block.candidates[0], block.candidates[1])
            block.final_source = "consensus"
            block.confidence_level = "high" if similarity >= 0.94 else "medium"
            block.locked = True
        else:
            block.final_source = block.candidates[0].service
            block.confidence_level = "low"
            block.locked = False
            base.conflicts.append(conflict)
    if mineru is not None:
        _append_unmatched_unlimited(base, unlimited_groups, matched_chunks)
    base.blocks.sort(key=lambda item: (item.page, item.order, item.bbox[1], item.bbox[0]))
    for order, block in enumerate(base.blocks):
        block.order = order
    return base


def _geometry_fallback(
    unlimited_groups: list[dict], profiles: list[PageProfile]
) -> DocumentIR:
    page_count = max(
        [profile.page for profile in profiles]
        + [page for group in unlimited_groups for page in group.get("pages", [])],
        default=-1,
    ) + 1
    pages = [PageIR(index, 0, 0) for index in range(page_count)]
    blocks = []
    for order, group in enumerate(unlimited_groups):
        group_pages = [int(page) for page in group.get("pages", [])]
        page = group_pages[0] if group_pages else 0
        text = str(group.get("text") or "").strip()
        blocks.append(BlockIR(
            id=f"p{page}-unlimited-{order}",
            type="paragraph",
            page=page,
            order=order,
            bbox=[0, 0, 1000, 1000],
            source="unlimited",
            source_content=text,
            candidates=[BlockCandidate(
                "unlimited_ocr", text, [], raw_ref=str(group.get("raw_ref") or "")
            )],
        ))
    return DocumentIR("four-model-fusion", "1", "", page_count, pages, blocks)


def _block_text(block: BlockIR) -> str:
    if block.source_content.strip():
        return block.source_content.strip()
    structured = block.structured_content
    if block.type == "table":
        return "\n".join(" | ".join(str(cell) for cell in row) for row in structured.get("rows", []))
    if block.type == "list":
        return "\n".join(str(item) for item in structured.get("items", []))
    labels = structured.get("labels") or []
    return "\n".join(
        str(item.get("text") or "") for item in labels if isinstance(item, dict)
    ).strip()


def _best_unlimited_candidate(
    block: BlockIR, groups: list[dict]
) -> tuple[int, int, BlockCandidate, float] | None:
    source = _block_text(block)
    best = None
    for index, group in enumerate(groups):
        if block.page not in group.get("pages", []):
            continue
        chunks = _text_chunks(str(group.get("text") or ""))
        if not chunks:
            continue
        chunk_index, chunk = max(
            enumerate(chunks), key=lambda item: _text_similarity(source, item[1])
        )
        score = _text_similarity(source, chunk)
        candidate = BlockCandidate(
            "unlimited_ocr",
            chunk,
            [],
            raw_ref=str(group.get("raw_ref") or ""),
        )
        if best is None or score > best[3]:
            best = (index, chunk_index, candidate, score)
    return best


def _best_native_candidate(
    block: BlockIR,
    native: DocumentIR | None,
) -> BlockCandidate | None:
    if native is None:
        return None
    source = _block_text(block)
    if not source:
        return None
    candidates: list[tuple[float, BlockCandidate]] = []
    for candidate_block in native.blocks:
        if (
            candidate_block.page != block.page
            or not _compatible_types(block, candidate_block)
        ):
            continue
        content = _block_text(candidate_block)
        if not _reliable_native_text(content):
            continue
        bbox = _normalized_native_bbox(candidate_block, native)
        similarity = _text_similarity(source, content)
        overlap = _bbox_iou(block.bbox, bbox) if block.bbox and bbox else 0.0
        if similarity < 0.82 and not (similarity >= 0.55 and overlap >= 0.35):
            continue
        candidates.append((
            similarity + overlap * 0.25,
            BlockCandidate(
                "pymupdf_native",
                content,
                bbox,
                dict(candidate_block.structured_content),
            ),
        ))
    return max(candidates, key=lambda item: item[0])[1] if candidates else None


def _compatible_types(left: BlockIR, right: BlockIR) -> bool:
    return left.type == right.type or {
        left.type,
        right.type,
    } <= {"title", "paragraph"}


def _reliable_native_text(text: str) -> bool:
    value = str(text or "").strip()
    if not value or "\ufffd" in value:
        return False
    printable_ratio = sum(character.isprintable() for character in value) / len(value)
    alphanumeric_ratio = sum(character.isalnum() for character in value) / len(value)
    return printable_ratio >= 0.95 and alphanumeric_ratio >= 0.20


def _normalized_native_bbox(block: BlockIR, native: DocumentIR) -> list[float]:
    bbox = list(block.bbox)
    if block.coordinate_space == "normalized" or len(bbox) < 4:
        return bbox
    page = next(
        (item for item in native.pages if item.index == block.page),
        None,
    )
    if page is None or page.width <= 0 or page.height <= 0:
        return []
    return [
        bbox[0] / page.width * 1000,
        bbox[1] / page.height * 1000,
        bbox[2] / page.width * 1000,
        bbox[3] / page.height * 1000,
    ]


def _text_chunks(text: str) -> list[str]:
    chunks = [" ".join(part.split()) for part in re.split(r"\n\s*\n|\n", text) if part.strip()]
    return chunks or ([" ".join(text.split())] if text.strip() else [])


def _canonical(text: str) -> str:
    value = unicodedata.normalize("NFKC", str(text or "")).casefold()
    value = re.sub(r"[`*_#|]+", " ", value)
    return " ".join(value.split())


def _text_similarity(left: str, right: str) -> float:
    return difflib.SequenceMatcher(None, _canonical(left), _canonical(right)).ratio()


def _candidate_similarity(left: BlockCandidate, right: BlockCandidate) -> float:
    return _text_similarity(left.content, right.content)


def _classify_conflict(block: BlockIR) -> ConflictRecord | None:
    services = [candidate.service for candidate in block.candidates]
    if len(block.candidates) < 2:
        return ConflictRecord(
            block.id, "omission", services, "open", "仅一条解析主线提供了内容"
        )
    primary, secondary = block.candidates[:2]
    primary_tokens = extract_protected_tokens(primary.content)
    secondary_tokens = extract_protected_tokens(secondary.content)
    if primary_tokens != secondary_tokens:
        return ConflictRecord(
            block.id,
            "protected_token",
            services,
            "open",
            f"工程关键字符不一致：{primary_tokens!r} / {secondary_tokens!r}",
        )
    if _structure_differs(primary, secondary):
        return ConflictRecord(block.id, "structure", services, "open", "表格或列表结构不一致")
    if primary.bbox and secondary.bbox and _bbox_iou(primary.bbox, secondary.bbox) < 0.20:
        return ConflictRecord(block.id, "coordinate", services, "open", "候选坐标重叠度过低")
    similarity = _candidate_similarity(primary, secondary)
    if similarity < 0.82:
        return ConflictRecord(
            block.id, "text", services, "open", f"归一化文本相似度 {similarity:.3f}"
        )
    return None


def _structure_differs(left: BlockCandidate, right: BlockCandidate) -> bool:
    left_rows = left.structured_content.get("rows") or []
    right_rows = right.structured_content.get("rows") or []
    if not left_rows or not right_rows:
        return False
    return [len(row) for row in left_rows] != [len(row) for row in right_rows]


def _bbox_iou(left: list[float], right: list[float]) -> float:
    lx0, ly0, lx1, ly1 = left[:4]
    rx0, ry0, rx1, ry1 = right[:4]
    width = max(0.0, min(lx1, rx1) - max(lx0, rx0))
    height = max(0.0, min(ly1, ry1) - max(ly0, ry0))
    intersection = width * height
    union = max(0.0, (lx1 - lx0) * (ly1 - ly0)) + max(
        0.0, (rx1 - rx0) * (ry1 - ry0)
    ) - intersection
    return intersection / union if union else 0.0


def _append_unmatched_unlimited(
    ir: DocumentIR, groups: list[dict], matched: set[tuple[int, int]]
) -> None:
    for index, group in enumerate(groups):
        pages = [int(page) for page in group.get("pages", [])]
        page = pages[0] if pages else 0
        for chunk_index, text in enumerate(_text_chunks(str(group.get("text") or ""))):
            if (
                (index, chunk_index) in matched
                or not text
                or _covered_by_existing_blocks(ir, page, text)
            ):
                continue
            block_id = f"p{page}-unlimited-extra-{index}-{chunk_index}"
            candidate = BlockCandidate(
                "unlimited_ocr", text, [], raw_ref=str(group.get("raw_ref") or "")
            )
            ir.blocks.append(BlockIR(
                block_id, "paragraph", page, len(ir.blocks), [0, 0, 1000, 1000],
                source="unlimited", source_content=text, candidates=[candidate],
                final_source="unlimited_ocr", confidence_level="low", locked=False,
                coordinate_space="normalized",
            ))
            ir.conflicts.append(ConflictRecord(
                block_id, "omission", ["unlimited_ocr"], "open",
                "Unlimited-OCR提供了MinerU未匹配到的独有内容",
            ))


def _covered_by_existing_blocks(ir: DocumentIR, page: int, text: str) -> bool:
    existing = [
        _block_text(block)
        for block in ir.blocks
        if block.page == page and _block_text(block)
    ]
    candidate_tokens = extract_protected_tokens(text)
    for value in existing:
        if (
            _text_similarity(text, value) >= 0.82
            and candidate_tokens == extract_protected_tokens(value)
        ):
            return True
    candidate = _canonical(text)
    joined = " ".join(_canonical(value) for value in existing)
    if not candidate or not joined:
        return False
    joined_tokens = extract_protected_tokens(" ".join(existing))
    tokens_covered = all(token in joined_tokens for token in candidate_tokens)
    return tokens_covered and (
        candidate in joined
        or difflib.SequenceMatcher(None, candidate, joined).ratio() >= 0.82
    )
