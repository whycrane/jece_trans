import json
from pathlib import Path

import fitz
from docx import Document

from core.document_export import (
    export_bilingual_web,
    export_editable_docx,
    export_fixed_layout_pdf,
    export_reader_pdf,
)
from core.document_images import export_image_pairs
from core.document_ir import BlockIR, DocumentIR, PageIR


def _ir(*blocks: BlockIR, pages=None) -> DocumentIR:
    return DocumentIR(
        "four-model-fusion",
        "1",
        "hash",
        len(pages or [PageIR(0, 240, 160)]),
        pages or [PageIR(0, 240, 160)],
        list(blocks),
    )


def test_image_export_keeps_original_and_translated_pair(tmp_path):
    assets = tmp_path / "assets"
    assets.mkdir()
    pix = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, 320, 180), False)
    pix.clear_with(255)
    pix.save(assets / "drawing.png")
    ir = _ir(BlockIR(
        "d1", "drawing", 0, 0, [0, 0, 1000, 1000],
        asset_ref="assets/drawing.png", locked=True,
        structured_content={
            "labels": [{"text": "Feed pump", "bbox": [10, 10, 120, 40]}],
            "translated_labels": ["进料泵"],
        },
    ))

    result = export_image_pairs(ir, tmp_path / "images", base_dir=tmp_path)

    assert result.failed == []
    assert (tmp_path / "images/original/drawing.png").is_file()
    assert (tmp_path / "images/translated/drawing.png").is_file()
    mapping = json.loads((tmp_path / "images/image-map.json").read_text(encoding="utf-8"))
    assert mapping["images"][0]["labels"][0] == {
        "english": "Feed pump", "chinese": "进料泵", "protected": False,
    }


def test_image_export_keeps_protected_label_unchanged(tmp_path):
    assets = tmp_path / "assets"
    assets.mkdir()
    pix = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, 160, 80), False)
    pix.clear_with(255)
    pix.save(assets / "tag.png")
    ir = _ir(BlockIR(
        "d1", "drawing", 0, 0, [0, 0, 1000, 1000],
        asset_ref="assets/tag.png", locked=True,
        structured_content={
            "labels": [{"text": "FV-101", "bbox": [10, 10, 80, 30]}],
            "translated_labels": ["FV-101"],
        },
    ))

    export_image_pairs(ir, tmp_path / "images", base_dir=tmp_path)
    mapping = json.loads((tmp_path / "images/image-map.json").read_text(encoding="utf-8"))
    assert mapping["images"][0]["labels"][0]["protected"] is True


def test_word_export_uses_native_table_cells_and_fallback_comment(tmp_path):
    ir = _ir(BlockIR(
        "t1", "table", 0, 0, [0, 0, 1000, 300], locked=True,
        warnings=["表格结构需要复核"],
        structured_content={
            "rows": [["Tag", "Description"], ["FV-101", "Flow control valve"]],
            "translated_rows": [["位号", "说明"], ["FV-101", "流量控制阀"]],
        },
    ))

    path = export_editable_docx(ir, tmp_path / "translated.docx", base_dir=tmp_path)
    doc = Document(path)

    assert doc.tables[0].cell(1, 0).text == "FV-101"
    assert doc.tables[0].cell(1, 1).text == "流量控制阀"
    assert len(doc.comments) == 1
    assert "表格结构需要复核" in next(iter(doc.comments)).text


def test_fixed_layout_pdf_marks_shortened_translation(tmp_path):
    source = tmp_path / "source.pdf"
    pdf = fitz.open()
    pdf.new_page(width=240, height=160).insert_textbox(
        fitz.Rect(10, 10, 80, 30), "Long instruction", fontsize=10,
    )
    pdf.save(source)
    pdf.close()
    ir = _ir(BlockIR(
        "p0-b0", "paragraph", 0, 0, [10, 10, 80, 30],
        source_content="Long instruction",
        translation="这是一个故意超过原始狭小文本框容量的完整中文译文，用于验证明确标记的精简显示。",
        locked=True, translation_status="translated",
    ))

    outputs = export_fixed_layout_pdf(ir, source, tmp_path / "layout.pdf")

    assert outputs.shortened_blocks == ["p0-b0"]
    with fitz.open(outputs.path) as result:
        assert "完整译文见阅读版" in result[0].get_text()


def test_reader_pdf_and_offline_web_contain_full_translation(tmp_path):
    full = "这是完整中文译文，不应被固定版的空间限制截断。"
    ir = _ir(BlockIR(
        "p1", "paragraph", 0, 0, [10, 10, 200, 80],
        source_content="Full source paragraph", translation=full,
        locked=True, translation_status="translated",
    ))

    pdf_path = export_reader_pdf(ir, tmp_path / "reader.pdf", base_dir=tmp_path)
    index = export_bilingual_web(ir, tmp_path / "offline", base_dir=tmp_path)

    assert pdf_path.is_file() and pdf_path.stat().st_size > 0
    page = index.read_text(encoding="utf-8")
    assert full in page
    assert "fetch(" not in (tmp_path / "offline/offline_reader.js").read_text(encoding="utf-8")
    assert (tmp_path / "offline/offline_reader.css").is_file()
