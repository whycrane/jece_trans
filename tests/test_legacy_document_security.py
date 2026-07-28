from __future__ import annotations

import asyncio
import io
from types import SimpleNamespace

from fastapi import HTTPException, UploadFile
import pytest

import app as app_module
import jobs


def _guard_legacy_pdf_work(monkeypatch):
    async def forbidden_translate(*_args, **_kwargs):
        raise AssertionError("legacy PDF translation must not run")

    def forbidden_job(*_args, **_kwargs):
        raise AssertionError("legacy PDF job must not be created")

    monkeypatch.setattr(app_module, "translate_document", forbidden_translate)
    monkeypatch.setattr(app_module.jobs, "create", forbidden_job)


def test_legacy_pdf_reader_request_is_rejected_before_translation(monkeypatch):
    _guard_legacy_pdf_work(monkeypatch)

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
    _guard_legacy_pdf_work(monkeypatch)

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
