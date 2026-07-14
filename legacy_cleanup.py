"""Conservative cleanup for the two pre-persistent, in-memory task APIs."""
from __future__ import annotations

import re
import shutil
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable

import jobs
from sqlalchemy import or_, select

from config import OUTPUT_DIR, UPLOAD_DIR, settings
from database import SessionLocal
from models import StorageReference, TaskRecord, UserDocument
from storage_paths import path_hash


_ID = r"(?P<id>[0-9a-f]{32})"
_UPLOAD = re.compile(rf"^{_ID}(?:\.xlsx|\.xlsm|\.pdf|\.docx|\.txt|\.md)$")
_TEMP_UPLOAD = re.compile(rf"^\.{_ID}\.upload\.xlsx$")
_EXCEL_OUTPUT = re.compile(rf"^{_ID}_.+_translated\.xlsx$")
_PLAIN_ID = re.compile(r"^[0-9a-f]{32}$")
_TERMINAL = {"done", "error", "cancelled"}
_cursor = 0
_cursor_lock = threading.Lock()


def _chunks(values: list[str], size: int = 40):
    for index in range(0, len(values), size):
        yield values[index:index + size]


def _persistent_protection(
    session_factory, data_dir: Path, candidate_ids: set[str], candidate_paths: set[Path],
) -> tuple[set[str], set[Path]]:
    """Load only rows selected by candidate IDs or controlled path needles."""
    ids: set[str] = set()
    paths: set[Path] = set()
    id_values = sorted(candidate_ids)
    normalized_candidates = {str(path.resolve(strict=False)) for path in candidate_paths}
    candidate_hashes = sorted(path_hash(path) for path in normalized_candidates)
    with session_factory() as db:
        for batch in _chunks(id_values):
            ids.update(db.scalars(select(TaskRecord.id).where(TaskRecord.id.in_(batch))).all())
            ids.update(db.scalars(select(UserDocument.id).where(UserDocument.id.in_(batch))).all())
        # Hash indexes keep this candidate-driven even on PostgreSQL where a
        # B-tree index on an unbounded Text path is unsafe.  Compare the stored
        # path too so an (extremely unlikely) digest collision cannot protect or
        # delete the wrong candidate.
        for batch in _chunks(candidate_hashes):
            rows = db.execute(select(
                StorageReference.normalized_path,
                StorageReference.normalized_path_hash,
                StorageReference.ancestor_path,
                StorageReference.ancestor_path_hash,
            ).where(or_(
                StorageReference.normalized_path_hash.in_(batch),
                StorageReference.ancestor_path_hash.in_(batch),
            )))
            for normalized, normalized_hash, ancestor, ancestor_hash in rows:
                if normalized_hash in batch and normalized in normalized_candidates:
                    paths.add(Path(normalized))
                if ancestor_hash in batch and ancestor in normalized_candidates:
                    paths.add(Path(ancestor))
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
            match = _UPLOAD.fullmatch(path.name) or _TEMP_UPLOAD.fullmatch(path.name)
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


def _protected_candidate_paths(
    candidates: set[Path], references: set[Path], data_dir: Path,
) -> set[Path]:
    """Map references to candidate ancestors in O(c + r * bounded-depth)."""
    candidate_set = {path.resolve(strict=False) for path in candidates}
    protected: set[Path] = set()
    for reference in references:
        current = reference.resolve(strict=False)
        while True:
            if current in candidate_set:
                protected.add(current)
            if current == data_dir or current.parent == current:
                break
            try:
                current.relative_to(data_dir)
            except ValueError:
                break
            current = current.parent
    return protected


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
    max_candidates: int = 200,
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
    groups, unsafe = _discover(upload_dir, output_dir)
    memory = jobs.snapshot()
    protected_active = set(active_ids)
    candidates: list[tuple[str, list[Path]]] = []
    for job_id, paths in groups.items():
        if job_id in unsafe or job_id in protected_active:
            continue
        if any(path.is_symlink() for path in paths):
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
        candidates.append((job_id, paths))

    candidates.sort(key=lambda pair: pair[0])
    limit = max(0, max_candidates)
    global _cursor
    with _cursor_lock:
        if candidates and limit:
            total_candidates = len(candidates)
            start = _cursor % total_candidates
            take = min(limit, total_candidates)
            candidates = (candidates[start:] + candidates[:start])[:take]
            _cursor = (start + take) % total_candidates
        else:
            candidates = []
    candidate_ids = {job_id for job_id, _ in candidates}
    candidate_paths = {
        path.resolve(strict=False) for _, paths in candidates for path in paths
    }
    persistent_ids, references = _persistent_protection(
        session_factory, data_dir, candidate_ids, candidate_paths
    ) if candidates else (set(), set())
    protected_paths = _protected_candidate_paths(candidate_paths, references, data_dir)
    removed = 0
    for job_id, paths in candidates:
        if job_id in persistent_ids or any(
            path.resolve(strict=False) in protected_paths for path in paths
        ):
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
