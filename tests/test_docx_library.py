from __future__ import annotations

import asyncio
import io
import json
import zipfile
from pathlib import Path
from types import SimpleNamespace

import fitz
import pytest
from docx import Document
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

import config
import document_api
import document_store
import task_queue
import worker
from app import app
from auth import current_user
from core.layout_docx_translator import LayoutDocxResult
from database import get_db
from models import (
    Asset, AuditEvent, DocumentGrant, StorageReference, TaskRecord,
    TranslationVersion, User, UserDocument,
)


def _docx_bytes(text: str = "DCS Distributed Control System") -> bytes:
    stream = io.BytesIO()
    document = Document()
    document.add_paragraph(text)
    document.save(stream)
    return stream.getvalue()


def _pdf_bytes() -> bytes:
    stream = io.BytesIO()
    document = fitz.open()
    document.new_page().insert_text((72, 72), "Flow meter")
    stream.write(document.tobytes())
    document.close()
    return stream.getvalue()


@pytest.fixture
def library_env(tmp_path, monkeypatch, db_session):
    data = tmp_path / "data"
    content = data / "content"
    parsed = data / "parsed"
    outputs = data / "outputs"
    for path in (content, parsed, outputs):
        path.mkdir(parents=True)
    factory = sessionmaker(bind=db_session.bind, expire_on_commit=False)
    monkeypatch.setattr(config, "DATA_DIR", data)
    monkeypatch.setattr(document_store, "CONTENT_DIR", content)
    monkeypatch.setattr(document_store, "PARSE_DIR", parsed)
    monkeypatch.setattr(document_store, "OUTPUT_DIR", outputs)
    monkeypatch.setattr(document_api, "PARSE_DIR", parsed)
    monkeypatch.setattr(document_api, "OUTPUT_DIR", outputs)
    monkeypatch.setattr(worker, "CONTENT_DIR", content)
    monkeypatch.setattr(worker, "DATA_DIR", data)
    monkeypatch.setattr(worker, "PARSE_DIR", parsed)
    monkeypatch.setattr(worker, "OUTPUT_DIR", outputs)
    monkeypatch.setattr(worker, "SessionLocal", factory)
    monkeypatch.setattr(task_queue, "SessionLocal", factory)
    monkeypatch.setattr(document_api, "SessionLocal", factory)
    monkeypatch.setattr(document_api, "enqueue", lambda *_args: "rq")
    cfg = {
        "base_url": "http://internal/v1", "model": "translate-a", "temperature": 0.2,
        "json_mode": True, "use_mock": True,
        "model_profiles": {
            "translation_model": {"enabled": True, "base_url": "http://internal/v1", "model": "translate-a", "api_key": "secret"},
            "engineering_context_model": {"enabled": True, "base_url": "http://internal/v1", "model": "context-a", "api_key": "secret"},
        },
    }
    monkeypatch.setattr(document_api.config_store, "get", lambda: cfg)
    monkeypatch.setattr(worker.config_store, "get", lambda: cfg)
    users = (User(username="alice", display_name="Alice"), User(username="bob", display_name="Bob"))
    db_session.add_all(users)
    db_session.commit()
    yield SimpleNamespace(data=data, content=content, parsed=parsed, outputs=outputs,
                          factory=factory, cfg=cfg, alice=users[0], bob=users[1])
    app.dependency_overrides.clear()


def _client(db, user) -> TestClient:
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[current_user] = lambda: user
    return TestClient(app)


def _upload(client: TestClient, *, name: str = "instrument.docx", payload: bytes | None = None):
    return client.post("/api/documents", files={"file": (name, payload or _docx_bytes())})


async def _fake_translate(source, output, *, report_path, progress, cancelled, **_kwargs):
    progress("解析文档", 1, 2)
    if cancelled():
        raise asyncio.CancelledError
    output = Path(output); report_path = Path(report_path)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_bytes(Path(source).read_bytes())
    report = {
        "total_visible_paragraphs": 1, "translatable_segments": 1,
        "translated_paragraphs": 1, "failed_paragraphs": 0,
        "translated_segments": 1, "failed_segments": 0, "skipped_paragraphs": 0,
        "textbox_count": 0, "image_relationship_count": 0,
        "section_break_count": 1, "page_break_count": 0,
        "render_check": {"status": "warning", "reason": "test"},
        "domain": {"industry": "chemical", "disciplines": ["仪表"], "document_type": "datasheet", "confidence": 0.9, "evidence_count": 1},
    }
    report_path.write_text(json.dumps(report), encoding="utf-8")
    progress("生成文件", 2, 2)
    return LayoutDocxResult(output, report_path, report)


def test_docx_upload_worker_owner_download_and_no_ir(db_session, library_env, monkeypatch):
    client = _client(db_session, library_env.alice)
    uploaded = _upload(client, name="仪表 数据表.exe")
    assert uploaded.status_code == 200
    document_id = uploaded.json()["document_id"]
    document = db_session.get(UserDocument, document_id)
    asset = db_session.get(Asset, document.asset_id)
    assert asset.suffix == ".docx" and document.filename.endswith(".docx")

    created = client.post(f"/api/documents/{document_id}/translations")
    assert created.status_code == 200
    payload = created.json()
    monkeypatch.setattr(worker, "translate_layout_docx", _fake_translate)
    asyncio.run(worker.run_document_task_async(payload["task_id"]))
    db_session.expire_all()
    version = db_session.get(TranslationVersion, payload["version"]["id"])
    task = db_session.get(TaskRecord, payload["task_id"])
    assert version.status == "done" and version.output_path.endswith("translated.docx")
    assert not version.ir_path and not version.translated_ir_path and not version.pdf_path
    assert "output_path" in task.result
    assert db_session.scalar(select(StorageReference).where(
        StorageReference.owner_type == "version", StorageReference.owner_id == version.id,
        StorageReference.role == "output_path",
    ))
    public = client.get(f"/api/tasks/{task.id}").json()["result"]
    assert "output_path" not in public and "report_path" not in public
    response = client.get(f"/api/documents/{document_id}/translations/{version.id}/download")
    assert response.status_code == 200 and response.content.startswith(b"PK")
    header = response.headers["content-disposition"]
    assert "filename*=UTF-8''" in header and "%E4%B8%AD%E6%96%87.docx" in header
    assert db_session.scalar(select(AuditEvent).where(AuditEvent.action == "translation_download")).actor_id == library_env.alice.id


def test_docx_share_download_revoke_and_guessed_ids_are_404(db_session, library_env):
    owner = _client(db_session, library_env.alice)
    document_id = _upload(owner).json()["document_id"]
    document = db_session.get(UserDocument, document_id)
    root = library_env.outputs / "documents" / document.asset_id / "version"
    root.mkdir(parents=True)
    output = root / "translated.docx"; output.write_bytes(_docx_bytes("Chinese"))
    version = TranslationVersion(id="version", asset_id=document.asset_id, created_by_id=library_env.alice.id,
                                 signature="a" * 64, status="done", output_path=str(output))
    db_session.add(version); db_session.commit()
    owner.post(f"/api/documents/{document_id}/shares", data={"username": "bob"})
    bob = _client(db_session, library_env.bob)
    url = f"/api/documents/{document_id}/translations/{version.id}/download"
    assert bob.get(url).status_code == 200
    _client(db_session, library_env.alice).delete(f"/api/documents/{document_id}/shares/{library_env.bob.id}")
    assert _client(db_session, library_env.bob).get(url).status_code == 404
    assert _client(db_session, library_env.bob).get(f"/api/documents/{'f' * 32}").status_code == 404


def test_download_rejects_wrong_asset_queued_traversal_and_symlink(db_session, library_env, tmp_path):
    client = _client(db_session, library_env.alice)
    first = db_session.get(UserDocument, _upload(client, name="first.docx").json()["document_id"])
    second = db_session.get(UserDocument, _upload(client, name="second.docx", payload=_docx_bytes("Other English")).json()["document_id"])
    root = library_env.outputs / "documents" / first.asset_id / "queued"
    root.mkdir(parents=True); output = root / "translated.docx"; output.write_bytes(_docx_bytes())
    queued = TranslationVersion(id="queued", asset_id=first.asset_id, created_by_id=library_env.alice.id,
                                signature="b" * 64, status="queued", output_path=str(output))
    wrong = TranslationVersion(id="wrong", asset_id=second.asset_id, created_by_id=library_env.alice.id,
                               signature="c" * 64, status="done")
    db_session.add_all((queued, wrong)); db_session.commit()
    base = f"/api/documents/{first.id}/translations"
    assert client.get(f"{base}/{queued.id}/download").status_code == 409
    assert client.get(f"{base}/{wrong.id}/download").status_code == 404
    queued.status = "done"; queued.output_path = str(tmp_path / "outside.docx"); Path(queued.output_path).write_bytes(_docx_bytes())
    db_session.commit()
    assert client.get(f"{base}/{queued.id}/download").status_code == 404
    link = root / "link.docx"
    link.symlink_to(Path(queued.output_path))
    queued.output_path = str(link); db_session.commit()
    assert client.get(f"{base}/{queued.id}/download").status_code == 404


def test_signature_reuse_and_model_change_creates_new_version(db_session, library_env):
    client = _client(db_session, library_env.alice)
    document_id = _upload(client).json()["document_id"]
    first = client.post(f"/api/documents/{document_id}/translations").json()
    reused = client.post(f"/api/documents/{document_id}/translations").json()
    assert reused["reused"] and reused["version"]["id"] == first["version"]["id"]
    library_env.cfg["model_profiles"]["translation_model"]["model"] = "translate-b"
    changed = client.post(f"/api/documents/{document_id}/translations").json()
    assert not changed["reused"] and changed["version"]["id"] != first["version"]["id"]
    actions = db_session.scalars(select(AuditEvent.action)).all()
    assert "translation_create" in actions and "translation_reuse" in actions


def test_version_api_never_exposes_paths_raw_errors_or_model_payloads(db_session, library_env):
    client = _client(db_session, library_env.alice)
    document_id = _upload(client).json()["document_id"]
    document = db_session.get(UserDocument, document_id)
    version = TranslationVersion(
        asset_id=document.asset_id, created_by_id=library_env.alice.id,
        signature="e" * 64, status="error", error="/private/api key=secret",
        output_path="/private/output.docx",
        stats={"total": 2, "export_error": "/private/render", "raw_response": "secret payload"},
    )
    db_session.add(version); db_session.commit()
    body = client.get(f"/api/documents/{document_id}").text
    assert '"total":2' in body
    assert "private" not in body and "secret" not in body and "raw_response" not in body


def test_bad_or_macro_docx_upload_has_no_database_or_content_side_effect(db_session, library_env):
    client = _client(db_session, library_env.alice)
    content_types = '<Types><Override PartName="/word/document.xml" ContentType="application/vnd.ms-word.document.macroEnabled.main+xml"/></Types>'
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as archive:
        archive.writestr("[Content_Types].xml", content_types)
        archive.writestr("word/document.xml", "<document/>")
    response = _upload(client, name="safe.docx", payload=stream.getvalue())
    assert response.status_code == 400
    assert db_session.scalar(select(Asset)) is None
    assert not [path for path in library_env.content.rglob("*") if path.is_file()]


def test_pdf_upload_and_unsupported_docx_reader_are_explicit(db_session, library_env):
    client = _client(db_session, library_env.alice)
    pdf = client.post("/api/documents", files={"file": ("renamed.bin", _pdf_bytes())})
    assert pdf.status_code == 200
    pdf_doc = db_session.get(UserDocument, pdf.json()["document_id"])
    assert db_session.get(Asset, pdf_doc.asset_id).suffix == ".pdf"
    docx_id = _upload(client).json()["document_id"]
    document = db_session.get(UserDocument, docx_id)
    version = TranslationVersion(asset_id=document.asset_id, created_by_id=library_env.alice.id,
                                 signature="d" * 64, status="done")
    db_session.add(version); db_session.commit()
    assert client.get(f"/api/documents/{docx_id}/read/{version.id}").status_code == 409
    assert client.post(f"/api/documents/{docx_id}/exports", json={"version_id": version.id}).status_code == 409


def test_pdf_download_isolated_per_version_and_old_route_uses_same_guard(db_session, library_env):
    client = _client(db_session, library_env.alice)
    response = client.post("/api/documents", files={"file": ("source.pdf", _pdf_bytes())})
    document = db_session.get(UserDocument, response.json()["document_id"])
    first = TranslationVersion(id="pdf-v1", asset_id=document.asset_id, created_by_id=library_env.alice.id,
                               signature="1" * 64, status="done")
    second = TranslationVersion(id="pdf-v2", asset_id=document.asset_id, created_by_id=library_env.alice.id,
                                signature="2" * 64, status="done")
    second_root = library_env.parsed / document.asset_id / "versions" / second.id
    second_root.mkdir(parents=True); second_file = second_root / "translated.pdf"; second_file.write_bytes(_pdf_bytes())
    first.pdf_path = str(second_file); second.pdf_path = str(second_file)
    db_session.add_all((first, second)); db_session.commit()
    unified = f"/api/documents/{document.id}/translations/{first.id}/download"
    legacy = f"/api/documents/{document.id}/exports/{first.id}/pdf"
    assert client.get(unified).status_code == client.get(legacy).status_code == 404

    first_root = library_env.parsed / document.asset_id / "versions" / first.id
    first_root.mkdir(parents=True); first_file = first_root / "translated.pdf"; first_file.write_bytes(_pdf_bytes())
    first.pdf_path = str(first_file); db_session.commit()
    assert client.get(unified).status_code == client.get(legacy).status_code == 200
    first.status = "queued"; db_session.commit()
    assert client.get(unified).status_code == client.get(legacy).status_code == 409
    first.status = "done"
    from models import utcnow
    first.deleted_at = utcnow(); db_session.commit()
    assert client.get(unified).status_code == client.get(legacy).status_code == 404
    first.deleted_at = None
    first_file.unlink(); outside = library_env.parsed / "outside.pdf"; outside.write_bytes(_pdf_bytes())
    first_file.symlink_to(outside); first.pdf_path = str(first_file); db_session.commit()
    assert client.get(unified).status_code == client.get(legacy).status_code == 404


@pytest.mark.parametrize("failure_point", ["register", "commit"])
def test_failed_upload_registration_compensates_new_blob(db_session, library_env, monkeypatch, failure_point):
    if failure_point == "register":
        original_register = document_api.register_document
        def flushed_then_failed(*args, **kwargs):
            original_register(*args, **kwargs)
            raise RuntimeError("flush failed")
        monkeypatch.setattr(document_api, "register_document", flushed_then_failed)
    else:
        monkeypatch.setattr(db_session, "commit", lambda: (_ for _ in ()).throw(RuntimeError("precommit failed")))
    response = _client(db_session, library_env.alice).post(
        "/api/documents", files={"file": ("new.docx", _docx_bytes("Unique precommit text"))}
    )
    assert response.status_code == 500
    assert not list(library_env.content.glob("*/*.docx"))
    with library_env.factory() as verification:
        assert verification.scalar(select(Asset)) is None


def test_uncertain_commit_and_existing_blob_are_never_deleted(db_session, library_env, monkeypatch):
    client = _client(db_session, library_env.alice)
    original_commit = db_session.commit
    def committed_then_raised():
        original_commit()
        raise RuntimeError("socket closed after commit")
    monkeypatch.setattr(db_session, "commit", committed_then_raised)
    payload = _docx_bytes("Committed document")
    response = client.post("/api/documents", files={"file": ("committed.docx", payload)})
    assert response.status_code == 500
    blobs = list(library_env.content.glob("*/*.docx"))
    assert len(blobs) == 1 and blobs[0].read_bytes() == payload
    with library_env.factory() as verification:
        assert verification.scalar(select(Asset)) is not None

    monkeypatch.setattr(db_session, "commit", original_commit)
    monkeypatch.setattr(document_api, "register_document", lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("concurrent failure")))
    again = client.post("/api/documents", files={"file": ("same.docx", payload)})
    assert again.status_code == 500 and blobs[0].is_file()


def test_queued_docx_rejects_changed_config_without_output(db_session, library_env, monkeypatch):
    client = _client(db_session, library_env.alice)
    document_id = _upload(client).json()["document_id"]
    created = client.post(f"/api/documents/{document_id}/translations").json()
    called = False
    async def must_not_run(*_args, **_kwargs):
        nonlocal called
        called = True
        raise AssertionError
    monkeypatch.setattr(worker, "translate_layout_docx", must_not_run)
    library_env.cfg["model_profiles"]["translation_model"]["model"] = "changed-after-queue"
    asyncio.run(worker.run_document_task_async(created["task_id"]))
    db_session.expire_all()
    task = db_session.get(TaskRecord, created["task_id"])
    version = db_session.get(TranslationVersion, created["version"]["id"])
    assert not called and task.status == version.status == "error"
    assert task.error == version.error == "配置已变化，请新建翻译版本"
    assert not (library_env.outputs / "documents" / version.asset_id / version.id).exists()


def test_running_docx_uses_one_frozen_config_snapshot(db_session, library_env, monkeypatch):
    client = _client(db_session, library_env.alice)
    document_id = _upload(client).json()["document_id"]
    created = client.post(f"/api/documents/{document_id}/translations").json()
    observed = []
    async def inspect_config(*args, services, **kwargs):
        observed.append(services.cfg["model_profiles"]["translation_model"]["model"])
        library_env.cfg["model_profiles"]["translation_model"]["model"] = "mutated-during-run"
        await asyncio.sleep(0)
        observed.append(services.cfg["model_profiles"]["translation_model"]["model"])
        return await _fake_translate(*args, services=services, **kwargs)
    monkeypatch.setattr(worker, "translate_layout_docx", inspect_config)
    asyncio.run(worker.run_document_task_async(created["task_id"]))
    assert observed == ["translate-a", "translate-a"]


def test_enqueue_failure_is_redacted_everywhere(db_session, library_env, monkeypatch, caplog):
    client = _client(db_session, library_env.alice)
    document_id = _upload(client).json()["document_id"]
    monkeypatch.setattr(document_api, "enqueue", lambda *_args: (_ for _ in ()).throw(
        RuntimeError("postgres://secret api_key=top-secret")
    ))
    with caplog.at_level("WARNING"):
        response = client.post(f"/api/documents/{document_id}/translations")
    assert response.status_code == 503
    assert "secret" not in response.text and "postgres" not in response.text
    version = db_session.scalar(select(TranslationVersion).order_by(TranslationVersion.created_at.desc()))
    task = db_session.scalar(select(TaskRecord).where(TaskRecord.version_id == version.id))
    assert task.error == version.error == "任务队列暂时不可用，请稍后重试"
    assert "secret" not in caplog.text and "postgres" not in caplog.text
    assert all("secret" not in json.dumps(event.metadata_json) for event in db_session.scalars(select(AuditEvent)).all())


def test_worker_duplicate_delivery_cancel_and_error_are_safe(db_session, library_env, monkeypatch):
    client = _client(db_session, library_env.alice)
    document_id = _upload(client).json()["document_id"]
    created = client.post(f"/api/documents/{document_id}/translations").json()
    calls = 0

    async def counted(*args, **kwargs):
        nonlocal calls
        calls += 1
        return await _fake_translate(*args, **kwargs)

    monkeypatch.setattr(worker, "translate_layout_docx", counted)
    asyncio.run(worker.run_document_task_async(created["task_id"]))
    db_session.expire_all()
    first_result = dict(db_session.get(TaskRecord, created["task_id"]).result)
    asyncio.run(worker.run_document_task_async(created["task_id"]))
    db_session.expire_all()
    assert calls == 1 and db_session.get(TaskRecord, created["task_id"]).result == first_result

    second = client.post(f"/api/documents/{document_id}/translations", params={"force": "true"}).json()
    task = db_session.get(TaskRecord, second["task_id"]); task.cancel_requested = True; db_session.commit()
    asyncio.run(worker.run_document_task_async(task.id)); db_session.expire_all()
    assert db_session.get(TaskRecord, task.id).status == "cancelled"

    third = client.post(f"/api/documents/{document_id}/translations", params={"force": "true"}).json()
    async def fail(*_args, **_kwargs):
        raise RuntimeError("/private/path api_key=secret")
    monkeypatch.setattr(worker, "translate_layout_docx", fail)
    asyncio.run(worker.run_document_task_async(third["task_id"])); db_session.expire_all()
    failed = db_session.get(TaskRecord, third["task_id"])
    assert failed.status == "error" and "private" not in failed.error and "secret" not in failed.error
    failed_version = db_session.get(TranslationVersion, third["version"]["id"])
    assert "private" not in failed_version.error and "secret" not in failed_version.error


def test_legacy_docx_reuses_layout_pipeline(tmp_path, monkeypatch):
    from core import doc_translator
    source = tmp_path / "legacy.docx"; source.write_bytes(_docx_bytes())
    called = []

    async def fake(source, output, **kwargs):
        called.append(Path(source))
        Path(output).write_bytes(Path(source).read_bytes())
        report = {"translatable_segments": 1}
        Path(kwargs["report_path"]).write_text("{}", encoding="utf-8")
        return LayoutDocxResult(Path(output), Path(kwargs["report_path"]), report)

    monkeypatch.setattr(doc_translator, "translate_layout_docx", fake)
    result = asyncio.run(doc_translator.translate_document(source, tmp_path / "out", modes={"pure", "reader"}))
    assert len(called) == 1 and result["pure"].is_file() and result["bilingual"].is_file()
