"""内存级任务/进度跟踪。单进程足够；重启即清空，符合「临时产出」定位。"""
from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any

_jobs: dict[str, dict[str, Any]] = {}


def create(kind: str, filename: str, owner_id: str = "") -> str:
    job_id = uuid.uuid4().hex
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
    }
    return job_id


def set_progress(job_id: str, stage: str, done: int, total: int) -> None:
    job = _jobs.get(job_id)
    if job:
        job["stage"], job["done"], job["total"] = stage, done, total


def finish(job_id: str, outputs: dict[str, Path], stats: dict) -> None:
    job = _jobs.get(job_id)
    if job:
        job.update(status="done", outputs=outputs, stats=stats)


def fail(job_id: str, error: str) -> None:
    job = _jobs.get(job_id)
    if job:
        job.update(status="error", error=error)


def mark_cancelled(job_id: str) -> None:
    job = _jobs.get(job_id)
    if job and job["status"] == "running":
        job.update(status="cancelled")


def get(job_id: str) -> dict | None:
    return _jobs.get(job_id)


def public_view(job_id: str) -> dict | None:
    """对外的 JSON（去掉 Path 对象）。"""
    job = _jobs.get(job_id)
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
    job = _jobs.get(job_id)
    if not job:
        return None
    return job["outputs"].get(variant)
