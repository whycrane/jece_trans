from __future__ import annotations

import asyncio
import io
from types import SimpleNamespace

import pytest
from fastapi import HTTPException, UploadFile
from fastapi.testclient import TestClient

import app as app_module
import jobs
from auth import current_user


def _guard_legacy_document_work(monkeypatch):
    async def forbidden_translate(*_args, **_kwargs):
        raise AssertionError("legacy document translation must not run")

    def forbidden_job(*_args, **_kwargs):
        raise AssertionError("legacy document job must not be created")

    async def forbidden_save(*_args, **_kwargs):
        raise AssertionError("legacy document upload must not be saved")

    monkeypatch.setattr(app_module, "translate_document", forbidden_translate)
    monkeypatch.setattr(app_module.jobs, "create", forbidden_job)
    monkeypatch.setattr(app_module, "_save_upload", forbidden_save)


def test_legacy_pdf_reader_request_is_rejected_before_translation(monkeypatch):
    _guard_legacy_document_work(monkeypatch)

    async def run_request():
        return await app_module.api_document(
            UploadFile(file=io.BytesIO(b"fake pdf"), filename="source.pdf"),
            mode=["reader"],
            user=SimpleNamespace(id="legacy-user"),
        )

    with pytest.raises(HTTPException) as error:
        asyncio.run(run_request())

    assert error.value.status_code == 409
    assert error.value.detail == "PDF 请从文档库上传，以使用文本翻译流程"


def test_legacy_pdf_images_request_is_rejected_before_translation(monkeypatch):
    _guard_legacy_document_work(monkeypatch)

    async def run_request():
        return await app_module.api_document(
            UploadFile(file=io.BytesIO(b"fake pdf"), filename="source.pdf"),
            mode=["images"],
            user=SimpleNamespace(id="legacy-user"),
        )

    with pytest.raises(HTTPException) as error:
        asyncio.run(run_request())

    assert error.value.status_code == 400
    assert error.value.detail == "当前仅保留原始图片，不提供图片文字翻译"


def test_legacy_docx_images_request_is_rejected_before_translation(monkeypatch):
    _guard_legacy_document_work(monkeypatch)

    async def run_request():
        return await app_module.api_document(
            UploadFile(file=io.BytesIO(b"fake docx"), filename="source.docx"),
            mode=["images"],
            user=SimpleNamespace(id="legacy-user"),
        )

    with pytest.raises(HTTPException) as error:
        asyncio.run(run_request())

    assert error.value.status_code == 400
    assert error.value.detail == "图片文字翻译不适用于当前文档格式"


def test_authenticated_legacy_pdf_route_returns_exact_rejection(
    monkeypatch,
):
    _guard_legacy_document_work(monkeypatch)
    app_module.app.dependency_overrides[current_user] = lambda: SimpleNamespace(
        id="legacy-user"
    )
    try:
        response = TestClient(app_module.app).post(
            "/api/document",
            files={"file": ("source.pdf", b"fake pdf", "application/pdf")},
            data={"mode": "reader"},
        )
    finally:
        app_module.app.dependency_overrides.clear()

    assert response.status_code == 409
    assert response.json() == {
        "detail": "PDF 请从文档库上传，以使用文本翻译流程"
    }


def test_unauthenticated_legacy_pdf_route_has_no_side_effects(monkeypatch):
    _guard_legacy_document_work(monkeypatch)
    app_module.app.dependency_overrides.clear()

    response = TestClient(app_module.app, follow_redirects=False).post(
        "/api/document",
        files={"file": ("source.pdf", b"fake pdf", "application/pdf")},
        data={"mode": "reader"},
        headers={"accept": "application/json"},
    )

    assert response.status_code == 401


def test_legacy_document_failure_is_redacted(tmp_path, monkeypatch, caplog):
    async def fail(*_args, **_kwargs):
        raise RuntimeError(
            "https://internal.example/v1 key=top-secret /srv/private/model-response.json"
        )

    monkeypatch.setattr(app_module, "UPLOAD_DIR", tmp_path / "uploads")
    monkeypatch.setattr(app_module, "OUTPUT_DIR", tmp_path / "outputs")
    (tmp_path / "uploads").mkdir()
    (tmp_path / "outputs").mkdir()
    monkeypatch.setattr(app_module, "translate_document", fail)

    async def run_request():
        response = await app_module.api_document(
            UploadFile(file=io.BytesIO(b"fake docx"), filename="source.docx"),
            mode=["reader"], user=SimpleNamespace(id="legacy-user"),
        )
        for _ in range(20):
            view = jobs.public_view(response["job_id"])
            if view and view["status"] == "error":
                return response["job_id"], view
            await asyncio.sleep(0)
        raise AssertionError("background document task did not finish")

    with caplog.at_level("WARNING"):
        job_id, view = asyncio.run(run_request())
    assert view["error"] == "Word 文档翻译失败，请检查文件或模型配置后重试"
    public_text = str(view)
    assert "top-secret" not in public_text
    assert "internal.example" not in public_text
    assert "/srv/private" not in public_text
    assert job_id in caplog.text and "RuntimeError" in caplog.text
    assert "top-secret" not in caplog.text and "internal.example" not in caplog.text
