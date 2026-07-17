"""Persistent task records with optional Redis/RQ dispatch."""
from __future__ import annotations

import json
import logging
import re
from datetime import timezone
from pathlib import Path

from sqlalchemy.orm import Session

from config import DATA_DIR, OUTPUT_DIR, settings
from database import SessionLocal
from models import TaskRecord, TranslationVersion, new_id, utcnow

logger = logging.getLogger(__name__)


_PUBLIC_FALLBACK_FIELDS = ("service", "capability", "fallback", "page")


def _public_fallback_events(value) -> list[dict]:
    if not isinstance(value, list):
        return []
    return [
        {
            key: event[key]
            for key in _PUBLIC_FALLBACK_FIELDS
            if key in event and isinstance(event[key], (str, int))
        }
        for event in value[:100]
        if isinstance(event, dict)
    ]


def set_task_result(db: Session, task: TaskRecord, result: dict | None) -> None:
    """Central assignment API; before_flush guarantees indexed refs stay in sync."""
    task.result = dict(result or {})
    db.add(task)


def create_task(db: Session, *, kind: str, user_id: str, document_id=None, version_id=None) -> TaskRecord:
    task = TaskRecord(
        id=new_id(), kind=kind, user_id=user_id, document_id=document_id, version_id=version_id,
        status="queued", stage="排队中…",
    )
    db.add(task)
    db.flush()
    return task


def update_task(
    task_id: str, *, status=None, stage=None, done=None, total=None, error=None,
    result=None, merge_result: bool = False,
) -> None:
    with SessionLocal.begin() as db:
        task = db.get(TaskRecord, task_id)
        if not task:
            return
        if status is not None:
            task.status = status
        if stage is not None:
            task.stage = stage
        if done is not None:
            task.done = done
        if total is not None:
            task.total = total
        if error is not None:
            task.error = error
        if result is not None:
            payload = dict(result or {})
            if merge_result:
                payload = {**dict(task.result or {}), **payload}
            set_task_result(db, task, payload)
        task.updated_at = utcnow()


def is_cancelled(task_id: str) -> bool:
    with SessionLocal() as db:
        task = db.get(TaskRecord, task_id)
        return bool(task and task.cancel_requested)


def request_cancel(db: Session, task: TaskRecord) -> None:
    if task.status in {"queued", "running"}:
        task.cancel_requested = True
        task.stage = "正在停止…"


def public_task(task: TaskRecord) -> dict:
    total = task.total or 0
    percent = int(task.done / total * 100) if total else (100 if task.status == "done" else 0)
    result = dict(task.result or {})
    if task.kind == "document_translation" and "fallback_events" in result:
        result["fallback_events"] = _public_fallback_events(result["fallback_events"])
    if task.kind in {"engineering_excel", "document_translation"}:
        # Storage locations are server implementation details.  Clients use the
        # authenticated download/report routes and never receive filesystem paths.
        for key in (
            "upload_path", "output_path", "report_path", "render_check_path",
            "render_summary_path", "config_fingerprint",
        ):
            result.pop(key, None)
    created_at = task.created_at
    if created_at is not None and created_at.tzinfo is None:
        created_at = created_at.replace(tzinfo=timezone.utc)
    return {
        "id": task.id, "kind": task.kind, "status": task.status, "stage": task.stage,
        "done": task.done, "total": total, "percent": percent, "error": task.error,
        "cancel_requested": bool(task.cancel_requested),
        "result": result, "document_id": task.document_id, "version_id": task.version_id,
        "created_at": created_at.isoformat() if created_at else None,
    }


def enqueue(task_id: str, function_path: str, *args) -> str:
    """Enqueue a worker call. Inline execution is handled by the FastAPI caller."""
    if settings.use_inline_tasks:
        return "inline"
    from redis import Redis
    from rq import Queue

    queue = Queue(settings.task_queue, connection=Redis.from_url(settings.redis_url))
    queue.enqueue(function_path, task_id, *args, job_id=task_id, job_timeout="6h")
    return "rq"


def _repair_engineering_output(task: TaskRecord) -> dict | None:
    """Validate only the deterministic publish names below this task's output root."""
    if re.fullmatch(r"[0-9a-f]{32}", task.id or "") is None:
        return None
    # OUTPUT_DIR itself must remain inside DATA_DIR; never repair from a
    # redirected deployment path or a symlinked task ancestor.
    try:
        output_base = OUTPUT_DIR.resolve(strict=True)
        output_base.relative_to(DATA_DIR.resolve(strict=True))
    except (OSError, ValueError):
        return None
    raw_root = OUTPUT_DIR / task.id
    if raw_root.is_symlink() or any(parent.is_symlink() for parent in (OUTPUT_DIR, raw_root)):
        return None
    root = raw_root.resolve()
    output, report = root / "translated.xlsx", root / "quality-report.json"
    try:
        for candidate in (output, report):
            # ``resolve`` alone would bless a leaf symlink that points back into
            # this directory. Published artifacts must be ordinary files.
            if candidate.is_symlink() or candidate.resolve().parent != root or not candidate.is_file():
                return None
        # Opening the archive rejects an incomplete/garbled publication without
        # accepting a worker-controlled arbitrary path.
        from core.ooxml_excel import scan_workbook
        scan_workbook(output)
        payload = json.loads(report.read_text(encoding="utf-8"))
        if not isinstance(payload, dict) or _contains_credential_key(payload):
            return None
        required = ("total_text_cells", "translated_cells", "skipped_cells", "failed_cells")
        if any(type(payload.get(key)) is not int or payload[key] < 0 for key in required):
            return None
    except (OSError, ValueError, json.JSONDecodeError):
        return None
    seed = task.result if isinstance(task.result, dict) else {}
    summary = {key: value for key, value in payload.items()
               if key in {"total_text_cells", "translated_cells", "skipped_cells", "failed_cells"}
               and type(value) is int and value >= 0}
    return {
        "original_filename": seed.get("original_filename", "workbook.xlsx"),
        "upload_path": seed.get("upload_path"),
        "expires_at": seed.get("expires_at"),
        "domain_override": seed.get("domain_override"),
        "client_upload_id": seed.get("client_upload_id"),
        "config_fingerprint": seed.get("config_fingerprint"),
        "output_path": output.relative_to(DATA_DIR.resolve()).as_posix(),
        "report_path": report.relative_to(DATA_DIR.resolve()).as_posix(),
        "report_summary": summary,
    }


def _contains_credential_key(value) -> bool:
    if isinstance(value, dict):
        return any(
            _is_credential_key(key)
            or _contains_credential_key(item)
            for key, item in value.items()
        )
    if isinstance(value, list):
        return any(_contains_credential_key(item) for item in value)
    return False


def _is_credential_key(key) -> bool:
    """Match credential field names across common casing and separator styles."""
    raw = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", str(key))
    parts = tuple(part for part in re.split(r"[^a-z0-9]+", raw.casefold()) if part)
    normalized = "".join(parts)
    if normalized in {
        "apikey", "accesstoken", "clientsecret", "authorization", "credential",
        "credentials", "password", "secret", "token",
    }:
        return True
    # Preserve harmless metrics such as ``token_count`` while rejecting named
    # secret-bearing fields (for example ``service_secret_value``). Compound
    # credential names can appear within a longer metadata field name.
    pairs = set(zip(parts, parts[1:]))
    return (
        ("api", "key") in pairs
        or ("access", "token") in pairs
        or ("client", "secret") in pairs
        or any(part in {"password", "secret", "credential", "credentials", "authorization"} for part in parts)
    )


def reconcile_rq_tasks() -> int:
    """Turn orphaned/failed RQ work into a safely retryable persistent task state."""
    if settings.use_inline_tasks:
        return 0
    try:
        from redis import Redis
        from rq.job import Job
        connection = Redis.from_url(settings.redis_url)
        with SessionLocal.begin() as db:
            tasks = db.query(TaskRecord).filter(
                TaskRecord.status.in_(["queued", "running", "done"])
            ).all()
            changed = 0
            for task in tasks:
                version = db.get(TranslationVersion, task.version_id) if task.version_id else None
                if task.kind == "document_translation" and version and version.status == "done":
                    published_paths = [
                        Path(value) for value in (
                            version.ir_path, version.translated_ir_path,
                            version.pdf_path, version.output_path,
                        ) if value
                    ]
                    if published_paths and all(path.is_file() for path in published_paths):
                        result = {
                            "document_id": task.document_id,
                            "version_id": version.id,
                        }
                        if task.document_id and (version.output_path or version.pdf_path):
                            result["download_url"] = (
                                f"/api/documents/{task.document_id}/translations/{version.id}/download"
                            )
                        if version.output_path:
                            result["output_path"] = version.output_path
                        current = task.result if isinstance(task.result, dict) else {}
                        result_matches = (
                            current.get("document_id") == task.document_id
                            and current.get("version_id") == version.id
                            and (
                                not version.output_path
                                or current.get("output_path") == version.output_path
                            )
                        )
                        if task.status != "done" or not result_matches:
                            task.status, task.stage, task.done, task.total = "done", "完成", 1, 1
                            task.error, task.cancel_requested = "", False
                            set_task_result(db, task, result)
                            changed += 1
                    else:
                        public_error = "翻译结果发布校验失败，请重试"
                        for field in ("ir_path", "translated_ir_path", "pdf_path", "output_path"):
                            value = getattr(version, field, "")
                            if value and not Path(value).is_file():
                                setattr(version, field, "")
                        version.status, version.error = "error", public_error
                        task.status, task.stage, task.error = "error", "失败", public_error
                        task.done, task.total, task.cancel_requested = 0, 0, False
                        set_task_result(db, task, {
                            "document_id": task.document_id, "version_id": version.id,
                        })
                        changed += 1
                    continue
                if task.status == "done":
                    continue
                try:
                    status = Job.fetch(task.id, connection=connection).get_status(refresh=True)
                except Exception:
                    status = "missing"
                if status in {"finished", "failed", "stopped", "canceled", "missing"}:
                    if task.kind == "engineering_excel":
                        repaired = _repair_engineering_output(task)
                        if repaired is not None:
                            task.status, task.stage, task.done, task.total = "done", "完成", 1, 1
                            task.error, task.cancel_requested = "", False
                            set_task_result(db, task, repaired)
                            changed += 1
                            continue
                    task.status, task.stage = "error", "任务中断，可安全重试"
                    task.error = (
                        "worker已结束但翻译结果未完成；原始文档和中间产物仍保留，可安全重试。"
                        if status == "finished"
                        else "worker重启或队列任务丢失；原始文档和已缓存解析结果仍保留。"
                    )
                    if version and version.status in {"queued", "running"}:
                        version.status, version.error = "error", task.error
                    changed += 1
            return changed
    except Exception as err:
        logger.exception("RQ任务对账失败 type=%s", type(err).__name__)
        return 0
