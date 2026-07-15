from __future__ import annotations

import asyncio
import io
import json
import os
import shutil
import subprocess
import threading
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from openpyxl import Workbook
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

import engineering_excel_api as api
import app as app_module
import database
import legacy_cleanup
import task_queue
import worker
from app import app
from auth import current_user
from core.engineering_excel_translator import EngineeringExcelResult
from database import get_db
from models import AuditEvent, TaskRecord, User, new_id, utcnow


def _xlsx_bytes(text="Flow meter") -> bytes:
    stream = io.BytesIO()
    book = Workbook()
    book.active["A1"] = text
    book.save(stream)
    return stream.getvalue()


@pytest.fixture
def users(db_session):
    alice = User(username="alice", display_name="Alice")
    bob = User(username="bob", display_name="Bob")
    admin = User(username="admin2", display_name="Admin", is_admin=True)
    db_session.add_all((alice, bob, admin))
    db_session.commit()
    return alice, bob, admin


def _client(db_session, user):
    app.dependency_overrides[get_db] = lambda: db_session
    app.dependency_overrides[current_user] = lambda: user
    return TestClient(app)


@pytest.fixture(autouse=True)
def isolated_paths(tmp_path, monkeypatch, db_session):
    data = tmp_path / "data"
    uploads, outputs, trash = data / "uploads", data / "outputs", data / "trash"
    uploads.mkdir(parents=True)
    outputs.mkdir()
    trash.mkdir()
    monkeypatch.setattr(api, "DATA_DIR", data)
    monkeypatch.setattr(api, "UPLOAD_DIR", uploads)
    monkeypatch.setattr(api, "OUTPUT_DIR", outputs)
    monkeypatch.setattr(api, "TRASH_DIR", trash)
    monkeypatch.setattr(worker, "DATA_DIR", data)
    monkeypatch.setattr(worker, "OUTPUT_DIR", outputs)
    monkeypatch.setattr(legacy_cleanup, "UPLOAD_DIR", uploads)
    monkeypatch.setattr(legacy_cleanup, "OUTPUT_DIR", outputs)
    factory = sessionmaker(bind=db_session.bind, expire_on_commit=False)
    monkeypatch.setattr(api, "SessionLocal", factory)
    monkeypatch.setattr(worker, "SessionLocal", factory)
    monkeypatch.setattr(task_queue, "SessionLocal", factory)
    monkeypatch.setattr(database, "SessionLocal", factory)
    monkeypatch.setattr(legacy_cleanup, "SessionLocal", factory)
    monkeypatch.setattr(api, "enqueue", lambda *_args: "rq")
    yield SimpleNamespace(data=data, uploads=uploads, outputs=outputs, trash=trash, factory=factory)
    app.dependency_overrides.clear()


def _upload(client, *, domain=None, content=None, name="plant.xlsx", client_upload_id=None):
    data = {} if domain is None else {"domain_override": domain}
    if client_upload_id is not None:
        data["client_upload_id"] = client_upload_id
    return client.post(
        "/api/engineering-excel",
        data=data,
        files={"file": (name, content if content is not None else _xlsx_bytes())},
    )


def _finish(db, task_id, paths):
    task = db.get(TaskRecord, task_id)
    root = paths.outputs / task.id
    root.mkdir()
    output = root / "translated.xlsx"
    report = root / "quality-report.json"
    output.write_bytes(_xlsx_bytes("流量计"))
    report.write_text('{"translated_cells":1}', encoding="utf-8")
    task.status = "done"
    task.result = {
        **task.result,
        "output_path": output.relative_to(paths.data).as_posix(),
        "report_path": report.relative_to(paths.data).as_posix(),
        "report_summary": {"translated_cells": 1},
    }
    db.commit()
    return task, output, report


def test_engineering_excel_page_requires_login():
    response = TestClient(app).get("/engineering-excel", follow_redirects=False)
    assert response.status_code in {401, 307}


def test_engineering_excel_page_copy_options_and_navigation(db_session, users):
    alice, _, admin = users
    html = _client(db_session, alice).get("/engineering-excel").text
    assert "仅阶段性保存" in html
    assert "自动识别专业场景" in html
    assert "/static/engineering_excel.js" in html
    assert f'<body data-user-key="{alice.id}">' in html
    assert 'accept=".xlsx"' in html
    assert 'id="engineering-drop" role="button" tabindex="0"' in html
    assert "保持自动识别（推荐）" in html
    assert "required" not in html
    assert 'type="file"' in html and "术语表文件" not in html
    assert all(f'value="{value}"' in html for value in api.DOMAIN_OVERRIDE_PROFILES)
    assert html.count(">—</dd>") == 8
    navigation = html[html.index('<nav class="nav">'):html.index("</nav>")]
    assert navigation.index("文档库与翻译") < navigation.index("工程 Excel 翻译") < navigation.index("图纸表格翻译")
    assert 'href="/admin"' not in html
    assert 'href="/admin"' in _client(db_session, admin).get("/engineering-excel").text


def test_engineering_excel_page_uses_configured_retention(db_session, users, monkeypatch):
    alice, *_ = users
    monkeypatch.setattr(
        api, "settings", SimpleNamespace(clean_retention_hours=48)
    )
    html = _client(db_session, alice).get("/engineering-excel").text
    assert "默认在 2 天后自动清理" in html
    assert api._retention_label(36) == "36 小时"


def test_engineering_excel_script_is_isolated_and_xss_safe():
    script = Path("web/static/engineering_excel.js").read_text(encoding="utf-8")
    assert 'const API = "/api/engineering-excel"' in script
    assert '"/api/excel"' not in script
    assert '"jcec:engineering-excel:" + root.dataset.userKey' in script
    assert '":pending-upload"' in script
    assert "crypto.getRandomValues(bytes)" in script
    assert 'body.append("client_upload_id", clientUploadId)' in script
    assert "textContent" in script
    assert "innerHTML" not in script
    assert "Object.prototype.hasOwnProperty.call(reportSummary, key)" in script
    assert '? String(reportSummary[key]) : "—"' in script
    assert "visibilitychange" in script and "beforeunload" in script
    assert "new AbortController()" in script
    assert "currentTask === id && taskGate.matches(id, capturedGeneration)" in script
    assert "if (!isCurrent(id, capturedGeneration)) return" in script
    assert 'response.status === 401 || response.status === 403' in script
    assert 'window.location.assign("/login")' in script
    assert 'fetch(API + "/tasks"' in script
    assert "PendingUploadRecovery.candidate(tasks, marker)" in script
    assert "result.client_upload_id === pending.client_upload_id" in script
    assert "PENDING_MAX_ATTEMPTS" in script
    assert "上传完成前请勿关闭页面" in script
    assert "xhr.abort" not in script and "activeUpload" not in script
    assert "PendingUploadRecovery.clearOnHttpStatus(xhr.status)" in script
    assert 'stop.hidden = !ACTIVE_STATES.has(next)' in script
    assert 'close.hidden = !(currentTask && TERMINAL_STATES.has(next))' in script
    assert "clearSavedTask();\n    if (task.status" not in script

    sidebar = Path("web/static/sidebar.js").read_text(encoding="utf-8")
    assert 'document.body.dataset.userKey' in sidebar
    assert '"jcec:engineering-excel:" + userKey' in sidebar
    assert '"/api/engineering-excel/tasks/"' in sidebar
    assert '"/api/jobs/" + encodeURIComponent(id)' in sidebar
    assert "innerHTML" not in sidebar and "textContent" in sidebar


def test_slow_old_task_response_cannot_clear_new_task():
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is unavailable")
    subprocess.run(
        [node, "tests/js/test_engineering_excel_generation.js"],
        cwd=Path(__file__).parents[1], check=True,
    )


def test_progress_live_region_does_not_wrap_stage_list(db_session, users):
    alice, *_ = users
    html = _client(db_session, alice).get("/engineering-excel").text
    live_start = html.index('class="progress-copy" aria-live="polite"')
    live_end = html.index("</div>", live_start)
    stages = html.index('class="engineering-stages"')
    assert live_start < live_end < stages


def test_report_summary_keeps_real_zero_and_omits_missing_or_invalid_counts():
    summary = worker._report_summary({
        "translated_cells": 0,
        "failed_cells": 0,
        "protected_token_count": True,
        "low_confidence_cell_count": -1,
        "skipped_formula_cells": "3",
        "drawing_parts": 1.0,
        "render_check": {"status": "ok", "pages": 1},
        "term_plan": {"term_count": 0, "conflict_count": False},
    })
    assert summary["translated_cells"] == 0
    assert summary["failed_cells"] == 0
    assert summary["render_check"] == {"status": "ok", "pages": 1}
    assert summary["term_plan"] == {"term_count": 0}
    assert not {
        "protected_token_count", "low_confidence_cell_count",
        "skipped_formula_cells", "drawing_parts",
    } & summary.keys()


def test_upload_is_persistent_owned_and_audited(db_session, users, isolated_paths):
    alice, bob, admin = users
    nonce = "d" * 32
    response = _upload(
        _client(db_session, alice), domain="instrumentation", client_upload_id=nonce
    )
    assert response.status_code == 200, response.text
    task = db_session.get(TaskRecord, response.json()["task_id"])
    assert response.json()["task"]["created_at"].endswith("+00:00")
    assert response.json()["task"]["result"]["client_upload_id"] == nonce
    assert task.kind == "engineering_excel" and task.user_id == alice.id
    assert (isolated_paths.data / task.result["upload_path"]).is_file()
    actions = set(db_session.scalars(select(AuditEvent.action)).all())
    assert {"engineering_excel_upload", "engineering_domain_override"} <= actions

    assert _client(db_session, bob).get(f"/api/engineering-excel/tasks/{task.id}").status_code == 404
    assert _client(db_session, admin).get(f"/api/engineering-excel/tasks/{task.id}").status_code == 200


def test_task_list_is_current_user_only_even_for_admin(db_session, users):
    alice, _, admin = users
    alice_id = _upload(_client(db_session, alice)).json()["task_id"]
    admin_id = _upload(_client(db_session, admin)).json()["task_id"]
    alice_tasks = _client(db_session, alice).get("/api/engineering-excel/tasks").json()["tasks"]
    admin_tasks = _client(db_session, admin).get("/api/engineering-excel/tasks").json()["tasks"]
    assert [task["id"] for task in alice_tasks] == [alice_id]
    assert [task["id"] for task in admin_tasks] == [admin_id]
    assert all(task["status"] == "queued" for task in alice_tasks + admin_tasks)


def test_invalid_override_and_bad_workbook_leave_no_side_effects(db_session, users, isolated_paths):
    alice, *_ = users
    client = _client(db_session, alice)
    assert _upload(client, domain="not-a-discipline").status_code == 400
    assert _upload(client, content=b"not a zip").status_code == 400
    assert db_session.scalar(select(TaskRecord)) is None
    assert list(isolated_paths.uploads.iterdir()) == []


def test_invalid_client_upload_id_has_no_file_or_task_side_effects(db_session, users, isolated_paths):
    alice, *_ = users
    client = _client(db_session, alice)
    assert _upload(client, client_upload_id="A" * 32).status_code == 400
    assert _upload(client, client_upload_id="../not-a-nonce").status_code == 400
    assert db_session.scalar(select(TaskRecord)) is None
    assert list(isolated_paths.uploads.iterdir()) == []


def test_wrong_extension_and_stream_limit_are_rejected(db_session, users, isolated_paths, monkeypatch):
    alice, *_ = users
    client = _client(db_session, alice)
    assert _upload(client, name="plant.xlsm").status_code == 400
    monkeypatch.setattr(api, "settings", SimpleNamespace(max_upload_mb=0, clean_retention_hours=24))
    assert _upload(client).status_code == 413
    assert list(isolated_paths.uploads.iterdir()) == []


def test_enqueue_failure_marks_task_and_removes_upload(db_session, users, isolated_paths, monkeypatch):
    alice, *_ = users
    monkeypatch.setattr(api, "enqueue", lambda *_args: (_ for _ in ()).throw(RuntimeError("redis secret")))
    nonce = "a" * 32
    response = _upload(_client(db_session, alice), client_upload_id=nonce)
    assert response.status_code == 503
    task = db_session.scalar(select(TaskRecord))
    db_session.refresh(task)
    assert task.status == "error" and "redis secret" not in task.error
    assert task.result["client_upload_id"] == nonce
    assert list(isolated_paths.uploads.iterdir()) == []


def test_access_matrix_download_report_cancel_delete(db_session, users, isolated_paths):
    alice, bob, admin = users
    owner = _client(db_session, alice)
    task_id = _upload(owner).json()["task_id"]
    task = db_session.get(TaskRecord, task_id)
    bob_client = _client(db_session, bob)
    for suffix, method in [
        ("", "get"), ("/download", "get"), ("/report", "get"),
        ("/cancel", "post"), ("", "delete"),
    ]:
        assert getattr(bob_client, method)(f"/api/engineering-excel/tasks/{task.id}{suffix}").status_code == 404
    owner = _client(db_session, alice)
    assert owner.get(f"/api/engineering-excel/tasks/{task.id}/download").status_code == 409
    assert owner.delete(f"/api/engineering-excel/tasks/{task.id}").status_code == 409

    first = owner.post(f"/api/engineering-excel/tasks/{task.id}/cancel")
    second = owner.post(f"/api/engineering-excel/tasks/{task.id}/cancel")
    assert first.status_code == second.status_code == 200
    assert len(db_session.scalars(select(AuditEvent).where(
        AuditEvent.action == "engineering_excel_cancel"
    )).all()) == 1

    task.status = "cancelled"
    db_session.commit()
    assert _client(db_session, admin).delete(f"/api/engineering-excel/tasks/{task.id}").status_code == 200


def test_completed_download_report_and_delete_only_own_files(db_session, users, isolated_paths):
    alice, *_ = users
    client = _client(db_session, alice)
    task_id = _upload(client).json()["task_id"]
    task, output, report = _finish(db_session, task_id, isolated_paths)
    unrelated = isolated_paths.outputs / "unrelated" / "keep.txt"
    unrelated.parent.mkdir()
    unrelated.write_text("keep")
    assert client.get(f"/api/engineering-excel/tasks/{task.id}/download").status_code == 200
    assert client.get(f"/api/engineering-excel/tasks/{task.id}/report").status_code == 200
    assert client.delete(f"/api/engineering-excel/tasks/{task.id}").status_code == 200
    assert not output.exists() and not report.exists() and unrelated.exists()


def test_download_rejects_traversal_and_symlink(db_session, users, isolated_paths):
    alice, *_ = users
    client = _client(db_session, alice)
    task_id = _upload(client).json()["task_id"]
    task = db_session.get(TaskRecord, task_id)
    task.status = "done"
    outside = isolated_paths.data / "secret.xlsx"
    outside.write_bytes(_xlsx_bytes())
    task.result = {**task.result, "output_path": "secret.xlsx"}
    db_session.commit()
    assert client.get(f"/api/engineering-excel/tasks/{task.id}/download").status_code == 404

    root = isolated_paths.outputs / task.id
    root.mkdir()
    link = root / "translated.xlsx"
    link.symlink_to(outside)
    task.result = {**task.result, "output_path": link.relative_to(isolated_paths.data).as_posix()}
    db_session.commit()
    assert client.get(f"/api/engineering-excel/tasks/{task.id}/download").status_code == 404


@pytest.mark.parametrize("rq_state", ("finished", "missing"))
def test_reconcile_engineering_repairs_only_controlled_complete_publication(
    db_session, users, isolated_paths, monkeypatch, rq_state,
):
    alice, *_ = users
    task_id = new_id()
    root = isolated_paths.outputs / task_id
    root.mkdir()
    output = root / "translated.xlsx"
    output.write_bytes(_xlsx_bytes("中文"))
    report = root / "quality-report.json"
    report.write_text(json.dumps({
        "total_text_cells": 1, "translated_cells": 1,
        "skipped_cells": 0, "failed_cells": 0,
        "raw_prompt": "must not be copied",
    }), encoding="utf-8")
    task = TaskRecord(
        id=task_id, kind="engineering_excel", user_id=alice.id, status="running",
        result={"original_filename": "plant.xlsx", "upload_path": "uploads/input.xlsx", "api_key": "secret"},
    )
    db_session.add(task); db_session.commit()
    monkeypatch.setattr(task_queue, "DATA_DIR", isolated_paths.data)
    monkeypatch.setattr(task_queue, "OUTPUT_DIR", isolated_paths.outputs)
    monkeypatch.setattr(task_queue, "settings", SimpleNamespace(
        use_inline_tasks=False, redis_url="redis://unused", task_queue="translations",
    ))
    from rq.job import Job
    monkeypatch.setattr(Job, "fetch", staticmethod(lambda *_args, **_kwargs: SimpleNamespace(
        get_status=lambda refresh=True: rq_state,
    )))

    assert task_queue.reconcile_rq_tasks() == 1
    db_session.expire_all()
    repaired = db_session.get(TaskRecord, task_id)
    assert repaired.status == "done" and repaired.done == repaired.total == 1
    assert repaired.result == {
        "original_filename": "plant.xlsx", "upload_path": "uploads/input.xlsx",
        "expires_at": None, "domain_override": None, "client_upload_id": None,
        "config_fingerprint": None,
        "output_path": f"outputs/{task_id}/translated.xlsx",
        "report_path": f"outputs/{task_id}/quality-report.json",
        "report_summary": {
            "total_text_cells": 1, "translated_cells": 1,
            "skipped_cells": 0, "failed_cells": 0,
        },
    }
    public = _client(db_session, alice).get(f"/api/engineering-excel/tasks/{task_id}").json()
    assert "output_path" not in public["result"] and "api_key" not in json.dumps(public)
    assert _client(db_session, users[1]).get(
        f"/api/engineering-excel/tasks/{task_id}/download"
    ).status_code == 404


@pytest.mark.parametrize(
    "case",
    (
        "bad_id", "path_escape", "ancestor_symlink", "output_symlink", "report_symlink",
        "credential_report", "missing_required_field",
    ),
)
def test_reconcile_engineering_rejects_untrusted_or_incomplete_publication(
    db_session, users, isolated_paths, monkeypatch, case,
):
    alice, *_ = users
    task_id = "not-a-uuid" if case == "bad_id" else ("../escape" if case == "path_escape" else new_id())
    root = isolated_paths.outputs / task_id
    actual_root = isolated_paths.outputs / "published"
    if case == "ancestor_symlink":
        actual_root.mkdir()
        root.symlink_to(actual_root, target_is_directory=True)
        root = actual_root
    else:
        root.mkdir()
    output = root / "translated.xlsx"
    output.write_bytes(_xlsx_bytes("中文"))
    report = {
        "total_text_cells": 1, "translated_cells": 1,
        "skipped_cells": 0, "failed_cells": 0,
    }
    if case == "credential_report":
        report["nested"] = {"api_key": "secret"}
    if case == "missing_required_field":
        del report["failed_cells"]
    report_path = root / "quality-report.json"
    report_path.write_text(json.dumps(report), encoding="utf-8")
    if case == "output_symlink":
        staged = root / "staged.xlsx"
        output.rename(staged)
        output.symlink_to(staged.name)
    if case == "report_symlink":
        staged = root / "staged.json"
        report_path.rename(staged)
        report_path.symlink_to(staged.name)
    task = TaskRecord(id=task_id, kind="engineering_excel", user_id=alice.id, status="running")
    db_session.add(task); db_session.commit()
    monkeypatch.setattr(task_queue, "DATA_DIR", isolated_paths.data)
    monkeypatch.setattr(task_queue, "OUTPUT_DIR", isolated_paths.outputs)
    monkeypatch.setattr(task_queue, "settings", SimpleNamespace(
        use_inline_tasks=False, redis_url="redis://unused", task_queue="translations",
    ))
    from rq.job import Job
    monkeypatch.setattr(Job, "fetch", staticmethod(lambda *_args, **_kwargs: SimpleNamespace(
        get_status=lambda refresh=True: "finished",
    )))

    assert task_queue.reconcile_rq_tasks() == 1
    db_session.expire_all()
    saved = db_session.get(TaskRecord, task_id)
    assert saved.status == "error" and saved.result == {}
    assert saved.error == "worker已结束但翻译结果未完成；原始文档和中间产物仍保留，可安全重试。"


@pytest.mark.parametrize(
    "key",
    (
        "api_key", "API-KEY", "apikey", "access_token", "Access-Token",
        "client_secret", "CLIENT-SECRET", "Authorization", "credential",
        "credentials", "password", "secret", "service_secret_value",
    ),
)
def test_reconcile_credential_filter_normalizes_sensitive_field_names(key):
    assert task_queue._contains_credential_key({"outer": [{key: "secret"}]})


@pytest.mark.parametrize("key", ("token_count", "secretary"))
def test_reconcile_credential_filter_allows_non_secret_metric_names(key):
    assert not task_queue._contains_credential_key({"outer": [{key: 1}]})


def test_worker_uses_persistent_services_override_and_safe_result(
    db_session, users, isolated_paths, monkeypatch,
):
    alice, *_ = users
    source = isolated_paths.uploads / "task.xlsx"
    source.write_bytes(_xlsx_bytes())
    nonce = "b" * 32
    task = TaskRecord(
        id="task", kind="engineering_excel", user_id=alice.id, status="queued",
        result={
            "original_filename": "plant.xlsx", "upload_path": "uploads/task.xlsx",
            "expires_at": (utcnow() + timedelta(hours=24)).isoformat(),
            "domain_override": "instrumentation",
            "client_upload_id": nonce,
        },
    )
    db_session.add(task)
    db_session.commit()
    captured = {}

    async def fake_translate(src, out, **kwargs):
        captured.update(kwargs)
        profile = await kwargs["services"].detect_domain([])
        assert profile.disciplines == ("仪表与自控",)
        out = Path(out)
        out.write_bytes(_xlsx_bytes("中文"))
        report = Path(kwargs["report_path"])
        payload = {
            "domain": {"industry": "chemical", "disciplines": ["仪表与自控"], "confidence": 1.0},
            "translated_cells": 2, "failed_cells": 0, "render_check": {"status": "ok", "pages": 1},
        }
        report.write_text(json.dumps(payload), encoding="utf-8")
        return EngineeringExcelResult(out, report, payload)

    monkeypatch.setattr(worker, "translate_engineering_excel", fake_translate)
    asyncio.run(worker.run_engineering_excel_task_async(task.id))
    db_session.expire_all()
    saved = db_session.get(TaskRecord, task.id)
    assert saved.status == "done"
    assert saved.result["client_upload_id"] == nonce
    public = _client(db_session, alice).get(
        f"/api/engineering-excel/tasks/{task.id}"
    ).json()["result"]["report_summary"]
    assert public["translated_cells"] == 2 and public["failed_cells"] == 0
    assert "low_confidence_cell_count" not in public
    assert "protected_token_count" not in public
    assert isinstance(captured["services"]._delegate, worker.DefaultEngineeringServices)
    assert captured["services"]._delegate._session_factory is isolated_paths.factory
    encoded = json.dumps(saved.result)
    assert "api_key" not in encoded and "raw_prompt" not in encoded and "Flow meter" not in encoded
    assert (isolated_paths.data / saved.result["output_path"]).is_file()
    completed_event = db_session.scalar(select(AuditEvent).where(
        AuditEvent.action == "engineering_excel_complete"
    ))
    assert completed_event.actor_id is None and completed_event.target_user_id == alice.id
    asyncio.run(worker.run_engineering_excel_task_async(task.id))
    assert db_session.get(TaskRecord, task.id).status == "done"


def test_worker_failure_keeps_client_upload_id_for_recovery(
    db_session, users, isolated_paths, monkeypatch,
):
    alice, *_ = users
    nonce = "c" * 32
    source = isolated_paths.uploads / "failed.xlsx"
    source.write_bytes(_xlsx_bytes())
    task = TaskRecord(
        id="failed-task", kind="engineering_excel", user_id=alice.id, status="queued",
        result={
            "original_filename": "plant.xlsx", "upload_path": "uploads/failed.xlsx",
            "expires_at": (utcnow() + timedelta(hours=24)).isoformat(),
            "client_upload_id": nonce,
        },
    )
    db_session.add(task)
    db_session.commit()

    async def fail_translate(*_args, **_kwargs):
        raise RuntimeError("model unavailable")

    monkeypatch.setattr(worker, "translate_engineering_excel", fail_translate)
    asyncio.run(worker.run_engineering_excel_task_async(task.id))
    db_session.expire_all()
    saved = db_session.get(TaskRecord, task.id)
    assert saved.status == "error"
    assert saved.result["client_upload_id"] == nonce
    public = _client(db_session, alice).get(
        f"/api/engineering-excel/tasks/{task.id}"
    ).json()
    assert public["result"]["client_upload_id"] == nonce


def test_cleanup_expires_only_old_terminal_engineering_tasks(db_session, users, isolated_paths):
    alice, *_ = users
    old = utcnow() - timedelta(hours=48)
    rows = [
        TaskRecord(id="done-old", kind="engineering_excel", user_id=alice.id, status="done", created_at=old),
        TaskRecord(id="run-old", kind="engineering_excel", user_id=alice.id, status="running", created_at=old),
        TaskRecord(id="doc-old", kind="document_translation", user_id=alice.id, status="done", created_at=old),
    ]
    for task in rows:
        upload = isolated_paths.uploads / f"{task.id}.xlsx"
        upload.write_bytes(b"x")
        root = isolated_paths.outputs / task.id
        root.mkdir()
        (root / "translated.xlsx").write_bytes(b"x")
        task.result = {
            "upload_path": upload.relative_to(isolated_paths.data).as_posix(),
            "output_path": (root / "translated.xlsx").relative_to(isolated_paths.data).as_posix(),
            "expires_at": (old + timedelta(hours=24)).isoformat(),
        }
    db_session.add_all(rows)
    db_session.commit()
    assert api.cleanup_expired_engineering_excel(now=utcnow()) == 1
    db_session.expire_all()
    assert db_session.get(TaskRecord, "done-old").status == "expired"
    assert db_session.get(TaskRecord, "run-old").status == "running"
    assert db_session.get(TaskRecord, "doc-old").status == "done"
    assert (isolated_paths.outputs / "run-old").exists()
    assert (isolated_paths.outputs / "doc-old").exists()
    event = db_session.scalar(select(AuditEvent).where(
        AuditEvent.action == "engineering_excel_expire"
    ))
    assert event.actor_id is None and event.metadata_json["reason"] == "scheduled"
    assert api.cleanup_expired_engineering_excel(now=utcnow()) == 0


def test_delete_and_expiry_never_follow_cross_task_paths(db_session, users, isolated_paths):
    alice, *_ = users
    client = _client(db_session, alice)
    first_id = _upload(client).json()["task_id"]
    second_id = _upload(client).json()["task_id"]
    first, _, _ = _finish(db_session, first_id, isolated_paths)
    second, victim_output, victim_report = _finish(db_session, second_id, isolated_paths)
    victim_upload = isolated_paths.data / second.result["upload_path"]
    first.result = {
        **first.result,
        "upload_path": second.result["upload_path"],
        "output_path": second.result["output_path"],
        "report_path": second.result["report_path"],
    }
    db_session.commit()
    assert client.delete(f"/api/engineering-excel/tasks/{first.id}").status_code == 200
    assert victim_upload.exists() and victim_output.exists() and victim_report.exists()
    mismatch = db_session.scalar(select(AuditEvent).where(
        AuditEvent.action == "engineering_excel_path_mismatch",
        AuditEvent.metadata_json["task_id"].as_string() == first.id,
    ))
    assert mismatch is not None
    assert set(mismatch.metadata_json["fields"]) >= {"upload_path", "output_path", "report_path"}

    expired = TaskRecord(
        id="expired-corrupt", kind="engineering_excel", user_id=alice.id,
        status="done", created_at=utcnow() - timedelta(hours=48),
        result={
            "upload_path": second.result["upload_path"],
            "output_path": second.result["output_path"],
            "expires_at": (utcnow() - timedelta(hours=1)).isoformat(),
        },
    )
    db_session.add(expired)
    db_session.commit()
    assert api.cleanup_expired_engineering_excel(now=utcnow()) == 1
    assert victim_upload.exists() and victim_output.exists()


def test_app_cleanup_preserves_all_nonexpired_and_document_storage(
    db_session, users, isolated_paths,
):
    alice, *_ = users
    old = utcnow() - timedelta(hours=48)
    document_output = isolated_paths.outputs / "document-old" / "translated.pdf"
    document_output.parent.mkdir()
    document_output.write_bytes(b"document")
    running_output = isolated_paths.outputs / "running-eng" / "partial.xlsx"
    running_output.parent.mkdir()
    running_output.write_bytes(b"partial")
    running_upload = isolated_paths.uploads / "running-eng.xlsx"
    running_upload.write_bytes(b"upload")
    content = isolated_paths.data / "content" / "asset.pdf"
    content.parent.mkdir()
    content.write_bytes(b"long term")
    expired_upload = isolated_paths.uploads / "expired-eng.xlsx"
    expired_upload.write_bytes(b"expired")
    expired_output = isolated_paths.outputs / "expired-eng" / "translated.xlsx"
    expired_output.parent.mkdir()
    expired_output.write_bytes(b"expired")
    db_session.add_all([
        TaskRecord(
            id="document-old", kind="document_translation", user_id=alice.id,
            status="done", created_at=old,
            result={"output_path": document_output.relative_to(isolated_paths.data).as_posix()},
        ),
        TaskRecord(
            id="running-eng", kind="engineering_excel", user_id=alice.id,
            status="running", created_at=old,
            result={"upload_path": "uploads/running-eng.xlsx"},
        ),
        TaskRecord(
            id="expired-eng", kind="engineering_excel", user_id=alice.id,
            status="done", created_at=old,
            result={
                "upload_path": "uploads/expired-eng.xlsx",
                "output_path": "outputs/expired-eng/translated.xlsx",
                "expires_at": (old + timedelta(hours=24)).isoformat(),
            },
        ),
    ])
    db_session.commit()
    app_module._clean_old()
    db_session.expire_all()
    assert document_output.exists() and content.exists()
    assert running_upload.exists() and running_output.exists()
    assert not expired_upload.exists() and not expired_output.exists()
    assert db_session.get(TaskRecord, "expired-eng").status == "expired"


def test_admin_cleanup_is_attributed_to_admin(db_session, users, isolated_paths):
    *_, admin = users
    old = utcnow() - timedelta(hours=48)
    upload = isolated_paths.uploads / "manual-expired.xlsx"
    upload.write_bytes(b"expired")
    task = TaskRecord(
        id="manual-expired", kind="engineering_excel", user_id=admin.id,
        status="done", created_at=old,
        result={
            "upload_path": "uploads/manual-expired.xlsx",
            "expires_at": (old + timedelta(hours=24)).isoformat(),
        },
    )
    db_session.add(task)
    db_session.commit()
    response = _client(db_session, admin).post("/api/admin/engineering-excel/cleanup")
    assert response.status_code == 200 and response.json()["expired"] == 1
    db_session.expire_all()
    events = db_session.scalars(select(AuditEvent).where(AuditEvent.actor_id == admin.id)).all()
    by_action = {event.action: event for event in events}
    assert by_action["engineering_excel_expire"].metadata_json["reason"] == "manual"
    assert by_action["engineering_excel_cleanup"].metadata_json == {
        "expired_count": 1, "reason": "manual",
    }


def test_admin_cancel_of_other_users_task_keeps_real_actor(db_session, users):
    alice, _, admin = users
    task_id = _upload(_client(db_session, alice)).json()["task_id"]
    response = _client(db_session, admin).post(
        f"/api/engineering-excel/tasks/{task_id}/cancel"
    )
    assert response.status_code == 200
    event = db_session.scalar(select(AuditEvent).where(
        AuditEvent.action == "engineering_excel_cancel"
    ))
    assert event.actor_id == admin.id and event.actor_id != alice.id


class _FakeUpload:
    def __init__(self, chunks):
        self.chunks = iter(chunks)
        self.closed = False

    async def read(self, _size):
        value = next(self.chunks, b"")
        if isinstance(value, BaseException):
            raise value
        return value

    async def close(self):
        self.closed = True


def test_cancelled_upload_read_and_fsync_leave_no_temporary_file(isolated_paths, monkeypatch):
    destination = isolated_paths.uploads / f"{'a' * 32}.xlsx"
    upload = _FakeUpload([asyncio.CancelledError()])
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(api._stream_upload(upload, destination))
    assert upload.closed and list(isolated_paths.uploads.iterdir()) == []

    upload = _FakeUpload([_xlsx_bytes(), b""])
    monkeypatch.setattr(api.os, "fsync", lambda _fd: (_ for _ in ()).throw(
        asyncio.CancelledError()
    ))
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(api._stream_upload(upload, destination))
    assert list(isolated_paths.uploads.iterdir()) == []


def test_cancelled_scan_unlinks_temporary_while_worker_thread_finishes(
    isolated_paths, monkeypatch,
):
    destination = isolated_paths.uploads / f"{'b' * 32}.xlsx"
    started, release = threading.Event(), threading.Event()

    def blocked_scan(_path):
        started.set()
        release.wait(timeout=5)

    monkeypatch.setattr(api, "scan_workbook", blocked_scan)

    async def run():
        task = asyncio.create_task(api._stream_upload(_FakeUpload([_xlsx_bytes(), b""]), destination))
        await asyncio.to_thread(started.wait, 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert list(isolated_paths.uploads.iterdir()) == []
        release.set()

    asyncio.run(run())


def test_delete_commit_failure_restores_files_and_database(
    db_session, users, isolated_paths, monkeypatch,
):
    alice, *_ = users
    task_id = _upload(_client(db_session, alice)).json()["task_id"]
    task, output, report = _finish(db_session, task_id, isolated_paths)
    upload = isolated_paths.data / task.result["upload_path"]

    def fail_commit():
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(db_session, "commit", fail_commit)
    with pytest.raises(RuntimeError):
        api._commit_task_removal(
            db_session, task, status="deleted", stage="已删除",
            action="engineering_excel_delete", actor_id=alice.id, reason="test",
        )
    assert upload.exists() and output.exists() and report.exists()
    db_session.expire_all()
    assert db_session.get(TaskRecord, task_id).status == "done"


def test_staging_partial_rename_failure_compensates_all_moves(
    db_session, users, isolated_paths, monkeypatch,
):
    alice, *_ = users
    task_id = _upload(_client(db_session, alice)).json()["task_id"]
    task, output, _ = _finish(db_session, task_id, isolated_paths)
    upload = isolated_paths.data / task.result["upload_path"]
    real_replace = os.replace
    calls = 0

    def fail_second(source, destination):
        nonlocal calls
        calls += 1
        if calls == 3:
            raise OSError("simulated rename failure")
        return real_replace(source, destination)

    monkeypatch.setattr(api.os, "replace", fail_second)
    with pytest.raises(OSError):
        api._stage_task_files(task, "c" * 32)
    assert upload.exists() and output.exists()
    assert not (isolated_paths.trash / ("c" * 32)).exists()


def test_committed_tombstone_is_not_downloadable_and_periodic_cleanup_removes_it(
    db_session, users, isolated_paths, monkeypatch,
):
    alice, *_ = users
    client = _client(db_session, alice)
    task_id = _upload(client).json()["task_id"]
    task, _, _ = _finish(db_session, task_id, isolated_paths)
    monkeypatch.setattr(api._Tombstone, "purge", lambda _self: None)
    assert client.delete(f"/api/engineering-excel/tasks/{task.id}").status_code == 200
    tombstones = list(isolated_paths.trash.iterdir())
    assert len(tombstones) == 1
    assert client.get(f"/api/engineering-excel/tasks/{task.id}/download").status_code == 404
    old = (utcnow() - timedelta(hours=48)).timestamp()
    os.utime(tombstones[0], (old, old))
    assert api.cleanup_engineering_trash(now=utcnow(), retention_hours=24) == 1
    assert list(isolated_paths.trash.iterdir()) == []


def test_expiry_commit_failure_is_isolated_and_restores_files(
    db_session, users, isolated_paths, monkeypatch,
):
    alice, *_ = users
    task_id = _upload(_client(db_session, alice)).json()["task_id"]
    task, output, report = _finish(db_session, task_id, isolated_paths)
    upload = isolated_paths.data / task.result["upload_path"]
    task.created_at = utcnow() - timedelta(hours=48)
    task.result = {
        **task.result,
        "expires_at": (utcnow() - timedelta(hours=1)).isoformat(),
    }
    db_session.commit()
    real_factory = isolated_paths.factory

    class FailRemovalCommit:
        calls = 0

        def __call__(self):
            session = real_factory()
            self.calls += 1
            if self.calls == 2:
                session.commit = lambda: (_ for _ in ()).throw(RuntimeError("commit failed"))
            return session

    monkeypatch.setattr(api, "SessionLocal", FailRemovalCommit())
    assert api.cleanup_expired_engineering_excel(now=utcnow()) == 0
    db_session.expire_all()
    assert db_session.get(TaskRecord, task_id).status == "done"
    assert upload.exists() and output.exists() and report.exists()


def test_stale_pending_tombstone_recovers_when_database_was_not_committed(
    db_session, users, isolated_paths,
):
    alice, *_ = users
    task_id = _upload(_client(db_session, alice)).json()["task_id"]
    task, output, _ = _finish(db_session, task_id, isolated_paths)
    upload = isolated_paths.data / task.result["upload_path"]
    tombstone, _ = api._stage_task_files(task, "d" * 32)
    assert not upload.exists() and not output.exists()
    old = (utcnow() - timedelta(seconds=90)).timestamp()
    os.utime(tombstone.root, (old, old))
    assert api.cleanup_engineering_trash(
        now=utcnow(), retention_hours=24, pending_stale_seconds=60,
        session_factory=isolated_paths.factory,
    ) == 0
    assert upload.exists() and output.exists() and not tombstone.root.exists()
    db_session.expire_all()
    assert db_session.get(TaskRecord, task_id).status == "done"


def test_uncertain_commit_verified_as_committed_does_not_restore(
    db_session, users, isolated_paths, monkeypatch,
):
    alice, *_ = users
    task_id = _upload(_client(db_session, alice)).json()["task_id"]
    task, output, _ = _finish(db_session, task_id, isolated_paths)
    upload = isolated_paths.data / task.result["upload_path"]
    real_commit = db_session.commit

    def committed_then_error():
        real_commit()
        raise RuntimeError("connection lost after COMMIT")

    monkeypatch.setattr(db_session, "commit", committed_then_error)
    api._commit_task_removal(
        db_session, task, status="deleted", stage="已删除",
        action="engineering_excel_delete", actor_id=alice.id, reason="test",
    )
    assert not upload.exists() and not output.exists()
    assert list(isolated_paths.trash.iterdir()) == []
    with isolated_paths.factory() as verification:
        assert verification.get(TaskRecord, task_id).status == "deleted"


def test_uncertain_commit_verification_failure_leaves_pending_tombstone(
    db_session, users, isolated_paths, monkeypatch,
):
    alice, *_ = users
    task_id = _upload(_client(db_session, alice)).json()["task_id"]
    task, output, _ = _finish(db_session, task_id, isolated_paths)
    upload = isolated_paths.data / task.result["upload_path"]
    monkeypatch.setattr(db_session, "commit", lambda: (_ for _ in ()).throw(
        RuntimeError("commit outcome unknown")
    ))

    def unavailable_verification():
        raise RuntimeError("database unavailable")

    with pytest.raises(RuntimeError):
        api._commit_task_removal(
            db_session, task, status="deleted", stage="已删除",
            action="engineering_excel_delete", actor_id=alice.id, reason="test",
            verification_factory=unavailable_verification,
        )
    assert not upload.exists() and not output.exists()
    tombstones = list(isolated_paths.trash.iterdir())
    assert len(tombstones) == 1
    manifest = json.loads((tombstones[0] / "manifest.json").read_text())
    assert manifest["state"] == "pending"
    with isolated_paths.factory() as verification:
        assert verification.get(TaskRecord, task_id).status == "done"


def test_recent_pending_reconciliation_purges_hidden_and_skips_active_operation(
    db_session, users, isolated_paths,
):
    alice, *_ = users
    task_id = _upload(_client(db_session, alice)).json()["task_id"]
    task, _, _ = _finish(db_session, task_id, isolated_paths)
    tombstone, _ = api._stage_task_files(task, "e" * 32)
    task.status = "deleted"
    task.result = api._cleared_result(task)
    db_session.commit()
    recent = (utcnow() - timedelta(seconds=90)).timestamp()
    os.utime(tombstone.root, (recent, recent))
    with api._ACTIVE_TOMBSTONES_LOCK:
        api._ACTIVE_TOMBSTONES.add(tombstone.root.name)
    try:
        assert api.cleanup_engineering_trash(
            now=utcnow(), pending_stale_seconds=60,
            session_factory=isolated_paths.factory,
        ) == 0
        assert tombstone.root.exists()
    finally:
        with api._ACTIVE_TOMBSTONES_LOCK:
            api._ACTIVE_TOMBSTONES.discard(tombstone.root.name)
    assert api.cleanup_engineering_trash(
        now=utcnow(), pending_stale_seconds=60,
        session_factory=isolated_paths.factory,
    ) == 1
    assert not tombstone.root.exists()
