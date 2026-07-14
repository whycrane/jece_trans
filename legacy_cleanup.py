"""Conservative cleanup for the two pre-persistent, in-memory task APIs."""
from __future__ import annotations

import re
import shutil
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable

import jobs
from sqlalchemy import Text, cast, or_, select

from config import OUTPUT_DIR, UPLOAD_DIR, settings
from database import SessionLocal
from models import Asset, TaskRecord, TranslationVersion, UserDocument


_ID = r"(?P<id>[0-9a-f]{32})"
_UPLOAD = re.compile(rf"^{_ID}(?:\.xlsx|\.xlsm|\.pdf|\.docx|\.txt|\.md)$")
_TEMP_UPLOAD = re.compile(rf"^\.{_ID}\.upload\.xlsx$")
_EXCEL_OUTPUT = re.compile(rf"^{_ID}_.+_translated\.xlsx$")
_PLAIN_ID = re.compile(r"^[0-9a-f]{32}$")
_TERMINAL = {"done", "error", "cancelled"}
_cursor = 0
_cursor_lock = threading.Lock()


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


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


def _chunks(values: list[Any], size: int = 40):
    for index in range(0, len(values), size):
        yield values[index:index + size]


def _needles(paths: Iterable[Path], data_dir: Path) -> set[str]:
    result: set[str] = set()
    for path in paths:
        resolved = path.resolve(strict=False)
        result.add(str(resolved))
        try:
            result.add(resolved.relative_to(data_dir).as_posix())
        except ValueError:
            pass
    return result


def _persistent_protection(
    session_factory, data_dir: Path, candidate_ids: set[str], candidate_paths: set[Path],
) -> tuple[set[str], set[Path]]:
    """Load only rows selected by candidate IDs or controlled path needles."""
    ids: set[str] = set()
    paths: set[Path] = set()
    id_values = sorted(candidate_ids)
    path_needles = sorted(_needles(candidate_paths, data_dir))
    with session_factory() as db:
        for batch in _chunks(id_values):
            ids.update(db.scalars(select(TaskRecord.id).where(TaskRecord.id.in_(batch))).all())
            ids.update(db.scalars(select(UserDocument.id).where(UserDocument.id.in_(batch))).all())
        for batch in _chunks(path_needles):
            asset_conditions = [Asset.storage_path.in_(batch)]
            asset_conditions.extend(
                Asset.storage_path.like(f"{_escape_like(needle.rstrip('/'))}%", escape="\\")
                for needle in batch
            )
            for value in db.scalars(select(Asset.storage_path).where(
                or_(*asset_conditions)
            )).all():
                path = _canonical(value, data_dir)
                if path is not None:
                    paths.add(path)

            columns = (
                TranslationVersion.ir_path, TranslationVersion.translated_ir_path,
                TranslationVersion.pdf_path, TranslationVersion.output_path,
            )
            version_conditions = []
            for column in columns:
                version_conditions.append(column.in_(batch))
                version_conditions.extend(
                    column.like(f"{_escape_like(needle.rstrip('/'))}%", escape="\\")
                    for needle in batch
                )
            for row in db.execute(select(*columns).where(or_(*version_conditions))):
                for value in row:
                    path = _canonical(value, data_dir)
                    if path is not None:
                        paths.add(path)

            json_text = cast(TaskRecord.result, Text)
            result_conditions = [
                json_text.like(f"%{_escape_like(needle)}%", escape="\\") for needle in batch
            ]
            for result in db.scalars(select(TaskRecord.result).where(
                or_(*result_conditions)
            )).all():
                paths.update(_result_paths(result or {}, data_dir))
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
