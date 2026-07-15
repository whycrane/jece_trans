import asyncio
from pathlib import Path

import core.doc_translator as dt
from core.document_export import export_fixed_layout_pdf
from core.document_ir import BlockIR, DocumentIR, PageIR

ROOT = Path(__file__).resolve().parents[1]


def test_pdf_extension_is_supported():
    assert ".pdf" in dt.SUPPORTED


def test_sample_pdf_exists_for_manual_smoke():
    assert (ROOT / "samples" / "test.pdf").exists()


def test_layout_uses_legacy_pdf_extractor(monkeypatch, tmp_path):
    called = {"extract_pdf": False}

    def fake_extract_pdf(src):
        called["extract_pdf"] = True
        return (["hello"], [{"page": 0, "bbox": (0, 0, 10, 10), "size": 10}])

    def fail_structured_pdf(src):
        raise AssertionError("structured extractor should not be used")

    async def fake_translate_segments(texts, progress=None):
        return ["你好"]

    def fake_build_viewer(src, out_dir, texts, blocks, translations, progress):
        return tmp_path / "viewer"

    def fake_render_sbs(src, path, blocks, translations):
        path.write_bytes(b"pdf")

    monkeypatch.setattr(dt, "_extract_pdf", fake_extract_pdf)
    monkeypatch.setattr(dt, "_extract_structured_pdf", fail_structured_pdf)
    monkeypatch.setattr(dt, "translate_segments", fake_translate_segments)
    monkeypatch.setattr(dt, "_build_viewer", fake_build_viewer)
    monkeypatch.setattr(dt, "_render_sbs", fake_render_sbs)

    src = tmp_path / "sample.pdf"
    src.write_bytes(b"%PDF")

    out = asyncio.run(dt._emit_pdf(src, tmp_path, "sample", {"layout"}, None))

    assert called["extract_pdf"]
    assert out["viewer"] == tmp_path / "viewer"
    assert out["bilingual"] == tmp_path / "sample_bilingual.pdf"


def test_ir_fixed_layout_converts_normalized_bbox(tmp_path):
    source = tmp_path / "source.pdf"
    pdf = dt.fitz.open()
    page = pdf.new_page(width=400, height=200)
    page.insert_textbox(dt.fitz.Rect(40, 20, 360, 70), "Operating instruction", fontsize=10)
    pdf.save(source)
    pdf.close()
    ir = DocumentIR(
        "four-model-fusion", "1", "hash", 1,
        [PageIR(0, 400, 200)],
        [BlockIR(
            "p0-b0", "paragraph", 0, 0, [100, 100, 900, 350],
            source="mineru", source_content="Operating instruction",
            translation="操作说明", locked=True, translation_status="translated",
        )],
    )

    result = export_fixed_layout_pdf(ir, source, tmp_path / "layout.pdf")

    assert result.path.is_file()
    with dt.fitz.open(result.path) as output:
        assert "操作说明" in output[0].get_text()
