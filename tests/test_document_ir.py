import json

from core.document_ir import BlockIR, DocumentIR, FallbackEvent, PageIR
from core.mineru_client import normalize_output


def test_document_ir_roundtrip(tmp_path):
    ir = DocumentIR("mineru", "3.4", "a" * 64, 1, [PageIR(0, 612, 792)], [
        BlockIR("p0-b0", "paragraph", 0, 0, [1, 2, 3, 4], source_content="Hello")
    ])
    path = tmp_path / "ir.json"
    ir.save(path)
    assert DocumentIR.load(path).to_dict() == ir.to_dict()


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
