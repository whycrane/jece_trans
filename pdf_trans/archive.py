from __future__ import annotations

import stat
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path, PurePosixPath
from shutil import copyfileobj
from typing import Iterable
from zipfile import BadZipFile, ZipFile, ZipInfo

from pdf_trans.errors import ArchiveError


@dataclass(frozen=True)
class ArchiveLimits:
    max_members: int = 20_000
    max_member_bytes: int = 100 * 1024 * 1024
    max_total_bytes: int = 512 * 1024 * 1024
    max_ratio: float = 1000.0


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
    for member in members:
        normalized_name = member.filename.replace("\\", "/")
        member_path = PurePosixPath(normalized_name)
        if member_path.is_absolute() or ".." in member_path.parts:
            raise ArchiveError(f"ZIP 包含不安全路径：{member.filename}")
        if member_path in reserved:
            raise ArchiveError(f"ZIP 包含保留路径：{member.filename}")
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
            raise ArchiveError(f"ZIP 包含不安全路径：{member.filename}")
    return members


def extract_zip(
    archive_bytes: bytes,
    output_dir: Path,
    *,
    reserved_paths: Iterable[str] = (),
    limits: ArchiveLimits = ArchiveLimits(),
) -> tuple[Path, ...]:
    output_root = output_dir.resolve()
    reserved = {PurePosixPath(path) for path in reserved_paths}
    extracted: list[Path] = []

    try:
        with ZipFile(BytesIO(archive_bytes)) as archive:
            members = _validated_members(
                archive,
                output_root,
                reserved,
                limits,
            )
            output_root.mkdir(parents=True, exist_ok=True)
            for member in members:
                member_path = PurePosixPath(
                    member.filename.replace("\\", "/")
                )
                target = (output_root / Path(*member_path.parts)).resolve()

                if member.is_dir():
                    target.mkdir(parents=True, exist_ok=True)
                    continue

                target.parent.mkdir(parents=True, exist_ok=True)
                with archive.open(member) as source, target.open("wb") as destination:
                    copyfileobj(source, destination)
                extracted.append(target)
    except ArchiveError:
        raise
    except (BadZipFile, OSError) as exc:
        raise ArchiveError(f"无法解压 MinerU 结果：{exc}") from exc

    return tuple(extracted)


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
