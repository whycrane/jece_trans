"""Determine the text-only translation scope for a document IR."""
from __future__ import annotations

from collections.abc import Callable

from core.document_ir import BlockIR, DocumentIR, PageIR, PageProfile


TRANSLATED_PAGE = "translated"
IMAGE_ONLY_SKIPPED_PAGE = "image_only_skipped"
PARSE_FAILED_PAGE = "parse_failed"
NO_TRANSLATION_REQUIRED_PAGE = "no_translation_required"

_EXCLUDED_PAGE_DISPOSITIONS = {
    IMAGE_ONLY_SKIPPED_PAGE,
    PARSE_FAILED_PAGE,
    NO_TRANSLATION_REQUIRED_PAGE,
}
_VISUAL_OR_TABLE_TYPES = {"table", "figure", "chart", "drawing"}


def translation_units(ir: DocumentIR) -> tuple[dict[str, str], dict[str, tuple]]:
    """Return independent source-text units and assign_translation-compatible slots."""
    return _collect_translation_units(ir, respect_page_disposition=True)


def apply_page_translation_dispositions(
    ir: DocumentIR, *, requires_translation: Callable[[str], bool]
) -> None:
    """Classify each page without allowing visual content into translation scope."""
    raw_texts, raw_slots = _collect_translation_units(ir, respect_page_disposition=False)
    texts_by_page: dict[int, list[str]] = {}
    for unit_id, text in raw_texts.items():
        page = raw_slots[unit_id][0].page
        texts_by_page.setdefault(page, []).append(text)
    asset_pages = {
        block.page
        for block in ir.blocks
        if block.type in _VISUAL_OR_TABLE_TYPES and block.asset_ref
    }
    profiles = {profile.page: profile for profile in ir.page_profiles}

    for page in ir.pages:
        if page.parse_status == "failed":
            page.translation_disposition = PARSE_FAILED_PAGE
            continue

        page_texts = texts_by_page.get(page.index, [])
        profile = profiles.get(page.index)
        if _is_image_only_page(profile, page_texts, page.index in asset_pages):
            page.translation_disposition = IMAGE_ONLY_SKIPPED_PAGE
        elif any(requires_translation(text) for text in page_texts):
            page.translation_disposition = TRANSLATED_PAGE
        else:
            page.translation_disposition = NO_TRANSLATION_REQUIRED_PAGE


def _collect_translation_units(
    ir: DocumentIR, *, respect_page_disposition: bool
) -> tuple[dict[str, str], dict[str, tuple]]:
    texts: dict[str, str] = {}
    slots: dict[str, tuple] = {}
    pages = {page.index: page for page in ir.pages}

    for block in ir.blocks:
        if block.structured_content.get("unparsed_page"):
            continue
        page = pages.get(block.page)
        if respect_page_disposition and _page_is_excluded(page):
            continue
        _collect_block_units(block, texts, slots)
    return texts, slots


def _page_is_excluded(page: PageIR | None) -> bool:
    return page is not None and (
        page.parse_status == "failed"
        or page.translation_disposition in _EXCLUDED_PAGE_DISPOSITIONS
    )


def _collect_block_units(block: BlockIR, texts: dict[str, str], slots: dict[str, tuple]) -> None:
    if block.type in {"title", "paragraph", "equation"}:
        _add_unit(texts, slots, block.id, block.source_content, (block, "text"))
    elif block.type == "list":
        for index, value in enumerate(_sequence(block.structured_content.get("items"))):
            _add_unit(texts, slots, f"{block.id}:list:{index}", value, (block, "list", index))
    elif block.type == "table":
        for row_index, row in enumerate(_sequence(block.structured_content.get("rows"))):
            for column_index, value in enumerate(_sequence(row)):
                _add_unit(
                    texts, slots, f"{block.id}:cell:{row_index}:{column_index}", value,
                    (block, "cell", row_index, column_index),
                )
        _collect_annotations(block, texts, slots, "caption")
    elif block.type in {"figure", "chart", "drawing"}:
        _collect_annotations(block, texts, slots, "caption")
        _collect_annotations(block, texts, slots, "footnote")


def _collect_annotations(
    block: BlockIR, texts: dict[str, str], slots: dict[str, tuple], kind: str
) -> None:
    for index, value in enumerate(_sequence(block.structured_content.get(kind))):
        _add_unit(texts, slots, f"{block.id}:{kind}:{index}", value, (block, kind, index))


def _add_unit(
    texts: dict[str, str], slots: dict[str, tuple], unit_id: str, value: object, slot: tuple
) -> None:
    text = "" if value is None else str(value)
    if text.strip():
        texts[unit_id] = text
        slots[unit_id] = slot


def _sequence(value: object) -> list | tuple:
    return value if isinstance(value, (list, tuple)) else ()


def _is_image_only_page(
    profile: PageProfile | None, page_texts: list[str], has_visual_or_table_asset: bool
) -> bool:
    if profile is not None and profile.text_chars == 0 and profile.image_ratio >= 0.40:
        return True
    return not page_texts and has_visual_or_table_asset
