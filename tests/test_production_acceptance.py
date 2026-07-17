import asyncio
import json
from types import SimpleNamespace

import pytest
import worker
from core.document_ir import BlockIR, DocumentIR, PageIR
from core.document_quality import PublicationBlocked
from core.production_acceptance import (
    AcceptanceCorpus, AcceptanceResult, AcceptanceRun, ServiceReadiness,
    _public_case_failure, build_acceptance_corpus, compare_outputs_to_truth,
    run_acceptance, run_acceptance_pipeline,
)
from core.versioned_translation import TranslationIncomplete
from worker import _acceptance_failure_message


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


def test_acceptance_translation_failure_message_is_safe_and_actionable():
    error = TranslationIncomplete(["p0-b0", "p0-b1"])

    message = _acceptance_failure_message(error)

    assert message == "自动验收翻译不完整：2个单元未通过（p0-b0、p0-b1）"
    assert _acceptance_failure_message(RuntimeError("secret")) == (
        "自动验收运行失败，请检查服务状态后重试"
    )


def test_translation_incomplete_sanitizes_rule_details():
    error = TranslationIncomplete(
        ["p0-b1", "p0-b1"],
        {"p0-b1": ["tags_changed", "term:Feed", "tags_changed"]},
    )

    assert error.failed_ids == ("p0-b1",)
    assert error.failure_rules == {
        "p0-b1": ("tags_changed", "quality_gate_failed"),
    }
    assert "Feed" not in str(error)


@pytest.mark.parametrize(("error", "error_type", "rule", "reason"), [
    (
        PublicationBlocked("secret source"),
        "PublicationBlocked",
        "quality_gate_failed",
        "质量门禁或结果包完整性检查未通过",
    ),
    (
        OSError("secret path"),
        "OSError",
        "infrastructure_error",
        "验收文件读写失败（OSError）",
    ),
    (
        ValueError("secret value"),
        "ValueError",
        "pipeline_failed",
        "质量校验流程失败（ValueError）",
    ),
    (
        RuntimeError("secret runtime"),
        "RuntimeError",
        "pipeline_failed",
        "质量校验流程失败（RuntimeError）",
    ),
])
def test_public_case_failure_normalizes_controlled_errors(
    error, error_type, rule, reason,
):
    item = _public_case_failure("native_text", "quality", error)

    assert item == {
        "case": "native_text",
        "stage": "quality",
        "type": error_type,
        "unit_ids": [],
        "rules": [rule],
        "reason": reason,
    }
    assert "secret" not in json.dumps(item)


def test_public_case_failure_limits_and_sanitizes_unit_ids():
    failed_ids = [f"p0-b{index}<script>" for index in range(12)]
    error = TranslationIncomplete(
        failed_ids,
        {unit_id: ["tags_changed"] for unit_id in failed_ids},
    )

    item = _public_case_failure("case<script>", "translation", error)

    assert item["case"] == "case_script_"
    assert len(item["unit_ids"]) == 10
    assert all("<" not in unit_id and ">" not in unit_id for unit_id in item["unit_ids"])
    assert item["rules"] == ["tags_changed"]
    assert item["reason"] == "翻译单元未通过完整性校验"


def test_public_case_failure_exposes_lock_reason_without_secret_or_body():
    locked = _public_case_failure(
        "formula",
        "parse",
        RuntimeError("第 1、2 页仍有无法锁定的英文内容，停止正式翻译"),
    )
    secret = _public_case_failure(
        "formula",
        "parse",
        RuntimeError("Authorization: Bearer abc source document text"),
    )

    assert locked["reason"] == "第 1、2 页仍有无法锁定的英文内容"
    assert secret["reason"] == "解析流程失败（RuntimeError）"
    serialized = json.dumps(secret, ensure_ascii=False)
    assert "abc" not in serialized
    assert "source document text" not in serialized


def _small_corpus(tmp_path, *names):
    root = tmp_path / "corpus"
    root.mkdir()
    cases = {}
    for name in names:
        path = root / f"{name}.pdf"
        path.write_bytes(b"pdf")
        cases[name] = {"path": path.name}
    return AcceptanceCorpus(root, root / "manifest.json", {"cases": cases})


def test_acceptance_pipeline_collects_case_failures_and_continues(
    monkeypatch, tmp_path,
):
    corpus = _small_corpus(tmp_path, "first", "second", "third")
    visited = []

    async def execute(source, case_dir, source_root, cfg, set_stage):
        visited.append(case_dir.name)
        set_stage("translation")
        DocumentIR(
            "four-model-fusion",
            "1",
            "hash",
            1,
            [PageIR(0, 100, 100)],
            [BlockIR(
                "p0-b0", "paragraph", 0, 0, [0, 0, 100, 20],
                source_content="content", locked=True,
            )],
        ).save(case_dir / "locked_english_ir.json")
        if case_dir.name in {"first", "third"}:
            unit_id = "p0-b1" if case_dir.name == "first" else "p0-b2"
            raise TranslationIncomplete(
                [unit_id], {unit_id: ["tags_changed", "term:secret"]}
            )
        return []

    monkeypatch.setattr(
        "core.production_acceptance._execute_acceptance_case", execute,
    )

    outputs = asyncio.run(run_acceptance_pipeline(corpus, tmp_path / "runs", {}))

    assert visited == ["first", "second", "third"]
    assert [path.name for path in outputs.documents] == ["second"]
    assert [path.name for path in outputs.parsed_documents] == [
        "first", "second", "third",
    ]
    assert outputs.case_failures == [
        {
            "case": "first",
            "stage": "translation",
            "type": "TranslationIncomplete",
            "unit_ids": ["p0-b1"],
            "rules": ["tags_changed", "quality_gate_failed"],
            "reason": "翻译单元未通过完整性校验",
        },
        {
            "case": "third",
            "stage": "translation",
            "type": "TranslationIncomplete",
            "unit_ids": ["p0-b2"],
            "rules": ["tags_changed", "quality_gate_failed"],
            "reason": "翻译单元未通过完整性校验",
        },
    ]
    assert "secret" not in json.dumps(outputs.case_failures)


def test_acceptance_pipeline_propagates_uncontrolled_errors(monkeypatch, tmp_path):
    corpus = _small_corpus(tmp_path, "broken")

    async def execute(source, case_dir, source_root, cfg, set_stage):
        set_stage("translation")
        raise TypeError("programmer bug")

    monkeypatch.setattr(
        "core.production_acceptance._execute_acceptance_case", execute,
    )

    with pytest.raises(TypeError, match="programmer bug"):
        asyncio.run(run_acceptance_pipeline(corpus, tmp_path / "runs", {}))


def _passing_acceptance_dependencies(monkeypatch):
    monkeypatch.setattr(
        "core.production_acceptance.verify_required_capability_results",
        lambda cfg: ServiceReadiness(True, {"all": {"ok": True}}),
    )
    monkeypatch.setattr(
        "core.production_acceptance.compare_outputs_to_truth",
        lambda outputs, manifest: {"truth": {"ok": True}},
    )
    monkeypatch.setattr(
        "core.production_acceptance.verify_all_manifests",
        lambda outputs: {"ok": True},
    )
    monkeypatch.setattr(
        "core.production_acceptance.verify_fallback_visibility",
        lambda outputs: {"ok": True},
    )
    monkeypatch.setattr(
        "core.production_acceptance.acceptance_fingerprint",
        lambda cfg, manifest: "fingerprint",
    )


def test_acceptance_aggregates_case_failures_without_establishing_baseline(
    monkeypatch, tmp_path,
):
    _passing_acceptance_dependencies(monkeypatch)
    failure = {
        "case": "multi_column",
        "stage": "translation",
        "type": "TranslationIncomplete",
        "unit_ids": ["p0-b1"],
        "rules": ["tags_changed"],
    }

    async def pipeline(corpus, out_dir, cfg):
        return AcceptanceRun(
            "started", "finished", [], {"document_ms": [10]}, [], [failure],
        )

    result = asyncio.run(run_acceptance({}, tmp_path, pipeline=pipeline))

    assert result.status == "failed"
    assert result.checks["case_execution"] == {
        "ok": False,
        "failed_count": 1,
        "blocking_count": 1,
        "advisory_count": 0,
        "blocking_items": [failure],
        "advisory_items": [],
        "items": [failure],
    }
    assert result.baseline == {}


def test_passing_acceptance_establishes_first_baseline(monkeypatch, tmp_path):
    _passing_acceptance_dependencies(monkeypatch)

    async def pipeline(corpus, out_dir, cfg):
        return AcceptanceRun(
            "started", "finished", [], {"document_ms": [10, 12]}, [],
        )

    result = asyncio.run(run_acceptance({}, tmp_path, pipeline=pipeline))

    assert result.status == "passed"
    assert result.checks["case_execution"] == {
        "ok": True,
        "failed_count": 0,
        "blocking_count": 0,
        "advisory_count": 0,
        "blocking_items": [],
        "advisory_items": [],
        "items": [],
    }
    assert result.baseline["document_ms"]["median"] == 11


def test_only_advisory_case_failures_pass_with_warning(monkeypatch, tmp_path):
    _passing_acceptance_dependencies(monkeypatch)
    failure = {
        "case": "variant_1_blur",
        "stage": "parse",
        "type": "RuntimeError",
        "unit_ids": [],
        "rules": ["pipeline_failed"],
    }

    async def pipeline(corpus, out_dir, cfg):
        return AcceptanceRun(
            "started", "finished", [], {"document_ms": [10]}, [], [failure],
        )

    result = asyncio.run(run_acceptance({}, tmp_path, pipeline=pipeline))

    assert result.status == "passed"
    assert result.checks["case_execution"] == {
        "ok": True,
        "failed_count": 1,
        "blocking_count": 0,
        "advisory_count": 1,
        "blocking_items": [],
        "advisory_items": [failure],
        "items": [failure],
    }


@pytest.mark.parametrize("case_name", ["native_text", "future_core_case"])
def test_core_and_unknown_case_failures_remain_blocking(
    monkeypatch,
    tmp_path,
    case_name,
):
    _passing_acceptance_dependencies(monkeypatch)
    failure = {
        "case": case_name,
        "stage": "parse",
        "type": "RuntimeError",
        "unit_ids": [],
        "rules": ["pipeline_failed"],
    }

    async def pipeline(corpus, out_dir, cfg):
        return AcceptanceRun(
            "started", "finished", [], {"document_ms": [10]}, [], [failure],
        )

    result = asyncio.run(run_acceptance({}, tmp_path, pipeline=pipeline))

    assert result.status == "failed"
    assert result.checks["case_execution"]["blocking_items"] == [failure]
    assert result.checks["case_execution"]["advisory_items"] == []


def test_truth_metrics_use_parsed_documents_before_translation(tmp_path):
    directory = tmp_path / "native_text"
    directory.mkdir()
    DocumentIR(
        "four-model-fusion",
        "1",
        "hash",
        1,
        [PageIR(0, 100, 100)],
        [BlockIR(
            "p0-b0",
            "paragraph",
            0,
            0,
            [0, 0, 100, 20],
            source_content="OPERATING INSTRUCTION",
            locked=True,
        )],
    ).save(directory / "locked_english_ir.json")
    run = AcceptanceRun(
        "start", "finish", [], {}, [], parsed_documents=[directory],
    )
    manifest = {
        "truth": {
            "source_blocks": [{
                "case": "native_text",
                "id": "n1",
                "text": "OPERATING INSTRUCTION",
            }],
            "protected_tokens": [],
            "table_grids": {"table": []},
        },
        "thresholds": {
            "source_character_accuracy": 0.97,
            "reading_order_accuracy": 0.95,
            "protected_token_retention": 1.0,
            "blank_result_pages": 0,
        },
    }

    checks = compare_outputs_to_truth(run, manifest)

    assert checks["source_character_accuracy"] == {"ok": True, "value": 1.0}
    assert checks["reading_order_accuracy"] == {"ok": True, "value": 1.0}


def test_acceptance_stage_mentions_advisory_warnings():
    result = AcceptanceResult(
        "passed",
        "fingerprint",
        "started",
        "finished",
        {"case_execution": {"ok": True, "advisory_count": 2}},
        {},
        [],
        {},
    )

    assert worker._acceptance_result_stage(result) == "自动验收通过（有告警）"


def test_worker_marks_collected_acceptance_failure_done(monkeypatch, tmp_path):
    task = SimpleNamespace(
        kind="production_acceptance",
        status="queued",
        stage="",
        done=0,
        total=0,
    )

    class FakeDb:
        def get(self, model, task_id):
            return task

    class FakeBegin:
        def __enter__(self):
            return FakeDb()

        def __exit__(self, exc_type, exc, traceback):
            return False

    class FakeSessionLocal:
        @staticmethod
        def begin():
            return FakeBegin()

    result = AcceptanceResult(
        "failed",
        "fingerprint",
        "started",
        "finished",
        {"case_execution": {
            "ok": False,
            "failed_count": 1,
            "items": [{
                "case": "multi_column",
                "stage": "translation",
                "type": "TranslationIncomplete",
                "unit_ids": ["p0-b1"],
                "rules": ["tags_changed"],
            }],
        }},
        {},
        [],
        {},
    )

    async def fake_acceptance(cfg, work_dir):
        return result

    updates = []
    recorded = []
    monkeypatch.setattr(worker, "SessionLocal", FakeSessionLocal)
    monkeypatch.setattr(worker, "ACCEPTANCE_DIR", tmp_path)
    monkeypatch.setattr(worker, "run_acceptance", fake_acceptance)
    monkeypatch.setattr(
        worker, "update_task",
        lambda task_id, **values: updates.append(values),
    )
    monkeypatch.setattr(worker.config_store, "get", lambda: {})
    monkeypatch.setattr(worker.config_store, "record_acceptance", recorded.append)

    asyncio.run(worker.run_production_acceptance_async("task-1"))

    assert updates[-1]["status"] == "done"
    assert updates[-1]["stage"] == "自动验收未通过"
    assert recorded[-1]["status"] == "failed"
