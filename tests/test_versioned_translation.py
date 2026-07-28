from core.document_ir import BlockIR, DocumentIR
from core.versioned_translation import assign_translation, translation_units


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
