from core.document_ir import BlockIR, DocumentIR, PageIR, PageProfile
from core.translation_scope import (
    IMAGE_ONLY_SKIPPED_PAGE,
    NO_TRANSLATION_REQUIRED_PAGE,
    PARSE_FAILED_PAGE,
    TRANSLATED_PAGE,
    apply_page_translation_dispositions,
    translation_units,
)


def _ir(*, pages=None, blocks=None, profiles=None):
    resolved_pages = [PageIR(0, 612, 792)] if pages is None else pages
    return DocumentIR(
        "mineru", "3.4", "hash", len(resolved_pages),
        pages=resolved_pages,
        blocks=blocks or [],
        page_profiles=profiles or [],
    )


def test_ir_helper_preserves_explicit_empty_pages():
    ir = _ir(pages=[])

    assert ir.page_count == 0
    assert ir.pages == []


def test_translation_units_collect_only_allowlisted_text_with_stable_slots():
    blocks = [
        BlockIR("title", "title", 0, 0, [0, 0, 1, 1], source_content="Title"),
        BlockIR("paragraph", "paragraph", 0, 1, [0, 0, 1, 1], source_content="Body"),
        BlockIR("equation", "equation", 0, 2, [0, 0, 1, 1], source_content="x = y"),
        BlockIR("list", "list", 0, 3, [0, 0, 1, 1], structured_content={"items": ["One"]}),
        BlockIR("table", "table", 0, 4, [0, 0, 1, 1], structured_content={
            "rows": [["A", "B"]], "caption": ["Table caption"],
        }),
        BlockIR("figure", "figure", 0, 5, [0, 0, 1, 1], structured_content={
            "caption": ["Figure caption"], "footnote": ["Figure note"],
        }),
        BlockIR("chart", "chart", 0, 6, [0, 0, 1, 1], structured_content={"caption": ["Chart caption"]}),
        BlockIR("drawing", "drawing", 0, 7, [0, 0, 1, 1], structured_content={"footnote": ["Drawing note"]}),
    ]

    texts, slots = translation_units(_ir(blocks=blocks))

    assert texts == {
        "title": "Title", "paragraph": "Body", "equation": "x = y", "list:list:0": "One",
        "table:cell:0:0": "A", "table:cell:0:1": "B", "table:caption:0": "Table caption",
        "figure:caption:0": "Figure caption", "figure:footnote:0": "Figure note",
        "chart:caption:0": "Chart caption", "drawing:footnote:0": "Drawing note",
    }
    assert slots["title"] == (blocks[0], "text")
    assert slots["list:list:0"] == (blocks[3], "list", 0)
    assert slots["table:cell:0:1"] == (blocks[4], "cell", 0, 1)
    assert slots["table:caption:0"] == (blocks[4], "caption", 0)
    assert slots["figure:footnote:0"] == (blocks[5], "footnote", 0)


def test_translation_units_default_deny_visual_text_and_unknown_fields():
    block = BlockIR("figure", "figure", 0, 0, [0, 0, 1, 1], structured_content={
        "labels": [{"text": "Valve V-101"}], "analysis": "A process diagram",
        "translated_labels": ["阀门 V-101"], "translated_analysis": "流程图",
        "caption": ["Figure 1"], "unknown": ["must not translate"],
    })

    texts, _ = translation_units(_ir(blocks=[block]))

    assert texts == {"figure:caption:0": "Figure 1"}


def test_translation_units_exclude_skipped_and_failed_pages():
    pages = [
        PageIR(0, 612, 792, translation_disposition=IMAGE_ONLY_SKIPPED_PAGE),
        PageIR(1, 612, 792, translation_disposition=NO_TRANSLATION_REQUIRED_PAGE),
        PageIR(2, 612, 792, parse_status="failed"),
    ]
    blocks = [
        BlockIR("image", "paragraph", 0, 0, [0, 0, 1, 1], source_content="Skip"),
        BlockIR("none", "paragraph", 1, 0, [0, 0, 1, 1], source_content="Skip"),
        BlockIR("failed", "paragraph", 2, 0, [0, 0, 1, 1], source_content="Skip"),
    ]

    texts, _ = translation_units(_ir(pages=pages, blocks=blocks))

    assert texts == {}


def test_translation_units_exclude_parse_failed_disposition_on_parsed_page():
    page = PageIR(0, 612, 792, translation_disposition=PARSE_FAILED_PAGE)
    block = BlockIR("failed", "paragraph", 0, 0, [0, 0, 1, 1], source_content="Skip")

    texts, _ = translation_units(_ir(pages=[page], blocks=[block]))

    assert texts == {}


def test_translation_units_exclude_unparsed_compatibility_block_on_default_page():
    page = PageIR(0, 612, 792)
    block = BlockIR(
        "fallback",
        "figure",
        0,
        0,
        [0, 0, 1, 1],
        structured_content={
            "unparsed_page": True,
            "caption": ["Page one failed"],
        },
    )

    texts, slots = translation_units(_ir(pages=[page], blocks=[block]))

    assert texts == {}
    assert slots == {}


def test_numeric_zero_allowlisted_units_are_collected_and_not_image_only():
    blocks = [
        BlockIR("list", "list", 0, 0, [0, 0, 1, 1], structured_content={"items": [0]}),
        BlockIR(
            "table", "table", 0, 1, [0, 0, 1, 1], asset_ref="assets/table.png",
            structured_content={"rows": [[0]]},
        ),
    ]
    ir = _ir(blocks=blocks)

    texts, _ = translation_units(ir)
    apply_page_translation_dispositions(ir, requires_translation=lambda text: text.startswith("English"))

    assert texts == {"list:list:0": "0", "table:cell:0:0": "0"}
    assert ir.pages[0].translation_disposition == NO_TRANSLATION_REQUIRED_PAGE


def test_profile_image_only_condition_overrides_allowlisted_ocr_text():
    block = BlockIR("ocr", "paragraph", 0, 0, [0, 0, 1, 1], source_content="English OCR")
    ir = _ir(blocks=[block], profiles=[PageProfile(0, "image", 0, 0.40)])

    apply_page_translation_dispositions(ir, requires_translation=lambda text: text.startswith("English"))

    assert ir.pages[0].translation_disposition == IMAGE_ONLY_SKIPPED_PAGE


def test_asset_image_only_condition_without_allowlisted_text_or_image_heavy_profile():
    block = BlockIR("visual", "figure", 0, 0, [0, 0, 1, 1], asset_ref="assets/figure.png")
    ir = _ir(blocks=[block], profiles=[PageProfile(0, "mixed", 12, 0.10)])

    apply_page_translation_dispositions(ir, requires_translation=lambda text: text.startswith("English"))

    assert ir.pages[0].translation_disposition == IMAGE_ONLY_SKIPPED_PAGE


def test_apply_page_translation_dispositions_classifies_all_outcomes():
    pages = [PageIR(index, 612, 792) for index in range(4)]
    pages[3].parse_status = "failed"
    blocks = [
        BlockIR("text", "paragraph", 0, 0, [0, 0, 1, 1], source_content="English text"),
        BlockIR("image", "figure", 1, 0, [0, 0, 1, 1], asset_ref="assets/figure.png"),
        BlockIR("chinese", "paragraph", 2, 0, [0, 0, 1, 1], source_content="中文"),
        BlockIR("failed", "paragraph", 3, 0, [0, 0, 1, 1], source_content="English text"),
    ]
    ir = _ir(pages=pages, blocks=blocks, profiles=[PageProfile(1, "image", 0, 0.5)])

    apply_page_translation_dispositions(ir, requires_translation=lambda text: text.startswith("English"))

    assert [page.translation_disposition for page in ir.pages] == [
        TRANSLATED_PAGE, IMAGE_ONLY_SKIPPED_PAGE, NO_TRANSLATION_REQUIRED_PAGE, PARSE_FAILED_PAGE,
    ]
