from pathlib import Path

from core.doc_translator import SUPPORTED


def test_pdf_extension_is_supported():
    assert ".pdf" in SUPPORTED


def test_sample_pdf_exists_for_manual_smoke():
    assert Path("samples/test.pdf").exists()
