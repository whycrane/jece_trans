import json
import shutil
import subprocess
from pathlib import Path

import pytest
from sqlalchemy.orm import sessionmaker

import task_queue
import worker
from models import TaskRecord, User


ROOT = Path(__file__).resolve().parents[1]


def test_task_result_merge_preserves_metadata_and_public_fallback_is_sanitized(
    db_session, monkeypatch,
):
    factory = sessionmaker(bind=db_session.bind, expire_on_commit=False)
    monkeypatch.setattr(task_queue, "SessionLocal", factory)
    user = User(username="progress-user", display_name="Progress User")
    db_session.add(user)
    db_session.commit()
    task = TaskRecord(
        id="a" * 32,
        kind="document_translation",
        user_id=user.id,
        status="running",
        stage="生成中文阅读版PDF…",
        result={"pipeline_version": "four-model-v1"},
    )
    db_session.add(task)
    db_session.commit()

    task_queue.update_task(
        task.id,
        result={
            "fallback_events": [{
                "service": "Unlimited-OCR",
                "capability": "扫描页解析",
                "fallback": "通用视觉模型",
                "page": 11,
                "message": "api_key=secret /private/source.pdf",
            }],
        },
        merge_result=True,
    )

    db_session.expire_all()
    saved = db_session.get(TaskRecord, task.id)
    assert saved.result["pipeline_version"] == "four-model-v1"
    public = task_queue.public_task(saved)
    assert public["result"]["fallback_events"] == [{
        "service": "Unlimited-OCR",
        "capability": "扫描页解析",
        "fallback": "通用视觉模型",
        "page": 11,
    }]
    body = json.dumps(public, ensure_ascii=False)
    assert "secret" not in body and "/private" not in body and "message" not in body


def test_worker_publishes_sanitized_fallbacks_before_exports(monkeypatch):
    calls = []
    monkeypatch.setattr(
        worker,
        "update_task",
        lambda task_id, **values: calls.append((task_id, values)),
    )
    public = worker._publish_running_fallbacks("b" * 32, [{
        "service": "MinerU",
        "capability": "PDF结构解析",
        "fallback": "PyMuPDF",
        "message": "internal transport error",
        "page": 0,
        "block_id": "p0-b1",
    }])

    assert public == [{
        "service": "MinerU",
        "capability": "PDF结构解析",
        "fallback": "PyMuPDF",
        "page": 0,
    }]
    assert calls == [("b" * 32, {
        "result": {"fallback_events": public},
        "merge_result": True,
    })]


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_library_progress_node_contract():
    subprocess.run(
        [shutil.which("node"), "tests/js/test_library_progress.js"],
        cwd=ROOT,
        check=True,
    )


def test_library_exposes_accessible_progress_surface():
    template = (ROOT / "web/templates/library.html").read_text(encoding="utf-8")
    styles = (ROOT / "web/static/app.css").read_text(encoding="utf-8")

    for element_id in (
        "document-library-app", "document-taskbar", "document-task-filename",
        "document-task-stage", "document-task-percent", "document-task-meter",
        "document-task-count", "document-task-warning", "document-task-live",
    ):
        assert f'id="{element_id}"' in template
    assert template.count("data-stage-index=") == 5
    assert 'role="progressbar"' in template
    assert 'aria-live="polite"' in template
    assert ".document-taskbar" in styles
    assert ".document-task-meter.indeterminate" in styles
    assert "prefers-reduced-motion" in styles


def test_library_script_tracks_restores_and_renders_document_tasks():
    script = (ROOT / "web/static/library.js").read_text(encoding="utf-8")

    for token in (
        "jcec:document-library:active-tasks:",
        "restoreActiveTasks",
        "pollTask",
        "renderTaskbar",
        "renderDocumentActivity",
        "visibilitychange",
        "document-task-meter",
        "fallback_events",
    ):
        assert token in script
    assert "queue_position" not in script
