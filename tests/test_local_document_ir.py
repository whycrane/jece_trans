from __future__ import annotations

from docx import Document

from core.local_document_ir import (
    LOCAL_DOCUMENT_PIPELINE_VERSION,
    build_local_document_ir,
)


def test_build_local_markdown_ir_keeps_paragraphs_and_headings(tmp_path):
    source = tmp_path / "process.md"
    source.write_text("# Instrumentation\n\nFlow meter\ncontinues here.\n\nPressure switch", encoding="utf-8")

    ir = build_local_document_ir(source, "a" * 64)

    assert ir.parser_name == "local-document"
    assert ir.parser_version == LOCAL_DOCUMENT_PIPELINE_VERSION
    assert [(block.type, block.source_content) for block in ir.blocks] == [
        ("title", "Instrumentation"),
        ("paragraph", "Flow meter\ncontinues here."),
        ("paragraph", "Pressure switch"),
    ]
    assert all(block.locked and block.confidence_level == "high" for block in ir.blocks)


def test_build_local_docx_ir_uses_visible_scan_text(tmp_path):
    source = tmp_path / "instrument.docx"
    document = Document()
    document.add_paragraph("Distributed control system")
    document.save(source)

    ir = build_local_document_ir(source, "b" * 64)

    assert [block.source_content for block in ir.blocks] == ["Distributed control system"]
    assert ir.blocks[0].source == "docx-visible-text"
    assert ir.blocks[0].structured_content["part"] == "word/document.xml"
