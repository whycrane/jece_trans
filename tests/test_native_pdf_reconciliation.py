from pathlib import Path

import fitz

from core.document_ir import BlockIR, DocumentIR, PageIR
from core.native_pdf_reconciliation import reconcile_native_pdf_text


def _pdf(path: Path, text: str) -> Path:
    document = fitz.open()
    page = document.new_page(width=300, height=200)
    page.insert_text((20, 40), text)
    document.save(path)
    document.close()
    return path


def _ir(text: str) -> DocumentIR:
    return DocumentIR(
        "mineru", "test", "hash", 1,
        pages=[PageIR(0, 300, 200)],
        blocks=[BlockIR(
            "p0-b0", "paragraph", 0, 0, [0, 0, 1000, 400],
            source_content=text,
        )],
    )


def test_native_text_corrects_high_similarity_mineru_prose(tmp_path: Path):
    source = _pdf(tmp_path / "source.pdf", "Pump station inlet control valve")
    ir = _ir("Pump station in1et control valve")

    stats = reconcile_native_pdf_text(ir, source)

    assert ir.blocks[0].source_content == "Pump station inlet control valve"
    assert ir.blocks[0].candidates[0].service == "pymupdf_native"
    assert stats.corrected_blocks == 1
    assert stats.pages_with_native_text == 1
    assert ir.page_profiles[0].kind in {"sparse", "mixed", "native_text"}
    assert ir.stage_versions["native_text"].startswith("pymupdf-native-reconcile:")


def test_native_text_never_overwrites_conflicting_engineering_tokens(tmp_path: Path):
    source = _pdf(tmp_path / "source.pdf", "Pump P-102 design pressure")
    ir = _ir("Pump P-101 design pressure")

    stats = reconcile_native_pdf_text(ir, source)

    assert ir.blocks[0].source_content == "Pump P-101 design pressure"
    assert ir.blocks[0].candidates == []
    assert stats.corrected_blocks == 0
    assert stats.protected_token_conflicts == 1
