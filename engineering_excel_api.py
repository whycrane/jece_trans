"""Authenticated, persistent engineering-Excel task API."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from fastapi import APIRouter, BackgroundTasks, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from auth import current_admin, current_user
from config import DATA_DIR, OUTPUT_DIR, TRASH_DIR, UPLOAD_DIR, settings
from core.engineering_context import DOMAIN_OVERRIDE_PROFILES
from core.ooxml_excel import scan_workbook
from database import SessionLocal, get_db
from models import AuditEvent, TaskRecord, User, new_id, utcnow
from task_queue import enqueue, public_task, request_cancel, set_task_result
from worker import run_engineering_excel_task_async


router = APIRouter()
_TERMINAL = {"done", "error", "cancelled"}
_HIDDEN = {"deleted", "expired"}
_CHUNK = 1024 * 1024
_ACTIVE_TOMBSTONES: set[str] = set()
_ACTIVE_TOMBSTONES_LOCK = threading.Lock()


def _domain_override_choices() -> tuple[dict[str, str], ...]:
    """Build the optional UI choices from the domain layer's canonical enum."""
    return tuple({
        "value": value,
        "label": profile.disciplines[0] if profile.disciplines else profile.prompt_profile,
    } for value, profile in DOMAIN_OVERRIDE_PROFILES.items())


def _retention_label(hours: int) -> str:
    if hours > 0 and hours % 24 == 0:
        days = hours // 24
        return f"{days} 天"
    return f"{hours} 小时"


@router.get("/engineering-excel", response_class=HTMLResponse)
async def engineering_excel_page(request: Request, user: User = Depends(current_user)):
    return request.app.state.templates.TemplateResponse(
        request,
        "engineering_excel.html",
        {
            "active": "engineering_excel",
            "user": user,
            "domain_override_choices": _domain_override_choices(),
            "retention_label": _retention_label(settings.clean_retention_hours),
        },
    )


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
    except asyncio.CancelledError:
        temporary.unlink(missing_ok=True)
        destination.unlink(missing_ok=True)
        raise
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
    client_upload_id: str | None = Form(None),
    db: Session = Depends(get_db),
    user: User = Depends(current_user),
):
    filename = _safe_filename(file.filename)
    if Path(filename).suffix.lower() != ".xlsx":
        raise HTTPException(400, "请上传 .xlsx 文件")
    override = (domain_override or "").strip()
    if override and override not in DOMAIN_OVERRIDE_PROFILES:
        raise HTTPException(400, "专业覆盖值无效")
    if client_upload_id is not None and re.fullmatch(r"[0-9a-f]{32}", client_upload_id) is None:
        raise HTTPException(400, "上传标识无效")

    task_id = new_id()
    upload_path = UPLOAD_DIR / f"{task_id}.xlsx"
    size = await _stream_upload(file, upload_path)
    expires_at = utcnow() + timedelta(hours=settings.clean_retention_hours)
    task = TaskRecord(
        id=task_id, kind="engineering_excel", user_id=user.id,
        status="queued", stage="排队中…",
    )
    db.add(task)
    set_task_result(db, task, {
        "original_filename": filename,
        "upload_path": _relative(upload_path),
        "expires_at": expires_at.isoformat(),
        "domain_override": override or None,
        "client_upload_id": client_upload_id,
    })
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
        set_task_result(db, task, {
            "original_filename": filename,
            "expires_at": expires_at.isoformat(),
            "domain_override": override or None,
            "client_upload_id": client_upload_id,
        })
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
        TaskRecord.kind == "engineering_excel",
        TaskRecord.status.notin_(_HIDDEN),
        TaskRecord.user_id == user.id,
    )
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


@dataclass
class _Tombstone:
    root: Path
    task_id: str
    moves: list[tuple[Path, Path]]
    planned: dict[str, bool]

    def write_state(self, state: str) -> None:
        temporary = self.root / ".manifest.tmp"
        manifest = self.root / "manifest.json"
        temporary.write_text(json.dumps({
            "task_id": self.task_id, "state": state,
            "upload": self.planned.get("upload", False),
            "output": self.planned.get("output", False),
        }, separators=(",", ":")), encoding="utf-8")
        os.replace(temporary, manifest)

    def restore(self) -> bool:
        restored = True
        for source, staged in reversed(self.moves):
            try:
                if staged.exists():
                    if source.exists() or source.is_symlink():
                        restored = False
                    else:
                        source.parent.mkdir(parents=True, exist_ok=True)
                        os.replace(staged, source)
            except OSError:
                restored = False
        if restored:
            shutil.rmtree(self.root, ignore_errors=True)
        else:
            try:
                (self.root / ".restore-required").touch(exist_ok=True)
            except OSError:
                pass
        return restored

    def purge(self) -> None:
        try:
            shutil.rmtree(self.root)
        except OSError:
            # A strict periodic trash cleanup retries later.
            pass


def _stage_task_files(task: TaskRecord, operation_id: str) -> tuple[_Tombstone, tuple[str, ...]]:
    """Atomically rename this task's controlled resources into same-FS trash."""
    result = task.result or {}
    mismatches: list[str] = []
    expected_upload = UPLOAD_DIR / f"{task.id}.xlsx"
    upload_source = None
    upload = _stored_path(result.get("upload_path"))
    if upload is not None:
        if (
            upload.resolve(strict=False) == expected_upload.resolve(strict=False)
            and not _has_symlink(upload)
        ):
            upload_source = expected_upload if expected_upload.is_file() else None
        else:
            mismatches.append("upload_path")

    output_root = _task_output_root(task.id)
    if output_root.is_symlink():
        mismatches.append("output_root")
    for key in ("output_path", "report_path", "render_check_path"):
        stored = _stored_path(result.get(key))
        if stored is None:
            continue
        try:
            stored.resolve(strict=False).relative_to(output_root.resolve(strict=False))
        except ValueError:
            mismatches.append(key)
    output_source = output_root if output_root.is_dir() and not output_root.is_symlink() else None

    root = TRASH_DIR / operation_id
    if root.exists() or root.is_symlink():
        raise OSError("事务暂存目录冲突")
    root.mkdir(parents=True)
    tombstone = _Tombstone(
        root=root, task_id=task.id, moves=[],
        planned={"upload": upload_source is not None, "output": output_source is not None},
    )
    tombstone.write_state("pending")

    def move(source: Path, destination: Path) -> None:
        destination.parent.mkdir(parents=True, exist_ok=True)
        os.replace(source, destination)
        tombstone.moves.append((source, destination))

    try:
        if upload_source is not None:
            move(upload_source, root / "upload.xlsx")
        if output_source is not None:
            move(output_source, root / "output")
    except BaseException:
        tombstone.restore()
        raise
    return tombstone, tuple(mismatches)


def _audit_path_mismatches(db: Session, task: TaskRecord, fields: tuple[str, ...], actor_id: str | None) -> None:
    if fields:
        db.add(AuditEvent(
            actor_id=actor_id,
            action="engineering_excel_path_mismatch",
            metadata_json={"task_id": task.id, "fields": list(fields)},
        ))


def _commit_task_removal(
    db: Session,
    task: TaskRecord,
    *,
    status: str,
    stage: str,
    action: str,
    actor_id: str | None,
    reason: str,
    verification_factory=None,
) -> None:
    task_id = task.id
    original_status = task.status
    original_result = dict(task.result or {})
    operation_id = new_id()
    with _ACTIVE_TOMBSTONES_LOCK:
        _ACTIVE_TOMBSTONES.add(operation_id)
    try:
        tombstone, mismatches = _stage_task_files(task, operation_id)
    except BaseException:
        with _ACTIVE_TOMBSTONES_LOCK:
            _ACTIVE_TOMBSTONES.discard(operation_id)
        raise
    try:
        _audit_path_mismatches(db, task, mismatches, actor_id)
        set_task_result(db, task, _cleared_result(task))
        task.status, task.stage = status, stage
        db.add(AuditEvent(
            actor_id=actor_id,
            action=action,
            metadata_json={"task_id": task.id, "reason": reason},
        ))
        db.commit()
    except BaseException as commit_error:
        try:
            db.rollback()
        except Exception:
            pass
        factory = verification_factory or sessionmaker(
            bind=db.get_bind(), expire_on_commit=False, class_=Session
        )
        state = "unknown"
        try:
            with factory() as verification_db:
                persisted = verification_db.get(TaskRecord, task_id)
                persisted_result = dict(persisted.result or {}) if persisted else {}
                paths_cleared = not any(
                    persisted_result.get(key)
                    for key in ("upload_path", "output_path", "report_path", "render_check_path")
                )
                if persisted and persisted.status in _HIDDEN and paths_cleared:
                    state = "committed"
                elif (
                    persisted and persisted.status == original_status
                    and all(persisted_result.get(key) == original_result.get(key) for key in (
                        "upload_path", "output_path", "report_path", "render_check_path"
                    ))
                ):
                    state = "not_committed"
        except Exception:
            state = "unknown"

        if state == "committed":
            try:
                tombstone.write_state("committed")
            except OSError:
                pass
            tombstone.purge()
            return
        if state == "not_committed":
            restored = tombstone.restore()
            if not restored:
                logging.getLogger("uvicorn.error").error(
                    "工程 Excel 文件补偿恢复失败 task_id=%s", task_id
                )
        # Unknown state deliberately leaves a pending tombstone for startup
        # reconciliation; guessing could either lose a committed deletion or
        # strand an otherwise readable task.
        raise commit_error
    else:
        try:
            tombstone.write_state("committed")
        except OSError:
            pass
        tombstone.purge()
    finally:
        with _ACTIVE_TOMBSTONES_LOCK:
            _ACTIVE_TOMBSTONES.discard(operation_id)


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
    try:
        _commit_task_removal(
            db, task, status="deleted", stage="已删除",
            action="engineering_excel_delete", actor_id=user.id, reason="user",
        )
    except OSError as err:
        raise HTTPException(500, "删除失败，原任务和文件已保留") from err
    return {"ok": True}


def cleanup_expired_engineering_excel(
    *, now: datetime | None = None, actor_id: str | None = None, reason: str = "scheduled",
) -> int:
    now = now or datetime.now(timezone.utc)
    cutoff = now - timedelta(hours=settings.clean_retention_hours)
    expired = 0
    with SessionLocal() as db:
        task_ids = db.scalars(select(TaskRecord.id).where(
            TaskRecord.kind == "engineering_excel",
            TaskRecord.status.in_(_TERMINAL),
        ).order_by(TaskRecord.created_at).limit(500)).all()
    for task_id in task_ids:
        with SessionLocal() as db:
            task = db.get(TaskRecord, task_id)
            if not task or task.kind != "engineering_excel" or task.status not in _TERMINAL:
                continue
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
            try:
                _commit_task_removal(
                    db, task, status="expired", stage="已过期清理",
                    action="engineering_excel_expire", actor_id=actor_id, reason=reason,
                )
            except Exception:
                logging.getLogger("uvicorn.error").warning(
                    "工程 Excel 单项到期清理失败 task_id=%s", task.id
                )
                continue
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
    db.commit()
    return {"ok": True, "expired": count, "actor": admin.username}


def cleanup_engineering_trash(
    *, now: datetime | None = None, retention_hours: int | None = None,
    pending_stale_seconds: int = 60, session_factory=None,
) -> int:
    now = now or datetime.now(timezone.utc)
    hours = settings.clean_retention_hours if retention_hours is None else retention_hours
    cutoff = (now - timedelta(hours=hours)).timestamp()
    removed = 0
    if not TRASH_DIR.is_dir():
        return 0
    session_factory = session_factory or SessionLocal
    with _ACTIVE_TOMBSTONES_LOCK:
        active_operations = set(_ACTIVE_TOMBSTONES)
    for path in TRASH_DIR.iterdir():
        if (
            len(path.name) != 32 or any(ch not in "0123456789abcdef" for ch in path.name)
            or path.is_symlink() or not path.is_dir()
        ):
            continue
        if path.name in active_operations:
            continue
        try:
            age_seconds = now.timestamp() - path.lstat().st_mtime
            manifest = json.loads((path / "manifest.json").read_text(encoding="utf-8"))
            task_id = manifest.get("task_id")
            if (
                not isinstance(task_id, str) or len(task_id) != 32
                or any(ch not in "0123456789abcdef" for ch in task_id)
            ):
                continue
            with session_factory() as db:
                task = db.get(TaskRecord, task_id)
            if task and task.status in _HIDDEN:
                shutil.rmtree(path)
                removed += 1
                continue
            if task and task.status not in _HIDDEN:
                if age_seconds < pending_stale_seconds:
                    continue
                moves = []
                if manifest.get("upload"):
                    moves.append((UPLOAD_DIR / f"{task_id}.xlsx", path / "upload.xlsx"))
                if manifest.get("output"):
                    moves.append((OUTPUT_DIR / task_id, path / "output"))
                _Tombstone(path, task_id, moves, {
                    "upload": bool(manifest.get("upload")),
                    "output": bool(manifest.get("output")),
                }).restore()
                continue
            if not task and path.lstat().st_mtime > cutoff:
                continue
            shutil.rmtree(path)
            removed += 1
        except OSError:
            continue
        except (UnicodeError, json.JSONDecodeError, TypeError):
            try:
                if path.lstat().st_mtime <= cutoff:
                    shutil.rmtree(path)
                    removed += 1
            except OSError:
                pass
    return removed


__all__ = [
    "cleanup_engineering_trash", "cleanup_expired_engineering_excel",
    "require_owned_task", "router",
]
