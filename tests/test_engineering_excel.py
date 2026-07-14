from __future__ import annotations

import asyncio
import functools
import json
import subprocess
import threading
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import core.engineering_excel_translator as translator
from core.engineering_context import DomainProfile, TaskTerm, TaskTermPlan
from core.llm_client import LLMClient
from core.ooxml_excel import scan_workbook, workbook_snapshot
from core.term_memory import lookup_terms, observe_terms
from models import Base


def async_test(function):
    @functools.wraps(function)
    def run(*args, **kwargs):
        return asyncio.run(function(*args, **kwargs))

    return run


def set_async_render(monkeypatch, result=None, callback=None):
    async def render(*args, **kwargs):
        if callback is not None:
            return callback(*args, **kwargs)
        return result

    monkeypatch.setattr(translator, "async_render_smoke_check", render)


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
        expected_locked = {"Service": "用途"} if "Service" in texts else {}
        assert locked_terms == expected_locked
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
    set_async_render(monkeypatch, {"status": "ok", "pages": 2})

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
    set_async_render(monkeypatch, {"status": "warning"})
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
    set_async_render(monkeypatch, {"status": "warning"})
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

    set_async_render(monkeypatch, {"status": "warning"})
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

    set_async_render(monkeypatch, {"status": "warning"})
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
    set_async_render(monkeypatch, {"status": "warning"})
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


class _EmptyAsyncStream:
    def __init__(self):
        self.read_calls = 0
        self.drained = False

    async def read(self, _size):
        self.read_calls += 1
        self.drained = True
        return b""


class _FakeProcess:
    def __init__(self, *, terminate_exits=True):
        self.returncode = None
        self.stdout = _EmptyAsyncStream()
        self.stderr = _EmptyAsyncStream()
        self.terminate_exits = terminate_exits
        self.exit = asyncio.Event()
        self.terminate_calls = 0
        self.kill_calls = 0
        self.wait_calls = 0

    async def wait(self):
        self.wait_calls += 1
        await self.exit.wait()
        return self.returncode

    def terminate(self):
        self.terminate_calls += 1
        if self.terminate_exits:
            self.returncode = -15
            self.exit.set()

    def kill(self):
        self.kill_calls += 1
        self.returncode = -9
        self.exit.set()


@async_test
async def test_async_render_cancellation_terminates_waits_and_is_repeatable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
):
    workbook = tmp_path / "book.xlsx"
    workbook.write_bytes(b"x")
    monkeypatch.setattr(translator.shutil, "which", lambda _name: "/internal/soffice")
    processes = []
    created = asyncio.Event()

    async def create(*_args, **_kwargs):
        process = _FakeProcess()
        processes.append(process)
        created.set()
        return process

    monkeypatch.setattr(translator.asyncio, "create_subprocess_exec", create)
    for mode in ("callback", "task"):
        state = {"cancel": False}
        created.clear()
        operation = asyncio.create_task(translator.async_render_smoke_check(
            workbook, cancelled=lambda: state["cancel"], timeout=10,
        ))
        await created.wait()
        await asyncio.sleep(0)
        if mode == "callback":
            state["cancel"] = True
        else:
            operation.cancel()
        with pytest.raises(asyncio.CancelledError):
            await operation
    assert len(processes) == 2
    assert all(process.terminate_calls == 1 for process in processes)
    assert all(process.kill_calls == 0 for process in processes)
    assert all(process.wait_calls == 1 and process.returncode == -15 for process in processes)


@async_test
async def test_stop_process_kills_after_terminate_grace_timeout():
    process = _FakeProcess(terminate_exits=False)
    wait_task = asyncio.create_task(process.wait())
    await translator._stop_process(process, wait_task, grace=0.001)
    assert process.terminate_calls == 1
    assert process.kill_calls == 1
    assert process.wait_calls == 1
    assert wait_task.done()


@async_test
async def test_async_render_repeated_cancellation_still_kills_waits_and_drains(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
):
    workbook = tmp_path / "book.xlsx"
    workbook.write_bytes(b"x")
    process = _FakeProcess(terminate_exits=False)
    monkeypatch.setattr(translator.shutil, "which", lambda _name: "/internal/soffice")
    monkeypatch.setattr(translator, "_PROCESS_TERMINATE_GRACE_SECONDS", 0.01)

    async def create(*_args, **_kwargs):
        return process

    monkeypatch.setattr(translator.asyncio, "create_subprocess_exec", create)
    operation = asyncio.create_task(translator.async_render_smoke_check(
        workbook, timeout=10,
    ))
    await asyncio.sleep(0)
    operation.cancel()
    while process.terminate_calls == 0:
        await asyncio.sleep(0)
    operation.cancel()
    await asyncio.sleep(0)
    operation.cancel()

    with pytest.raises(asyncio.CancelledError):
        await operation
    assert process.terminate_calls == 1
    assert process.kill_calls == 1
    assert process.wait_calls == 1
    assert process.returncode == -9
    assert process.stdout.drained is True
    assert process.stderr.drained is True


@async_test
async def test_progress_stage_order(engineering_book: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    events = []
    set_async_render(monkeypatch, {"status": "warning"})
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

    set_async_render(monkeypatch, {"status": "warning"})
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


def _existing_artifacts(tmp_path: Path) -> tuple[Path, Path]:
    output = tmp_path / "existing.xlsx"
    report = tmp_path / "existing-report.json"
    output.write_bytes(b"old-output")
    report.write_bytes(b"old-report")
    return output, report


@async_test
async def test_cancel_after_generation_keeps_old_output_and_report(
    engineering_book: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
):
    output, report = _existing_artifacts(tmp_path)
    state = {"cancel": False}

    def progress(stage, done, total):
        if stage == translator.STAGES[5] and done == total == 1:
            state["cancel"] = True

    set_async_render(monkeypatch, {"status": "ok", "pages": 1})
    services = FakeEngineeringServices()
    with pytest.raises(asyncio.CancelledError):
        await translator.translate_engineering_excel(
            engineering_book, output, report_path=report,
            services=services, progress=progress,
            cancelled=lambda: state["cancel"],
        )
    assert output.read_bytes() == b"old-output"
    assert report.read_bytes() == b"old-report"
    assert services.observed == []


@async_test
async def test_cancel_during_async_render_keeps_old_artifacts_and_event_loop_ticks(
    engineering_book: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
):
    output, report = _existing_artifacts(tmp_path)
    started = asyncio.Event()
    release = asyncio.Event()
    state = {"cancel": False, "ticked": False}

    async def render(*_args, **_kwargs):
        started.set()
        await release.wait()
        return {"status": "ok", "pages": 1}

    async def ticker():
        await started.wait()
        await asyncio.sleep(0.01)
        state["ticked"] = True
        state["cancel"] = True
        release.set()

    monkeypatch.setattr(translator, "async_render_smoke_check", render)
    translation = asyncio.create_task(translator.translate_engineering_excel(
        engineering_book, output, report_path=report,
        services=FakeEngineeringServices(), cancelled=lambda: state["cancel"],
    ))
    tick = asyncio.create_task(ticker())
    with pytest.raises(asyncio.CancelledError):
        await translation
    await tick
    assert state["ticked"] is True
    assert output.read_bytes() == b"old-output"
    assert report.read_bytes() == b"old-report"


@async_test
async def test_cancel_after_render_is_precommit_but_observation_is_postcommit(
    engineering_book: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
):
    for point in ("render", "observe"):
        root = tmp_path / point
        root.mkdir()
        output, report = _existing_artifacts(root)
        state = {"cancel": False}

        class Services(FakeEngineeringServices):
            async def observe_terms(self, discipline, observations):
                if point == "observe":
                    state["cancel"] = True
                    await asyncio.sleep(0)
                return await super().observe_terms(discipline, observations)

        def render(*_args, **_kwargs):
            if point == "render":
                state["cancel"] = True
            return {"status": "ok", "pages": 1}

        set_async_render(monkeypatch, callback=render)
        operation = translator.translate_engineering_excel(
            engineering_book, output, report_path=report,
            services=Services(), cancelled=lambda: state["cancel"],
        )
        if point == "render":
            with pytest.raises(asyncio.CancelledError):
                await operation
            assert output.read_bytes() == b"old-output"
            assert report.read_bytes() == b"old-report"
        else:
            result = await operation
            assert output.read_bytes() != b"old-output"
            assert report.read_bytes() != b"old-report"
            assert result.report["term_memory"]["status"] == "ok"


@async_test
async def test_publish_failure_rolls_back_report_and_preserves_output(
    engineering_book: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
):
    output, report = _existing_artifacts(tmp_path)
    set_async_render(monkeypatch, {"status": "ok", "pages": 1})
    services = FakeEngineeringServices()
    original_replace = translator.os.replace

    def fail_output(source, destination):
        if Path(destination) == output:
            raise OSError("simulated publish failure")
        return original_replace(source, destination)

    monkeypatch.setattr(translator.os, "replace", fail_output)
    with pytest.raises(OSError, match="publish failure"):
        await translator.translate_engineering_excel(
            engineering_book, output, report_path=report, services=services,
        )
    assert output.read_bytes() == b"old-output"
    assert report.read_bytes() == b"old-report"
    assert services.observed == []


@async_test
async def test_term_observation_runs_only_after_output_commit_and_failure_is_best_effort(
    engineering_book: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
):
    set_async_render(monkeypatch, {"status": "ok", "pages": 1})
    for should_fail in (False, True):
        output = tmp_path / f"committed-{should_fail}.xlsx"
        report = tmp_path / f"committed-{should_fail}.json"
        events = []

        class Services(FakeEngineeringServices):
            async def observe_terms(self, discipline, observations):
                assert output.is_file() and report.is_file()
                events.append("observed-after-commit")
                if should_fail:
                    raise RuntimeError("database secret must not escape")
                return await super().observe_terms(discipline, observations)

        result = await translator.translate_engineering_excel(
            engineering_book, output, report_path=report, services=Services(),
        )
        assert events == ["observed-after-commit"]
        assert output.is_file() and report.is_file()
        assert result.report["term_memory"]["status"] == ("warning" if should_fail else "ok")
        persisted = json.loads(report.read_text(encoding="utf-8"))
        assert persisted["term_memory"]["status"] == ("warning" if should_fail else "ok")


@async_test
async def test_final_report_rewrite_failure_returns_the_persisted_pending_report(
    engineering_book: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
):
    output = tmp_path / "committed.xlsx"
    report = tmp_path / "committed.json"
    set_async_render(monkeypatch, {"status": "ok", "pages": 1})
    original_atomic_json = translator._atomic_json

    def fail_final(path, payload):
        if Path(path) == report:
            raise OSError("report storage unavailable")
        return original_atomic_json(path, payload)

    monkeypatch.setattr(translator, "_atomic_json", fail_final)
    result = await translator.translate_engineering_excel(
        engineering_book, output, report_path=report, services=FakeEngineeringServices(),
    )
    persisted = json.loads(report.read_text(encoding="utf-8"))
    assert output.is_file()
    assert persisted["term_memory"]["status"] == "pending"
    assert result.report == persisted


@async_test
async def test_term_observation_timeout_detaches_cancel_ignoring_observer(
    engineering_book: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
):
    output = tmp_path / "observe-timeout.xlsx"
    report = tmp_path / "observe-timeout.json"
    started = asyncio.Event()
    cancelled = asyncio.Event()
    release = asyncio.Event()

    class Services(FakeEngineeringServices):
        async def observe_terms(self, discipline, observations):
            started.set()
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                cancelled.set()
                await release.wait()

    set_async_render(monkeypatch, {"status": "ok", "pages": 1})
    monkeypatch.setattr(translator, "TERM_OBSERVE_TIMEOUT_SECONDS", 0.01)
    result = await asyncio.wait_for(translator.translate_engineering_excel(
        engineering_book, output, report_path=report, services=Services(),
    ), timeout=0.5)
    await started.wait()
    await cancelled.wait()
    assert output.is_file()
    assert result.report["term_memory"]["status"] == "warning"
    assert json.loads(report.read_text(encoding="utf-8"))["term_memory"]["status"] == "warning"
    release.set()
    await asyncio.sleep(0)


@async_test
async def test_repository_observation_is_absent_on_publish_failure_then_written_after_success(
    engineering_book: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
):
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(engine, expire_on_commit=False)
    repository = translator.DefaultEngineeringServices(
        session_factory=factory, cfg={"use_mock": True}
    )

    class Services(FakeEngineeringServices):
        memory_enabled = True
        memory_write_enabled = True

        async def observe_terms(self, discipline, observations):
            return await repository.observe_terms(discipline, observations)

    set_async_render(monkeypatch, {"status": "ok", "pages": 1})
    original_replace = translator.os.replace
    failed_output = tmp_path / "failed-publish.xlsx"

    def fail_once(source, destination):
        if Path(destination) == failed_output:
            raise OSError("publish failed")
        return original_replace(source, destination)

    monkeypatch.setattr(translator.os, "replace", fail_once)
    with pytest.raises(OSError):
        await translator.translate_engineering_excel(
            engineering_book, failed_output, services=Services(),
        )
    with factory.begin() as session:
        assert lookup_terms(session, ["Maximum flow"], "仪表与自控") == []

    monkeypatch.setattr(translator.os, "replace", original_replace)
    await translator.translate_engineering_excel(
        engineering_book, tmp_path / "successful-publish.xlsx", services=Services(),
    )
    with factory.begin() as session:
        assert lookup_terms(session, ["Maximum flow"], "仪表与自控")[0].target == "最大流量"
    engine.dispose()


@async_test
async def test_task_cancellation_after_commit_does_not_revoke_delivered_result(
    engineering_book: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
):
    output = tmp_path / "committed-before-cancel.xlsx"
    report = tmp_path / "committed-before-cancel.json"
    started = asyncio.Event()
    release = asyncio.Event()

    class Services(FakeEngineeringServices):
        async def observe_terms(self, discipline, observations):
            assert output.is_file()
            started.set()
            await release.wait()
            return await super().observe_terms(discipline, observations)

    set_async_render(monkeypatch, {"status": "ok", "pages": 1})
    operation = asyncio.create_task(translator.translate_engineering_excel(
        engineering_book, output, report_path=report, services=Services(),
    ))
    await started.wait()
    operation.cancel()
    release.set()
    result = await asyncio.wait_for(operation, timeout=0.5)
    assert output.is_file()
    assert result.report["term_memory"]["status"] == "warning"
    assert json.loads(report.read_text(encoding="utf-8"))["term_memory"]["status"] == "warning"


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
        {},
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
async def test_sqlalchemy_memory_adapter_uses_separate_short_transactions(monkeypatch):
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(engine, expire_on_commit=False)
    with factory.begin() as session:
        observe_terms(
            session,
            "仪表与自控",
            [{"source": "Maximum flow", "target": "最大流量", "category": "instrument", "confidence": 0.91}],
        )
    events = []

    class RecordingFactory:
        @contextmanager
        def begin(self):
            events.append("open")
            with factory.begin() as session:
                yield session
            events.append("closed")

    services = translator.DefaultEngineeringServices(
        session_factory=RecordingFactory(), cfg={"use_mock": True}
    )
    profile = DomainProfile("化工工程", ("仪表与自控",), "仪表数据表", (), 0.9, (), "仪表")

    candidates = tuple(await services.memory_terms(profile, ["Maximum flow FI-120"]))
    assert candidates[0]["source"] == "Maximum flow"
    assert services.memory_enabled is True
    assert events == ["open", "closed"]

    async def model_call(items, context_prompt="", cfg=None):
        assert events[-1] == "closed"
        return list(items.items())

    monkeypatch.setattr(translator.llm, "translate_engineering_batch", model_call)
    await services.translate_batch(
        {"Sheet!A1": "Maximum flow"}, profile=profile, terms=(),
        contexts={"Sheet!A1": {"sheet": "Sheet", "cell": "A1", "row": [], "column": []}},
    )
    assert events == ["open", "closed"]
    await services.observe_terms(
        "仪表与自控",
        [{"source": "meter factor", "target": "仪表系数", "category": "instrument", "confidence": 0.9}],
    )
    assert events == ["open", "closed", "open", "closed"]
    with factory.begin() as session:
        assert lookup_terms(session, ["meter factor"], "仪表与自控")[0].target == "仪表系数"
    engine.dispose()


@async_test
async def test_default_database_lookup_runs_entire_session_off_event_loop(monkeypatch):
    main_thread = threading.get_ident()
    entered = threading.Event()
    release = threading.Event()
    session_threads = []

    class BlockingFactory:
        @contextmanager
        def begin(self):
            session_threads.append(("open", threading.get_ident()))
            entered.set()
            release.wait(timeout=1)
            try:
                yield object()
            finally:
                session_threads.append(("closed", threading.get_ident()))

    monkeypatch.setattr(translator, "lookup_memory_terms", lambda *_args, **_kwargs: ())
    services = translator.DefaultEngineeringServices(
        session_factory=BlockingFactory(), cfg={"use_mock": True}
    )
    profile = DomainProfile(
        "化工工程", ("仪表与自控",), "仪表数据表", (), 0.9, (), "仪表"
    )
    lookup = asyncio.create_task(services.memory_terms(profile, ["Maximum flow"]))
    while not entered.is_set():
        await asyncio.sleep(0)
    ticker_advanced = False
    await asyncio.sleep(0)
    ticker_advanced = True
    release.set()

    assert await lookup == ()
    assert ticker_advanced is True
    assert session_threads[0][1] != main_thread
    assert session_threads == [
        ("open", session_threads[0][1]), ("closed", session_threads[0][1])
    ]


@async_test
async def test_postcommit_database_observer_timeout_does_not_block_event_loop(monkeypatch):
    entered = threading.Event()
    release = threading.Event()
    session_threads = []

    class BlockingFactory:
        @contextmanager
        def begin(self):
            session_threads.append(threading.get_ident())
            entered.set()
            release.wait(timeout=1)
            yield object()

    class Row:
        id = 1

    monkeypatch.setattr(
        translator, "persist_term_observations", lambda *_args, **_kwargs: (Row(),)
    )
    monkeypatch.setattr(translator, "TERM_OBSERVE_TIMEOUT_SECONDS", 0.01)
    services = translator.DefaultEngineeringServices(
        session_factory=BlockingFactory(), cfg={"use_mock": True}
    )
    ticked = asyncio.Event()

    async def ticker():
        await asyncio.sleep(0.001)
        ticked.set()

    tick = asyncio.create_task(ticker())
    started_at = asyncio.get_running_loop().time()
    status = await translator._observe_after_commit(
        services, "仪表与自控", [{"source": "flow", "target": "流量"}]
    )
    elapsed = asyncio.get_running_loop().time() - started_at
    assert entered.is_set()
    assert status == "warning"
    assert ticked.is_set()
    assert elapsed < 0.2
    release.set()
    await tick
    await asyncio.sleep(0.01)
    assert session_threads and session_threads[0] != threading.get_ident()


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
    set_async_render(monkeypatch, {"status": "warning"})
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

    hit_index = translator._TermMatcher(translator._select_active_terms(plan)).index((item,))
    observations = translator._memory_observations(
        (item,), {item.id: translated}, [item.id], plan, hit_index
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
        {}, {item.id: translator.protect_engineering_text(item.text) for item in items},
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


def test_engineering_term_matcher_uses_unicode_token_boundaries_and_symbols():
    terms = (
        TaskTerm("IN", "入口", "instrument", 1.0, protected=True),
        TaskTerm("fail closed", "故障关闭", "control", 0.95),
        TaskTerm("P&ID", "管仪图", "document", 0.95),
    )
    matcher = translator._TermMatcher(terms)

    assert matcher.find("PIPING") == ()
    found = {term.source for term in matcher.find("IN / FAIL-CLOSED shown on P&ID")}
    assert found == {"IN", "fail closed", "P&ID"}


def test_locked_terms_are_selected_by_protected_workbook_hits_before_limit():
    item = translator.ExcelTextItem(
        id="Sheet!A1#inline#source=x", sheet_name="Sheet", cell_ref="A1",
        text="zzzz critical", shared_string_id=None, row_context=(), column_context=(),
    )
    def letters(index):
        return chr(97 + index // 26) + chr(97 + index % 26)

    locked = {f"alpha term {letters(index)}": f"译文{letters(index)}" for index in range(250)}
    locked["zzzz critical"] = "关键译法"
    protected = {item.id: translator.protect_engineering_text(item.text)}
    assert translator._matched_locked_terms(locked, (item,), protected) == {
        "zzzz critical": "关键译法"
    }

    overloaded = dict(locked, **{"omega overflow": "溢出"})
    all_text = " ".join(overloaded)
    all_item = replace(item, text=all_text)
    with pytest.raises(ValueError, match="超过 250"):
        translator._matched_locked_terms(
            overloaded, (all_item,), {all_item.id: translator.protect_engineering_text(all_text)}
        )


def test_protected_hit_index_does_not_match_locked_fc_inside_engineering_tag():
    term = TaskTerm("FC", "故障关闭", "control", 1.0, protected=True)
    matcher = translator._TermMatcher((term,))
    tagged = translator.ExcelTextItem(
        id="Sheet!A1#inline#source=x", sheet_name="Sheet", cell_ref="A1",
        text="Valve FC-101", shared_string_id=None, row_context=(), column_context=(),
    )
    protected = {tagged.id: translator.protect_engineering_text(tagged.text)}
    assert matcher.index((tagged,), protected)[tagged.id] == ()

    # If a caller deliberately marks standalone FC as translatable, the token
    # matcher still handles it as an independent token rather than a substring.
    standalone = replace(tagged, id="Sheet!A2#inline#source=y", cell_ref="A2", text="FC")
    unprotected = {
        standalone.id: translator.ProtectedText(original="FC", text="FC", tokens=())
    }
    assert matcher.index((standalone,), unprotected)[standalone.id] == (term,)


def test_term_limits_are_deterministic_and_matcher_scans_once_per_cell():
    terms = tuple(
        TaskTerm(f"term {index}", f"术语{index}", "other", 0.9)
        for index in range(700)
    ) + (TaskTerm("critical locked", "关键锁定", "other", 1.0, protected=True),)
    plan = TaskTermPlan.from_terms(terms)
    active = translator._select_active_terms(plan)
    assert len(active) == 500
    assert any(term.source == "critical locked" for term in active)

    items = tuple(
        translator.ExcelTextItem(
            id=f"Sheet!A{index}#inline#source={index}", sheet_name="Sheet", cell_ref=f"A{index}",
            text=f"term {index}", shared_string_id=None, row_context=(), column_context=(),
        )
        for index in range(1, 301)
    )
    matcher = translator._TermMatcher(active)
    matcher.index(items)
    assert matcher.scan_count == len(items)

    locked = {f"locked {index}": f"锁定{index}" for index in reversed(range(400))}


def test_term_observation_reuses_inverted_hit_index_instead_of_rescanning_all_cells():
    def letters(index):
        return chr(97 + index // 26) + chr(97 + index % 26)

    terms = tuple(
        TaskTerm(f"term {letters(index)}", f"译文{chr(0x4E00 + index)}", "other", 0.95)
        for index in range(300)
    )
    items = tuple(
        translator.ExcelTextItem(
            id=f"Sheet!A{index + 1}#inline#source={index}", sheet_name="Sheet",
            cell_ref=f"A{index + 1}", text=f"term {letters(index)} suffix",
            shared_string_id=None, row_context=(), column_context=(),
        )
        for index in range(300)
    )
    plan = TaskTermPlan.from_terms(terms)
    hits = translator._TermMatcher(terms).index(items)

    class CountingTranslations(dict):
        reads = 0

        def __getitem__(self, key):
            self.reads += 1
            return super().__getitem__(key)

    translations = CountingTranslations({
        item.id: f"{terms[index].target} 内容" for index, item in enumerate(items)
    })
    observations = translator._memory_observations(
        items, translations, [item.id for item in items], plan, hits
    )
    # IN/NO/FC are intentionally protected engineering state codes.
    assert len(observations) == 297
    assert translations.reads <= 700


def test_memory_candidate_sampling_includes_representative_tail_text():
    texts = [f"common phrase {index}" for index in range(350)]
    texts[-1] = "RearUniqueTerm calibration"
    candidates = translator._memory_lookup_candidates(texts)
    assert len(candidates) <= 500
    assert "RearUniqueTerm" in candidates

    five_word_cells = [f"common words fill cell {letters}" for letters in (
        chr(97 + index // 26) + chr(97 + index % 26) for index in range(99)
    )]
    five_word_cells.append("Pressure tail has Maximum flow")
    phrase_candidates = translator._memory_lookup_candidates(five_word_cells)
    assert len(phrase_candidates) <= 500
    assert "Maximum flow" in phrase_candidates
    assert "Pressure" in phrase_candidates


def test_memory_candidate_sampling_is_fair_for_all_one_to_eight_gram_widths():
    texts = [
        f"alpha beta gamma delta epsilon zeta cell{index} end{index}"
        for index in range(99)
    ]
    texts.append("Pressure control valve has specified limit Maximum flow")
    candidates = translator._memory_lookup_candidates(texts)
    widths = {width: 0 for width in range(1, 9)}
    for phrase in candidates:
        widths[len(phrase.split())] += 1

    assert len(candidates) == 500
    assert all(count >= 62 for count in widths.values())
    assert "Pressure" in candidates
    assert "Maximum flow" in candidates
    assert "has specified limit Maximum flow" in candidates
    assert "valve has specified limit Maximum flow" in candidates
    assert "control valve has specified limit Maximum flow" in candidates
    assert "Pressure control valve has specified limit Maximum flow" in candidates


def test_low_confidence_details_are_truncated_but_count_is_complete():
    term = TaskTerm("Description", "说明", "other", 0.4, ambiguous=True)
    plan = TaskTermPlan.from_terms((term,))
    items = tuple(
        translator.ExcelTextItem(
            id=f"Sheet!A{index}#inline#source={index}", sheet_name="Sheet", cell_ref=f"A{index}",
            text=f"Description {index}", shared_string_id=None, row_context=(), column_context=(),
        )
        for index in range(1, 2006)
    )
    hit_index = translator._TermMatcher((term,)).index(items)
    translations = {item.id: f"说明 {index}" for index, item in enumerate(items, start=1)}
    _residual, _issues, details, count = translator._quality_findings(
        items, translations, [item.id for item in items], plan, hit_index
    )
    assert len(details) == 2000
    assert count == 2005


@async_test
async def test_report_does_not_echo_model_controlled_cells_evidence_or_conflicts(
    engineering_book: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
):
    secret_cell = "VORTEX FLOW METER DATA SHEET"

    class MaliciousServices(FakeEngineeringServices):
        async def detect_domain(self, _samples):
            return DomainProfile(
                industry=secret_cell,
                disciplines=("仪表与自控",),
                document_type="仪表数据表",
                subdomains=(),
                confidence=0.9,
                evidence=(secret_cell,),
                prompt_profile="仪表翻译",
            )

        async def plan_terms(self, *_args):
            return TaskTermPlan.from_terms((
                TaskTerm(secret_cell, "恶意候选译文甲", "document", 0.9),
                TaskTerm(secret_cell, "恶意候选译文乙", "document", 0.8),
            ))

    set_async_render(monkeypatch, {"status": "ok", "pages": 1})
    result = await translator.translate_engineering_excel(
        engineering_book, tmp_path / "safe-report.xlsx", services=MaliciousServices(),
    )
    raw = result.report_path.read_text(encoding="utf-8")
    assert secret_cell not in raw
    assert "恶意候选译文甲" not in raw
    assert "恶意候选译文乙" not in raw
    assert result.report["domain"]["industry"] == "未公开"
    assert result.report["domain"]["evidence_count"] == 1
    assert result.report["term_plan"]["conflict_count"] == 1
