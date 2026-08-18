import asyncio

from core.document_ir import BlockIR, DocumentIR, PageIR
import core.versioned_translation as versioned_translation
from core.versioned_translation import assign_translation, translation_units
from core.translation_scope import IMAGE_ONLY_SKIPPED_PAGE


def test_translation_units_include_figure_caption_and_footnote_and_assign_them():
    block = BlockIR(
        "p0-figure-0",
        "figure",
        0,
        0,
        [0, 0, 100, 100],
        structured_content={
            "caption": ["Figure caption"],
            "footnote": ["Figure footnote"],
            "labels": [{"text": "INLET"}],
            "analysis": "A pump diagram analysis",
        },
    )
    ir = DocumentIR("mineru", "1", "hash", 1, blocks=[block])

    units, slots = translation_units(ir)

    assert units == {
        "p0-figure-0:caption:0": "Figure caption",
        "p0-figure-0:footnote:0": "Figure footnote",
    }
    assign_translation(slots["p0-figure-0:caption:0"], "图题", [])
    assign_translation(slots["p0-figure-0:footnote:0"], "图注", [])
    assert block.structured_content["translated_caption"] == ["图题"]
    assert block.structured_content["translated_footnote"] == ["图注"]
    assert block.translation_status == "done"


def test_assign_translation_preserves_warning_status_contract():
    block = BlockIR("p0-b0", "paragraph", 0, 0, [0, 0, 1, 1], source_content="Pump")
    ir = DocumentIR("mineru", "1", "hash", 1, blocks=[block])
    _, slots = translation_units(ir)

    assign_translation(slots["p0-b0"], "Pump", ["翻译失败，已保留原文"])

    assert block.translation == "Pump"
    assert block.translation_status == "warning"
    assert block.warnings == ["翻译失败，已保留原文"]


def test_assign_translation_keeps_composite_block_warning_after_later_success():
    block = BlockIR(
        "p0-table", "table", 0, 0, [0, 0, 1, 1],
        structured_content={"rows": [["Broken", "Pump"]]},
    )
    ir = DocumentIR("mineru", "1", "hash", 1, blocks=[block])
    _, slots = translation_units(ir)

    assign_translation(
        slots["p0-table:cell:0:0"],
        "Broken",
        ["翻译失败，已保留原文"],
    )
    assign_translation(slots["p0-table:cell:0:1"], "泵", [])

    assert block.structured_content["translated_rows"] == [["Broken", "泵"]]
    assert block.translation_status == "warning"
    assert block.warnings == ["翻译失败，已保留原文"]


def test_unit_contexts_exclude_titles_and_paragraphs_from_skipped_pages():
    allowed_title = BlockIR(
        "allowed-title",
        "title",
        0,
        0,
        [0, 0, 1, 1],
        source_content="Allowed section",
    )
    first_body = BlockIR(
        "first-body",
        "paragraph",
        0,
        1,
        [0, 0, 1, 1],
        source_content="Pump station",
    )
    excluded_title = BlockIR(
        "excluded-title",
        "title",
        1,
        0,
        [0, 0, 1, 1],
        source_content="EXCLUDED SECRET TITLE",
    )
    excluded_ocr = BlockIR(
        "excluded-ocr",
        "paragraph",
        1,
        1,
        [0, 0, 1, 1],
        source_content="EXCLUDED OCR PARAGRAPH",
    )
    second_body = BlockIR(
        "second-body",
        "paragraph",
        2,
        0,
        [0, 0, 1, 1],
        source_content="Valve pressure",
    )
    ir = DocumentIR(
        "mineru",
        "1",
        "hash",
        3,
        pages=[
            PageIR(0, 612, 792),
            PageIR(
                1,
                612,
                792,
                translation_disposition=IMAGE_ONLY_SKIPPED_PAGE,
            ),
            PageIR(2, 612, 792),
        ],
        blocks=[
            allowed_title,
            first_body,
            excluded_title,
            excluded_ocr,
            second_body,
        ],
    )
    _units, slots = translation_units(ir)

    contexts = versioned_translation._unit_contexts(ir, slots)
    combined = "\n".join(contexts.values())

    assert "Allowed section" in combined
    assert "EXCLUDED SECRET TITLE" not in combined
    assert "EXCLUDED OCR PARAGRAPH" not in combined


def test_empty_task_context_skips_domain_and_term_planning(monkeypatch):
    async def unexpected_call(*_args, **_kwargs):
        raise AssertionError("empty translation scope must not invoke context planning")

    monkeypatch.setattr(versioned_translation, "detect_domain", unexpected_call)
    monkeypatch.setattr(versioned_translation, "plan_terms", unexpected_call)

    prompt, stats = asyncio.run(
        versioned_translation.build_task_translation_context(
            {},
            {"Pump": "泵"},
            {"enable_document_context": True, "use_mock": False},
        )
    )

    assert prompt == ""
    assert stats == {
        "domain": {"prompt_profile": "化工通用工程", "confidence": 0.0},
        "term_plan": {"term_count": 1, "conflict_count": 0},
    }
