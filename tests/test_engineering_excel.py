from __future__ import annotations

import asyncio
import functools
import json
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest

import core.engineering_excel_translator as translator
from core.engineering_context import DomainProfile, TaskTerm, TaskTermPlan
from core.llm_client import LLMClient
from core.ooxml_excel import scan_workbook, workbook_snapshot
from core.term_memory import lookup_terms, observe_terms


def async_test(function):
    @functools.wraps(function)
    def run(*args, **kwargs):
        return asyncio.run(function(*args, **kwargs))

    return run


@pytest.fixture
def engineering_book(tmp_path: Path) -> Path:
    openpyxl = pytest.importorskip("openpyxl")
    path = tmp_path / "instrument-data.xlsx"
    book = openpyxl.Workbook()
    sheet = book.active
    sheet.title = "Data Sheet"
    sheet["A1"] = "VORTEX FLOW METER DATA SHEET"
    sheet["A2"] = "Service"
    sheet["B2"] = "Cooling Water"
    sheet["A3"] = "Maximum flow FI-120"
    sheet["B3"] = "14 t/h"
    sheet["C3"] = "=SUM(1,2)"
    sheet.merge_cells("A5:B5")
    sheet["A5"] = "Drawing No. ETIC-B-1400-10"
    sheet.print_area = "A1:C5"
    hidden = book.create_sheet("Reference")
    hidden.sheet_state = "hidden"
    hidden["A1"] = "Service"
    book.save(path)
    return path


class FakeEngineeringServices:
    def __init__(self, responder=None):
        self.responder = responder
        self.calls = 0
        self.observed = []
        self.terms_seen = []

    def locked_terms(self):
        return {"Service": "用途"}

    def memory_terms(self, profile, texts):
        return [("Maximum flow", "最大流量")]

    async def detect_domain(self, samples):
        assert samples
        return DomainProfile(
            industry="化工工程",
            disciplines=("仪表与自控",),
            document_type="仪表数据表",
            subdomains=("流量测量",),
            confidence=0.98,
            evidence=("VORTEX FLOW METER",),
            prompt_profile="化工仪表数据表",
        )

    async def plan_terms(self, texts, profile, locked_terms, memory_terms):
        assert profile.document_type == "仪表数据表"
        assert locked_terms == {"Service": "用途"}
        assert tuple(memory_terms) == (("Maximum flow", "最大流量"),)
        return TaskTermPlan.from_terms((
            TaskTerm("Service", "用途", "document", 1.0, protected=True),
            TaskTerm("Maximum flow", "最大流量", "instrument", 0.96),
            TaskTerm("Cooling Water", "循环水", "process", 0.4, ambiguous=True),
        ))

    async def translate_batch(self, items, *, profile, terms, contexts):
        self.calls += 1
        self.terms_seen.extend(terms)
        assert set(items) == set(contexts)
        assert all("source_digest" in value for value in contexts.values())
        if self.responder:
            return self.responder(self.calls, items)
        result = {}
        for key, value in items.items():
            value = value.replace("VORTEX FLOW METER DATA SHEET", "涡街流量计数据表")
            value = value.replace("Maximum flow", "最大流量")
            value = value.replace("Cooling Water", "循环水")
            value = value.replace("Service", "用途")
            value = value.replace("Drawing No.", "图号")
            result[key] = value
        return result

    async def observe_terms(self, discipline, observations):
        self.observed.extend((discipline, dict(item)) for item in observations)


@async_test
async def test_pipeline_reports_domain_terms_and_preserves_structure(
    engineering_book: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    services = FakeEngineeringServices()
    output = tmp_path / "中文.xlsx"
    before = workbook_snapshot(engineering_book)
    monkeypatch.setattr(translator, "render_smoke_check", lambda *_args, **_kwargs: {"status": "ok", "pages": 2})

    result = await translator.translate_engineering_excel(
        engineering_book, output, services=services,
        progress=lambda *_: None, cancelled=lambda: False,
    )

    assert result.report["domain"]["document_type"] == "仪表数据表"
    assert result.report["translated_cells"] > 0
    assert result.report["formula_changes"] == 0
    assert result.report["render_check"] == {"status": "ok", "pages": 2}
    assert result.output_path.is_file() and result.report_path.is_file()
    assert workbook_snapshot(output) == before
    texts = {(item.sheet_name, item.cell_ref): item.text for item in scan_workbook(output).items}
    assert texts[("Data Sheet", "A3")] == "最大流量 FI-120"
    assert texts[("Data Sheet", "A2")] == "用途"
    assert not any(term.ambiguous for term in services.terms_seen)


@async_test
@pytest.mark.parametrize("kind", ["missing", "extra", "duplicate"])
async def test_invalid_batch_ids_retry_then_preserve_only_failed_cells(
    engineering_book: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
):
    def bad(_call, items):
        pairs = [(key, f"译文 {value}") for key, value in items.items()]
        if kind == "missing":
            return dict(pairs[:-1])
        if kind == "extra":
            return dict(pairs, **{"Unknown!Z99": "多余"})
        return pairs + [pairs[0]]

    services = FakeEngineeringServices(bad)
    monkeypatch.setattr(translator, "render_smoke_check", lambda *_args, **_kwargs: {"status": "warning"})
    result = await translator.translate_engineering_excel(
        engineering_book, tmp_path / f"{kind}.xlsx", services=services,
        max_retries=2, batch_size=50,
    )

    assert result.report["failed_cells"] > 0
    assert result.report["translated_cells"] == 0
    assert services.calls >= 2
    assert workbook_snapshot(result.output_path) == workbook_snapshot(engineering_book)


@async_test
async def test_batch_failure_isolated_and_good_single_cells_survive(
    engineering_book: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    def partial(_call, items):
        if len(items) > 1:
            return {}
        key, value = next(iter(items.items()))
        if key.endswith("!B2"):
            return {}
        translated = value.replace("Service", "用途").replace("Maximum flow", "最大流量")
        return {key: translated}

    services = FakeEngineeringServices(partial)
    monkeypatch.setattr(translator, "render_smoke_check", lambda *_args, **_kwargs: {"status": "warning"})
    result = await translator.translate_engineering_excel(
        engineering_book, tmp_path / "isolated.xlsx", services=services,
        max_retries=2, batch_size=50,
    )
    assert 0 < result.report["translated_cells"]
    assert result.report["failed_cells"] > 0


@async_test
async def test_failed_batch_consumes_one_per_id_and_never_exceeds_retry_budget(
    engineering_book: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    calls_by_id = {}

    def always_bad(_call, items):
        for item_id in items:
            calls_by_id[item_id] = calls_by_id.get(item_id, 0) + 1
        return {}

    monkeypatch.setattr(translator, "render_smoke_check", lambda *_args, **_kwargs: {"status": "warning"})
    result = await translator.translate_engineering_excel(
        engineering_book, tmp_path / "budget.xlsx",
        services=FakeEngineeringServices(always_bad), max_retries=2, batch_size=50,
    )

    assert result.report["failed_cells"] == len(calls_by_id)
    assert calls_by_id and set(calls_by_id.values()) == {2}


@async_test
async def test_placeholder_failure_retries_and_keeps_source(
    engineering_book: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    def destroys_placeholder(_call, items):
        return {key: value.replace("{{P0001}}", "") for key, value in items.items()}

    monkeypatch.setattr(translator, "render_smoke_check", lambda *_args, **_kwargs: {"status": "warning"})
    result = await translator.translate_engineering_excel(
        engineering_book, tmp_path / "protected.xlsx",
        services=FakeEngineeringServices(destroys_placeholder), max_retries=1,
    )
    assert result.report["failed_cells"] >= 1
    output = {(item.sheet_name, item.cell_ref): item.text for item in scan_workbook(result.output_path).items}
    assert output[("Data Sheet", "A3")] == "Maximum flow FI-120"


@async_test
async def test_cancel_checks_between_stages(engineering_book: Path, tmp_path: Path):
    checks = 0

    def cancelled():
        nonlocal checks
        checks += 1
        return checks >= 2

    with pytest.raises(asyncio.CancelledError):
        await translator.translate_engineering_excel(
            engineering_book, tmp_path / "cancelled.xlsx",
            services=FakeEngineeringServices(), cancelled=cancelled,
        )
    assert not (tmp_path / "cancelled.xlsx").exists()


@async_test
async def test_structure_change_rejected_without_overwriting_existing_output(
    engineering_book: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    output = tmp_path / "existing.xlsx"
    output.write_bytes(b"old-output")
    original = translator.workbook_snapshot

    def changed(path):
        snapshot = original(path)
        if Path(path) != engineering_book:
            return replace(snapshot, sheet_order=snapshot.sheet_order + ("Injected",))
        return snapshot

    monkeypatch.setattr(translator, "workbook_snapshot", changed)
    with pytest.raises(ValueError, match="结构校验失败"):
        await translator.translate_engineering_excel(
            engineering_book, output, services=FakeEngineeringServices(),
        )
    assert output.read_bytes() == b"old-output"


@async_test
async def test_report_is_redacted_and_observations_are_only_short_terms(
    engineering_book: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    services = FakeEngineeringServices()
    monkeypatch.setattr(translator, "render_smoke_check", lambda *_args, **_kwargs: {"status": "warning"})
    result = await translator.translate_engineering_excel(
        engineering_book, tmp_path / "safe.xlsx", services=services,
    )
    report_text = result.report_path.read_text(encoding="utf-8")
    assert "api_key" not in report_text
    assert "Authorization" not in report_text
    assert "Maximum flow FI-120" not in report_text
    assert services.observed == [
        ("仪表与自控", {"source": "Maximum flow", "target": "最大流量", "category": "instrument", "confidence": 0.96})
    ]


def test_render_smoke_missing_and_timeout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    workbook = tmp_path / "book.xlsx"
    workbook.write_bytes(b"x")
    monkeypatch.setattr(translator.shutil, "which", lambda _name: None)
    assert translator.render_smoke_check(workbook)["status"] == "warning"

    monkeypatch.setattr(translator.shutil, "which", lambda _name: "/usr/bin/soffice")

    def timeout(*_args, **_kwargs):
        raise subprocess.TimeoutExpired("soffice", 180)

    monkeypatch.setattr(translator.subprocess, "run", timeout)
    result = translator.render_smoke_check(workbook)
    assert result["status"] == "warning"
    assert "超时" in result["reason"]


def test_render_smoke_success_validates_pdf_pages(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    pytest.importorskip("fitz")
    workbook = tmp_path / "book.xlsx"
    workbook.write_bytes(b"x")
    monkeypatch.setattr(translator.shutil, "which", lambda _name: "/usr/bin/soffice")

    def succeed(command, **_kwargs):
        import fitz

        outdir = Path(command[command.index("--outdir") + 1])
        document = fitz.open()
        document.new_page()
        document.save(outdir / "book.pdf")
        document.close()
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(translator.subprocess, "run", succeed)
    assert translator.render_smoke_check(workbook) == {"status": "ok", "pages": 1}


@async_test
async def test_progress_stage_order(engineering_book: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    events = []
    monkeypatch.setattr(translator, "render_smoke_check", lambda *_args, **_kwargs: {"status": "warning"})
    await translator.translate_engineering_excel(
        engineering_book, tmp_path / "progress.xlsx", services=FakeEngineeringServices(),
        progress=lambda stage, done, total: events.append((stage, done, total)),
    )
    first_seen = list(dict.fromkeys(stage for stage, _, _ in events))
    assert first_seen == list(translator.STAGES)
    assert all(0 <= done <= total for _, done, total in events)


@async_test
async def test_shared_string_can_receive_context_specific_translations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    # Reuse a compact OOXML fixture where both cells point to shared-string 0.
    from tests.test_ooxml_excel import _fixture

    source = tmp_path / "shared.xlsx"
    _fixture(source)

    def divergent(_call, items):
        return {key: ("译文甲" if key.endswith("!B1") else "译文乙") for key in items}

    monkeypatch.setattr(translator, "render_smoke_check", lambda *_args, **_kwargs: {"status": "warning"})
    output = tmp_path / "shared-out.xlsx"
    await translator.translate_engineering_excel(
        source, output, services=FakeEngineeringServices(divergent), batch_size=50,
    )
    values = {(item.sheet_name, item.cell_ref): item.text for item in scan_workbook(output).items}
    assert values[("Process", "B1")] == "译文甲"
    assert values[("Process", "C1")] == "译文乙"


def test_report_json_is_valid_utf8(engineering_book: Path):
    # Guard the helper independently so report writes never fall back to platform encoding.
    path = engineering_book.parent / "质量.json"
    translator._atomic_json(path, {"状态": "通过"})
    assert json.loads(path.read_bytes().decode("utf-8")) == {"状态": "通过"}


@async_test
async def test_default_service_sends_bounded_context_to_strict_internal_llm(
    monkeypatch: pytest.MonkeyPatch,
):
    captured = {}

    async def strict(items, context_prompt="", cfg=None):
        captured.update(items=items, prompt=context_prompt, cfg=cfg)
        return list(items.items())

    monkeypatch.setattr(translator.llm, "translate_engineering_batch", strict)
    services = translator.DefaultEngineeringServices(cfg={"use_mock": True})
    profile = DomainProfile("化工工程", ("仪表与自控",), "仪表数据表", (), 0.9, (), "仪表")
    items = {"Data Sheet!A1": "Maximum flow"}
    contexts = {
        "Data Sheet!A1": {
            "sheet": "Data Sheet",
            "cell": "A1",
            "row": ["Service", "Maximum flow", "x" * 500],
            "column": ["Item", "Value"],
            "source_digest": "secret-internal-digest",
        }
    }

    response = await services.translate_batch(
        items, profile=profile, terms=(), contexts=contexts
    )

    assert response == list(items.items())
    assert '"Data Sheet!A1"' in captured["prompt"]
    assert '"row":["Service","Maximum flow","' in captured["prompt"]
    assert "secret-internal-digest" not in captured["prompt"]
    assert "x" * 61 not in captured["prompt"]


@async_test
@pytest.mark.parametrize("raw", [
    '{"Sheet!A1":"译文","extra":"多余"}',
    '{"other":"缺失"}',
    '{"Sheet!A1":"甲","Sheet!A1":"乙"}',
])
async def test_default_service_chain_rejects_extra_missing_and_duplicate_keys(
    monkeypatch: pytest.MonkeyPatch, raw: str,
):

    async def fake_call(*_args, **_kwargs):
        return raw

    monkeypatch.setattr(translator.llm, "_call", fake_call)
    cfg = {
        "use_mock": False,
        "base_url": "http://internal/v1",
        "api_key": "secret",
        "model": "internal",
        "temperature": 0,
        "json_mode": True,
        "model_profiles": {},
    }
    services = translator.DefaultEngineeringServices(cfg=cfg)
    item = translator.ExcelTextItem(
        id="Sheet!A1#inline#source=digest", sheet_name="Sheet", cell_ref="A1",
        text="Description", shared_string_id=None, row_context=(), column_context=(),
    )
    values, reason = await translator._request_exact(
        services,
        [item],
        {item.id: translator.protect_engineering_text(item.text)},
        DomainProfile("化工工程", ("仪表与自控",), "仪表数据表", (), 0.9, (), "仪表"),
        TaskTermPlan.from_terms(()),
        lambda: False,
    )
    assert values == {}
    assert reason == "模型返回的 ID 或空值校验失败"


@async_test
async def test_strict_llm_mock_returns_same_unfiltered_pair_shape():
    pairs = await LLMClient().translate_engineering_batch(
        {"Sheet!A1": "Service"}, cfg={"use_mock": True}
    )
    assert pairs == [("Sheet!A1", "【译】Service")]


@async_test
async def test_sqlalchemy_memory_adapter_reads_and_observes_without_commit(db_session, monkeypatch):
    observe_terms(
        db_session,
        "仪表与自控",
        [{"source": "Maximum flow", "target": "最大流量", "category": "instrument", "confidence": 0.91}],
    )
    services = translator.DefaultEngineeringServices(db=db_session, cfg={"use_mock": True})
    profile = DomainProfile("化工工程", ("仪表与自控",), "仪表数据表", (), 0.9, (), "仪表")

    candidates = tuple(services.memory_terms(profile, ["Maximum flow FI-120"]))
    assert candidates[0]["source"] == "Maximum flow"
    assert services.memory_enabled is True

    def forbidden_commit():
        raise AssertionError("core adapter must not commit the caller's transaction")

    monkeypatch.setattr(db_session, "commit", forbidden_commit)
    await services.observe_terms(
        "仪表与自控",
        [{"source": "meter factor", "target": "仪表系数", "category": "instrument", "confidence": 0.9}],
    )
    assert lookup_terms(db_session, ["meter factor"], "仪表与自控")[0].target == "仪表系数"
    assert db_session.in_transaction()


def test_default_service_without_database_explicitly_disables_memory():
    services = translator.DefaultEngineeringServices(cfg={"use_mock": True})
    assert services.memory_enabled is False


@async_test
async def test_pipeline_reports_memory_disabled_for_default_service_without_db(
    engineering_book: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
):
    services = translator.DefaultEngineeringServices(cfg={"use_mock": True})
    profile = DomainProfile("化工工程", ("仪表与自控",), "仪表数据表", (), 0.9, (), "仪表")

    async def domain(_samples):
        return profile

    async def terms(_texts, _profile, _locked, _memory):
        return TaskTermPlan.from_terms(())

    async def translated(items, **_kwargs):
        return [(key, f"中文 {value}") for key, value in items.items()]

    monkeypatch.setattr(services, "detect_domain", domain)
    monkeypatch.setattr(services, "plan_terms", terms)
    monkeypatch.setattr(services, "translate_batch", translated)
    monkeypatch.setattr(services, "locked_terms", lambda: {})
    monkeypatch.setattr(translator, "render_smoke_check", lambda *_args, **_kwargs: {"status": "warning"})
    result = await translator.translate_engineering_excel(
        engineering_book, tmp_path / "disabled.xlsx", services=services, max_retries=1,
    )
    assert result.report["term_memory"] == {"status": "disabled", "observed": 0}


def test_term_observation_rejects_full_cells_identifiers_and_context_leaks():
    source = "valid term extra FI-120 leak\ncontext a|b neighbor context"
    translated = "包含 合格术语 extra 完整译文 位号 泄露 拼接 整格原文 相邻上下文"
    item = translator.ExcelTextItem(
        id="Sheet!A1#inline#source=digest",
        sheet_name="Sheet",
        cell_ref="A1",
        text=source,
        shared_string_id=None,
        row_context=("neighbor context",),
        column_context=(),
    )
    plan = TaskTermPlan.from_terms((
        TaskTerm("valid term", "合格术语", "instrument", 0.95),
        TaskTerm(source, "整格原文", "other", 0.95),
        TaskTerm("extra", translated, "other", 0.95),
        TaskTerm("FI-120", "位号", "instrument", 0.95),
        TaskTerm("leak\ncontext", "泄露", "other", 0.95),
        TaskTerm("a|b", "拼接", "other", 0.95),
        TaskTerm("neighbor context", "相邻上下文", "other", 0.95),
    ))

    observations = translator._memory_observations(
        (item,), {item.id: translated}, [item.id], plan
    )

    assert observations == [{
        "source": "valid term",
        "target": "合格术语",
        "category": "instrument",
        "confidence": 0.95,
    }]


@async_test
async def test_failure_detail_truncation_keeps_full_counts():
    class FailedServices:
        async def translate_batch(self, *_args, **_kwargs):
            return {}

    items = tuple(
        translator.ExcelTextItem(
            id=f"Sheet!A{index}#inline#source={index}",
            sheet_name="Sheet",
            cell_ref=f"A{index}",
            text=f"Description {index}",
            shared_string_id=None,
            row_context=(),
            column_context=(),
        )
        for index in range(1, 2006)
    )
    profile = DomainProfile("化工工程", ("仪表与自控",), "仪表数据表", (), 0.9, (), "仪表")
    result = await translator._translate_items(
        items, FailedServices(), profile, TaskTermPlan.from_terms(()),
        lambda *_: None, lambda: False, batch_size=50, retries=1,
    )
    _translations, failure_details, failure_count, translated_ids = result
    assert len(failure_details) == 2000
    assert failure_count == 2005
    assert translated_ids == []
    assert translator._cell_statistics(len(items), len(translated_ids), failure_count) == {
        "total_text_cells": 2005,
        "translated_cells": 0,
        "skipped_cells": 0,
        "failed_cells": 2005,
    }
