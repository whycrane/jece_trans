import asyncio
from pathlib import Path

import core.doc_translator as doc_translator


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


def test_pdf_visual_reading_uses_the_translation_model_without_legacy_vision_model(monkeypatch):
    cfg = {
        "use_mock": False,
        "vision_model": "",
        "ocr_backend": "vision",
        "model_profiles": {"translation_model": {
            "enabled": True,
            "base_url": "http://intranet/v1",
            "api_key": "secret",
            "model": "multimodal",
        }},
    }

    class FakeLLM:
        async def ocr_extract(self, _png, _cfg):
            return "Pump station"

        async def vision_table(self, _png, _cfg):
            return [["Tag", "Service"], ["FV-101", "Flow valve"]]

    monkeypatch.setattr(doc_translator.config_store, "get", lambda: cfg)
    monkeypatch.setattr(doc_translator, "llm", FakeLLM())
    items = []
    asyncio.run(doc_translator._ocr_into_items(
        items, [{"page": 0, "rect": {"page": 0, "x": 0, "y": 0, "w": 100, "h": 100}, "png": b"image"}], None,
    ))
    table_items = [{"type": "table", "rows": [["fallback"]], "png": b"table"}]
    asyncio.run(doc_translator._vlm_read_tables(table_items, None))

    assert items[0]["text"] == "Pump station"
    assert table_items[0]["rows"] == [["Tag", "Service"], ["FV-101", "Flow valve"]]


def test_legacy_bbox_configuration_never_invokes_paddleocr(monkeypatch):
    cfg = {
        "use_mock": False,
        "bbox_backend": "paddleocr",
        "model_profiles": {"translation_model": {
            "enabled": True,
            "base_url": "http://intranet/v1",
            "api_key": "secret",
            "model": "multimodal",
        }},
    }
    paddle_called = False

    def unexpected_paddle(*_args, **_kwargs):
        nonlocal paddle_called
        paddle_called = True
        raise AssertionError("legacy PaddleOCR must not be called")

    class FakeLLM:
        async def ocr_extract(self, _png, _cfg):
            return "Pump station"

        async def translate_batch(self, texts, _glossary):
            return {key: f"译 {value}" for key, value in texts.items()}

        async def translate_text(self, text, _glossary):
            return f"译 {text}"

    monkeypatch.setattr(doc_translator.config_store, "get", lambda: cfg)
    monkeypatch.setattr(doc_translator, "llm", FakeLLM())
    monkeypatch.setattr(doc_translator, "detect_text_boxes", unexpected_paddle, raising=False)
    item = {
        "type": "figure",
        "png": b"image",
        "rect": {"page": 0, "x": 0, "y": 0, "w": 100, "h": 100},
    }

    asyncio.run(doc_translator._translate_items([item], None))

    assert paddle_called is False
    assert item["ocr_lines"][0]["bbox_source"] == "estimated"
