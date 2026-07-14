"""Authenticated, persistent engineering-Excel task API."""
from __future__ import annotations

import asyncio
import os
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from fastapi import APIRouter, BackgroundTasks, Depends, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from auth import current_admin, current_user
from config import DATA_DIR, OUTPUT_DIR, UPLOAD_DIR, settings
from core.engineering_context import DOMAIN_OVERRIDE_PROFILES
from core.ooxml_excel import scan_workbook
from database import SessionLocal, get_db
from models import AuditEvent, TaskRecord, User, new_id, utcnow
from task_queue import enqueue, public_task, request_cancel
from worker import run_engineering_excel_task_async


router = APIRouter()
_TERMINAL = {"done", "error", "cancelled"}
_HIDDEN = {"deleted", "expired"}
_CHUNK = 1024 * 1024


def _safe_filename(value: str | None) -> str:
    name = Path((value or "workbook.xlsx").replace("\\", "/")).name
    name = "".join(ch for ch in name if ch >= " " and ch not in {"\x7f", "\x00"}).strip()
    return (name or "workbook.xlsx")[:240]


def _relative(path: Path) -> str:
    return path.resolve().relative_to(DATA_DIR.resolve()).as_posix()


def _controlled_path(value: Any, root: Path, *, file_only: bool = True) -> Path:
    if not isinstance(value, str) or not value:
        raise HTTPException(404, "结果不存在")
    unresolved = DATA_DIR / value
    candidate = unresolved.resolve(strict=False)
    base = root.resolve()
    try:
        candidate.relative_to(base)
    except ValueError as err:
        raise HTTPException(404, "结果不存在") from err
    current = DATA_DIR
    has_symlink = False
    for part in Path(value).parts:
        current = current / part
        if current.is_symlink():
            has_symlink = True
            break
    if has_symlink or not candidate.exists() or (file_only and not candidate.is_file()):
        raise HTTPException(404, "结果不存在")
    # resolve() above catches a symlinked parent escaping the controlled root.
    return candidate


def _task_output_root(task_id: str) -> Path:
    return OUTPUT_DIR / task_id


def require_owned_task(db: Session, user: User, task_id: str, *, include_hidden: bool = False) -> TaskRecord:
    task = db.get(TaskRecord, task_id)
    if (
        not task
        or task.kind != "engineering_excel"
        or (task.user_id != user.id and not user.is_admin)
        or (not include_hidden and task.status in _HIDDEN)
    ):
        raise HTTPException(404, "任务不存在")
    return task


async def _stream_upload(upload: UploadFile, destination: Path) -> int:
    limit = settings.max_upload_mb * 1024 * 1024
    # The OOXML scanner deliberately rejects non-XLSX suffixes, while the dot
    # prefix keeps an incomplete upload out of normal task discovery.
    temporary = destination.with_name(f".{destination.stem}.upload.xlsx")
    total = 0
    try:
        with temporary.open("xb") as handle:
            while True:
                chunk = await upload.read(_CHUNK)
                if not chunk:
                    break
                total += len(chunk)
                if total > limit:
                    raise HTTPException(
                        413, f"文件超过 {settings.max_upload_mb} MB 上限，请压缩后上传。"
                    )
                handle.write(chunk)
            handle.flush()
            os.fsync(handle.fileno())
        if not total:
            raise HTTPException(400, "上传文件为空")
        await asyncio.to_thread(scan_workbook, temporary)
        os.replace(temporary, destination)
        return total
    except HTTPException:
        temporary.unlink(missing_ok=True)
        destination.unlink(missing_ok=True)
        raise
    except Exception as err:
        temporary.unlink(missing_ok=True)
        destination.unlink(missing_ok=True)
        raise HTTPException(400, "文件不是有效且受支持的 XLSX 工作簿") from err
    finally:
        await upload.close()


@router.post("/api/engineering-excel")
async def upload_engineering_excel(
    background: BackgroundTasks,
    file: UploadFile = File(...),
    domain_override: str | None = Form(None),
    db: Session = Depends(get_db),
    user: User = Depends(current_user),
):
    filename = _safe_filename(file.filename)
    if Path(filename).suffix.lower() != ".xlsx":
        raise HTTPException(400, "请上传 .xlsx 文件")
    override = (domain_override or "").strip()
    if override and override not in DOMAIN_OVERRIDE_PROFILES:
        raise HTTPException(400, "专业覆盖值无效")

    task_id = new_id()
    upload_path = UPLOAD_DIR / f"{task_id}.xlsx"
    size = await _stream_upload(file, upload_path)
    expires_at = utcnow() + timedelta(hours=settings.clean_retention_hours)
    task = TaskRecord(
        id=task_id, kind="engineering_excel", user_id=user.id,
        status="queued", stage="排队中…",
    )
    db.add(task)
    task.result = {
        "original_filename": filename,
        "upload_path": _relative(upload_path),
        "expires_at": expires_at.isoformat(),
        "domain_override": override or None,
    }
    db.add(AuditEvent(
        actor_id=user.id,
        action="engineering_excel_upload",
        metadata_json={"task_id": task.id, "filename": filename, "size_bytes": size},
    ))
    if override:
        db.add(AuditEvent(
            actor_id=user.id,
            action="engineering_domain_override",
            metadata_json={"task_id": task.id, "domain_override": override},
        ))
    # A separate worker can consume immediately, so the record must be durable first.
    try:
        db.commit()
    except Exception:
        upload_path.unlink(missing_ok=True)
        raise
    try:
        mode = enqueue(task.id, "worker.run_engineering_excel_task")
    except Exception as err:
        upload_path.unlink(missing_ok=True)
        task.status, task.stage = "error", "入队失败"
        task.error = "任务队列暂时不可用，请稍后重试"
        task.result = {
            "original_filename": filename,
            "expires_at": expires_at.isoformat(),
            "domain_override": override or None,
        }
        db.add(AuditEvent(
            actor_id=user.id, action="engineering_excel_enqueue_failed",
            metadata_json={"task_id": task.id},
        ))
        db.commit()
        raise HTTPException(503, "任务队列不可用，请稍后重试") from err
    if mode == "inline":
        background.add_task(run_engineering_excel_task_async, task.id)
    return {"task_id": task.id, "task": public_task(task)}


@router.get("/api/engineering-excel/tasks")
async def list_engineering_excel_tasks(
    db: Session = Depends(get_db), user: User = Depends(current_user),
):
    query = select(TaskRecord).where(
        TaskRecord.kind == "engineering_excel", TaskRecord.status.notin_(_HIDDEN)
    )
    if not user.is_admin:
        query = query.where(TaskRecord.user_id == user.id)
    tasks = db.scalars(query.order_by(TaskRecord.created_at.desc()).limit(200)).all()
    return {"tasks": [public_task(task) for task in tasks]}


@router.get("/api/engineering-excel/tasks/{task_id}")
async def engineering_excel_task(
    task_id: str, db: Session = Depends(get_db), user: User = Depends(current_user),
):
    return public_task(require_owned_task(db, user, task_id))


def _completed_file(task: TaskRecord, key: str) -> Path:
    if task.status != "done":
        raise HTTPException(409, "任务尚未完成")
    value = (task.result or {}).get(key)
    return _controlled_path(value, _task_output_root(task.id))


@router.get("/api/engineering-excel/tasks/{task_id}/download")
async def download_engineering_excel(
    task_id: str, db: Session = Depends(get_db), user: User = Depends(current_user),
):
    task = require_owned_task(db, user, task_id)
    path = _completed_file(task, "output_path")
    filename = _safe_filename((task.result or {}).get("original_filename"))
    db.add(AuditEvent(
        actor_id=user.id, action="engineering_excel_download",
        metadata_json={"task_id": task.id},
    ))
    return FileResponse(path, filename=f"{Path(filename).stem}_中文.xlsx")


@router.get("/api/engineering-excel/tasks/{task_id}/report")
async def download_engineering_excel_report(
    task_id: str, db: Session = Depends(get_db), user: User = Depends(current_user),
):
    task = require_owned_task(db, user, task_id)
    path = _completed_file(task, "report_path")
    db.add(AuditEvent(
        actor_id=user.id, action="engineering_excel_report_download",
        metadata_json={"task_id": task.id},
    ))
    return FileResponse(path, media_type="application/json", filename="quality-report.json")


@router.post("/api/engineering-excel/tasks/{task_id}/cancel")
async def cancel_engineering_excel(
    task_id: str, db: Session = Depends(get_db), user: User = Depends(current_user),
):
    task = require_owned_task(db, user, task_id)
    before = task.cancel_requested
    if task.status == "queued":
        task.cancel_requested = True
        task.status, task.stage = "cancelled", "已停止"
    else:
        request_cancel(db, task)
    if not before and task.cancel_requested:
        db.add(AuditEvent(
            actor_id=user.id, action="engineering_excel_cancel",
            metadata_json={"task_id": task.id},
        ))
    return public_task(task)


def _stored_path(value: Any) -> Path | None:
    if not isinstance(value, str) or not value:
        return None
    return DATA_DIR / value


def _has_symlink(path: Path) -> bool:
    current = DATA_DIR
    try:
        parts = path.relative_to(DATA_DIR).parts
    except ValueError:
        return True
    for part in parts:
        current = current / part
        if current.is_symlink():
            return True
    return False


def _remove_task_files(task: TaskRecord) -> tuple[str, ...]:
    """Delete only paths derived from this task ID, never stored arbitrary paths."""
    result = task.result or {}
    mismatches: list[str] = []
    upload = _stored_path(result.get("upload_path"))
    expected_upload = UPLOAD_DIR / f"{task.id}.xlsx"
    if upload is not None:
        if (
            upload.resolve(strict=False) == expected_upload.resolve(strict=False)
            and not _has_symlink(upload)
        ):
            expected_upload.unlink(missing_ok=True)
        else:
            mismatches.append("upload_path")

    root = _task_output_root(task.id)
    if root.is_symlink():
        mismatches.append("output_root")
    for key in ("output_path", "report_path", "render_check_path"):
        stored = _stored_path(result.get(key))
        if stored is None:
            continue
        try:
            stored.resolve(strict=False).relative_to(root.resolve(strict=False))
        except ValueError:
            mismatches.append(key)
    if root.is_symlink():
        root.unlink(missing_ok=True)
    elif root.is_dir():
        shutil.rmtree(root)
    return tuple(mismatches)


def _audit_path_mismatches(db: Session, task: TaskRecord, fields: tuple[str, ...], actor_id: str | None) -> None:
    if fields:
        db.add(AuditEvent(
            actor_id=actor_id,
            action="engineering_excel_path_mismatch",
            metadata_json={"task_id": task.id, "fields": list(fields)},
        ))


def _cleared_result(task: TaskRecord) -> dict:
    result = dict(task.result or {})
    for key in ("upload_path", "output_path", "report_path", "render_check_path"):
        result.pop(key, None)
    return result


@router.delete("/api/engineering-excel/tasks/{task_id}")
async def delete_engineering_excel(
    task_id: str, db: Session = Depends(get_db), user: User = Depends(current_user),
):
    task = require_owned_task(db, user, task_id)
    if task.status in {"queued", "running"}:
        raise HTTPException(409, "任务运行中，请先停止并等待任务结束")
    mismatches = _remove_task_files(task)
    _audit_path_mismatches(db, task, mismatches, user.id)
    task.result = _cleared_result(task)
    task.status, task.stage = "deleted", "已删除"
    db.add(AuditEvent(
        actor_id=user.id, action="engineering_excel_delete",
        metadata_json={"task_id": task.id},
    ))
    return {"ok": True}


def cleanup_expired_engineering_excel(
    *, now: datetime | None = None, actor_id: str | None = None, reason: str = "scheduled",
) -> int:
    now = now or datetime.now(timezone.utc)
    cutoff = now - timedelta(hours=settings.clean_retention_hours)
    expired = 0
    with SessionLocal.begin() as db:
        tasks = db.scalars(select(TaskRecord).where(
            TaskRecord.kind == "engineering_excel",
            TaskRecord.status.in_(_TERMINAL),
        )).all()
        for task in tasks:
            raw_expiry = (task.result or {}).get("expires_at")
            due = None
            if raw_expiry:
                try:
                    due = datetime.fromisoformat(raw_expiry)
                    if due.tzinfo is None:
                        due = due.replace(tzinfo=timezone.utc)
                except (TypeError, ValueError):
                    due = None
            if due is not None:
                if due > now:
                    continue
            elif task.created_at:
                created = task.created_at
                if created.tzinfo is None:
                    created = created.replace(tzinfo=timezone.utc)
                if created >= cutoff:
                    continue
            mismatches = _remove_task_files(task)
            _audit_path_mismatches(db, task, mismatches, actor_id)
            task.result = _cleared_result(task)
            task.status, task.stage = "expired", "已过期清理"
            db.add(AuditEvent(
                actor_id=actor_id, action="engineering_excel_expire",
                metadata_json={"task_id": task.id, "reason": reason},
            ))
            expired += 1
    return expired


@router.post("/api/admin/engineering-excel/cleanup")
async def admin_cleanup_engineering_excel(
    admin: User = Depends(current_admin), db: Session = Depends(get_db),
):
    count = await asyncio.to_thread(
        cleanup_expired_engineering_excel, actor_id=admin.id, reason="manual"
    )
    db.add(AuditEvent(
        actor_id=admin.id,
        action="engineering_excel_cleanup",
        metadata_json={"expired_count": count, "reason": "manual"},
    ))
    return {"ok": True, "expired": count, "actor": admin.username}


__all__ = [
    "cleanup_expired_engineering_excel", "require_owned_task", "router",
]
