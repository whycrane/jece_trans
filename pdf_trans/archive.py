from __future__ import annotations

import math
import os
import shutil
import stat
import tempfile
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path, PurePosixPath
from shutil import copyfileobj
from typing import Iterable
from zipfile import BadZipFile, ZipFile, ZipInfo

from pdf_trans.errors import ArchiveError, sanitize_error_detail


@dataclass(frozen=True)
class ArchiveLimits:
    max_members: int = 20_000
    max_member_bytes: int = 100 * 1024 * 1024
    max_total_bytes: int = 512 * 1024 * 1024
    max_ratio: float = 1000.0

    def __post_init__(self) -> None:
        for name in (
            "max_members",
            "max_member_bytes",
            "max_total_bytes",
        ):
            value = getattr(self, name)
            if type(value) is not int or value <= 0:
                raise ValueError(f"{name} 必须是大于 0 的整数")
        if self.max_total_bytes < self.max_member_bytes:
            raise ValueError("max_total_bytes 不能小于 max_member_bytes")
        if (
            isinstance(self.max_ratio, bool)
            or not isinstance(self.max_ratio, (int, float))
            or not math.isfinite(self.max_ratio)
            or self.max_ratio <= 0
        ):
            raise ValueError("max_ratio 必须是大于 0 的有限数字")


def _validated_members(
    archive: ZipFile,
    output_root: Path,
    reserved: set[PurePosixPath],
    limits: ArchiveLimits,
) -> list[ZipInfo]:
    members = archive.infolist()
    if len(members) > limits.max_members:
        raise ArchiveError("ZIP 文件数量超过安全限制")

    total_bytes = 0
    seen_paths: set[PurePosixPath] = set()
    for member in members:
        normalized_name = member.filename.replace("\\", "/")
        member_path = PurePosixPath(normalized_name)
        if member_path.is_absolute() or ".." in member_path.parts:
            name = sanitize_error_detail(member.filename)
            raise ArchiveError(f"ZIP 包含不安全路径：{name}")
        if member_path in reserved:
            name = sanitize_error_detail(member.filename)
            raise ArchiveError(f"ZIP 包含保留路径：{name}")
        if member_path in seen_paths:
            name = sanitize_error_detail(member.filename)
            raise ArchiveError(f"ZIP 包含重复路径：{name}")
        seen_paths.add(member_path)
        if (
            member.create_system == 3
            and stat.S_ISLNK(member.external_attr >> 16)
        ):
            raise ArchiveError("ZIP 包含不允许的 Unix 符号链接")
        if member.file_size > limits.max_member_bytes:
            raise ArchiveError("ZIP 单个文件大小超过安全限制")

        total_bytes += member.file_size
        if total_bytes > limits.max_total_bytes:
            raise ArchiveError("ZIP 解压后总大小超过安全限制")

        if member.file_size:
            ratio = member.file_size / max(member.compress_size, 1)
            if ratio > limits.max_ratio:
                raise ArchiveError("ZIP 文件压缩比超过安全限制")

        target = (output_root / Path(*member_path.parts)).resolve()
        if target != output_root and output_root not in target.parents:
            name = sanitize_error_detail(member.filename)
            raise ArchiveError(f"ZIP 包含不安全路径：{name}")
    return members


def _existing_stage_parent(output_root: Path) -> Path:
    candidate = output_root.parent
    while not candidate.exists():
        candidate = candidate.parent
    return candidate


def _remove_target(path: Path) -> None:
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    else:
        path.unlink(missing_ok=True)


def _commit_staged_files(
    staging_root: Path,
    backup_root: Path,
    output_root: Path,
    members: list[ZipInfo],
) -> tuple[Path, ...]:
    relative_files = [
        Path(*PurePosixPath(member.filename.replace("\\", "/")).parts)
        for member in members
        if not member.is_dir()
    ]
    relative_directories = {Path()}
    for member in members:
        relative = Path(
            *PurePosixPath(member.filename.replace("\\", "/")).parts
        )
        directory = relative if member.is_dir() else relative.parent
        relative_directories.update((directory, *directory.parents))

    backups: list[tuple[Path, Path]] = []
    installed: list[Path] = []
    created_directories: list[Path] = []

    def backup_target(target: Path, relative: Path) -> None:
        backup = (
            backup_root / "__output_root__"
            if relative == Path()
            else backup_root / relative
        )
        backup.parent.mkdir(parents=True, exist_ok=True)
        os.replace(target, backup)
        backups.append((target, backup))

    try:
        missing_parents: list[Path] = []
        parent = output_root.parent
        while not parent.exists():
            missing_parents.append(parent)
            parent = parent.parent
        for directory in reversed(missing_parents):
            directory.mkdir()
            created_directories.append(directory)

        for relative in sorted(
            relative_directories,
            key=lambda value: len(value.parts),
        ):
            target = output_root / relative
            target_exists = target.exists() or target.is_symlink()
            if target_exists and target.is_dir() and not target.is_symlink():
                continue
            if target_exists:
                backup_target(target, relative)
            target.mkdir()
            created_directories.append(target)

        for relative in relative_files:
            target = output_root / relative
            if target.exists() or target.is_symlink():
                backup_target(target, relative)
            os.replace(staging_root / relative, target)
            installed.append(target)
    except BaseException:
        for target in reversed(installed):
            _remove_target(target)
        for directory in reversed(created_directories):
            try:
                directory.rmdir()
            except OSError:
                pass
        for target, backup in reversed(backups):
            if target.exists() or target.is_symlink():
                _remove_target(target)
            target.parent.mkdir(parents=True, exist_ok=True)
            os.replace(backup, target)
        raise

    return tuple((output_root / relative).resolve() for relative in relative_files)


def extract_zip(
    archive_bytes: bytes,
    output_dir: Path,
    *,
    reserved_paths: Iterable[str] = (),
    limits: ArchiveLimits = ArchiveLimits(),
) -> tuple[Path, ...]:
    output_root = output_dir.resolve()
    reserved = {PurePosixPath(path) for path in reserved_paths}
    workspace: Path | None = None

    try:
        with ZipFile(BytesIO(archive_bytes)) as archive:
            members = _validated_members(
                archive,
                output_root,
                reserved,
                limits,
            )
            workspace = Path(
                tempfile.mkdtemp(
                    prefix=".pdf-trans-extract-",
                    dir=_existing_stage_parent(output_root),
                )
            )
            staging_root = workspace / "staged"
            backup_root = workspace / "backup"
            staging_root.mkdir()
            for member in members:
                member_path = PurePosixPath(
                    member.filename.replace("\\", "/")
                )
                target = staging_root / Path(*member_path.parts)

                if member.is_dir():
                    target.mkdir(parents=True, exist_ok=True)
                    continue

                target.parent.mkdir(parents=True, exist_ok=True)
                with archive.open(member) as source, target.open("wb") as destination:
                    copyfileobj(source, destination)
            return _commit_staged_files(
                staging_root,
                backup_root,
                output_root,
                members,
            )
    except ArchiveError:
        raise
    except (BadZipFile, OSError) as exc:
        detail = sanitize_error_detail(exc)
        raise ArchiveError(f"无法解压 MinerU 结果：{detail}") from exc
    finally:
        if workspace is not None:
            shutil.rmtree(workspace, ignore_errors=True)


def find_content_list(extracted_paths: Iterable[Path]) -> Path:
    matches = sorted(
        path.resolve()
        for path in extracted_paths
        if path.is_file() and path.name.endswith("_content_list.json")
    )
    if len(matches) != 1:
        raise ArchiveError(
            f"本次 MinerU 结果中应有 1 个 content list，实际找到 {len(matches)} 个"
        )
    return matches[0]
