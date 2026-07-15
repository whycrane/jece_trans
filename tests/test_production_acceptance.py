import asyncio

from core.production_acceptance import (
    AcceptanceRun, ServiceReadiness, build_acceptance_corpus, run_acceptance,
)


def test_acceptance_corpus_is_repeatable_and_has_machine_truth(tmp_path):
    first = build_acceptance_corpus(tmp_path / "a", seed=20260715)
    second = build_acceptance_corpus(tmp_path / "b", seed=20260715)

    assert first.manifest["corpus_sha256"] == second.manifest["corpus_sha256"]
    assert set(first.manifest["cases"]) >= {
        "native_text", "multi_column", "table", "formula", "scan",
        "pid_labels", "flowchart", "low_contrast", "rotated", "large_drawing",
    }
    protected = first.manifest["truth"]["protected_tokens"]
    assert {"FV-101", "12.5", "MPa", "GB 150-2011"}.issubset(protected)


def test_corpus_contains_rotation_blur_contrast_noise_and_dpi_variants(tmp_path):
    corpus = build_acceptance_corpus(tmp_path, seed=1)

    variants = {item["transform"] for item in corpus.manifest["variants"]}
    assert variants == {"rotation", "blur", "low_contrast", "scan_noise", "dpi"}
    assert all((corpus.root / item["path"]).is_file() for item in corpus.manifest["variants"])


def test_truth_has_reading_order_tables_and_regions(tmp_path):
    corpus = build_acceptance_corpus(tmp_path, seed=7)
    truth = corpus.manifest["truth"]

    assert truth["source_blocks"]
    assert truth["reading_order"]
    assert truth["table_grids"]["table"] == [
        ["Tag", "Description", "Set point"],
        ["FV-101", "Flow control valve", "12.5 MPa"],
    ]
    assert {"pid_labels", "flowchart", "large_drawing"} <= set(truth["regions"])
    assert "semantic_translation_accuracy" not in corpus.manifest["thresholds"]


def test_acceptance_requires_all_service_capabilities(monkeypatch, tmp_path):
    readiness = ServiceReadiness(False, {"paddle_ocr_vl": {
        "ok": False, "message": "PaddleOCR-VL版面解析能力未通过",
    }})
    monkeypatch.setattr(
        "core.production_acceptance.verify_required_capability_results",
        lambda cfg: readiness,
    )

    async def never_called(*args, **kwargs):
        raise AssertionError("服务能力未通过时不应运行完整验收")

    result = asyncio.run(run_acceptance({}, tmp_path, pipeline=never_called))

    assert result.status == "failed"
    assert result.checks["services"]["paddle_ocr_vl"]["message"] == "PaddleOCR-VL版面解析能力未通过"


def test_failed_acceptance_reports_actual_fallback(monkeypatch, tmp_path):
    monkeypatch.setattr(
        "core.production_acceptance.verify_required_capability_results",
        lambda cfg: ServiceReadiness(True, {"all": {"ok": True, "message": "通过"}}),
    )
    monkeypatch.setattr(
        "core.production_acceptance.compare_outputs_to_truth",
        lambda outputs, manifest: {"source_character_accuracy": {"ok": False, "value": 0.8}},
    )
    monkeypatch.setattr(
        "core.production_acceptance.verify_all_manifests", lambda outputs: {"ok": True},
    )
    monkeypatch.setattr(
        "core.production_acceptance.verify_fallback_visibility", lambda outputs: {"ok": True},
    )

    async def pipeline(corpus, out_dir, cfg):
        return AcceptanceRun(
            started_at="2026-07-15T00:00:00+00:00",
            finished_at="2026-07-15T00:01:00+00:00",
            documents=[], metrics={"p95_ms": 60000},
            public_fallbacks=[{
                "service": "MinerU", "capability": "medium 文档解析",
                "fallback": "Unlimited-OCR + PyMuPDF几何",
            }],
        )

    result = asyncio.run(run_acceptance({}, tmp_path, pipeline=pipeline))

    assert result.status == "failed"
    assert result.fallbacks[0]["service"] == "MinerU"
    assert result.fallbacks[0]["fallback"] == "Unlimited-OCR + PyMuPDF几何"
