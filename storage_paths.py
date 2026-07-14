"""Canonical storage-reference extraction shared by runtime and migrations."""
from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any, Iterable


_STORAGE_ROOTS = {"uploads", "outputs", "content", "parsed", "trash"}


def normalize_storage_path(value: Any, data_dir: Path) -> str | None:
    if not isinstance(value, (str, Path)) or not str(value):
        return None
    path = Path(value)
    if not path.is_absolute():
        if not path.parts or path.parts[0] not in _STORAGE_ROOTS:
            return None
        path = data_dir / path
    return str(path.resolve(strict=False))


def storage_ancestor(normalized_path: str, data_dir: Path) -> str:
    path = Path(normalized_path)
    try:
        relative = path.relative_to(data_dir.resolve(strict=False))
    except ValueError:
        return normalized_path
    if len(relative.parts) >= 2 and relative.parts[0] in _STORAGE_ROOTS:
        return str((data_dir / relative.parts[0] / relative.parts[1]).resolve(strict=False))
    return normalized_path


def path_hash(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8", errors="surrogatepass")).hexdigest()


def extract_task_result_paths(value: Any, data_dir: Path, key: str = "") -> Iterable[tuple[str, str]]:
    if isinstance(value, dict):
        for child_key, child in value.items():
            yield from extract_task_result_paths(child, data_dir, str(child_key))
        return
    if isinstance(value, (list, tuple)):
        for child in value:
            yield from extract_task_result_paths(child, data_dir, key)
        return
    if not isinstance(value, (str, Path)):
        return
    raw = Path(value)
    looks_like_storage = raw.is_absolute() or (
        bool(raw.parts) and raw.parts[0] in _STORAGE_ROOTS
    )
    if not (
        looks_like_storage or key == "result" or key.endswith("_path")
        or "output" in key or "upload" in key
    ):
        return
    normalized = normalize_storage_path(value, data_dir)
    if normalized:
        yield key or "result", normalized


def deduplicate_references(references: Iterable[tuple[str, str]], data_dir: Path):
    seen = set()
    for role, normalized in references:
        key = (str(role)[:64], normalized)
        if key in seen:
            continue
        seen.add(key)
        ancestor = storage_ancestor(normalized, data_dir)
        yield {
            "role": key[0], "normalized_path": normalized,
            "normalized_path_hash": path_hash(normalized),
            "ancestor_path": ancestor, "ancestor_path_hash": path_hash(ancestor),
        }


__all__ = [
    "deduplicate_references", "extract_task_result_paths", "normalize_storage_path",
    "path_hash", "storage_ancestor",
]
