"""Persistent task records with optional Redis/RQ dispatch."""
from __future__ import annotations

from datetime import timezone

from sqlalchemy.orm import Session

from config import settings
from database import SessionLocal
from models import TaskRecord, TranslationVersion, new_id, utcnow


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


def update_task(task_id: str, *, status=None, stage=None, done=None, total=None, error=None, result=None) -> None:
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
            set_task_result(db, task, result)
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


def reconcile_rq_tasks() -> int:
    """Turn orphaned/failed RQ work into a safely retryable persistent task state."""
    if settings.use_inline_tasks:
        return 0
    try:
        from redis import Redis
        from rq.job import Job
        connection = Redis.from_url(settings.redis_url)
        with SessionLocal.begin() as db:
            tasks = db.query(TaskRecord).filter(TaskRecord.status.in_(["queued", "running"])).all()
            changed = 0
            for task in tasks:
                version = db.get(TranslationVersion, task.version_id) if task.version_id else None
                if version and version.status == "done":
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
                    task.status, task.stage, task.done, task.total = "done", "完成", 1, 1
                    task.error, task.cancel_requested = "", False
                    set_task_result(db, task, result)
                    changed += 1
                    continue
                try:
                    status = Job.fetch(task.id, connection=connection).get_status(refresh=True)
                except Exception:
                    status = "missing"
                if status in {"failed", "stopped", "canceled", "missing"}:
                    task.status, task.stage = "error", "任务中断，可安全重试"
                    task.error = "worker重启或队列任务丢失；原始文档和已缓存解析结果仍保留。"
                    if version and version.status in {"queued", "running"}:
                        version.status, version.error = "error", task.error
                    changed += 1
            return changed
    except Exception:
        return 0
