"""Conservative cleanup for the two pre-persistent, in-memory task APIs."""
from __future__ import annotations

import re
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable

import jobs
from config import DATA_DIR, OUTPUT_DIR, UPLOAD_DIR, settings
from database import SessionLocal
from models import Asset, TaskRecord, TranslationVersion, UserDocument


_ID = r"(?P<id>[0-9a-f]{32})"
_UPLOAD = re.compile(rf"^{_ID}(?:\.xlsx|\.xlsm|\.pdf|\.docx|\.txt|\.md)$")
_EXCEL_OUTPUT = re.compile(rf"^{_ID}_.+_translated\.xlsx$")
_PLAIN_ID = re.compile(r"^[0-9a-f]{32}$")
_TERMINAL = {"done", "error", "cancelled"}


def _canonical(value: Any, data_dir: Path) -> Path | None:
    if not isinstance(value, (str, Path)) or not str(value):
        return None
    path = Path(value)
    if not path.is_absolute():
        path = data_dir / path
    return path.resolve(strict=False)


def _result_paths(value: Any, data_dir: Path, key: str = "") -> Iterable[Path]:
    if isinstance(value, dict):
        for child_key, child in value.items():
            yield from _result_paths(child, data_dir, str(child_key))
    elif isinstance(value, (list, tuple)):
        for child in value:
            yield from _result_paths(child, data_dir, key)
    elif isinstance(value, (str, Path)):
        raw = Path(value)
        looks_like_storage = raw.is_absolute() or (
            bool(raw.parts) and raw.parts[0] in {"uploads", "outputs", "content", "parsed"}
        )
        if (
            looks_like_storage or key == "result" or key.endswith("_path")
            or "output" in key or "upload" in key
        ):
            path = _canonical(value, data_dir)
            if path is not None:
                yield path


def _persistent_protection(session_factory, data_dir: Path) -> tuple[set[str], set[Path]]:
    ids: set[str] = set()
    paths: set[Path] = set()
    with session_factory() as db:
        for task in db.query(TaskRecord).all():
            ids.add(task.id)
            paths.update(_result_paths(task.result or {}, data_dir))
        ids.update(row.id for row in db.query(UserDocument.id).all())
        for asset in db.query(Asset).all():
            path = _canonical(asset.storage_path, data_dir)
            if path is not None:
                paths.add(path)
        for version in db.query(TranslationVersion).all():
            for value in (
                version.ir_path, version.translated_ir_path, version.pdf_path, version.output_path,
            ):
                path = _canonical(value, data_dir)
                if path is not None:
                    paths.add(path)
    return ids, paths


def _discover(upload_dir: Path, output_dir: Path) -> tuple[dict[str, list[Path]], set[str]]:
    groups: dict[str, list[Path]] = {}
    unsafe: set[str] = set()

    def add(job_id: str, path: Path, expected: str) -> None:
        if path.is_symlink():
            unsafe.add(job_id)
            return
        if (expected == "file" and not path.is_file()) or (expected == "dir" and not path.is_dir()):
            unsafe.add(job_id)
            return
        groups.setdefault(job_id, []).append(path)

    if upload_dir.is_dir():
        for path in upload_dir.iterdir():
            match = _UPLOAD.fullmatch(path.name)
            if match:
                add(match.group("id"), path, "file")
    if output_dir.is_dir():
        for path in output_dir.iterdir():
            if _PLAIN_ID.fullmatch(path.name):
                add(path.name, path, "dir")
                continue
            match = _EXCEL_OUTPUT.fullmatch(path.name)
            if match:
                add(match.group("id"), path, "file")
    return groups, unsafe


def _tree_has_symlink(path: Path) -> bool:
    if path.is_symlink():
        return True
    if not path.is_dir():
        return False
    try:
        return any(child.is_symlink() for child in path.rglob("*"))
    except OSError:
        return True


def _is_referenced(candidate: Path, references: set[Path]) -> bool:
    resolved = candidate.resolve(strict=False)
    for reference in references:
        if resolved == reference:
            return True
        if candidate.is_dir():
            try:
                reference.relative_to(resolved)
                return True
            except ValueError:
                pass
    return False


def _old_enough(paths: list[Path], cutoff_timestamp: float) -> bool:
    try:
        return bool(paths) and all(path.lstat().st_mtime <= cutoff_timestamp for path in paths)
    except OSError:
        return False


def cleanup_legacy_jobs(
    *,
    now: datetime | None = None,
    retention_hours: int | None = None,
    active_ids: Iterable[str] = (),
    upload_dir: Path | None = None,
    output_dir: Path | None = None,
    session_factory=None,
) -> int:
    """Remove only strict legacy groups proven expired and unreferenced.

    Unknown names, symlinks, persistent IDs/references and active in-memory jobs
    are fail-closed.  An empty in-memory registry after restart uses strict mtime
    eligibility because these legacy jobs cannot be resumed.
    """
    now = now or datetime.now(timezone.utc)
    hours = settings.clean_retention_hours if retention_hours is None else retention_hours
    cutoff = now - timedelta(hours=hours)
    upload_dir = upload_dir or UPLOAD_DIR
    output_dir = output_dir or OUTPUT_DIR
    data_dir = upload_dir.parent.resolve()
    session_factory = session_factory or SessionLocal
    persistent_ids, references = _persistent_protection(session_factory, data_dir)
    groups, unsafe = _discover(upload_dir, output_dir)
    memory = jobs.snapshot()
    protected_active = set(active_ids)
    removed = 0

    for job_id, paths in groups.items():
        if job_id in unsafe or job_id in persistent_ids or job_id in protected_active:
            continue
        if any(_tree_has_symlink(path) or _is_referenced(path, references) for path in paths):
            continue
        record = memory.get(job_id)
        if record is not None:
            completed = record.get("completed_at")
            eligible = (
                record.get("status") in _TERMINAL
                and isinstance(completed, datetime)
                and completed <= cutoff
            )
        else:
            eligible = _old_enough(paths, cutoff.timestamp())
        if not eligible:
            continue
        try:
            for path in paths:
                if path.is_dir():
                    shutil.rmtree(path)
                else:
                    path.unlink(missing_ok=True)
        except OSError:
            continue
        jobs.discard_completed(job_id, cutoff)
        removed += 1
    return removed


__all__ = ["cleanup_legacy_jobs"]
