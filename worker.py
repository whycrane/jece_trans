"""RQ/inline worker entrypoints for durable document processing."""
from __future__ import annotations

import asyncio
import hashlib
import json
import shutil
import fcntl
from pathlib import Path

import config_store
from config import PARSE_DIR
from core.document_export import export_pdf
from core.document_ir import DocumentIR
from core.document_pipeline import build_document_ir
from core.versioned_translation import translate_ir
from database import SessionLocal
from models import Asset, TaskRecord, TranslationVersion
from task_queue import is_cancelled, update_task


async def run_document_task_async(task_id: str) -> None:
    with SessionLocal() as db:
        task = db.get(TaskRecord, task_id)
        if not task or not task.version_id:
            return
        version = db.get(TranslationVersion, task.version_id)
        asset = db.get(Asset, version.asset_id) if version else None
        if not version or not asset:
            update_task(task_id, status="error", error="文档或翻译版本不存在")
            return
        version_id, asset_id, document_id = version.id, asset.id, task.document_id
        src, source_hash = Path(asset.storage_path), asset.sha256
    cfg = config_store.get()
    parse_key = _parse_fingerprint(cfg)
    parse_dir = PARSE_DIR / asset_id / f"parse-{parse_key[:16]}"
    out_dir = PARSE_DIR / asset_id / "versions" / version_id
    out_dir.mkdir(parents=True, exist_ok=True)

    def progress(stage, done, total):
        update_task(task_id, status="running", stage=stage, done=done, total=total)

    try:
        update_task(task_id, status="running", stage="准备解析…")
        parse_dir.mkdir(parents=True, exist_ok=True)
        lock = (parse_dir / ".lock").open("a+b")
        await asyncio.to_thread(fcntl.flock, lock.fileno(), fcntl.LOCK_EX)
        try:
            cached = parse_dir / "document_ir.json"
            if cached.is_file():
                progress("复用已有解析结果…", 1, 1)
                ir = DocumentIR.load(cached)
            else:
                ir = await build_document_ir(src, parse_dir, source_hash, cfg, progress, lambda: is_cancelled(task_id))
        finally:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
            lock.close()
        if is_cancelled(task_id):
            raise asyncio.CancelledError
        if (parse_dir / "assets").is_dir():
            shutil.copytree(parse_dir / "assets", out_dir / "assets", dirs_exist_ok=True)
        translated, stats = await translate_ir(
            ir, progress, lambda: is_cancelled(task_id), out_dir / "raw_responses"
        )
        ir_path = parse_dir / "document_ir.json"
        translated_path = out_dir / "translated_ir.json"
        translated.save(translated_path)
        update_task(task_id, status="running", stage="生成中文PDF…", done=0, total=0)
        pdf_path = ""
        try:
            pdf_path = str(await asyncio.to_thread(export_pdf, translated, out_dir, out_dir / "translated.pdf"))
        except Exception as export_err:
            stats["export_error"] = str(export_err)
        with SessionLocal.begin() as db:
            version = db.get(TranslationVersion, version_id)
            if version:
                version.status = "done"
                version.parser_version = f"{ir.parser_name}:{ir.parser_version}"
                version.ir_path = str(ir_path)
                version.translated_ir_path = str(translated_path)
                version.pdf_path = pdf_path
                version.stats = stats
        update_task(task_id, status="done", stage="完成（PDF导出失败，仍可网页阅读）" if stats.get("export_error") else "完成", done=1, total=1,
                    result={"document_id": document_id, "version_id": version_id})
    except asyncio.CancelledError:
        with SessionLocal.begin() as db:
            version = db.get(TranslationVersion, version_id)
            if version:
                version.status = "cancelled"
        update_task(task_id, status="cancelled", stage="已停止")
    except Exception as err:
        with SessionLocal.begin() as db:
            version = db.get(TranslationVersion, version_id)
            if version:
                version.status = "error"
                version.error = str(err)
        update_task(task_id, status="error", stage="失败", error=str(err))


def run_document_task(task_id: str) -> None:
    asyncio.run(run_document_task_async(task_id))


def _parse_fingerprint(cfg: dict) -> str:
    roles = ("mineru_api", "mineru_vlm", "paddle_ocr_vl", "unlimited_ocr", "vision_review_model")
    profiles = cfg.get("model_profiles") or {}
    safe = {role: {k: v for k, v in (profiles.get(role) or {}).items() if k != "api_key"} for role in roles}
    return hashlib.sha256(json.dumps(safe, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
