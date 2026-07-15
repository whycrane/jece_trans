from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def test_docx_has_single_layout_word_contract_and_pdf_modes_are_grouped():
    template = (ROOT / "web/templates/document.html").read_text(encoding="utf-8")
    script = (ROOT / "web/static/app.js").read_text(encoding="utf-8")

    assert 'data-pdf-modes' in template
    assert 'data-docx-mode-note' in template
    assert "保版式中文 Word" in template
    assert 'value="reader"' in template
    assert 'value="layout"' in template
    assert 'value="pure"' in template
    assert 'endsWith(".docx")' in script
    assert 'pdfModes.hidden = isDocx' in script
    assert 'docxModeNote.hidden = !isDocx' in script
    assert 'fd.append("mode", "reader")' in script


def test_reader_exposes_risk_filter_and_all_image_modes():
    html = (ROOT / "web/templates/library_reader.html").read_text(encoding="utf-8")

    assert 'id="reader-risk-only"' in html
    assert 'data-image-mode="original"' in html
    assert 'data-image-mode="translated"' in html
    assert 'data-image-mode="labels"' in html


def test_library_offers_all_verified_result_formats():
    script = (ROOT / "web/static/library.js").read_text(encoding="utf-8")

    for role in ("layout-pdf", "reader-pdf", "word", "images", "quality-html", "package"):
        assert f"/${{v.id}}/{role}" in script
