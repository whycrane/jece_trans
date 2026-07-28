import pytest

from core.document_ir import BlockIR, DocumentIR, FallbackEvent, PageIR
from core.document_quality import PublicationBlocked, evaluate_release
from core.translation_scope import IMAGE_ONLY_SKIPPED_PAGE


def _ir(rows):
    blocks = []
    for order, (block_id, source, translated) in enumerate(rows):
        blocks.append(BlockIR(
            block_id,
            "paragraph",
            0,
            order,
            [0, order * 20, 100, order * 20 + 15],
            source_content=source,
            translation=translated,
            locked=True,
            confidence_level="high",
            translation_status="done",
        ))
    return DocumentIR("four-model-fusion", "1", "hash", 1, blocks=blocks)


def test_release_rejects_source_echo_and_missing_translation():
    ir = _ir([
        ("b1", "Control valve", "Control valve"),
        ("b2", "Pump station", ""),
    ])

    with pytest.raises(PublicationBlocked, match="真实中文译文"):
        evaluate_release(ir, required_artifacts={})


def test_release_rejects_changed_protected_tokens():
    ir = _ir([("b1", "FV-101 at 12 MPa", "FV-107，压力为12 MPa")])

    with pytest.raises(PublicationBlocked, match="位号、数字、单位或标准号"):
        evaluate_release(ir, required_artifacts={})


def test_release_accepts_protected_only_cell_unchanged():
    result = evaluate_release(_ir([("b1", "FV-101", "FV-101")]), required_artifacts={})

    assert result["translation_coverage"] == 1.0
    assert result["protected_token_retention"] == 1.0


def test_release_accepts_preserved_tokens_next_to_chinese_text():
    result = evaluate_release(_ir([
        (
            "b1",
            "Product leaves through FV-101 at 12.5 MPa.",
            "产品经FV-101在12.5 MPa时排出。",
        ),
    ]), required_artifacts={})

    assert result["protected_token_retention"] == 1.0


def test_release_summary_contains_quality_level_and_risk_pages(tmp_path):
    artifact = tmp_path / "reader.pdf"
    artifact.write_bytes(b"readable")
    ir = _ir([("b1", "Pump station", "泵站")])
    ir.blocks[0].page = 1
    ir.blocks[0].confidence_level = "low"
    ir.fallback_events.append(FallbackEvent(
        "MinerU", "解析", "Unlimited-OCR", "调用失败", page=1,
    ))

    result = evaluate_release(ir, required_artifacts={"reader_pdf": artifact})

    assert result["quality_level"] == "可用，建议抽查"
    assert result["risk_pages"] == [2]
    assert result["fallback_count"] == 1


def test_release_rejects_missing_required_artifact(tmp_path):
    ir = _ir([("b1", "Pump station", "泵站")])

    with pytest.raises(PublicationBlocked, match="结果文件"):
        evaluate_release(ir, required_artifacts={"reader_pdf": tmp_path / "missing.pdf"})


def test_release_checks_figure_caption_and_footnote_translation():
    block = BlockIR(
        "fig", "figure", 0, 0, [0, 0, 1, 1], locked=True,
        structured_content={
            "caption": ["Figure caption"],
            "translated_caption": ["图题"],
            "footnote": ["Figure footnote"],
            "translated_footnote": ["图注"],
        },
    )
    ir = DocumentIR("mineru", "1", "hash", 1, blocks=[block])

    result = evaluate_release(ir, required_artifacts={})

    assert result["translated_blocks"] == 2
    assert result["translation_coverage"] == 1.0


def test_release_coverage_uses_shared_allowlist_and_skips_image_only_ocr():
    body = BlockIR(
        "body",
        "paragraph",
        0,
        0,
        [0, 0, 1, 1],
        source_content="Pump station",
        translation="泵站",
        locked=True,
    )
    figure = BlockIR(
        "figure",
        "figure",
        0,
        1,
        [0, 0, 1, 1],
        locked=False,
        structured_content={
            "labels": [{"text": "INLET"}],
            "translated_labels": [""],
            "analysis": "pump-diagram analysis",
            "translated_analysis": "",
        },
    )
    image_ocr = BlockIR(
        "image-ocr",
        "paragraph",
        1,
        0,
        [0, 0, 1, 1],
        source_content="OCR-like pump diagram",
        locked=False,
    )
    compatibility_fallback = BlockIR(
        "compatibility-fallback",
        "figure",
        0,
        2,
        [0, 0, 1, 1],
        locked=False,
        structured_content={
            "unparsed_page": True,
            "caption": ["Page one failed"],
        },
    )
    ir = DocumentIR(
        "mineru",
        "1",
        "hash",
        2,
        pages=[
            PageIR(0, 612, 792),
            PageIR(
                1,
                612,
                792,
                translation_disposition=IMAGE_ONLY_SKIPPED_PAGE,
            ),
        ],
        blocks=[body, figure, compatibility_fallback, image_ocr],
    )

    result = evaluate_release(ir, required_artifacts={})

    assert result["translated_blocks"] == 1
    assert result["translation_coverage"] == 1.0
    assert result["untranslated_blocks"] == []


def test_release_checks_table_caption_translation():
    table = BlockIR(
        "table",
        "table",
        0,
        0,
        [0, 0, 1, 1],
        locked=True,
        structured_content={
            "caption": ["Table caption"],
            "translated_caption": ["表题"],
        },
    )
    ir = DocumentIR("mineru", "1", "hash", 1, blocks=[table])

    result = evaluate_release(ir, required_artifacts={})

    assert result["translated_blocks"] == 1
    assert result["translation_coverage"] == 1.0
