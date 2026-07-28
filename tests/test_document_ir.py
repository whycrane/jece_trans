import json

from core.document_ir import (
    BlockCandidate,
    BlockIR,
    ConflictRecord,
    DocumentIR,
    FallbackEvent,
    PageIR,
    PageProfile,
)
from core.document_ir import IR_SCHEMA_VERSION, PAGE_TRANSLATION_DISPOSITIONS
from core.mineru_client import normalize_output


def test_document_ir_roundtrip(tmp_path):
    ir = DocumentIR("mineru", "3.4", "a" * 64, 1, [PageIR(0, 612, 792)], [
        BlockIR("p0-b0", "paragraph", 0, 0, [1, 2, 3, 4], source_content="Hello")
    ])
    path = tmp_path / "ir.json"
    ir.save(path)
    assert DocumentIR.load(path).to_dict() == ir.to_dict()


def test_page_ir_roundtrip_preserves_partial_status_and_warnings(tmp_path):
    ir = DocumentIR(
        "mineru", "3.4", "hash", 1,
        pages=[PageIR(0, 612, 792, "partial", ["MinerU图片资源缺失"])],
    )
    path = tmp_path / "page-status.json"

    ir.save(path)
    loaded = DocumentIR.load(path)

    assert loaded.pages[0].parse_status == "partial"
    assert loaded.pages[0].warnings == ["MinerU图片资源缺失"]


def test_old_page_ir_json_defaults_to_parsed():
    loaded = DocumentIR.from_dict({
        "parser_name": "mineru",
        "source_hash": "hash",
        "page_count": 1,
        "pages": [{"index": 0, "width": 612, "height": 792}],
        "blocks": [],
    })

    assert loaded.pages[0].parse_status == "parsed"
    assert loaded.pages[0].warnings == []


def test_invalid_page_parse_status_normalizes_to_parsed():
    page = PageIR(0, 612, 792, "unknown", ["warning"])

    assert page.parse_status == "parsed"


def test_page_ir_roundtrip_preserves_translation_disposition(tmp_path):
    ir = DocumentIR(
        "mineru", "3.4", "hash", 1,
        pages=[PageIR(0, 612, 792, "parsed", [], "image_only_skipped")],
    )
    path = tmp_path / "page-disposition.json"

    ir.save(path)

    assert DocumentIR.load(path).pages[0].translation_disposition == "image_only_skipped"


def test_old_page_ir_json_defaults_translation_disposition_to_translated():
    loaded = DocumentIR.from_dict({
        "parser_name": "mineru",
        "source_hash": "hash",
        "page_count": 1,
        "pages": [{"index": 0, "width": 612, "height": 792}],
        "blocks": [],
    })

    assert loaded.pages[0].translation_disposition == "translated"


def test_invalid_page_translation_disposition_normalizes_to_translated():
    page = PageIR(0, 612, 792, "parsed", [], "unknown")

    assert page.translation_disposition == "translated"


def test_page_translation_disposition_schema_contract():
    assert IR_SCHEMA_VERSION == 3
    assert PAGE_TRANSLATION_DISPOSITIONS == {
        "translated", "image_only_skipped", "parse_failed", "no_translation_required",
    }


def test_document_ir_roundtrip_preserves_fallback_events(tmp_path):
    ir = DocumentIR(
        "pymupdf-fallback", "1", "hash", 0,
        fallback_events=[FallbackEvent(
            service="MinerU", capability="PDF结构解析", fallback="PyMuPDF",
            message="调用失败，已使用兜底解析",
        )],
    )
    path = tmp_path / "fallback.json"
    ir.save(path)
    loaded = DocumentIR.load(path)
    assert loaded.fallback_events[0].fallback == "PyMuPDF"
    assert "调用失败" in loaded.fallback_events[0].message


def test_document_ir_roundtrip_preserves_fusion_evidence(tmp_path):
    ir = DocumentIR(
        "four-model-fusion",
        "1",
        "hash",
        1,
        pages=[PageIR(0, 612, 792)],
        page_profiles=[PageProfile(0, "mixed", 320, 0.45, ["table_like"])],
        blocks=[BlockIR(
            "p0-b0",
            "paragraph",
            0,
            0,
            [10, 10, 200, 30],
            source_content="FV-101 shall remain open.",
            candidates=[
                BlockCandidate("mineru", "FV-101 shall remain open.", [10, 10, 200, 30]),
                BlockCandidate("unlimited_ocr", "FV-101 shall remain open.", []),
            ],
            final_source="consensus",
            confidence_level="high",
            locked=True,
        )],
        conflicts=[ConflictRecord(
            "p0-b0", "text", ["mineru", "unlimited_ocr"], "resolved"
        )],
    )
    path = tmp_path / "ir.json"
    ir.save(path)

    loaded = DocumentIR.load(path)

    assert loaded.blocks[0].locked is True
    assert loaded.blocks[0].candidates[1].service == "unlimited_ocr"
    assert loaded.conflicts[0].kind == "text"
    assert loaded.page_profiles[0].kind == "mixed"


def test_old_document_ir_json_loads_with_empty_fusion_fields():
    loaded = DocumentIR.from_dict({
        "parser_name": "mineru",
        "source_hash": "hash",
        "page_count": 0,
        "pages": [],
        "blocks": [],
    })

    assert loaded.page_profiles == []
    assert loaded.conflicts == []


def test_mineru_content_list_normalizes_supported_blocks(tmp_path):
    (tmp_path / "sample_content_list.json").write_text(json.dumps([
        {"type": "text", "text": "Heading", "text_level": 1, "bbox": [1, 2, 3, 4], "page_idx": 0},
        {"type": "table", "table_body": "<table><tr><td>A</td></tr></table>", "bbox": [10, 20, 30, 40], "page_idx": 0},
        {"type": "chart", "img_path": "images/c.png", "content": "x vs y", "bbox": [4, 5, 6, 7], "page_idx": 1},
        {"type": "footer", "text": "ignore", "bbox": [0, 0, 1, 1], "page_idx": 1},
    ]), encoding="utf-8")
    (tmp_path / "sample_middle.json").write_text(json.dumps({
        "_version_name": "3.4", "pdf_info": [
            {"page_idx": 0, "page_size": [612, 792]}, {"page_idx": 1, "page_size": [612, 792]}
        ]
    }), encoding="utf-8")
    ir = normalize_output(tmp_path, "b" * 64)
    assert [b.type for b in ir.blocks] == ["title", "table", "chart"]
    assert ir.blocks[1].structured_content["html"].startswith("<table")
    assert ir.page_count == 2
