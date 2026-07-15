import asyncio
from pathlib import Path

import fitz
import pytest

import core.document_pipeline as pipeline
import core.versioned_translation as versioned_translation
from core.document_export import render_html
from core.document_ir import BlockIR, DocumentIR, PageIR
from core.document_ir import FallbackEvent, PageProfile
from core.document_preflight import PreflightResult
from core.document_sources import PrimarySources
from core.mineru_client import table_html_rows
from core.text_protection import ProtectedText
from core.versioned_translation import _make_batches
from worker import _parse_fingerprint


def _sample_pdf(path: Path, text: str = "") -> Path:
    doc = fitz.open()
    page = doc.new_page(width=300, height=200)
    if text:
        page.insert_text((20, 40), text)
    doc.save(path)
    doc.close()
    return path


def test_mineru_table_html_is_normalized_to_grid():
    rows = table_html_rows("<table><tr><th>Tag</th><th>Service</th></tr><tr><td>FV-101</td><td>Flow valve</td></tr></table>")
    assert rows == [["Tag", "Service"], ["FV-101", "Flow valve"]]


def test_translation_batches_respect_configured_budget():
    items = {f"b{i}": ProtectedText("x" * 100, {}) for i in range(8)}
    batches = _make_batches(items, 300)
    assert len(batches) >= 3
    assert sorted(key for batch in batches for key in batch) == sorted(items)


def test_export_never_emits_untrusted_mineru_html(tmp_path: Path):
    ir = DocumentIR("mineru", "1", "hash", 1, [PageIR(0, 100, 100)], [
        BlockIR("t", "table", 0, 0, [0, 0, 1, 1], structured_content={
            "html": '<img src="http://outside.invalid/secret">', "rows": [["Safe"]]
        })
    ])
    output = render_html(ir, base_dir=tmp_path)
    assert "outside.invalid" not in output
    assert "Safe" in output


def test_parse_fingerprint_ignores_secrets_but_tracks_models():
    first = {"model_profiles": {"paddle_ocr_vl": {
        "model": "paddle", "api_key": "a", "base_url": "http://paddle-a.internal",
    }}}
    second = {"model_profiles": {"paddle_ocr_vl": {
        "model": "paddle", "api_key": "b", "base_url": "http://paddle-b.internal",
    }}}
    changed = {"model_profiles": {"paddle_ocr_vl": {"model": "paddle-v2", "api_key": "b"}}}
    assert _parse_fingerprint(first) == _parse_fingerprint(second)
    assert _parse_fingerprint(first) != _parse_fingerprint(changed)


def test_mineru_failure_records_pymupdf_fallback_and_progress(tmp_path, monkeypatch):
    src = _sample_pdf(tmp_path / "source.pdf", "Native document text for fallback")

    monkeypatch.setattr(
        pipeline,
        "inspect_pdf",
        lambda source: PreflightResult(
            1,
            [PageProfile(0, "native_text", 33, 0.0, [])],
            "hash",
            [{"page": 0, "width": 300, "height": 200, "rotation": 0}],
        ),
    )

    async def sources(*args, **kwargs):
        return PrimarySources(
            None,
            [{
                "pages": [0],
                "text": "Native document text for fallback",
                "raw_ref": "raw/u.json",
            }],
            [FallbackEvent(
                "MinerU",
                "medium 文档解析",
                "Unlimited-OCR + PyMuPDF几何",
                "MinerU调用失败，使用Unlimited-OCR + PyMuPDF几何兜底解析",
            )],
        )

    stages = []
    monkeypatch.setattr(pipeline, "collect_primary_sources", sources)
    ir = asyncio.run(pipeline.build_document_ir(
        src, tmp_path / "out", "hash", {},
        progress=lambda stage, done, total: stages.append(stage),
    ))
    assert ir.parser_name == "four-model-fusion"
    assert ir.fallback_events[0].service == "MinerU"
    assert ir.fallback_events[0].fallback == "Unlimited-OCR + PyMuPDF几何"
    assert any("调用失败" in stage and "兜底解析" in stage for stage in stages)


def test_unlimited_failure_uses_general_vision_fallback(tmp_path, monkeypatch):
    src = _sample_pdf(tmp_path / "scan.pdf")
    ir = DocumentIR("mineru", "1", "hash", 1, [PageIR(0, 300, 200)], [])

    async def fail_unlimited(*args, **kwargs):
        raise RuntimeError("decoder rejected request")

    async def vision_text(*args, **kwargs):
        return "Pump station inlet and control valve"

    stages = []
    monkeypatch.setattr(pipeline, "unlimited_pages", fail_unlimited)
    monkeypatch.setattr(pipeline.llm, "vision_extract", vision_text)
    cfg = {"model_profiles": {
        "unlimited_ocr": {"enabled": True, "base_url": "http://ocr/v1", "model": "ocr"},
        "general_vision_model": {"enabled": True, "base_url": "http://vision/v1", "model": "vision"},
    }}
    asyncio.run(pipeline._fill_scan_pages(
        ir, src, tmp_path / "out", cfg,
        lambda stage, done, total: stages.append(stage), lambda: False,
    ))
    assert any(block.source == "vision" for block in ir.blocks)
    assert ir.fallback_events[0].service == "Unlimited-OCR"
    assert ir.fallback_events[0].fallback == "通用视觉模型"
    assert any("调用失败" in stage and "兜底解析" in stage for stage in stages)


def test_translation_failure_is_counted_instead_of_succeeding_silently(monkeypatch):
    ir = DocumentIR("mineru", "1", "hash", 1, [PageIR(0, 100, 100)], [
        BlockIR("p0-b0", "paragraph", 0, 0, [0, 0, 100, 20], source_content="control valve")
    ])

    async def fail_batch(*args, **kwargs):
        raise RuntimeError("model unavailable")

    async def fail_single(*args, **kwargs):
        raise RuntimeError("model unavailable")

    monkeypatch.setattr(versioned_translation.llm, "translate_batch", fail_batch)
    monkeypatch.setattr(versioned_translation.llm, "translate_text", fail_single)
    with pytest.raises(versioned_translation.TranslationIncomplete) as error:
        asyncio.run(versioned_translation.translate_ir(
            ir,
            cfg={"use_mock": False, "model_profiles": {"translation_model": {
                "enabled": True, "base_url": "http://llm/v1", "model": "translate",
                "concurrency": 1,
            }}},
            glossary={},
        ))

    assert error.value.failed_ids == ("p0-b0",)
