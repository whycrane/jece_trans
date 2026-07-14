"""内存级任务/进度跟踪。单进程足够；重启即清空，符合「临时产出」定位。"""
from __future__ import annotations

import uuid
import threading
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_jobs: dict[str, dict[str, Any]] = {}
_lock = threading.RLock()


def _now() -> datetime:
    return datetime.now(timezone.utc)


def create(kind: str, filename: str, owner_id: str = "") -> str:
    job_id = uuid.uuid4().hex
    now = _now()
    with _lock:
        _jobs[job_id] = {
            "id": job_id,
            "kind": kind,
            "filename": filename,
            "owner_id": owner_id,
            "status": "running",  # running | done | error | cancelled
            "stage": "排队中…",
            "done": 0,
            "total": 0,
            "error": None,
            "outputs": {},  # variant -> Path
            "stats": {},
            "created_at": now,
            "updated_at": now,
            "completed_at": None,
        }
    return job_id


def set_progress(job_id: str, stage: str, done: int, total: int) -> None:
    with _lock:
        job = _jobs.get(job_id)
        if job:
            job["stage"], job["done"], job["total"] = stage, done, total
            job["updated_at"] = _now()


def finish(job_id: str, outputs: dict[str, Path], stats: dict) -> None:
    with _lock:
        job = _jobs.get(job_id)
        if job:
            now = _now()
            job.update(status="done", outputs=outputs, stats=stats, updated_at=now, completed_at=now)


def fail(job_id: str, error: str) -> None:
    with _lock:
        job = _jobs.get(job_id)
        if job:
            now = _now()
            job.update(status="error", error=error, updated_at=now, completed_at=now)


def mark_cancelled(job_id: str) -> None:
    with _lock:
        job = _jobs.get(job_id)
        if job and job["status"] == "running":
            now = _now()
            job.update(status="cancelled", updated_at=now, completed_at=now)


def get(job_id: str) -> dict | None:
    with _lock:
        job = _jobs.get(job_id)
        return deepcopy(job) if job else None


def snapshot() -> dict[str, dict[str, Any]]:
    """Thread-safe read-only copy for the cleanup thread."""
    with _lock:
        return deepcopy(_jobs)


def discard_completed(job_id: str, cutoff: datetime) -> bool:
    """Forget a terminal job only if it is still the expired record inspected."""
    with _lock:
        job = _jobs.get(job_id)
        completed = job.get("completed_at") if job else None
        if not job or job.get("status") not in {"done", "error", "cancelled"}:
            return False
        if not isinstance(completed, datetime) or completed > cutoff:
            return False
        del _jobs[job_id]
        return True


def public_view(job_id: str) -> dict | None:
    """对外的 JSON（去掉 Path 对象）。"""
    job = get(job_id)
    if not job:
        return None
    total = job["total"] or 0
    pct = int(job["done"] / total * 100) if total else (100 if job["status"] == "done" else 0)
    return {
        "id": job["id"],
        "kind": job["kind"],
        "filename": job["filename"],
        "status": job["status"],
        "stage": job["stage"],
        "done": job["done"],
        "total": total,
        "percent": pct,
        "error": job["error"],
        "stats": job["stats"],
        "variants": list(job["outputs"].keys()),
    }


def output_path(job_id: str, variant: str) -> Path | None:
    with _lock:
        job = _jobs.get(job_id)
        return job["outputs"].get(variant) if job else None
