from __future__ import annotations

import asyncio
import base64
from copy import deepcopy
import gzip
import io
import json
import threading
import time
import zipfile
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import fitz
import pytest
from docx import Document
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import Session, sessionmaker

import config
import document_api
import document_store
import task_queue
import worker
from app import app
from auth import current_user
from core.document_ir import BlockIR, DocumentIR, PageIR
from core.content_list_translation import (
    ContentListTranslationResult, ContentListTranslationStats,
)
from core.local_document_ir import LOCAL_DOCUMENT_PIPELINE_VERSION, LOCAL_DOCUMENT_PROMPT_VERSION
from core.document_package import PackageInput, build_package
from core.layout_docx_translator import LayoutDocxResult
from database import get_db
from pdf_trans.cleaner import ContentStats
from pdf_trans.translation import TranslationStats
from pdf_trans.workflow import WorkflowResult
from models import (
    Asset, AuditEvent, Base, DocumentGrant, StorageReference, TaskRecord,
    TranslationVersion, User, UserDocument, utcnow,
)


def _docx_bytes(text: str = "DCS Distributed Control System") -> bytes:
    stream = io.BytesIO()
    document = Document()
    document.add_paragraph(text)
    document.save(stream)
    return stream.getvalue()


def _partial_table_docx_bytes() -> bytes:
    stream = io.BytesIO()
    document = Document()
    table = document.add_table(rows=1, cols=2)
    table.cell(0, 0).text = "English description"
    table.cell(0, 0).add_paragraph("FC-101")
    table.cell(0, 1).text = "Service English"
    document.save(stream)
    return stream.getvalue()


def _pdf_bytes() -> bytes:
    stream = io.BytesIO()
    document = fitz.open()
    document.new_page().insert_text((72, 72), "Flow meter")
    stream.write(document.tobytes())
    document.close()
    return stream.getvalue()


def _legacy_doc_bytes() -> bytes:
    fixture = Path(__file__).with_name("fixtures") / "minimal_word97.doc.gz.b64"
    return gzip.decompress(base64.b64decode(fixture.read_bytes()))


def _pdf_trans_result(work_dir: Path) -> WorkflowResult:
    """Write a minimal, realistic nested upstream workflow result."""
    upstream = Path(work_dir) / "mineru" / "result"
    upstream.mkdir(parents=True)
    item = {
        "type": "text", "page_idx": 0, "bbox": [72, 72, 180, 90],
        "text": "Flow meter",
    }
    source = upstream / "content_list.json"
    normalized = upstream / "normalized_content_list.json"
    candidates = upstream / "cross_page_candidates.json"
    translated = upstream / "translated_content_list.json"
    source.write_text(json.dumps([item]), encoding="utf-8")
    normalized.write_text(json.dumps([item]), encoding="utf-8")
    candidates.write_text("[]", encoding="utf-8")
    translated.write_text(json.dumps([{
        **item, "translation_status": "success", "translated_text": "流量计",
    }]), encoding="utf-8")
    markdown = upstream / "rendered.md"
    markdown.write_text("流量计\n", encoding="utf-8")
    return WorkflowResult(
        source_path=source, output_path=upstream / "cleaned_content_list.json",
        normalized_path=normalized, normalized_count=1, markdown_path=markdown,
        candidates_path=candidates, candidate_count=0, before_count=1,
        filtered_count=0, after_count=1,
        content_stats=ContentStats({"text": 1}, 0, {}, {0: 1}),
        translated_path=translated,
        translation_stats=TranslationStats(1, 1, 0, 1, 0, 0),
    )


@pytest.fixture
def library_env(tmp_path, monkeypatch, db_session):
    data = tmp_path / "data"
    content = data / "content"
    parsed = data / "parsed"
    outputs = data / "outputs"
    trash = data / "trash"
    for path in (content, parsed, outputs, trash):
        path.mkdir(parents=True)
    factory = sessionmaker(bind=db_session.bind, expire_on_commit=False)
    monkeypatch.setattr(config, "DATA_DIR", data)
    monkeypatch.setattr(document_store, "CONTENT_DIR", content)
    monkeypatch.setattr(document_store, "PARSE_DIR", parsed)
    monkeypatch.setattr(document_store, "OUTPUT_DIR", outputs)
    monkeypatch.setattr(document_store, "TRASH_DIR", trash)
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
            "translation_model": {
                "enabled": True, "base_url": "http://internal/v1", "model": "translate-a",
                "api_key": "secret", "timeout": 30, "concurrency": 2,
            },
            "engineering_context_model": {"enabled": True, "base_url": "http://internal/v1", "model": "context-a", "api_key": "secret"},
        },
    }
    monkeypatch.setattr(document_api.config_store, "get", lambda: cfg)
    monkeypatch.setattr(worker.config_store, "get", lambda: cfg)
    users = (User(username="alice", display_name="Alice"), User(username="bob", display_name="Bob"))
    db_session.add_all(users)
    db_session.commit()
    yield SimpleNamespace(data=data, content=content, parsed=parsed, outputs=outputs, trash=trash,
                          factory=factory, cfg=cfg, alice=users[0], bob=users[1])
    app.dependency_overrides.clear()


def _client(db, user) -> TestClient:
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[current_user] = lambda: user
    return TestClient(app)


def _upload(client: TestClient, *, name: str = "instrument.docx", payload: bytes | None = None):
    return client.post("/api/documents", files={"file": (name, payload or _docx_bytes())})


def _content_list_boundaries(monkeypatch, *, cancel_at: str = "", fail_at: str = ""):
    calls: list[str] = []

    def build(source: Path, work_dir: Path, *, cancelled=None):
        calls.append("adapter")
        if fail_at == "adapter":
            raise ValueError("private adapter failure")
        work_dir = Path(work_dir); work_dir.mkdir(parents=True, exist_ok=True)
        items = [{
            "source_id": "docx-text-001", "type": "text", "text": "Flow meter",
            "page_idx": 0, "story_index": 0, "translatable": True,
            "source_anchor": {
                "story_part": "word/document.xml", "paragraph_index": 0,
                "segment_index": 0, "in_textbox": False,
            },
        }]
        content = work_dir / "content_list.json"
        snapshot = work_dir / "docx_snapshot.json"
        content.write_text(json.dumps(items), encoding="utf-8")
        snapshot.write_text('{"schema_version":1}', encoding="utf-8")
        (work_dir / "assets").mkdir(exist_ok=True)
        return SimpleNamespace(
            source_path=Path(source), source_hash="a" * 64, items=tuple(items),
            content_list_path=content, snapshot_path=snapshot,
            asset_root=work_dir / "assets", cleanup_pending=False,
        )

    def translate(source_path: Path, translated_path: Path, **kwargs):
        calls.append("translation")
        if fail_at == "translation":
            raise RuntimeError("Authorization: Bearer sk-private raw response")
        items = json.loads(Path(source_path).read_text(encoding="utf-8"))
        items[0].update(translation_status="success", translated_text="流量计")
        Path(translated_path).write_text(json.dumps(items, ensure_ascii=False), encoding="utf-8")
        stats = ContentListTranslationStats(
            total_count=1, translated_unit_count=1, success_count=1,
            failed_count=0, skipped_count=0, fallback_count=0,
            equation_count=0, table_count=0, table_failed_count=0,
            auxiliary_count=0, model_call_count=1,
        )
        return ContentListTranslationResult(
            Path(source_path), Path(translated_path), stats,
            TranslationStats(1, 1, 0, 1, 0, 0),
        )

    def write(
        source: Path, items: list[dict], snapshot: Path, destination: Path, *,
        cancelled=None, destination_root: Path | None = None,
    ):
        calls.append("writer")
        if cancel_at == "writer":
            raise InterruptedError("cancelled")
        if fail_at == "writer":
            raise ValueError("private writer failure")
        target = Path(destination_root) / destination if destination_root is not None else Path(destination)
        target.write_bytes(Path(source).read_bytes())
        return target

    def convert(source: Path, work_dir: Path, *, timeout_seconds: float, cancelled=None):
        calls.append("converter")
        target = Path(work_dir) / "converted-source.docx"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(_docx_bytes("Flow meter"))
        return target

    monkeypatch.setattr(worker, "build_docx_content_list", build)
    monkeypatch.setattr(worker, "translate_content_list", translate)
    monkeypatch.setattr(worker, "write_translated_docx", write)
    monkeypatch.setattr(worker, "convert_doc_to_docx", convert)
    monkeypatch.setattr(worker, "run_pdf_translation", lambda *_args, **_kwargs: pytest.fail("PDF branch called"))
    monkeypatch.setattr(worker, "build_local_document_ir", lambda *_args, **_kwargs: pytest.fail("legacy local branch called"))
    monkeypatch.setattr(worker, "translate_ir", lambda *_args, **_kwargs: pytest.fail("legacy IR translation called"))
    return calls


def test_content_list_untranslated_count_cross_checks_manifest_and_adapter_stats():
    comparison = {
        "units": [{
            "type": "table",
            "source_content": "Tag\tService",
            "translation_status": "success",
            "structured_content": {"fallback_cell_count": 1},
        }]
    }

    assert worker._content_list_untranslated_count(
        comparison, {"fallback_count": 1},
    ) == 1
    with pytest.raises(ValueError, match="fallback 统计"):
        worker._content_list_untranslated_count(
            comparison, {"fallback_count": 0},
        )
    with pytest.raises(ValueError, match="fallback 统计"):
        worker._content_list_untranslated_count(
            comparison, {"fallback_count": True},
        )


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


async def _fake_translate_ir(ir, progress=None, cancelled=lambda: False, raw_dir=None, **_kwargs):
    translated = deepcopy(ir)
    values = {"Flow meter": "流量计", "Pressure switch": "压力开关"}
    for block in translated.blocks:
        if block.source_content:
            block.translation = values.get(block.source_content, "中文译文")
            block.translation_status = "translated"
    if progress:
        progress("翻译与质量检查…", len(translated.blocks), len(translated.blocks))
    return translated, {"total": len(translated.blocks), "failed": 0, "untranslated": 0}


def test_docx_uses_common_delivery_with_ir_and_package(db_session, library_env, monkeypatch):
    client = _client(db_session, library_env.alice)
    uploaded = _upload(client, name="仪表 数据表.exe", payload=_docx_bytes("Flow meter"))
    assert uploaded.status_code == 200
    document_id = uploaded.json()["document_id"]
    document = db_session.get(UserDocument, document_id)
    asset = db_session.get(Asset, document.asset_id)
    assert asset.suffix == ".docx" and document.filename.endswith(".docx")

    created = client.post(f"/api/documents/{document_id}/translations")
    assert created.status_code == 200
    payload = created.json()
    calls = _content_list_boundaries(monkeypatch)
    asyncio.run(worker.run_document_task_async(payload["task_id"]))
    db_session.expire_all()
    version = db_session.get(TranslationVersion, payload["version"]["id"])
    task = db_session.get(TaskRecord, payload["task_id"])
    assert version.status == "done" and version.output_path.endswith(".zip")
    assert Path(version.ir_path).is_file()
    assert Path(version.translated_ir_path).is_file()
    assert Path(version.pdf_path).is_file()
    assert Path(version.package_manifest_path).is_file()
    published = Path(version.translated_ir_path).parent
    assert calls == ["adapter", "translation", "writer"]
    assert {
        "content_list.json", "translated_content_list.json", "docx_snapshot.json",
        "comparison_manifest.json", "translated.docx", "locked_english_ir.json",
        "translated_ir.json",
    } <= {path.name for path in published.iterdir()}
    assert json.loads((published / "comparison_manifest.json").read_text(encoding="utf-8"))["source_kind"] == "docx"
    assert version.stats["canonical_translation"] == "translated_content_list.json"
    assert version.stats["comparison_manifest"] == "comparison_manifest.json"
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
    assert "filename*=UTF-8''" in header and "%E7%BF%BB%E8%AF%91" in header
    assert client.get(f"/api/documents/{document_id}/read/{version.id}").status_code == 200
    reader = client.get(f"/api/documents/{document_id}/read/{version.id}")
    assert reader.json()["source_kind"] == "docx"
    assert reader.json()["units"][0]["translated_content"] == "流量计"
    manifest_path = published / "comparison_manifest.json"
    relabeled = json.loads(manifest_path.read_text(encoding="utf-8"))
    relabeled["source_kind"] = "pdf"
    manifest_path.write_text(json.dumps(relabeled), encoding="utf-8")
    assert client.get(f"/api/documents/{document_id}/read/{version.id}").status_code == 404
    relabeled["source_kind"] = "docx"
    manifest_path.write_text(json.dumps(relabeled), encoding="utf-8")
    page = client.get(f"/documents/{document_id}/read/{version.id}")
    assert 'id="source-pdf"' in page.text and 'src="about:blank"' in page.text
    assert f'data-source-url="/api/documents/{document_id}/source#page=1"' in page.text
    assert db_session.scalar(select(AuditEvent).where(AuditEvent.action == "translation_download")).actor_id == library_env.alice.id


def test_docx_worker_real_adapter_and_writer_publish_inside_private_version_root(
    db_session, library_env, monkeypatch,
):
    client = _client(db_session, library_env.alice)
    document_id = _upload(client, name="real-boundaries.docx", payload=_docx_bytes("Flow meter")).json()["document_id"]
    created = client.post(f"/api/documents/{document_id}/translations").json()

    def translate(source_path: Path, translated_path: Path, **_kwargs):
        items = json.loads(Path(source_path).read_text(encoding="utf-8"))
        for item in items:
            if item["type"] == "text" and item.get("translatable") is not False:
                item.update(translation_status="success", translated_text="流量计")
            else:
                item["translation_status"] = "skipped"
        Path(translated_path).write_text(json.dumps(items, ensure_ascii=False), encoding="utf-8")
        stats = ContentListTranslationStats(
            total_count=len(items), translated_unit_count=1, success_count=1,
            failed_count=0, skipped_count=max(0, len(items) - 1), fallback_count=0,
            equation_count=0, table_count=0, table_failed_count=0,
            auxiliary_count=0, model_call_count=1,
        )
        return ContentListTranslationResult(
            Path(source_path), Path(translated_path), stats,
            TranslationStats(1, 1, 0, 1, 0, 0),
        )

    monkeypatch.setattr(worker, "translate_content_list", translate)
    monkeypatch.setattr(worker, "run_pdf_translation", lambda *_args, **_kwargs: pytest.fail("PDF branch called"))
    monkeypatch.setattr(worker, "build_local_document_ir", lambda *_args, **_kwargs: pytest.fail("legacy branch called"))
    asyncio.run(worker.run_document_task_async(created["task_id"]))
    db_session.expire_all()

    version = db_session.get(TranslationVersion, created["version"]["id"])
    assert version.status == "done"
    output = Path(version.translated_ir_path).parent / "translated.docx"
    assert output.is_file()
    assert "流量计" in "\n".join(paragraph.text for paragraph in Document(output).paragraphs)


def test_docx_worker_partial_table_cell_fallback_is_visible_and_counted(
    db_session, library_env, monkeypatch,
):
    client = _client(db_session, library_env.alice)
    uploaded = _upload(
        client,
        name="partial-table.docx",
        payload=_partial_table_docx_bytes(),
    ).json()
    document_id = uploaded["document_id"]
    created = client.post(
        f"/api/documents/{document_id}/translations"
    ).json()

    def translate_partial_table(
        source_path: Path, translated_path: Path, **_kwargs,
    ):
        items = json.loads(Path(source_path).read_text(encoding="utf-8"))
        table = next(item for item in items if item["type"] == "table")
        first, second = table["rows"][0]["cells"]
        assert first["writeback_safe"] is False
        assert second["writeback_safe"] is True
        table.update(
            translation_status="success",
            translated_table_body=table["table_body"].replace(
                "Service English", "介质说明"
            ),
            table_translation_partial=True,
            table_translation_success_cell_count=1,
            table_translation_fallback_cell_count=1,
            table_translation_fallbacks=[{
                "cell_id": "cell-0001",
                "error": "单元格无法安全回写，已保留原文",
            }],
        )
        for item in items:
            item.setdefault("translation_status", "skipped")
        Path(translated_path).write_text(
            json.dumps(items, ensure_ascii=False), encoding="utf-8"
        )
        stats = ContentListTranslationStats(
            total_count=len(items), translated_unit_count=1,
            success_count=1, failed_count=0,
            skipped_count=max(0, len(items) - 1), fallback_count=1,
            equation_count=0, table_count=1, table_failed_count=0,
            auxiliary_count=0, model_call_count=1,
        )
        return ContentListTranslationResult(
            Path(source_path), Path(translated_path), stats,
            TranslationStats(1, 1, 0, 1, 0, 0),
        )

    monkeypatch.setattr(worker, "translate_content_list", translate_partial_table)
    monkeypatch.setattr(
        worker, "run_pdf_translation",
        lambda *_args, **_kwargs: pytest.fail("PDF branch called"),
    )
    monkeypatch.setattr(
        worker, "build_local_document_ir",
        lambda *_args, **_kwargs: pytest.fail("legacy branch called"),
    )
    monkeypatch.setattr(
        worker, "translate_ir",
        lambda *_args, **_kwargs: pytest.fail("legacy translation called"),
    )

    asyncio.run(worker.run_document_task_async(created["task_id"]))
    db_session.expire_all()
    version = db_session.get(TranslationVersion, created["version"]["id"])

    assert version.status == "done"
    assert version.stats["untranslated"] == 1
    assert version.stats["translation_stats"]["fallback_count"] == 1
    published = Path(version.translated_ir_path).parent
    rendered = Document(published / "translated.docx")
    values = [
        paragraph.text
        for cell in rendered.tables[0].rows[0].cells
        for paragraph in cell.paragraphs
    ]
    assert values.count("FC-101") == 1
    assert "English description" in values
    assert "介质说明" in values

    manifest = json.loads(
        (published / "comparison_manifest.json").read_text(encoding="utf-8")
    )
    table = next(unit for unit in manifest["units"] if unit["type"] == "table")
    assert table["structured_content"]["fallback_cell_count"] == 1
    assert table["structured_content"]["translated_rows"][0][1] == "介质说明"
    assert table["warnings"] == ["表格有 1 个单元格未翻译，已保留原文"]

    public = client.get(
        f"/api/documents/{document_id}/read/{version.id}"
    ).json()
    public_table = next(unit for unit in public["units"] if unit["type"] == "table")
    assert public_table["structured_content"]["fallback_cell_count"] == 1
    assert public_table["structured_content"]["translated_rows"][0][1] == "介质说明"


def test_doc_converts_privately_publishes_docx_and_retains_original_download(
    db_session, library_env, monkeypatch,
):
    client = _client(db_session, library_env.alice)
    original = _legacy_doc_bytes()
    uploaded = _upload(client, name="legacy.doc", payload=original)
    assert uploaded.status_code == 200
    document_id = uploaded.json()["document_id"]
    document = db_session.get(UserDocument, document_id)
    asset = db_session.get(Asset, document.asset_id)
    assert asset.suffix == ".doc" and Path(asset.storage_path).read_bytes() == original

    created = client.post(f"/api/documents/{document_id}/translations")
    assert created.status_code == 200
    calls = _content_list_boundaries(monkeypatch)
    asyncio.run(worker.run_document_task_async(created.json()["task_id"]))
    db_session.expire_all()

    version = db_session.get(TranslationVersion, created.json()["version"]["id"])
    assert version.status == "done"
    assert calls == ["converter", "adapter", "translation", "writer"]
    manifest = json.loads((Path(version.translated_ir_path).parent / "comparison_manifest.json").read_text("utf-8"))
    assert manifest["source_kind"] == "doc"
    package_manifest = json.loads(Path(version.package_manifest_path).read_text("utf-8"))
    source_record = next(item for item in package_manifest["artifacts"] if item["role"] == "source")
    editable_record = next(item for item in package_manifest["artifacts"] if item["role"] == "editable_docx")
    assert source_record["path"].endswith(".doc")
    assert editable_record["path"].endswith(".docx")
    packaged_source = Path(version.package_manifest_path).parent / source_record["path"]
    assert packaged_source.read_bytes() == original
    source_response = client.get(f"/api/documents/{document_id}/source")
    assert source_response.status_code == 200 and source_response.content == original


def test_legacy_doc_upload_rejects_wrong_suffix_and_non_word_compound_file(
    db_session, library_env,
):
    client = _client(db_session, library_env.alice)
    assert _upload(client, name="legacy.xls", payload=_legacy_doc_bytes()).status_code == 400
    not_word = bytearray(_legacy_doc_bytes())
    fib_offset = not_word.find(b"\xec\xa5")
    assert fib_offset >= 0
    not_word[fib_offset : fib_offset + 2] = b"\x00\x00"
    response = _upload(client, name="legacy.doc", payload=bytes(not_word))
    assert response.status_code == 400
    assert "Word 97-2003" in response.json()["detail"]
    broken_chain = bytearray(_legacy_doc_bytes())
    broken_chain[48:52] = (99).to_bytes(4, "little")
    assert _upload(client, name="broken.doc", payload=bytes(broken_chain)).status_code == 400


@pytest.mark.parametrize(("terminal", "boundary"), [("cancelled", "writer"), ("error", "translation")])
def test_docx_content_list_cancel_or_failure_never_publishes_partial_version(
    db_session, library_env, monkeypatch, terminal: str, boundary: str,
):
    client = _client(db_session, library_env.alice)
    document_id = _upload(client, name=f"{terminal}.docx").json()["document_id"]
    document = db_session.get(UserDocument, document_id)
    created = client.post(f"/api/documents/{document_id}/translations").json()
    kwargs = {"cancel_at": boundary} if terminal == "cancelled" else {"fail_at": boundary}
    _content_list_boundaries(monkeypatch, **kwargs)

    asyncio.run(worker.run_document_task_async(created["task_id"]))
    db_session.expire_all()
    version = db_session.get(TranslationVersion, created["version"]["id"])
    task = db_session.get(TaskRecord, created["task_id"])

    assert version.status == terminal and task.status == terminal
    assert version.status != "done"
    assert not version.output_path and not version.package_manifest_path
    assert not (library_env.outputs / "documents" / document.asset_id / version.id).exists()
    assert not list((library_env.outputs / "documents" / document.asset_id).glob(f".{version.id}.building-*"))


def test_malformed_nontranslatable_status_never_publishes_final_version(
    db_session, library_env, monkeypatch,
):
    client = _client(db_session, library_env.alice)
    document_id = _upload(client, name="malformed-equation.docx").json()["document_id"]
    document = db_session.get(UserDocument, document_id)
    created = client.post(f"/api/documents/{document_id}/translations").json()
    _content_list_boundaries(monkeypatch)
    translate = worker.translate_content_list

    def malformed(source_path: Path, translated_path: Path, **kwargs):
        result = translate(source_path, translated_path, **kwargs)
        items = json.loads(Path(translated_path).read_text(encoding="utf-8"))
        items[0].pop("text", None)
        items[0].update(type="equation", formula_text="x^(2)", translation_status="success")
        Path(translated_path).write_text(json.dumps(items), encoding="utf-8")
        return result

    monkeypatch.setattr(worker, "translate_content_list", malformed)
    asyncio.run(worker.run_document_task_async(created["task_id"]))
    db_session.expire_all()
    version = db_session.get(TranslationVersion, created["version"]["id"])
    assert version.status == "error" and not version.output_path
    root = library_env.outputs / "documents" / document.asset_id
    assert not (root / version.id).exists()
    assert not list(root.glob(f".{version.id}.building-*"))


def test_export_failure_waits_for_sibling_threads_before_private_stage_cleanup(
    db_session, library_env, monkeypatch,
):
    client = _client(db_session, library_env.alice)
    document_id = _upload(client, name="export-race.docx").json()["document_id"]
    document = db_session.get(UserDocument, document_id)
    created = client.post(f"/api/documents/{document_id}/translations").json()
    _content_list_boundaries(monkeypatch)

    def fail_reader(*_args, **_kwargs):
        raise RuntimeError("reader export failed")

    def delayed_web(_ir, destination: Path, **_kwargs):
        time.sleep(0.1)
        destination.mkdir(parents=True, exist_ok=True)
        index = destination / "index.html"
        index.write_text("late exporter", encoding="utf-8")
        return index

    monkeypatch.setattr(worker, "export_reader_pdf", fail_reader)
    monkeypatch.setattr(worker, "export_bilingual_web", delayed_web)
    asyncio.run(worker.run_document_task_async(created["task_id"]))
    time.sleep(0.15)
    db_session.expire_all()

    version = db_session.get(TranslationVersion, created["version"]["id"])
    assert version.status == "error"
    root = library_env.outputs / "documents" / document.asset_id
    assert not (root / version.id).exists()
    assert not list(root.glob(f".{version.id}.building-*"))


def test_reader_data_exposes_only_safe_delivery_summary(db_session, library_env):
    client = _client(db_session, library_env.alice)
    document_id = _upload(client).json()["document_id"]
    document = db_session.get(UserDocument, document_id)
    output = library_env.outputs / "documents" / document.asset_id / "safe-reader"
    translated_ir = output / "translated_ir.json"
    DocumentIR(
        "mineru", "1", "f" * 64, 2,
        [PageIR(0, 100, 100, "parsed"), PageIR(1, 100, 100, "failed")],
        [BlockIR(
            "b1", "paragraph", 0, 0, [0, 0, 10, 10], source_content="Flow meter",
            asset_ref="../private-preview.png",
            warnings=["Traceback from http://private-parser/v1 at /private/parse/path"],
            structured_content={
                "level": 2,
                "private_error": "embedded exception secret",
                "analysis": "/embedded/model/reply/path",
            },
            candidates=[{
                "service": "private-service", "content": "private candidate reply",
                "raw_ref": "/private/raw/reply.json",
            }],
        )],
    ).save(translated_ir)
    embedded = json.loads(translated_ir.read_text(encoding="utf-8"))
    embedded["warnings"] = ["private document exception"]
    embedded["fallback_events"] = [{
        "service": "http://private-fallback/v1", "capability": "secret",
        "fallback": "/private/fallback/path", "message": "private exception detail",
    }]
    embedded["stage_versions"] = {"private_model": "private-model-version"}
    embedded["pages"][0]["warnings"] = ["private page exception /private/page/path"]
    embedded["blocks"][0]["confidence_level"] = "private-confidence-diagnostic"
    translated_ir.write_text(json.dumps(embedded), encoding="utf-8")
    version = TranslationVersion(
        asset_id=document.asset_id, created_by_id=library_env.alice.id,
        signature="b" * 64, status="done", translated_ir_path=str(translated_ir),
        stats={
            "page_summary": {
                "total": "2", "parsed": [1, "2", 0, -1, True, "bad"],
                "partial": "not-a-list", "failed": [2, 2.5, None],
                "private": {
                    "raw_reply": "nested secret reply",
                    "path": "/nested/private/path",
                    "error": "nested private error",
                },
            },
            "mineru_total_failure": False,
            "no_effective_translation": True,
            "untranslated": 3,
            "raw_replies": ["secret model reply"],
            "service_url": "http://private-service/v1",
            "model": "private-model",
            "api_key": "private-key",
            "exception": "private stack trace",
            "path": "/private/output/path",
        },
    )
    db_session.add(version)
    db_session.commit()

    response = client.get(f"/api/documents/{document_id}/read/{version.id}")

    assert response.status_code == 200
    assert response.json()["delivery_summary"] == {
        "page_summary": {"total": 2, "parsed": [1, 2], "partial": [], "failed": [2]},
        "mineru_total_failure": False,
        "no_effective_translation": True,
        "untranslated": 3,
    }
    serialized = response.text
    for private_value in (
        "secret model reply", "private-service", "private-model", "private-key",
        "private stack trace", "/private/output/path", "nested secret reply",
        "/nested/private/path", "nested private error", '"private"',
        "private-preview", "private-parser", "/private/parse/path",
        "embedded exception secret", "/embedded/model/reply/path",
        "private-service", "private candidate reply", "/private/raw/reply.json",
        "private document exception", "private-fallback", "/private/fallback/path",
        "private exception detail", "private-model-version", "/private/page/path",
        "private-confidence-diagnostic",
    ):
        assert private_value not in serialized
    payload = response.json()
    assert set(payload) == {"page_count", "pages", "blocks", "delivery_summary"}
    assert set(payload["pages"][0]) == {
        "index", "width", "height", "parse_status", "translation_disposition", "warnings",
    }
    assert payload["pages"][0]["warnings"] == ["本页包含需复核内容"]
    assert set(payload["blocks"][0]) == {
        "id", "type", "page", "order", "bbox", "source_content", "translation",
        "translation_status", "confidence_level", "warnings", "asset_ref", "structured_content",
    }
    assert payload["blocks"][0]["confidence_level"] == "low"
    assert payload["blocks"][0]["warnings"] == ["该内容可能不完整，请复核"]
    assert payload["blocks"][0]["asset_ref"] == ""
    assert payload["blocks"][0]["structured_content"] == {"level": 2}


def test_reader_exposes_image_only_scope_without_visual_analysis():
    ir = DocumentIR(
        "mineru", "1", "f" * 64, 1,
        [PageIR(
            0, 100, 100, "parsed",
            translation_disposition="image_only_skipped",
        )],
        [BlockIR(
            "figure", "figure", 0, 0, [0, 0, 100, 100],
            source_content="Original engineering figure",
            structured_content={
                "image_only_page": True,
                "labels": [{"text": "P-101"}],
                "translated_labels": ["泵-101"],
                "analysis": "private visual analysis",
                "translated_analysis": "私有视觉分析",
            },
        )],
    )

    payload = document_api._public_reader_payload(ir)

    assert payload["pages"][0]["translation_disposition"] == "image_only_skipped"
    assert payload["pages"][0]["warnings"] == [
        "本页仅包含图片内容，按当前文本翻译模式未翻译",
    ]
    assert payload["blocks"][0]["structured_content"] == {"image_only_page": True}
    assert all(
        key not in payload["blocks"][0]["structured_content"]
        for key in ("labels", "translated_labels", "analysis", "translated_analysis")
    )


def test_reader_distinguishes_reviewed_translation_from_source_fallback():
    ir = DocumentIR(
        "mineru", "1", "f" * 64, 1, [PageIR(0, 100, 100)], [
            BlockIR(
                "review", "paragraph", 0, 0, [0, 0, 1, 1],
                source_content="Pump station", translation="Pump station",
                translation_status="warning", warnings=["translation_not_chinese"],
            ),
            BlockIR(
                "fallback", "paragraph", 0, 1, [0, 0, 1, 1],
                source_content="Empty reply", translation="Empty reply",
                translation_status="warning", warnings=["翻译失败，已保留原文"],
            ),
        ],
    )

    payload = document_api._public_reader_payload(ir)

    assert payload["blocks"][0]["warnings"] == ["该内容可能不完整，请复核"]
    assert payload["blocks"][1]["warnings"] == ["翻译未完整完成，已保留原文"]


def test_library_accepts_utf8_text_and_marks_it_for_common_delivery(db_session, library_env):
    client = _client(db_session, library_env.alice)

    uploaded = _upload(client, name="procedure.md", payload=b"# Instrument\n\nFlow meter")

    assert uploaded.status_code == 200
    document_id = uploaded.json()["document_id"]
    document = db_session.get(UserDocument, document_id)
    asset = db_session.get(Asset, document.asset_id)
    assert asset.suffix == ".md"
    created = client.post(f"/api/documents/{document_id}/translations")
    assert created.status_code == 200
    version = db_session.get(TranslationVersion, created.json()["version"]["id"])
    task = db_session.get(TaskRecord, created.json()["task_id"])
    assert version.parser_version == LOCAL_DOCUMENT_PIPELINE_VERSION
    assert task.result["pipeline_version"] == LOCAL_DOCUMENT_PIPELINE_VERSION
    assert task.result["prompt_version"] == LOCAL_DOCUMENT_PROMPT_VERSION


def test_library_rejects_non_utf8_text_upload(db_session, library_env):
    client = _client(db_session, library_env.alice)

    response = _upload(client, name="broken.txt", payload=b"\xff\xfebroken")

    assert response.status_code == 400
    assert "UTF-8" in response.json()["detail"]


def test_worker_recovers_when_success_commit_raises_after_commit(
    db_session, library_env, monkeypatch,
):
    client = _client(db_session, library_env.alice)
    document_id = _upload(client).json()["document_id"]
    created = client.post(f"/api/documents/{document_id}/translations").json()
    _content_list_boundaries(monkeypatch)

    raised = False

    def committed_then_raised(session):
        nonlocal raised
        completed = any(
            isinstance(item, TaskRecord) and item.id == created["task_id"]
            and item.status == "done"
            for item in session.identity_map.values()
        )
        if completed and not raised:
            raised = True
            raise RuntimeError("connection lost after commit")

    event.listen(Session, "after_commit", committed_then_raised)
    try:
        asyncio.run(worker.run_document_task_async(created["task_id"]))
    finally:
        event.remove(Session, "after_commit", committed_then_raised)

    assert raised
    with library_env.factory() as verification:
        version = verification.get(TranslationVersion, created["version"]["id"])
        task = verification.get(TaskRecord, created["task_id"])
        output = Path(version.output_path)
        assert output.is_file()
        assert version.status == task.status == "done"
        assert task.result["output_path"] == str(output)
        references = verification.scalars(select(StorageReference).where(
            StorageReference.owner_id.in_([version.id, task.id])
        )).all()
        assert {(item.owner_type, item.role) for item in references} >= {
            ("version", "output_path"), ("task", "output_path"),
        }


def test_worker_preserves_outputs_and_retries_when_completion_cannot_be_verified(
    db_session, library_env, monkeypatch,
):
    client = _client(db_session, library_env.alice)
    document_id = _upload(client).json()["document_id"]
    created = client.post(f"/api/documents/{document_id}/translations").json()
    asset_id = db_session.get(TranslationVersion, created["version"]["id"]).asset_id
    _content_list_boundaries(monkeypatch)
    monkeypatch.setattr(
        worker, "_finish_document_success",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("commit outcome unknown")),
    )
    monkeypatch.setattr(
        worker, "_published_document_success",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("verification unavailable")),
    )

    with pytest.raises(RuntimeError, match="完成状态暂时无法核验"):
        asyncio.run(worker.run_document_task_async(created["task_id"]))

    out_dir = (
        library_env.outputs / "documents" / asset_id
        / created["version"]["id"]
    )
    assert (out_dir / "translated.docx").is_file()
    db_session.expire_all()
    assert db_session.get(TaskRecord, created["task_id"]).status == "running"
    assert db_session.get(TranslationVersion, created["version"]["id"]).status == "running"

    import redis
    from rq.job import Job
    monkeypatch.setattr(task_queue, "settings", SimpleNamespace(
        use_inline_tasks=False, redis_url="redis://unused", task_queue="translations",
    ))
    monkeypatch.setattr(redis.Redis, "from_url", lambda *_args, **_kwargs: object())
    monkeypatch.setattr(
        Job, "fetch", lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("failed job")),
    )
    assert task_queue.reconcile_rq_tasks() == 1
    db_session.expire_all()
    assert db_session.get(TaskRecord, created["task_id"]).status == "error"
    assert db_session.get(TranslationVersion, created["version"]["id"]).status == "error"
    assert (out_dir / "translated.docx").is_file()


def test_docx_late_uncommitted_finalization_failure_removes_published_directory(
    db_session, library_env, monkeypatch,
):
    client = _client(db_session, library_env.alice)
    document_id = _upload(client).json()["document_id"]
    created = client.post(f"/api/documents/{document_id}/translations").json()
    _content_list_boundaries(monkeypatch)
    monkeypatch.setattr(
        worker, "_finish_document_success",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("late DB failure")),
    )
    monkeypatch.setattr(
        worker, "_published_document_success",
        lambda *_args, **_kwargs: worker._CompletionOutcome.CONFIRMED_UNCOMMITTED,
    )

    asyncio.run(worker.run_document_task_async(created["task_id"]))
    db_session.expire_all()

    version = db_session.get(TranslationVersion, created["version"]["id"])
    task = db_session.get(TaskRecord, created["task_id"])
    root = library_env.outputs / "documents" / version.asset_id
    assert task.status == version.status == "error"
    assert not version.output_path and not version.package_manifest_path
    assert not (root / version.id).exists()
    assert not list(root.glob(f".{version.id}.building-*"))


def test_worker_marks_committed_completion_error_when_published_file_is_missing(
    db_session, library_env, monkeypatch,
):
    client = _client(db_session, library_env.alice)
    document_id = _upload(client).json()["document_id"]
    created = client.post(f"/api/documents/{document_id}/translations").json()
    _content_list_boundaries(monkeypatch)
    raised = False

    def remove_published_file_then_raise(session):
        nonlocal raised
        completed = next((
            item for item in session.identity_map.values()
            if isinstance(item, TranslationVersion)
            and item.id == created["version"]["id"] and item.status == "done"
        ), None)
        if completed is not None and not raised:
            raised = True
            Path(completed.output_path).unlink()
            raise RuntimeError("connection lost after commit")

    event.listen(Session, "after_commit", remove_published_file_then_raise)
    try:
        asyncio.run(worker.run_document_task_async(created["task_id"]))
    finally:
        event.remove(Session, "after_commit", remove_published_file_then_raise)

    assert raised
    db_session.expire_all()
    task = db_session.get(TaskRecord, created["task_id"])
    version = db_session.get(TranslationVersion, created["version"]["id"])
    assert task.status == version.status == "error"
    assert task.done == task.total == 0
    assert task.error == version.error == "翻译结果发布校验失败，请重试"
    assert "connection" not in task.error
    assert not (
        library_env.outputs / "documents" / version.asset_id / version.id
    ).exists()


def test_docx_share_download_revoke_and_guessed_ids_are_404(
    db_session, library_env, monkeypatch,
):
    owner = _client(db_session, library_env.alice)
    document_id = _upload(owner).json()["document_id"]
    document = db_session.get(UserDocument, document_id)
    created = owner.post(f"/api/documents/{document_id}/translations").json()
    _content_list_boundaries(monkeypatch)
    asyncio.run(worker.run_document_task_async(created["task_id"]))
    db_session.expire_all()
    version = db_session.get(TranslationVersion, created["version"]["id"])
    owner.post(f"/api/documents/{document_id}/shares", data={"username": "bob"})
    bob = _client(db_session, library_env.bob)
    url = f"/api/documents/{document_id}/translations/{version.id}/download"
    assert bob.get(url).status_code == 200
    _client(db_session, library_env.alice).delete(f"/api/documents/{document_id}/shares/{library_env.bob.id}")
    assert _client(db_session, library_env.bob).get(url).status_code == 404
    assert _client(db_session, library_env.bob).get(f"/api/documents/{'f' * 32}").status_code == 404


def test_admin_share_represents_selected_owner_and_is_idempotent(db_session, library_env):
    owner = _client(db_session, library_env.alice)
    document_id = _upload(owner).json()["document_id"]
    document = db_session.get(UserDocument, document_id)
    admin = User(username="admin", display_name="Admin", is_admin=True)
    carol = User(username="carol", display_name="Carol", email="carol@example.invalid")
    bob_document = UserDocument(asset_id=document.asset_id, user_id=library_env.bob.id, filename="bob.docx")
    db_session.add_all((admin, carol, bob_document)); db_session.flush()
    db_session.add(DocumentGrant(
        asset_id=document.asset_id, grantee_id=carol.id, granted_by_id=library_env.bob.id,
    ))
    db_session.commit()

    admin_client = _client(db_session, admin)
    endpoint = f"/api/documents/{document_id}/shares"
    assert admin_client.post(endpoint, data={"username": "carol"}).status_code == 200
    db_session.commit()
    # Repeating the same representative share must not trip the unique grant key.
    assert admin_client.post(endpoint, data={"username": "carol"}).status_code == 200
    db_session.commit()
    grants = db_session.scalars(select(DocumentGrant).where(
        DocumentGrant.asset_id == document.asset_id, DocumentGrant.grantee_id == carol.id,
    )).all()
    assert {grant.granted_by_id for grant in grants} == {library_env.alice.id, library_env.bob.id}
    assert len([grant for grant in grants if grant.granted_by_id == library_env.alice.id]) == 1

    assert _client(db_session, library_env.alice).get(endpoint).json()["shares"] == [{
        "user_id": carol.id, "username": "carol", "display_name": "Carol",
        "created_at": db_session.scalar(select(DocumentGrant.created_at).where(
            DocumentGrant.asset_id == document.asset_id,
            DocumentGrant.grantee_id == carol.id,
            DocumentGrant.granted_by_id == library_env.alice.id,
        )).isoformat(),
    }]
    assert [item["user_id"] for item in _client(db_session, admin).get(endpoint).json()["shares"]] == [carol.id]
    assert admin_client.delete(f"{endpoint}/{carol.id}").status_code == 200
    db_session.commit()
    assert db_session.scalar(select(DocumentGrant).where(
        DocumentGrant.asset_id == document.asset_id,
        DocumentGrant.grantee_id == carol.id,
        DocumentGrant.granted_by_id == library_env.alice.id,
    )) is None
    assert db_session.scalar(select(DocumentGrant).where(
        DocumentGrant.asset_id == document.asset_id,
        DocumentGrant.grantee_id == carol.id,
        DocumentGrant.granted_by_id == library_env.bob.id,
    )) is not None
    audit = db_session.scalars(select(AuditEvent).where(AuditEvent.action.in_(("share", "share_revoke")))).all()
    assert all(event.actor_id == admin.id for event in audit)
    assert all("carol@example.invalid" not in json.dumps(event.metadata_json) for event in audit)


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


def test_every_pdf_translation_request_creates_a_fresh_version(db_session, library_env):
    client = _client(db_session, library_env.alice)
    document_id = _upload(client, name="source.pdf", payload=_pdf_bytes()).json()["document_id"]
    first = client.post(f"/api/documents/{document_id}/translations").json()
    second = client.post(f"/api/documents/{document_id}/translations").json()
    forced = client.post(f"/api/documents/{document_id}/translations?force=true").json()

    assert first["reused"] is second["reused"] is forced["reused"] is False
    assert len({first["version"]["id"], second["version"]["id"], forced["version"]["id"]}) == 3
    assert len({first["task_id"], second["task_id"], forced["task_id"]}) == 3
    actions = db_session.scalars(select(AuditEvent.action)).all()
    assert actions.count("translation_create") == 3
    assert "translation_reuse" not in actions


def test_soft_deleted_version_is_not_resurrected(db_session, library_env):
    client = _client(db_session, library_env.alice)
    document_id = _upload(client).json()["document_id"]
    first = client.post(f"/api/documents/{document_id}/translations").json()
    version = db_session.get(TranslationVersion, first["version"]["id"])
    version.status, version.deleted_at, version.error = "done", utcnow(), "old error"
    version.output_path, version.stats = "/old/private/output.docx", {"raw": "old"}
    db_session.commit()
    resurrected = client.post(f"/api/documents/{document_id}/translations")
    assert resurrected.status_code == 200 and not resurrected.json()["reused"]
    assert resurrected.json()["version"]["id"] != version.id
    db_session.expire_all(); current = db_session.get(TranslationVersion, version.id)
    assert current.status == "done" and current.deleted_at is not None
    assert current.output_path == "/old/private/output.docx"


def test_concurrent_translation_requests_create_independent_versions(tmp_path, monkeypatch):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'race.db'}", connect_args={"check_same_thread": False, "timeout": 10}
    )
    with engine.connect() as connection:
        connection.exec_driver_sql("PRAGMA journal_mode=WAL")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    with factory.begin() as db:
        user = User(username="race-user", display_name="Race")
        asset = Asset(sha256="9" * 64, size_bytes=10, suffix=".docx", storage_path=str(tmp_path / "source.docx"))
        db.add_all((user, asset)); db.flush()
        document = UserDocument(asset_id=asset.id, user_id=user.id, filename="race.docx")
        db.add(document); db.flush()
        user_id, document_id = user.id, document.id

    def db_dependency():
        with factory() as db:
            try:
                yield db
                db.commit()
            except Exception:
                db.rollback(); raise

    detached_user = User(id=user_id, username="race-user", display_name="Race")
    app.dependency_overrides[get_db] = db_dependency
    app.dependency_overrides[current_user] = lambda: detached_user
    cfg = {
        "base_url": "http://internal/v1", "model": "m", "temperature": 0.2,
        "json_mode": True, "use_mock": True,
        "model_profiles": {"translation_model": {"enabled": True, "base_url": "http://internal/v1", "model": "m"}},
    }
    monkeypatch.setattr(document_api.config_store, "get", lambda: cfg)
    enqueue_count = 0
    enqueue_lock = threading.Lock()
    def enqueue_once(*_args):
        nonlocal enqueue_count
        with enqueue_lock: enqueue_count += 1
        return "rq"
    monkeypatch.setattr(document_api, "enqueue", enqueue_once)
    barrier = threading.Barrier(2)

    def pause_competing_flush(session, _ctx, _instances):
        if session.bind is engine and any(isinstance(item, TranslationVersion) for item in session.new):
            barrier.wait(timeout=10)
    event.listen(Session, "before_flush", pause_competing_flush)
    responses = []
    errors = []
    def request():
        try:
            responses.append(TestClient(app).post(f"/api/documents/{document_id}/translations"))
        except Exception as exc:
            errors.append(exc)
    threads = [threading.Thread(target=request) for _ in range(2)]
    try:
        for thread in threads: thread.start()
        for thread in threads: thread.join(timeout=15)
    finally:
        event.remove(Session, "before_flush", pause_competing_flush)
        app.dependency_overrides.clear()
    assert not errors and all(not thread.is_alive() for thread in threads)
    assert sorted(response.status_code for response in responses) == [200, 200]
    assert [response.json()["reused"] for response in responses] == [False, False]
    assert len({response.json()["version"]["id"] for response in responses}) == 2
    assert len({response.json()["task_id"] for response in responses}) == 2
    with factory() as db:
        assert len(db.scalars(select(TranslationVersion)).all()) == 2
        assert len(db.scalars(select(TaskRecord)).all()) == 2
    assert enqueue_count == 2
    engine.dispose()


def test_version_api_never_exposes_paths_raw_errors_or_model_payloads(db_session, library_env):
    client = _client(db_session, library_env.alice)
    document_id = _upload(client).json()["document_id"]
    document = db_session.get(UserDocument, document_id)
    version = TranslationVersion(
        asset_id=document.asset_id, created_by_id=library_env.alice.id,
        signature="e" * 64, status="error", error="/private/api key=secret",
        output_path="/private/output.docx",
        stats={
            "total": 2, "export_error": "/private/render", "raw_response": "secret payload",
            "fallback_count": 1,
            "fallback_events": [{
                "service": "MinerU", "capability": "PDF结构解析", "fallback": "PyMuPDF",
                "message": "/private/api key=secret", "page": 0,
            }],
        },
    )
    db_session.add(version); db_session.commit()
    body = client.get(f"/api/documents/{document_id}").text
    assert '"total":2' in body
    assert '"fallback_count":1' in body
    assert '"fallback":"PyMuPDF"' in body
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
    assert client.get(f"/api/documents/{docx_id}/read/{version.id}").status_code == 404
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
    assert client.get(unified).status_code == client.get(legacy).status_code == 404
    first.status = "queued"; db_session.commit()
    assert client.get(unified).status_code == 409
    assert client.get(legacy).status_code == 404
    first.status = "done"
    first.deleted_at = utcnow(); db_session.commit()
    assert client.get(unified).status_code == client.get(legacy).status_code == 404
    first.deleted_at = None
    first_file.unlink(); outside = library_env.parsed / "outside.pdf"; outside.write_bytes(_pdf_bytes())
    first_file.symlink_to(outside); first.pdf_path = str(first_file); db_session.commit()
    assert client.get(unified).status_code == client.get(legacy).status_code == 404


def test_pdf_completion_requires_verified_package_manifest(db_session, library_env):
    client = _client(db_session, library_env.alice)
    response = client.post("/api/documents", files={"file": ("source.pdf", _pdf_bytes())})
    document = db_session.get(UserDocument, response.json()["document_id"])
    version = TranslationVersion(
        asset_id=document.asset_id, created_by_id=library_env.alice.id,
        signature="8" * 64, status="running",
    )
    task = TaskRecord(
        kind="document_translation", user_id=library_env.alice.id,
        document_id=document.id, version_id=version.id, status="running",
    )
    db_session.add_all((version, task)); db_session.commit()

    with pytest.raises(RuntimeError, match="manifest"):
        worker._finish_document_success(
            task.id, version.id,
            version_values={"package_manifest_path": "", "output_path": ""},
            result={"document_id": document.id, "version_id": version.id},
        )


def test_authenticated_complete_package_download_uses_verified_manifest(db_session, library_env):
    client = _client(db_session, library_env.alice)
    response = client.post("/api/documents", files={"file": ("source.pdf", _pdf_bytes())})
    document = db_session.get(UserDocument, response.json()["document_id"])
    source = Path(db_session.get(Asset, document.asset_id).storage_path)
    work = library_env.parsed / document.asset_id / "package-input"
    work.mkdir(parents=True)
    artifacts = {
        "source": source,
        "layout_pdf": work / "layout.pdf", "reader_pdf": work / "reader.pdf",
        "editable_docx": work / "translated.docx",
        "bilingual_web": work / "web/index.html",
        "images": work / "images/image-map.json",
        "translated_markdown": work / "translated.md",
    }
    artifacts["layout_pdf"].write_bytes(_pdf_bytes())
    artifacts["reader_pdf"].write_bytes(_pdf_bytes())
    Document().save(artifacts["editable_docx"])
    artifacts["bilingual_web"].parent.mkdir(); artifacts["bilingual_web"].write_text("<!doctype html>中文")
    artifacts["images"].parent.mkdir(); artifacts["images"].write_text('{"images":[]}')
    artifacts["translated_markdown"].write_text(
        "<!-- page:1 -->\n\n## 第 1 页\n\n流量计\n", encoding="utf-8",
    )
    package = build_package(PackageInput(
        source_name="source.pdf", source_root=library_env.data,
        artifacts=artifacts, quality={"status": "pass"}, versions={"workflow": "test"},
    ), work / "publish")
    version = TranslationVersion(
        asset_id=document.asset_id, created_by_id=library_env.alice.id,
        signature="9" * 64, status="done", output_path=str(package.zip_path),
        package_manifest_path=str(package.manifest), pdf_path=str(artifacts["layout_pdf"]),
        stats={"quality_level": "可靠", "package_verified": True},
    )
    db_session.add(version); db_session.commit()

    downloaded = client.get(f"/api/documents/{document.id}/exports/{version.id}/package")

    assert downloaded.status_code == 200
    assert downloaded.headers["content-type"] == "application/zip"
    assert downloaded.content.startswith(b"PK")

    markdown = client.get(f"/api/documents/{document.id}/exports/{version.id}/markdown")
    assert markdown.status_code == 200
    assert markdown.headers["content-type"].startswith("text/markdown")
    assert "流量计" in markdown.text
    assert "%E4%B8%AD%E6%96%87%E8%AF%91%E6%96%87.md" in markdown.headers["content-disposition"]

    detail = client.get(f"/api/documents/{document.id}").json()
    public_version = next(item for item in detail["versions"] if item["id"] == version.id)
    assert "translated_markdown" in public_version["artifact_roles"]
    reader = client.get(f"/documents/{document.id}/read/{version.id}")
    assert reader.status_code == 200
    assert f"/exports/{version.id}/markdown" in reader.text


def test_reader_exposes_asset_backed_table_preview_from_verified_package(
    db_session, library_env,
):
    client = _client(db_session, library_env.alice)
    response = client.post(
        "/api/documents", files={"file": ("source.pdf", _pdf_bytes())},
    )
    document = db_session.get(UserDocument, response.json()["document_id"])
    source = Path(db_session.get(Asset, document.asset_id).storage_path)
    work = library_env.parsed / document.asset_id / "table-preview"
    work.mkdir(parents=True)
    translated_ir = work / "translated_ir.json"
    DocumentIR(
        "mineru", "1", "a" * 64, 1, [PageIR(0, 100, 100, "parsed")],
        [BlockIR(
            "table-image", "table", 0, 0, [0, 0, 1000, 1000],
            asset_ref="assets/table.png", structured_content={"rows": []},
        )],
    ).save(translated_ir)
    artifacts = {
        "source": source,
        "layout_pdf": work / "layout.pdf", "reader_pdf": work / "reader.pdf",
        "editable_docx": work / "translated.docx",
        "bilingual_web": work / "web/index.html",
        "images": work / "images/image-map.json",
    }
    artifacts["layout_pdf"].write_bytes(_pdf_bytes())
    artifacts["reader_pdf"].write_bytes(_pdf_bytes())
    Document().save(artifacts["editable_docx"])
    artifacts["bilingual_web"].parent.mkdir()
    artifacts["bilingual_web"].write_text("<!doctype html>中文", encoding="utf-8")
    original = artifacts["images"].parent / "original" / "table.png"
    original.parent.mkdir(parents=True)
    original.write_bytes(b"asset-backed-table")
    artifacts["images"].write_text(json.dumps({
        "schema_version": 2,
        "images": [{
            "block_id": "table-image", "original": "original/table.png",
            "translated": "", "status": "ok",
        }],
    }), encoding="utf-8")
    package = build_package(PackageInput(
        source_name="source.pdf", source_root=library_env.data,
        artifacts=artifacts, quality={"status": "pass"}, versions={"workflow": "test"},
    ), work / "publish")
    version = TranslationVersion(
        asset_id=document.asset_id, created_by_id=library_env.alice.id,
        signature="d" * 64, status="done", translated_ir_path=str(translated_ir),
        output_path=str(package.zip_path), package_manifest_path=str(package.manifest),
        stats={"package_verified": True},
    )
    db_session.add(version)
    db_session.commit()

    payload = client.get(f"/api/documents/{document.id}/read/{version.id}").json()
    table = payload["blocks"][0]
    preview_url = table["structured_content"]["original_image_url"]

    assert table["type"] == "table"
    assert preview_url.endswith("/original/table.png")
    preview = client.get(preview_url)
    assert preview.status_code == 200
    assert preview.content == b"asset-backed-table"


def test_reader_hides_markdown_link_when_verified_package_has_no_markdown(
    db_session, library_env,
):
    client = _client(db_session, library_env.alice)
    response = client.post("/api/documents", files={"file": ("source.pdf", _pdf_bytes())})
    document = db_session.get(UserDocument, response.json()["document_id"])
    source = Path(db_session.get(Asset, document.asset_id).storage_path)
    work = library_env.parsed / document.asset_id / "package-without-markdown"
    work.mkdir(parents=True)
    artifacts = {
        "source": source,
        "layout_pdf": work / "layout.pdf", "reader_pdf": work / "reader.pdf",
        "editable_docx": work / "translated.docx",
        "bilingual_web": work / "web/index.html",
        "images": work / "images/image-map.json",
    }
    artifacts["layout_pdf"].write_bytes(_pdf_bytes())
    artifacts["reader_pdf"].write_bytes(_pdf_bytes())
    Document().save(artifacts["editable_docx"])
    artifacts["bilingual_web"].parent.mkdir()
    artifacts["bilingual_web"].write_text("<!doctype html>中文", encoding="utf-8")
    artifacts["images"].parent.mkdir()
    artifacts["images"].write_text('{"images":[]}', encoding="utf-8")
    package = build_package(PackageInput(
        source_name="source.pdf", source_root=library_env.data,
        artifacts=artifacts, quality={"status": "pass"}, versions={"workflow": "test"},
    ), work / "publish")
    version = TranslationVersion(
        asset_id=document.asset_id, created_by_id=library_env.alice.id,
        signature="a" * 64, status="done", output_path=str(package.zip_path),
        package_manifest_path=str(package.manifest), pdf_path=str(artifacts["layout_pdf"]),
        stats={"package_verified": True},
    )
    db_session.add(version)
    db_session.commit()

    reader = client.get(f"/documents/{document.id}/read/{version.id}")

    assert reader.status_code == 200
    assert f"/exports/{version.id}/markdown" not in reader.text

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
    monkeypatch.setattr(worker, "translate_ir", must_not_run)
    library_env.cfg["model_profiles"]["translation_model"]["model"] = "changed-after-queue"
    asyncio.run(worker.run_document_task_async(created["task_id"]))
    db_session.expire_all()
    task = db_session.get(TaskRecord, created["task_id"])
    version = db_session.get(TranslationVersion, created["version"]["id"])
    assert not called and task.status == version.status == "error"
    assert task.error == version.error == "配置已变化，请新建翻译版本"
    assert not (library_env.outputs / "documents" / version.asset_id / version.id).exists()


@pytest.mark.parametrize("suffix", [".docx", ".doc"])
def test_docx_signature_ignores_mineru_but_tracks_translation_model(
    library_env, suffix,
):
    asset = SimpleNamespace(suffix=suffix, sha256="a" * 64)
    initial_signature, initial_model, _glossary = (
        document_api._provisional_signature(asset)
    )

    library_env.cfg["model_profiles"]["mineru_api"] = {
        "enabled": True,
        "base_url": "http://changed-mineru.internal:7100",
        "backend": "hybrid-engine",
        "server_url": "",
        "timeout": 900,
        "concurrency": 4,
    }
    mineru_signature, mineru_model, _glossary = (
        document_api._provisional_signature(asset)
    )
    assert (mineru_signature, mineru_model) == (
        initial_signature, initial_model,
    )

    library_env.cfg["model_profiles"]["translation_model"]["model"] = (
        "changed-translation-model"
    )
    translated_signature, translated_model, _glossary = (
        document_api._provisional_signature(asset)
    )
    assert translated_signature != initial_signature
    assert translated_model != initial_model


def test_queued_docx_ignores_mineru_change_after_queue(
    db_session, library_env, monkeypatch,
):
    client = _client(db_session, library_env.alice)
    document_id = _upload(client).json()["document_id"]
    created = client.post(f"/api/documents/{document_id}/translations").json()
    _content_list_boundaries(monkeypatch)
    library_env.cfg["model_profiles"]["mineru_api"] = {
        "enabled": True,
        "base_url": "http://changed-mineru.internal:7100",
        "backend": "hybrid-engine",
        "server_url": "",
        "timeout": 900,
        "concurrency": 4,
    }

    asyncio.run(worker.run_document_task_async(created["task_id"]))
    db_session.expire_all()

    task = db_session.get(TaskRecord, created["task_id"])
    version = db_session.get(TranslationVersion, created["version"]["id"])
    assert task.status == version.status == "done"


def test_running_docx_uses_one_frozen_config_snapshot(db_session, library_env, monkeypatch):
    client = _client(db_session, library_env.alice)
    document_id = _upload(client).json()["document_id"]
    created = client.post(f"/api/documents/{document_id}/translations").json()
    observed = []
    _content_list_boundaries(monkeypatch)
    translate = worker.translate_content_list

    def inspect_config(*args, translator, **kwargs):
        observed.append(translator.model)
        library_env.cfg["model_profiles"]["translation_model"]["model"] = "mutated-during-run"
        observed.append(translator.model)
        return translate(*args, translator=translator, **kwargs)

    monkeypatch.setattr(worker, "translate_content_list", inspect_config)
    asyncio.run(worker.run_document_task_async(created["task_id"]))
    assert observed == ["translate-a", "translate-a"]


def _create_pdf_translation(client, db):
    document_id = client.post(
        "/api/documents", files={"file": ("source.pdf", _pdf_bytes())}
    ).json()["document_id"]
    created = client.post(f"/api/documents/{document_id}/translations").json()
    return document_id, created


@pytest.mark.parametrize("changed", ["translation", "mineru", "glossary"])
def test_queued_pdf_rejects_changed_snapshot(db_session, library_env, monkeypatch, changed):
    client = _client(db_session, library_env.alice)
    _document_id, created = _create_pdf_translation(client, db_session)
    glossary = {}
    monkeypatch.setattr(worker, "load_glossary", lambda: dict(glossary))
    called = False
    async def must_not_parse(*_args, **_kwargs):
        nonlocal called
        called = True
        raise AssertionError
    monkeypatch.setattr(worker, "build_document_ir", must_not_parse)
    if changed == "translation":
        library_env.cfg["model_profiles"]["translation_model"]["model"] = "changed-pdf-model"
    elif changed == "mineru":
        library_env.cfg["model_profiles"]["mineru_api"] = {
            "enabled": True,
            "base_url": "http://changed-mineru.internal:7100",
            "backend": "hybrid-engine",
            "server_url": "",
            "timeout": 900,
            "concurrency": 4,
        }
    else:
        glossary["flow meter"] = "流量计"
    asyncio.run(worker.run_document_task_async(created["task_id"]))
    db_session.expire_all()
    task = db_session.get(TaskRecord, created["task_id"])
    version = db_session.get(TranslationVersion, created["version"]["id"])
    assert not called and task.status == version.status == "error"
    assert task.error == "配置已变化，请新建翻译版本"


def test_each_pdf_version_reparses_in_its_own_directory_and_uses_pdf_translator(
    db_session, library_env, monkeypatch,
):
    client = _client(db_session, library_env.alice)
    document_id, first = _create_pdf_translation(client, db_session)
    second = client.post(f"/api/documents/{document_id}/translations").json()
    glossary_state = {}
    monkeypatch.setattr(worker, "load_glossary", lambda: dict(glossary_state))
    workflow_calls = []
    workflow_snapshots = []

    def fake_pdf_trans(_src, work_dir, cfg, *, progress, cancelled):
        work_dir = Path(work_dir)
        workflow_calls.append(work_dir)
        workflow_snapshots.append(cfg["model_profiles"]["translation_model"]["model"])
        assert "versions" in work_dir.parts
        assert not any(part.startswith("parse-") for part in work_dir.parts)
        if len(workflow_calls) == 1:
            library_env.cfg["model_profiles"]["translation_model"]["model"] = "mutated-live-model"
            glossary_state["flow meter"] = "实时术语变更"
        progress("翻译正文、表格和附属文本", 1, 1)
        assert not cancelled()
        return _pdf_trans_result(work_dir)

    async def must_not_use_local_translator(*_args, **_kwargs):
        raise AssertionError("PDF 不应调用本地文档翻译器")

    monkeypatch.setattr(worker, "run_pdf_translation", fake_pdf_trans)
    monkeypatch.setattr(worker, "translate_ir", must_not_use_local_translator)
    asyncio.run(worker.run_document_task_async(first["task_id"]))
    assert workflow_snapshots == ["translate-a"]
    library_env.cfg["model_profiles"]["translation_model"]["model"] = "translate-a"
    glossary_state.clear()
    asyncio.run(worker.run_document_task_async(second["task_id"]))
    db_session.expire_all()
    assert len(workflow_calls) == 2 and workflow_calls[0] != workflow_calls[1]
    assert first["version"]["id"] in workflow_calls[0].name
    assert second["version"]["id"] in workflow_calls[1].name
    assert db_session.get(TaskRecord, first["task_id"]).status == "done"
    assert db_session.get(TaskRecord, second["task_id"]).status == "done"
    for created in (first, second):
        version = db_session.get(TranslationVersion, created["version"]["id"])
        manifest = json.loads(Path(version.package_manifest_path).read_text(encoding="utf-8"))
        assert "translated_markdown" in {item["role"] for item in manifest["artifacts"]}
    first_version = db_session.get(TranslationVersion, first["version"]["id"])
    second_version = db_session.get(TranslationVersion, second["version"]["id"])
    assert first_version.stats["page_summary"] == {
        "total": 1, "parsed": [1], "partial": [], "failed": [],
    }
    assert first_version.stats["mineru_total_failure"] is False
    assert first_version.stats["no_effective_translation"] is False
    assert second_version.stats["page_summary"] == {
        "total": 1, "parsed": [1], "partial": [], "failed": [],
    }
    assert second_version.stats["mineru_total_failure"] is False
    assert second_version.stats["no_effective_translation"] is False


def test_pdf_cancellation_during_packaging_never_publishes_version(
    db_session, library_env, monkeypatch,
):
    client = _client(db_session, library_env.alice)
    _document_id, created = _create_pdf_translation(client, db_session)

    entered_packaging = threading.Event()
    release_packaging = threading.Event()
    real_build_package = worker.build_package

    def blocked_package(*args, **kwargs):
        entered_packaging.set()
        assert release_packaging.wait(timeout=10)
        return real_build_package(*args, **kwargs)

    monkeypatch.setattr(worker, "run_pdf_translation", lambda _src, work_dir, _cfg, **_kwargs: _pdf_trans_result(work_dir))
    monkeypatch.setattr(worker, "build_package", blocked_package)
    failures = []

    def run_worker():
        try:
            asyncio.run(worker.run_document_task_async(created["task_id"]))
        except BaseException as exc:
            failures.append(exc)

    thread = threading.Thread(target=run_worker)
    thread.start()
    assert entered_packaging.wait(timeout=10)
    with library_env.factory.begin() as cancellation_db:
        task = cancellation_db.get(TaskRecord, created["task_id"])
        task.cancel_requested = True
        task.stage = "正在停止…"
    release_packaging.set()
    thread.join(timeout=15)

    assert not thread.is_alive() and not failures
    db_session.expire_all()
    task = db_session.get(TaskRecord, created["task_id"])
    version = db_session.get(TranslationVersion, created["version"]["id"])
    final_dir = library_env.parsed / version.asset_id / "versions" / version.id
    assert task.status == version.status == "cancelled"
    assert task.stage == "已停止"
    assert not final_dir.exists()
    assert not list(final_dir.parent.glob(f".{version.id}.building-*"))


@pytest.mark.parametrize("failing_loader", ["config", "glossary"])
def test_post_claim_snapshot_loader_failure_never_leaves_running(db_session, library_env, monkeypatch, failing_loader):
    client = _client(db_session, library_env.alice)
    _document_id, created = _create_pdf_translation(client, db_session)
    if failing_loader == "config":
        monkeypatch.setattr(worker.config_store, "get", lambda: (_ for _ in ()).throw(RuntimeError("secret config path")))
    else:
        monkeypatch.setattr(worker, "load_glossary", lambda: (_ for _ in ()).throw(RuntimeError("secret glossary path")))
    asyncio.run(worker.run_document_task_async(created["task_id"]))
    db_session.expire_all()
    task = db_session.get(TaskRecord, created["task_id"])
    version = db_session.get(TranslationVersion, created["version"]["id"])
    assert task.status == version.status == "error"
    assert task.error == version.error == "PDF 翻译失败，请检查文件或模型配置后重试"


def test_pdf_error_is_redacted_and_done_version_repairs_running_task(db_session, library_env, monkeypatch, caplog):
    library_env.cfg["model_profiles"]["mineru_api"] = {
        "enabled": True,
        "base_url": "http://mineru.internal:7100",
        "api_key": "mineru-test-key",
        "backend": "hybrid-http-client",
        "server_url": "http://gpu.internal:8000",
        "timeout": 1800,
        "concurrency": 1,
    }
    library_env.cfg["model_profiles"]["translation_model"].update({
        "enabled": True,
        "timeout": 120,
        "concurrency": 2,
        "enable_thinking": False,
    })
    client = _client(db_session, library_env.alice)
    _document_id, created = _create_pdf_translation(client, db_session)

    def fail(*_args, **_kwargs):
        raise RuntimeError("postgres://secret /private/source.pdf api_key=top-secret")
    monkeypatch.setattr(worker, "run_pdf_translation", fail)
    with caplog.at_level("WARNING"):
        asyncio.run(worker.run_document_task_async(created["task_id"]))
    db_session.expire_all()
    task = db_session.get(TaskRecord, created["task_id"])
    version = db_session.get(TranslationVersion, created["version"]["id"])
    assert task.error == version.error == "PDF 翻译失败，请检查文件或模型配置后重试"
    assert "secret" not in caplog.text and "private" not in caplog.text

    version.status, version.error = "done", ""
    task.status, task.stage, task.error = "running", "half committed", "old"
    db_session.commit()
    asyncio.run(worker.run_document_task_async(task.id)); db_session.expire_all()
    repaired = db_session.get(TaskRecord, task.id)
    assert repaired.status == "done" and repaired.stage == "完成" and not repaired.error


@pytest.mark.parametrize("rq_state", ["finished", "missing"])
def test_reconcile_repairs_task_from_done_version_before_rq_state(
    db_session, library_env, monkeypatch, rq_state,
):
    client = _client(db_session, library_env.alice)
    document_id = _upload(client).json()["document_id"]
    document = db_session.get(UserDocument, document_id)
    output = library_env.outputs / "documents" / document.asset_id / "reconciled" / "translated.docx"
    output.parent.mkdir(parents=True)
    output.write_bytes(_docx_bytes("中文"))
    version = TranslationVersion(
        id=f"version-{rq_state}", asset_id=document.asset_id,
        created_by_id=library_env.alice.id, signature=("8" if rq_state == "finished" else "9") * 64,
        status="done", output_path=str(output), stats={"translated_segments": 1},
    )
    task = TaskRecord(
        id=f"task-{rq_state}", kind="document_translation",
        user_id=library_env.alice.id, document_id=document_id,
        version_id=version.id, status="running", stage="处理中", result={},
    )
    db_session.add_all((version, task)); db_session.commit()

    class FakeJob:
        def get_status(self, refresh=True):
            assert refresh is True
            return rq_state

    def fetch(*_args, **_kwargs):
        if rq_state == "missing":
            raise RuntimeError("missing")
        return FakeJob()

    import redis
    from rq.job import Job
    monkeypatch.setattr(task_queue, "settings", SimpleNamespace(
        use_inline_tasks=False, redis_url="redis://unused", task_queue="translations",
    ))
    monkeypatch.setattr(redis.Redis, "from_url", lambda *_args, **_kwargs: object())
    monkeypatch.setattr(Job, "fetch", fetch)

    assert task_queue.reconcile_rq_tasks() == 1
    db_session.expire_all()
    repaired = db_session.get(TaskRecord, task.id)
    assert repaired.status == "done" and repaired.stage == "完成"
    assert repaired.done == repaired.total == 1 and not repaired.error
    assert repaired.result == {
        "document_id": document_id,
        "version_id": version.id,
        "download_url": f"/api/documents/{document_id}/translations/{version.id}/download",
        "output_path": str(output),
    }
    assert "output_path" not in task_queue.public_task(repaired)["result"]
    assert task_queue.reconcile_rq_tasks() == 0


def test_reconcile_finishes_rq_finished_without_durable_completion_as_error(
    db_session, library_env, monkeypatch,
):
    client = _client(db_session, library_env.alice)
    document_id = _upload(client).json()["document_id"]
    document = db_session.get(UserDocument, document_id)
    version = TranslationVersion(
        id="version-finished-running", asset_id=document.asset_id,
        created_by_id=library_env.alice.id, signature="a" * 64, status="running",
    )
    task = TaskRecord(
        id="task-finished-running", kind="document_translation",
        user_id=library_env.alice.id, document_id=document_id,
        version_id=version.id, status="running", stage="处理中",
    )
    db_session.add_all((version, task)); db_session.commit()

    class FinishedJob:
        def get_status(self, refresh=True):
            return "finished"

    import redis
    from rq.job import Job
    monkeypatch.setattr(task_queue, "settings", SimpleNamespace(
        use_inline_tasks=False, redis_url="redis://unused", task_queue="translations",
    ))
    monkeypatch.setattr(redis.Redis, "from_url", lambda *_args, **_kwargs: object())
    monkeypatch.setattr(Job, "fetch", lambda *_args, **_kwargs: FinishedJob())

    assert task_queue.reconcile_rq_tasks() == 1
    db_session.expire_all()
    assert db_session.get(TaskRecord, task.id).status == "error"
    assert db_session.get(TranslationVersion, version.id).status == "error"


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
    calls = _content_list_boundaries(monkeypatch)
    asyncio.run(worker.run_document_task_async(created["task_id"]))
    db_session.expire_all()
    first_result = dict(db_session.get(TaskRecord, created["task_id"]).result)
    asyncio.run(worker.run_document_task_async(created["task_id"]))
    db_session.expire_all()
    assert calls.count("translation") == 1
    assert db_session.get(TaskRecord, created["task_id"]).result == first_result

    second = client.post(f"/api/documents/{document_id}/translations", params={"force": "true"}).json()
    task = db_session.get(TaskRecord, second["task_id"]); task.cancel_requested = True; db_session.commit()
    asyncio.run(worker.run_document_task_async(task.id)); db_session.expire_all()
    assert db_session.get(TaskRecord, task.id).status == "cancelled"

    third = client.post(f"/api/documents/{document_id}/translations", params={"force": "true"}).json()
    _content_list_boundaries(monkeypatch, fail_at="translation")
    asyncio.run(worker.run_document_task_async(third["task_id"])); db_session.expire_all()
    failed = db_session.get(TaskRecord, third["task_id"])
    assert failed.status == "error" and "private" not in failed.error and "secret" not in failed.error
    failed_version = db_session.get(TranslationVersion, third["version"]["id"])
    assert "private" not in failed_version.error and "secret" not in failed_version.error


def _purge_fixture(db, env):
    client = _client(db, env.alice)
    document_id = _upload(client, payload=_docx_bytes("Purge document")).json()["document_id"]
    document = db.get(UserDocument, document_id)
    asset = db.get(Asset, document.asset_id)
    root = env.outputs / "documents" / asset.id / "purge-version"
    root.mkdir(parents=True); output = root / "translated.docx"; output.write_bytes(_docx_bytes("Chinese"))
    version = TranslationVersion(
        id="purge-version", asset_id=asset.id, created_by_id=env.alice.id,
        signature="7" * 64, status="done", output_path=str(output), stats={"total": 1},
    )
    db.add(version); db.flush()
    task = TaskRecord(
        id="purge-task", kind="document_translation", user_id=env.alice.id,
        document_id=document.id, version_id=version.id, status="done",
        result={"output_path": str(output), "download_url": "/private/download"},
    )
    db.add(task)
    document.deleted_at = utcnow()
    asset.purge_after = utcnow() - timedelta(seconds=1)
    db.commit()
    return document, asset, version, task, output, Path(asset.storage_path)


def test_purge_commit_failure_restores_files_then_retry_clears_refs(db_session, library_env, monkeypatch):
    _document, asset, version, task, output, source = _purge_fixture(db_session, library_env)
    original_commit = db_session.commit
    monkeypatch.setattr(db_session, "commit", lambda: (_ for _ in ()).throw(RuntimeError("commit failed")))
    assert document_store.purge_expired_content(db_session) == 0
    assert source.is_file() and output.is_file()
    db_session.expire_all()
    assert db_session.get(Asset, asset.id).storage_path
    assert db_session.get(TranslationVersion, version.id).output_path

    monkeypatch.setattr(db_session, "commit", original_commit)
    assert document_store.purge_expired_content(db_session) == 1
    db_session.expire_all()
    cleared_asset = db_session.get(Asset, asset.id)
    cleared_version = db_session.get(TranslationVersion, version.id)
    cleared_task = db_session.get(TaskRecord, task.id)
    assert not source.exists() and not output.exists()
    assert not cleared_asset.storage_path and cleared_asset.purge_after is None
    assert cleared_version.status == "deleted" and not cleared_version.output_path
    assert cleared_task.result["download_ready"] is False and "output_path" not in cleared_task.result
    assert not db_session.scalars(select(StorageReference).where(
        StorageReference.owner_id.in_([asset.id, version.id, task.id])
    )).all()


def test_purge_uncertain_commit_keeps_committed_deletion(db_session, library_env, monkeypatch):
    _document, asset, version, task, output, source = _purge_fixture(db_session, library_env)
    asset_id, version_id, task_id = asset.id, version.id, task.id
    original_commit = db_session.commit

    def committed_then_raised():
        original_commit()
        raise RuntimeError("socket closed after commit")

    monkeypatch.setattr(db_session, "commit", committed_then_raised)
    assert document_store.purge_expired_content(db_session) == 1
    assert not source.exists() and not output.exists()
    tombstone = library_env.trash / "document-purge" / asset_id
    assert not tombstone.exists()

    with library_env.factory() as verification:
        cleared_asset = verification.get(Asset, asset_id)
        cleared_version = verification.get(TranslationVersion, version_id)
        cleared_task = verification.get(TaskRecord, task_id)
        assert not cleared_asset.storage_path and cleared_asset.purge_after is None
        assert cleared_version.status == "deleted" and not cleared_version.output_path
        assert cleared_task.result["download_ready"] is False


def test_purge_manifest_resumes_after_crash_and_tombstone_cleanup_retries(db_session, library_env, monkeypatch):
    _document, asset, version, _task, output, source = _purge_fixture(db_session, library_env)
    tombstone, _mappings = document_store._stage_asset_purge(asset)
    assert tombstone.is_dir() and not source.exists() and not output.exists()
    # Simulated process crash: DB still points to original paths; next sweep resumes manifest.
    assert document_store.purge_expired_content(db_session) == 1
    db_session.expire_all()
    assert not db_session.get(Asset, asset.id).storage_path
    assert not db_session.get(TranslationVersion, version.id).output_path

    # A committed purge may leave only a tombstone if final cleanup fails; the
    # next sweep removes it without needing the cleared asset as a candidate.
    tombstone.mkdir(parents=True, exist_ok=True); (tombstone / "leftover").write_text("x")
    original_rmtree = document_store.shutil.rmtree
    failed_once = True
    def fail_once(path, *args, **kwargs):
        nonlocal failed_once
        if failed_once and Path(path) == tombstone:
            failed_once = False
            raise OSError("busy")
        return original_rmtree(path, *args, **kwargs)
    monkeypatch.setattr(document_store.shutil, "rmtree", fail_once)
    document_store.purge_expired_content(db_session)
    assert tombstone.exists()
    document_store.purge_expired_content(db_session)
    assert not tombstone.exists()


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
    assert len(called) == 1 and result["translated"].is_file()
    assert "pure" not in result and "bilingual" not in result
