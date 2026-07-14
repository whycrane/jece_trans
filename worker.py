"""RQ/inline worker entrypoints for durable document processing."""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import shutil
import fcntl
from pathlib import Path

from sqlalchemy import update

import config_store
from config import DATA_DIR, OUTPUT_DIR, PARSE_DIR
from core.engineering_context import DOMAIN_OVERRIDE_PROFILES
from core.engineering_excel_translator import DefaultEngineeringServices, translate_engineering_excel
from core.document_export import export_pdf
from core.document_ir import DocumentIR
from core.document_pipeline import build_document_ir
from core.versioned_translation import translate_ir
from database import SessionLocal
from models import Asset, AuditEvent, TaskRecord, TranslationVersion, utcnow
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


class _OverrideEngineeringServices:
    """Force only domain detection while retaining the standard service surface."""

    def __init__(self, delegate: DefaultEngineeringServices, override: str) -> None:
        self._delegate = delegate
        self._profile = DOMAIN_OVERRIDE_PROFILES[override]

    async def detect_domain(self, _samples):
        return self._profile

    def __getattr__(self, name):
        return getattr(self._delegate, name)


def _worker_data_path(value: object, root: Path) -> Path:
    if not isinstance(value, str) or not value:
        raise ValueError("工程 Excel 任务缺少受控输入路径")
    unresolved = DATA_DIR / value
    current = DATA_DIR
    for part in Path(value).parts:
        current = current / part
        if current.is_symlink():
            raise ValueError("工程 Excel 任务输入路径无效")
    path = unresolved.resolve(strict=True)
    path.relative_to(root.resolve())
    if not path.is_file() or unresolved.is_symlink():
        raise ValueError("工程 Excel 任务输入路径无效")
    return path


def _claim_engineering_task(task_id: str) -> dict | None:
    """Atomically claim one queued delivery; duplicate RQ deliveries become no-ops."""
    with SessionLocal.begin() as db:
        task = db.get(TaskRecord, task_id)
        if not task or task.kind != "engineering_excel":
            return None
        if task.cancel_requested and task.status == "queued":
            task.status, task.stage = "cancelled", "已停止"
            return None
        claimed = db.execute(
            update(TaskRecord)
            .where(
                TaskRecord.id == task_id,
                TaskRecord.kind == "engineering_excel",
                TaskRecord.status == "queued",
                TaskRecord.cancel_requested.is_(False),
            )
            .values(status="running", stage="准备工程 Excel 翻译…", updated_at=utcnow())
        ).rowcount
        if claimed != 1:
            return None
        db.flush()
        task = db.get(TaskRecord, task_id)
        return dict(task.result or {})


def _report_summary(report: dict) -> dict:
    """Whitelisted result fields; source strings, prompts and credentials stay out."""
    integer_fields = (
        "total_text_cells", "translated_cells", "skipped_cells", "failed_cells",
        "low_confidence_cell_count", "skipped_formula_cells", "protected_token_count",
        "preexisting_error_cells", "drawing_parts",
    )
    summary = {
        key: report[key]
        for key in integer_fields
        if type(report.get(key)) is int and report[key] >= 0
    }
    render = report.get("render_check") if isinstance(report.get("render_check"), dict) else {}
    summary["render_check"] = {
        key: render[key] for key in ("status", "pages", "reason")
        if key in render and isinstance(render[key], (str, int, float, bool))
    }
    term_plan = report.get("term_plan") if isinstance(report.get("term_plan"), dict) else {}
    summary["term_plan"] = {
        key: term_plan[key]
        for key in ("term_count", "active_term_count", "conflict_count")
        if type(term_plan.get(key)) is int and term_plan[key] >= 0
    }
    return summary


def _audit_engineering_task(task_id: str, action: str) -> None:
    try:
        with SessionLocal.begin() as db:
            task = db.get(TaskRecord, task_id)
            if task and task.kind == "engineering_excel":
                db.add(AuditEvent(
                    actor_id=None, action=action, target_user_id=task.user_id,
                    metadata_json={"task_id": task.id},
                ))
    except Exception:
        logging.getLogger("uvicorn.error").warning(
            "工程 Excel 审计写入失败 task_id=%s action=%s", task_id, action
        )


async def run_engineering_excel_task_async(task_id: str) -> None:
    seed = _claim_engineering_task(task_id)
    if seed is None:
        return
    output_dir = OUTPUT_DIR / task_id
    output = output_dir / "translated.xlsx"
    report_path = output_dir / "quality-report.json"
    render_dir = output_dir / "render-check"

    def progress(stage: str, done: int, total: int) -> None:
        update_task(task_id, status="running", stage=stage, done=done, total=total)

    try:
        source = _worker_data_path(seed.get("upload_path"), Path(DATA_DIR) / "uploads")
        override = seed.get("domain_override")
        if override is not None and override not in DOMAIN_OVERRIDE_PROFILES:
            raise ValueError("工程 Excel 专业覆盖值无效")
        output_dir.mkdir(parents=True, exist_ok=True)
        render_dir.mkdir(parents=True, exist_ok=True)
        base_services = DefaultEngineeringServices(session_factory=SessionLocal)
        services = _OverrideEngineeringServices(base_services, override) if override else base_services
        result = await translate_engineering_excel(
            source,
            output,
            report_path=report_path,
            services=services,
            progress=progress,
            cancelled=lambda: is_cancelled(task_id),
        )
        summary = _report_summary(result.report)
        render_summary = summary.get("render_check", {})
        render_summary_path = render_dir / "summary.json"
        try:
            render_summary_path.write_text(
                json.dumps(render_summary, ensure_ascii=False, indent=2), encoding="utf-8"
            )
        except OSError:
            # The quality report already carries the render result; failure to
            # create this convenience copy must not invalidate committed output.
            render_summary_path = None
        domain = result.report.get("domain") if isinstance(result.report.get("domain"), dict) else {}
        safe_domain = {
            key: domain[key] for key in (
                "industry", "disciplines", "document_type", "subdomains", "confidence",
                "evidence_count", "prompt_profile",
            ) if key in domain and isinstance(domain[key], (str, int, float, bool, list))
        }
        final = {
            "original_filename": seed.get("original_filename", "workbook.xlsx"),
            "upload_path": seed.get("upload_path"),
            "output_path": output.resolve().relative_to(DATA_DIR.resolve()).as_posix(),
            "report_path": report_path.resolve().relative_to(DATA_DIR.resolve()).as_posix(),
            "expires_at": seed.get("expires_at"),
            "domain_override": override,
            "client_upload_id": seed.get("client_upload_id"),
            "domain": safe_domain,
            "report_summary": summary,
        }
        if render_summary_path is not None:
            final["render_check_path"] = render_summary_path.resolve().relative_to(DATA_DIR.resolve()).as_posix()
        # A cancellation after the translator's publication commit must not hide a
        # valid deliverable.  The translator owns that exact commit boundary.
        update_task(
            task_id, status="done", stage="完成", done=1, total=1, error="", result=final
        )
        _audit_engineering_task(task_id, "engineering_excel_complete")
    except asyncio.CancelledError:
        shutil.rmtree(output_dir, ignore_errors=True)
        update_task(task_id, status="cancelled", stage="已停止", error="")
        _audit_engineering_task(task_id, "engineering_excel_cancelled")
    except Exception as err:
        shutil.rmtree(output_dir, ignore_errors=True)
        logging.getLogger("uvicorn.error").warning(
            "工程 Excel 任务失败 task_id=%s error_type=%s", task_id, type(err).__name__
        )
        update_task(
            task_id, status="error", stage="失败",
            error="工程 Excel 翻译失败，请联系管理员核查服务状态",
            result={
                "original_filename": seed.get("original_filename", "workbook.xlsx"),
                "upload_path": seed.get("upload_path"),
                "expires_at": seed.get("expires_at"),
                "domain_override": seed.get("domain_override"),
                "client_upload_id": seed.get("client_upload_id"),
            },
        )
        _audit_engineering_task(task_id, "engineering_excel_failed")


def run_engineering_excel_task(task_id: str) -> None:
    asyncio.run(run_engineering_excel_task_async(task_id))


def _parse_fingerprint(cfg: dict) -> str:
    roles = ("mineru_api", "mineru_vlm", "paddle_ocr_vl", "unlimited_ocr", "vision_review_model")
    profiles = cfg.get("model_profiles") or {}
    safe = {role: {k: v for k, v in (profiles.get(role) or {}).items() if k != "api_key"} for role in roles}
    return hashlib.sha256(json.dumps(safe, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
