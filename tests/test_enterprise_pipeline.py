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


def test_translation_prompt_version_tracks_protected_token_retry_contract():
    assert versioned_translation.PROMPT_VERSION == "document-ir-v3"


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
    assert _parse_fingerprint(first) != _parse_fingerprint(second)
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


def test_pipeline_saves_prelock_ir_before_rejecting_unlocked_content(
    tmp_path,
    monkeypatch,
):
    src = _sample_pdf(tmp_path / "source.pdf", "Flow control valve FV-101")
    unlocked = DocumentIR(
        "four-model-fusion",
        "1",
        "hash",
        1,
        [PageIR(0, 300, 200)],
        [BlockIR(
            "p0-b0",
            "paragraph",
            0,
            0,
            [20, 20, 280, 60],
            source_content="Flow control valve FV-101",
            locked=False,
        )],
    )
    monkeypatch.setattr(
        pipeline,
        "inspect_pdf",
        lambda source: PreflightResult(
            1,
            [PageProfile(0, "native_text", 25, 0.0, [])],
            "hash",
            [{"page": 0, "width": 300, "height": 200, "rotation": 0}],
        ),
    )

    async def sources(*args, **kwargs):
        return PrimarySources(unlocked, [], [])

    async def unchanged(ir, *args, **kwargs):
        return ir

    async def no_op(*args, **kwargs):
        return None

    monkeypatch.setattr(pipeline, "collect_primary_sources", sources)
    monkeypatch.setattr(
        pipeline,
        "fuse_primary_sources",
        lambda *args, **kwargs: unlocked,
    )
    monkeypatch.setattr(pipeline, "adjudicate_document", unchanged)
    monkeypatch.setattr(pipeline, "_fill_scan_pages", no_op)
    monkeypatch.setattr(pipeline, "_enhance_visuals", no_op)

    out_dir = tmp_path / "out"
    with pytest.raises(RuntimeError, match="无法锁定"):
        asyncio.run(pipeline.build_document_ir(src, out_dir, "hash", {}))

    prelock = DocumentIR.load(out_dir / "prelock_english_ir.json")
    assert prelock.blocks[0].locked is False
    assert not (out_dir / "locked_english_ir.json").exists()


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
    assert error.value.failure_rules == {"p0-b0": ("translation_failed",)}


def test_fast_path_keeps_source_and_delivers_when_model_translation_fails(monkeypatch):
    ir = DocumentIR("mineru", "1", "hash", 1, [PageIR(0, 100, 100)], [
        BlockIR("p0-b0", "paragraph", 0, 0, [0, 0, 100, 20], source_content="control valve")
    ])

    async def fail(*args, **kwargs):
        raise RuntimeError("model unavailable")

    monkeypatch.setattr(versioned_translation.llm, "translate_batch", fail)
    monkeypatch.setattr(versioned_translation.llm, "translate_text", fail)
    translated, stats = asyncio.run(versioned_translation.translate_ir(
        ir, cfg=_translation_cfg(), glossary={}, allow_partial_delivery=True,
    ))

    assert stats["partial_delivery"] is True
    assert stats["untranslated"] == 1
    assert translated.blocks[0].translation == "control valve"
    assert "翻译失败，已保留原文" in translated.blocks[0].warnings


def test_fast_path_keeps_chinese_prose_when_formula_placeholder_is_omitted(monkeypatch):
    ir = DocumentIR("mineru", "1", "hash", 1, [PageIR(0, 100, 100)], [
        BlockIR(
            "p0-b0", "paragraph", 0, 0, [0, 0, 100, 20],
            source_content="Pressure drop follows $Re=\\rho vd/\\mu$.",
        )
    ])

    async def translated_without_formula(*args, **kwargs):
        return {"p0-b0": "压降按下式计算。"}

    monkeypatch.setattr(versioned_translation.llm, "translate_batch", translated_without_formula)
    translated, stats = asyncio.run(versioned_translation.translate_ir(
        ir, cfg=_translation_cfg(), glossary={}, allow_partial_delivery=True,
    ))

    assert stats["untranslated"] == 0
    assert "压降按下式计算" in translated.blocks[0].translation
    assert "$Re=\\rho vd/\\mu$" in translated.blocks[0].translation


def test_invalid_batch_placeholders_trigger_single_item_recovery(monkeypatch):
    ir = DocumentIR("mineru", "1", "hash", 1, [PageIR(0, 100, 100)], [
        BlockIR(
            "p0-b0", "paragraph", 0, 0, [0, 0, 100, 20],
            source_content="Flow control valve FV-101 should open at 12.5 MPa",
        )
    ])
    calls = {"single": 0}

    async def invalid_batch(*args, **kwargs):
        return {"p0-b0": "流量控制阀 FV-101 应在 12.5 MPa 时开启"}

    async def valid_single(text, *args, **kwargs):
        calls["single"] += 1
        assert text == "Flow control valve ⟦KEEP_0000⟧ should open at ⟦KEEP_0001⟧"
        return "流量控制阀 ⟦KEEP_0000⟧ 应在 ⟦KEEP_0001⟧ 时开启"

    monkeypatch.setattr(versioned_translation.llm, "translate_batch", invalid_batch)
    monkeypatch.setattr(versioned_translation.llm, "translate_text", valid_single)
    translated, _ = asyncio.run(versioned_translation.translate_ir(
        ir,
        cfg=_translation_cfg(),
        glossary={},
    ))

    assert calls["single"] == 1
    assert translated.blocks[0].translation == "流量控制阀 FV-101 应在 12.5 MPa 时开启"
    assert "protected_tokens_missing" not in translated.blocks[0].warnings


def test_placeholder_loss_after_single_item_recovery_still_fails(monkeypatch):
    ir = DocumentIR("mineru", "1", "hash", 1, [PageIR(0, 100, 100)], [
        BlockIR(
            "p0-b0", "paragraph", 0, 0, [0, 0, 100, 20],
            source_content="Flow control valve FV-101 should open at 12.5 MPa",
        )
    ])

    async def invalid_translation(*args, **kwargs):
        return {"p0-b0": "流量控制阀 FV-101 应在 12.5 MPa 时开启"}

    async def invalid_single(*args, **kwargs):
        return "流量控制阀 FV-101 应在 12.5 MPa 时开启"

    monkeypatch.setattr(versioned_translation.llm, "translate_batch", invalid_translation)
    monkeypatch.setattr(versioned_translation.llm, "translate_text", invalid_single)
    with pytest.raises(versioned_translation.TranslationIncomplete) as error:
        asyncio.run(versioned_translation.translate_ir(
            ir,
            cfg=_translation_cfg(),
            glossary={},
        ))

    assert error.value.failed_ids == ("p0-b0",)
    assert error.value.failure_rules == {"p0-b0": ("translation_failed",)}


def test_translation_context_masks_neighboring_engineering_tokens(monkeypatch):
    ir = DocumentIR("mineru", "1", "hash", 1, [PageIR(0, 100, 100)], [
        BlockIR("p0-b0", "paragraph", 0, 0, [0, 0, 100, 20], source_content="control valve FV-101"),
        BlockIR("p0-b1", "paragraph", 0, 1, [0, 20, 100, 40], source_content="feed pump P-202"),
    ])
    captured = []

    async def valid_batch(items, glossary_prompt="", **kwargs):
        captured.append(glossary_prompt)
        return {
            "p0-b0": "控制阀 ⟦KEEP_0000⟧",
            "p0-b1": "进料泵 ⟦KEEP_0000⟧",
        }

    monkeypatch.setattr(versioned_translation.llm, "translate_batch", valid_batch)
    asyncio.run(versioned_translation.translate_ir(
        ir,
        cfg=_translation_cfg(),
        glossary={},
    ))

    context_prompt = "\n".join(captured)
    assert "FV-101" not in context_prompt
    assert "P-202" not in context_prompt
    assert "⟦KEEP_0000⟧" in context_prompt


def test_protected_only_units_bypass_model_and_restore_without_missing(monkeypatch):
    ir = DocumentIR("mineru", "1", "hash", 1, [PageIR(0, 100, 100)], [
        BlockIR(
            "p0-b0", "paragraph", 0, 0, [0, 0, 100, 20],
            source_content="FV-101",
        ),
        BlockIR(
            "p0-b1", "paragraph", 0, 1, [0, 20, 100, 40],
            source_content="12.5 MPa",
        ),
        BlockIR(
            "p0-b2", "paragraph", 0, 2, [0, 40, 100, 60],
            source_content="GB 150-2011",
        ),
    ])

    async def unexpected(*args, **kwargs):
        raise AssertionError("纯工程标记不应调用翻译模型")

    monkeypatch.setattr(versioned_translation.llm, "translate_batch", unexpected)
    monkeypatch.setattr(versioned_translation.llm, "translate_text", unexpected)

    translated, stats = asyncio.run(versioned_translation.translate_ir(
        ir,
        cfg=_translation_cfg(),
        glossary={},
    ))

    assert [block.translation for block in translated.blocks] == [
        "FV-101", "12.5 MPa", "GB 150-2011",
    ]
    assert all(
        "protected_tokens_missing" not in block.warnings
        for block in translated.blocks
    )
    assert stats["untranslated"] == 0


def _translation_cfg():
    return {
        "use_mock": False,
        "enable_document_context": False,
        "model_profiles": {"translation_model": {
            "enabled": True,
            "base_url": "http://llm/v1",
            "model": "translate",
            "concurrency": 1,
        }},
    }
