from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import io
import json
from dataclasses import asdict
from pathlib import Path

import fitz
from sqlalchemy.orm import sessionmaker

import config
import document_api
import document_store
import task_queue
import worker
from core.pdf_trans_runtime import PDF_TRANS_UPSTREAM_COMMIT
from models import Asset, TaskRecord, TranslationVersion, User, UserDocument
from pdf_trans.cleaner import ContentStats
from pdf_trans.translation import TranslationStats
from pdf_trans.workflow import WorkflowResult


def _pdf_bytes() -> bytes:
    document = fitz.open()
    document.new_page().insert_text((72, 72), "Flow meter")
    result = document.tobytes()
    document.close()
    return result


def _runtime_config() -> dict:
    return {
        "model_profiles": {
            "mineru_api": {
                "enabled": True,
                "base_url": "http://mineru.internal:7100",
                "api_key": "mineru-secret",
                "backend": "hybrid-http-client",
                "server_url": "http://gpu.internal:8000",
                "timeout": 1800,
                "concurrency": 1,
            },
            "translation_model": {
                "enabled": True,
                "base_url": "http://llm.internal/v1",
                "api_key": "llm-secret",
                "model": "qwen",
                "timeout": 120,
                "concurrency": 2,
                "enable_thinking": False,
            },
        },
    }


def _workflow_result(work_dir: Path, *, invalid_json: bool = False) -> WorkflowResult:
    upstream = work_dir / "mineru" / "result"
    upstream.mkdir(parents=True)
    item = {
        "type": "text",
        "page_idx": 0,
        "bbox": [72, 72, 180, 90],
        "text": "Flow meter",
    }
    source = upstream / "content_list.json"
    normalized = upstream / "normalized_content_list.json"
    candidates = upstream / "cross_page_candidates.json"
    translated = upstream / "translated_content_list.json"
    source.write_text(json.dumps([item]), encoding="utf-8")
    normalized.write_text(json.dumps([item]), encoding="utf-8")
    candidates.write_text("[]", encoding="utf-8")
    translated.write_text(
        "not-json" if invalid_json else json.dumps([{
            **item, "translation_status": "success", "translated_text": "流量计",
        }]),
        encoding="utf-8",
    )
    (upstream / "rendered.md").write_text("流量计\n", encoding="utf-8")
    (upstream / "assets").mkdir()
    (upstream / "assets" / "diagram.png").write_bytes(b"not-a-real-image")
    return WorkflowResult(
        source_path=source,
        output_path=upstream / "cleaned_content_list.json",
        normalized_path=normalized,
        normalized_count=1,
        markdown_path=upstream / "rendered.md",
        candidates_path=candidates,
        candidate_count=0,
        before_count=1,
        filtered_count=0,
        after_count=1,
        content_stats=ContentStats(
            type_counts={"text": 1}, text_level_count=0,
            text_level_counts={}, page_idx_counts={0: 1},
        ),
        translated_path=translated,
        translation_stats=TranslationStats(
            text_count=1, model_call_count=1, skipped_success_count=0,
            success_count=1, failed_count=0, pending_count=0,
        ),
    )


def _pdf_task(tmp_path: Path, db_session, monkeypatch):
    data = tmp_path / "data"
    content = data / "content"
    parsed = data / "parsed"
    outputs = data / "outputs"
    for directory in (content, parsed, outputs):
        directory.mkdir(parents=True)
    source = content / "source.pdf"
    source.write_bytes(_pdf_bytes())
    factory = sessionmaker(bind=db_session.bind, expire_on_commit=False)
    for module, name, value in (
        (config, "DATA_DIR", data),
        (document_store, "CONTENT_DIR", content),
        (document_store, "PARSE_DIR", parsed),
        (document_store, "OUTPUT_DIR", outputs),
        (document_api, "PARSE_DIR", parsed),
        (document_api, "OUTPUT_DIR", outputs),
        (worker, "CONTENT_DIR", content),
        (worker, "DATA_DIR", data),
        (worker, "PARSE_DIR", parsed),
        (worker, "OUTPUT_DIR", outputs),
        (worker, "SessionLocal", factory),
        (task_queue, "SessionLocal", factory),
    ):
        monkeypatch.setattr(module, name, value)
    cfg = _runtime_config()
    monkeypatch.setattr(worker.config_store, "get", lambda: cfg)
    monkeypatch.setattr(document_api.config_store, "get", lambda: cfg)
    user = User(username="pdf-worker", display_name="PDF Worker")
    asset = Asset(sha256="a" * 64, size_bytes=source.stat().st_size, suffix=".pdf", storage_path=str(source))
    db_session.add_all((user, asset))
    db_session.flush()
    document = UserDocument(asset_id=asset.id, user_id=user.id, filename="source.pdf")
    db_session.add(document)
    db_session.commit()
    return document, cfg


def test_pdf_worker_uses_pdf_trans_and_publishes_canonical_artifacts(tmp_path, db_session, monkeypatch):
    document, _cfg = _pdf_task(tmp_path, db_session, monkeypatch)
    # Create through the API helper so the task carries the real queued-version
    # fingerprint contract, then execute its durable worker entry point.
    signature, model_fp, glossary_fp = document_api._provisional_signature(
        db_session.get(Asset, document.asset_id)
    )
    version = TranslationVersion(
        asset_id=document.asset_id, created_by_id=document.user_id, signature=signature,
        status="queued", model_fingerprint=model_fp, glossary_version=glossary_fp,
        parser_version="",
    )
    db_session.add(version)
    db_session.flush()
    task = TaskRecord(
        kind="document_translation", user_id=document.user_id, document_id=document.id,
        version_id=version.id, status="queued", result={
            "pipeline_version": worker.PDF_TRANS_PIPELINE_VERSION,
            "prompt_version": worker.PDF_TRANS_PROMPT_VERSION,
        },
    )
    db_session.add(task)
    db_session.commit()

    def forbidden(*_args, **_kwargs):
        raise AssertionError("new PDF tasks must not use the legacy pipeline")

    def fake_pdf_trans(source, work_dir, cfg, *, progress, cancelled):
        assert source.suffix == ".pdf"
        progress("翻译正文、表格和附属文本", 1, 1)
        assert not cancelled()
        return _workflow_result(work_dir)

    monkeypatch.setattr(worker, "build_document_ir", forbidden)
    monkeypatch.setattr(worker, "run_pdf_translation", fake_pdf_trans)
    entered_roles = []

    @asynccontextmanager
    async def tracked_role_limit(role, _cfg):
        entered_roles.append(role)
        yield

    monkeypatch.setattr(worker, "role_limit", tracked_role_limit)

    asyncio.run(worker.run_document_task_async(task.id))

    db_session.expire_all()
    completed = db_session.get(TranslationVersion, version.id)
    assert completed.status == "done"
    assert completed.stats["engine"] == "pdf_trans"
    assert completed.stats["upstream_commit"] == PDF_TRANS_UPSTREAM_COMMIT
    assert completed.stats["canonical_translation"] == "translated_content_list.json"
    assert completed.stats["comparison_manifest"] == "comparison_manifest.json"
    assert completed.stats["translation_stats"] == asdict(_workflow_result(tmp_path / "stats").translation_stats)
    assert "secret" not in json.dumps(completed.stats, ensure_ascii=False)
    assert entered_roles == ["mineru_api", "translation_model"]
    published = Path(completed.translated_ir_path).parent
    assert (published / "locked_english_ir.json").is_file()
    assert (published / "translated_ir.json").is_file()
    assert (published / "translated_content_list.json").is_file()
    assert (published / "comparison_manifest.json").is_file()
    assert (published / "assets" / "diagram.png").read_bytes() == b"not-a-real-image"


def test_pdf_worker_rejects_invalid_canonical_json_without_publishing(tmp_path, db_session, monkeypatch):
    document, _cfg = _pdf_task(tmp_path, db_session, monkeypatch)
    signature, model_fp, glossary_fp = document_api._provisional_signature(db_session.get(Asset, document.asset_id))
    version = TranslationVersion(asset_id=document.asset_id, created_by_id=document.user_id, signature=signature,
                                 status="queued", model_fingerprint=model_fp, glossary_version=glossary_fp)
    db_session.add(version); db_session.flush()
    task = TaskRecord(kind="document_translation", user_id=document.user_id, document_id=document.id,
                      version_id=version.id, status="queued", result={
                          "pipeline_version": worker.PDF_TRANS_PIPELINE_VERSION,
                          "prompt_version": worker.PDF_TRANS_PROMPT_VERSION,
                      })
    db_session.add(task); db_session.commit()
    monkeypatch.setattr(worker, "run_pdf_translation", lambda _source, work_dir, _cfg, **_kwargs: _workflow_result(work_dir, invalid_json=True))

    asyncio.run(worker.run_document_task_async(task.id))

    db_session.expire_all()
    assert db_session.get(TranslationVersion, version.id).status == "error"
    assert db_session.get(TaskRecord, task.id).status == "error"
    assert not (tmp_path / "data" / "parsed" / document.asset_id / "versions" / version.id).exists()


def test_pdf_provisional_signature_tracks_runtime_without_api_keys(tmp_path, db_session, monkeypatch):
    document, cfg = _pdf_task(tmp_path, db_session, monkeypatch)
    asset = db_session.get(Asset, document.asset_id)
    original = document_api._provisional_signature(asset)

    cfg["model_profiles"]["translation_model"]["api_key"] = "rotated-secret"
    cfg["model_profiles"]["mineru_api"]["api_key"] = "rotated-mineru-secret"
    assert document_api._provisional_signature(asset) == original

    cfg["model_profiles"]["mineru_api"]["server_url"] = "http://gpu-2.internal:8000"
    assert document_api._provisional_signature(asset) != original
