"""Build and verify deterministic, secret-free document translation packages."""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import zipfile
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote, unquote

import fitz
from docx import Document
from jinja2 import Environment, FileSystemLoader, select_autoescape


REQUIRED_INPUT_ROLES = {
    "source", "layout_pdf", "reader_pdf", "editable_docx", "bilingual_web", "images",
}
OPTIONAL_INPUT_ROLES = {"translated_markdown"}
INPUT_ROLES = REQUIRED_INPUT_ROLES | OPTIONAL_INPUT_ROLES
REQUIRED_ROLES = REQUIRED_INPUT_ROLES | {"quality_html", "quality_json"}
ALLOWED_ROLES = REQUIRED_ROLES | OPTIONAL_INPUT_ROLES
_SENSITIVE_KEY = re.compile(
    r"(?:api.?key|access.?key|token|secret|password|credential|base.?url|endpoint|server|host|address|uri)$",
    re.IGNORECASE,
)
_ADDRESS = re.compile(r"(?:https?://|wss?://|\b(?:\d{1,3}\.){3}\d{1,3}(?::\d+)?\b)", re.IGNORECASE)
_CFB_MAGIC = bytes.fromhex("d0cf11e0a1b11ae1")
_CFB_FREE = 0xFFFFFFFF
_CFB_END = 0xFFFFFFFE
_CFB_FAT = 0xFFFFFFFD
_CFB_DIFAT = 0xFFFFFFFC


@dataclass(frozen=True)
class PackageResult:
    root: Path
    manifest: Path
    quality_json: Path
    quality_html: Path
    zip_path: Path


@dataclass(frozen=True)
class PackageInput:
    source_name: str
    source_root: Path
    artifacts: dict[str, Path]
    quality: dict
    versions: dict[str, str]


@dataclass(frozen=True)
class ManifestVerification:
    ok: bool
    errors: tuple[str, ...] = ()


def validate_legacy_doc(path: Path) -> None:
    """Validate the complete CFB graph and required Word binary streams."""
    source = Path(path)
    descriptor: int | None = None
    try:
        entry = source.lstat()
        if stat.S_ISLNK(entry.st_mode) or not stat.S_ISREG(entry.st_mode):
            raise ValueError
        descriptor = os.open(
            source,
            os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0),
        )
        opened = os.fstat(descriptor)
        if (
            not stat.S_ISREG(opened.st_mode)
            or (opened.st_dev, opened.st_ino, opened.st_size)
            != (entry.st_dev, entry.st_ino, entry.st_size)
        ):
            raise ValueError
        with os.fdopen(os.dup(descriptor), "rb") as stream:
            header = stream.read(512)
            if len(header) != 512 or header[:8] != _CFB_MAGIC or header[28:30] != b"\xfe\xff":
                raise ValueError
            major = int.from_bytes(header[26:28], "little")
            sector_shift = int.from_bytes(header[30:32], "little")
            if (major, sector_shift) not in {(3, 9), (4, 12)} or int.from_bytes(header[32:34], "little") != 6:
                raise ValueError
            sector_size = 1 << sector_shift
            if entry.st_size < sector_size * 3 or entry.st_size % sector_size:
                raise ValueError
            sector_count = entry.st_size // sector_size - 1

            def read_sector(sector_id: int) -> bytes:
                if type(sector_id) is not int or not 0 <= sector_id < sector_count:
                    raise ValueError
                data = os.pread(descriptor, sector_size, (sector_id + 1) * sector_size)
                if len(data) != sector_size:
                    raise ValueError
                return data

            fat_count = int.from_bytes(header[44:48], "little")
            if not 0 < fat_count <= sector_count:
                raise ValueError
            header_difat = [
                int.from_bytes(header[offset : offset + 4], "little")
                for offset in range(76, 512, 4)
            ]
            fat_sectors = [value for value in header_difat if value != _CFB_FREE]
            difat_sector = int.from_bytes(header[68:72], "little")
            difat_count = int.from_bytes(header[72:76], "little")
            if difat_count > sector_count:
                raise ValueError
            visited_difat: set[int] = set()
            for _ in range(difat_count):
                if difat_sector in visited_difat:
                    raise ValueError
                visited_difat.add(difat_sector)
                data = read_sector(difat_sector)
                values = [
                    int.from_bytes(data[offset : offset + 4], "little")
                    for offset in range(0, sector_size, 4)
                ]
                fat_sectors.extend(value for value in values[:-1] if value != _CFB_FREE)
                difat_sector = values[-1]
            if difat_sector != _CFB_END or len(fat_sectors) != fat_count:
                raise ValueError
            if len(set(fat_sectors)) != len(fat_sectors):
                raise ValueError
            fat: list[int] = []
            for sector_id in fat_sectors:
                data = read_sector(sector_id)
                fat.extend(
                    int.from_bytes(data[offset : offset + 4], "little")
                    for offset in range(0, sector_size, 4)
                )
            if len(fat) < sector_count:
                raise ValueError
            if any(value != _CFB_FREE for value in fat[sector_count:]):
                raise ValueError
            if any(fat[sector_id] != _CFB_FAT for sector_id in fat_sectors):
                raise ValueError
            if any(fat[sector_id] != _CFB_DIFAT for sector_id in visited_difat):
                raise ValueError
            claimed_regular = set(fat_sectors) | visited_difat

            def chain(
                start: int, allocation: list[int], limit: int,
                reserved: set[int] | frozenset[int] = frozenset(),
            ) -> list[int]:
                if start == _CFB_END:
                    return []
                result: list[int] = []
                current = start
                seen: set[int] = set()
                while current != _CFB_END:
                    if current in seen or not 0 <= current < limit or current >= len(allocation):
                        raise ValueError
                    if current in reserved:
                        raise ValueError
                    seen.add(current)
                    result.append(current)
                    current = allocation[current]
                    if current in {_CFB_FREE, _CFB_FAT, _CFB_DIFAT}:
                        raise ValueError
                return result

            directory_sector = int.from_bytes(header[48:52], "little")
            directory_chain = chain(directory_sector, fat, sector_count, claimed_regular)
            if not directory_chain:
                raise ValueError
            claimed_regular.update(directory_chain)
            declared_directory_count = int.from_bytes(header[40:44], "little")
            if major == 3 and declared_directory_count != 0:
                raise ValueError
            if major == 4 and declared_directory_count != len(directory_chain):
                raise ValueError
            directory = b"".join(read_sector(value) for value in directory_chain)

            mini_fat_count = int.from_bytes(header[64:68], "little")
            mini_fat_start = int.from_bytes(header[60:64], "little")
            mini_fat_chain = chain(mini_fat_start, fat, sector_count, claimed_regular)
            if len(mini_fat_chain) != mini_fat_count:
                raise ValueError
            claimed_regular.update(mini_fat_chain)
            mini_fat = [
                int.from_bytes(data[offset : offset + 4], "little")
                for sector_id in mini_fat_chain
                for data in (read_sector(sector_id),)
                for offset in range(0, sector_size, 4)
            ]

        records: list[dict] = []
        for offset in range(0, len(directory), 128):
            record = directory[offset : offset + 128]
            if len(record) != 128:
                raise ValueError
            name_size = int.from_bytes(record[64:66], "little")
            object_type = record[66]
            if object_type == 0:
                records.append({"type": 0})
                continue
            if object_type not in {1, 2, 5} or name_size < 2 or name_size > 64 or name_size % 2:
                raise ValueError
            if record[name_size - 2 : name_size] != b"\x00\x00":
                raise ValueError
            name = bytes(record[: name_size - 2]).decode("utf-16le")
            if not name:
                raise ValueError
            records.append({
                "name": name, "type": object_type,
                "left": int.from_bytes(record[68:72], "little"),
                "right": int.from_bytes(record[72:76], "little"),
                "child": int.from_bytes(record[76:80], "little"),
                "start": int.from_bytes(record[116:120], "little"),
                "size": int.from_bytes(record[120:128], "little"),
            })
        if (
            not records or records[0].get("name") != "Root Entry" or records[0].get("type") != 5
            or records[0].get("left") != _CFB_FREE or records[0].get("right") != _CFB_FREE
            or any(record.get("type") == 5 for record in records[1:])
        ):
            raise ValueError

        reachable = {0}
        children_by_parent: dict[int, list[int]] = {}
        pending = [(records[0]["child"], 0, 0)]
        while pending:
            index, parent, depth = pending.pop()
            if index == _CFB_FREE:
                continue
            if (
                depth > len(records) or not 0 <= index < len(records)
                or records[index].get("type") == 0 or index in reachable
            ):
                raise ValueError
            reachable.add(index)
            children_by_parent.setdefault(parent, []).append(index)
            record = records[index]
            pending.append((record["right"], parent, depth + 1))
            pending.append((record["left"], parent, depth + 1))
            if record["type"] == 1:
                pending.append((record["child"], index, depth + 1))
            elif record["child"] != _CFB_FREE:
                raise ValueError
        if any(record.get("type", 0) and index not in reachable for index, record in enumerate(records)):
            raise ValueError
        for children in children_by_parent.values():
            names = [records[index]["name"].casefold() for index in children]
            if len(names) != len(set(names)):
                raise ValueError
        if any(
            record["type"] == 1 and record["size"] != 0
            for record in (records[index] for index in reachable)
        ):
            raise ValueError

        def regular_stream(record: dict) -> bytes:
            size = record["size"]
            sectors = chain(record["start"], fat, sector_count, claimed_regular)
            expected = (size + sector_size - 1) // sector_size if size else 0
            if len(sectors) != expected:
                raise ValueError
            claimed_regular.update(sectors)
            return b"".join(read_sector(value) for value in sectors)[:size]

        mini_stream = regular_stream(records[0])
        mini_sector_size = 1 << int.from_bytes(header[32:34], "little")
        mini_cutoff = int.from_bytes(header[56:60], "little")
        if mini_cutoff != 4096 or len(mini_stream) % mini_sector_size:
            raise ValueError
        mini_sector_count = len(mini_stream) // mini_sector_size
        claimed_mini: set[int] = set()

        def stream_data(record: dict) -> bytes:
            size = record["size"]
            if size == 0:
                if record["start"] != _CFB_END:
                    raise ValueError
                return b""
            if size >= mini_cutoff:
                return regular_stream(record)
            mini_chain = chain(record["start"], mini_fat, mini_sector_count, claimed_mini)
            expected = (size + mini_sector_size - 1) // mini_sector_size
            if len(mini_chain) != expected:
                raise ValueError
            claimed_mini.update(mini_chain)
            data = bytearray()
            for sector_id in mini_chain:
                start = sector_id * mini_sector_size
                end = start + mini_sector_size
                if end > len(mini_stream):
                    raise ValueError
                data.extend(mini_stream[start:end])
            return bytes(data[:size])

        stream_payloads = {
            index: stream_data(records[index])
            for index in sorted(reachable)
            if records[index]["type"] == 2
        }
        if any(
            (sector_id in claimed_regular) != (fat[sector_id] != _CFB_FREE)
            for sector_id in range(sector_count)
        ):
            raise ValueError
        if any(
            (sector_id in claimed_mini) != (mini_fat[sector_id] != _CFB_FREE)
            for sector_id in range(mini_sector_count)
        ) or any(value != _CFB_FREE for value in mini_fat[mini_sector_count:]):
            raise ValueError

        root_entries = {
            records[index]["name"]: index for index in children_by_parent.get(0, [])
        }
        word_index = root_entries.get("WordDocument")
        if word_index is None or records[word_index].get("type") != 2:
            raise ValueError
        word_data = stream_payloads[word_index]
        if len(word_data) < 32 or int.from_bytes(word_data[:2], "little") != 0xA5EC:
            raise ValueError
        n_fib = int.from_bytes(word_data[2:4], "little")
        if not 0x0065 <= n_fib <= 0x0200:
            raise ValueError
        table_name = "1Table" if int.from_bytes(word_data[10:12], "little") & 0x0200 else "0Table"
        table_index = root_entries.get(table_name)
        if (
            table_index is None or records[table_index].get("type") != 2
            or not stream_payloads.get(table_index)
        ):
            raise ValueError
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise ValueError("DOC 文件容器无效或不是 Word 97-2003 文档") from exc
    finally:
        if descriptor is not None:
            os.close(descriptor)


def build_package(value: PackageInput, output_root: Path) -> PackageResult:
    missing = sorted(REQUIRED_INPUT_ROLES - set(value.artifacts))
    unexpected = sorted(set(value.artifacts) - INPUT_ROLES)
    if missing or unexpected:
        raise ValueError(f"结果文件角色不完整：缺少={missing}，未知={unexpected}")
    source_root = value.source_root.resolve(strict=True)
    _validate_input_paths(value.artifacts, source_root)
    output_root.mkdir(parents=True, exist_ok=True)
    if any(output_root.iterdir()):
        raise ValueError("结果包目录必须为空")

    targets = _copy_inputs(value, output_root)
    quality = _public_copy(value.quality)
    versions = _public_copy(value.versions)
    quality_json = output_root / "quality-report.json"
    quality_json.write_text(json.dumps(quality, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8")
    quality_html = output_root / "质量报告.html"
    _render_quality_html(quality, versions, quality_html)
    targets.update(quality_json=quality_json, quality_html=quality_html)

    for role, path in targets.items():
        _validate_artifact(role, path)
    records = [artifact_record(role, targets[role], output_root) for role in sorted(targets)]
    manifest_data = {
        "schema_version": 1,
        "source_name": Path(value.source_name).name,
        "versions": versions,
        "artifacts": records,
    }
    _assert_public_safe(manifest_data)
    manifest = output_root / "manifest.json"
    manifest.write_text(
        json.dumps(manifest_data, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8",
    )
    verification = verify_manifest(manifest)
    if not verification.ok:
        raise ValueError("结果包校验失败：" + "；".join(verification.errors))
    zip_path = output_root / f"{_safe_stem(value.source_name)}-翻译结果包.zip"
    _write_deterministic_zip(output_root, zip_path)
    zip_verification = verify_zip_against_manifest(zip_path, manifest)
    if not zip_verification.ok:
        zip_path.unlink(missing_ok=True)
        raise ValueError("结果包 ZIP 校验失败：" + "；".join(zip_verification.errors))
    return PackageResult(output_root, manifest, quality_json, quality_html, zip_path)


def artifact_record(role: str, path: Path, root: Path) -> dict:
    root_resolved = root.resolve(strict=True)
    if path.is_symlink():
        raise ValueError("结果包包含不安全路径")
    resolved = path.resolve(strict=True)
    try:
        relative = resolved.relative_to(root_resolved)
    except ValueError as exc:
        raise ValueError("结果包包含越界路径") from exc
    if any(part == ".." for part in relative.parts) or _tree_has_symlink(resolved):
        raise ValueError("结果包包含不安全路径")
    return {
        "role": role,
        "path": relative.as_posix(),
        "sha256": _hash_path(resolved),
        "size": _path_size(resolved),
        "status": "ready",
    }


def verify_manifest(manifest_path: Path) -> ManifestVerification:
    errors: list[str] = []
    try:
        root = manifest_path.parent.resolve(strict=True)
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
    except Exception as exc:
        return ManifestVerification(False, (f"清单不可读取：{exc}",))
    records = data.get("artifacts")
    if not isinstance(records, list):
        return ManifestVerification(False, ("清单缺少 artifacts",))
    roles = {str(record.get("role")) for record in records if isinstance(record, dict)}
    if not REQUIRED_ROLES.issubset(roles):
        errors.append("清单角色不完整")
    if roles - ALLOWED_ROLES:
        errors.append("清单包含未知角色")
    for record in records:
        if not isinstance(record, dict):
            errors.append("清单包含非法记录")
            continue
        raw_path = str(record.get("path") or "")
        relative = Path(raw_path)
        if relative.is_absolute() or ".." in relative.parts:
            errors.append(f"路径不安全：{raw_path}")
            continue
        path = root / relative
        try:
            resolved = path.resolve(strict=True)
            resolved.relative_to(root)
        except (OSError, ValueError):
            errors.append(f"文件缺失或越界：{raw_path}")
            continue
        if path.is_symlink() or _tree_has_symlink(path):
            errors.append(f"路径含符号链接：{raw_path}")
            continue
        if _hash_path(resolved) != record.get("sha256"):
            errors.append(f"文件哈希不匹配：{raw_path}")
        if _path_size(resolved) != record.get("size"):
            errors.append(f"文件大小不匹配：{raw_path}")
    try:
        _assert_public_safe(data)
    except ValueError as exc:
        errors.append(str(exc))
    return ManifestVerification(not errors, tuple(errors))


def verify_zip_against_manifest(zip_path: Path, manifest_path: Path) -> ManifestVerification:
    manifest_result = verify_manifest(manifest_path)
    if not manifest_result.ok:
        return manifest_result
    errors: list[str] = []
    root = manifest_path.parent.resolve(strict=True)
    try:
        expected = {
            path.relative_to(root).as_posix(): (path.stat().st_size, _hash_path(path))
            for path in root.rglob("*")
            if path.is_file() and path.resolve() != zip_path.resolve()
        }
        with zipfile.ZipFile(zip_path) as archive:
            files = [item for item in archive.infolist() if not item.is_dir()]
            names = [item.filename for item in files]
            if len(names) != len(set(names)):
                errors.append("ZIP 包含重复文件名")
            for name in names:
                relative = Path(name)
                if relative.is_absolute() or ".." in relative.parts:
                    errors.append(f"ZIP 路径不安全：{name}")
            if set(names) != set(expected):
                missing = sorted(set(expected) - set(names))
                extra = sorted(set(names) - set(expected))
                errors.append(f"ZIP 成员不一致：缺少={missing}，多出={extra}")
            for item in files:
                if item.filename not in expected:
                    continue
                payload = archive.read(item)
                size, digest = expected[item.filename]
                if len(payload) != size or hashlib.sha256(payload).hexdigest() != digest:
                    errors.append(f"ZIP 文件校验失败：{item.filename}")
    except Exception as exc:
        errors.append(f"ZIP 无法读取：{exc}")
    return ManifestVerification(not errors, tuple(errors))


def _copy_inputs(value: PackageInput, root: Path) -> dict[str, Path]:
    targets = {
        "source": root / "source" / Path(value.source_name).name,
        "layout_pdf": root / "outputs" / "固定版中文.pdf",
        "reader_pdf": root / "outputs" / "完整阅读版.pdf",
        "editable_docx": root / "outputs" / "可编辑中文版.docx",
        "bilingual_web": root / "bilingual-web",
        "images": root / "images",
    }
    for role in ("source", "layout_pdf", "reader_pdf", "editable_docx"):
        target = targets[role]
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(value.artifacts[role], target)
    shutil.copytree(Path(value.artifacts["bilingual_web"]).parent, targets["bilingual_web"])
    shutil.copytree(Path(value.artifacts["images"]).parent, targets["images"])
    _write_deterministic_zip(targets["images"], targets["images"] / "图片对照.zip")
    if "translated_markdown" in value.artifacts:
        target = root / "outputs" / "中文译文.md"
        target.parent.mkdir(parents=True, exist_ok=True)
        _copy_translated_markdown(value.artifacts["translated_markdown"], target, targets["images"], root)
        targets["translated_markdown"] = target
    return targets


def _validate_input_paths(artifacts: dict[str, Path], root: Path) -> None:
    for role, raw in artifacts.items():
        path = Path(raw)
        if path.is_symlink():
            raise ValueError(f"{role} 使用了不安全的符号链接")
        try:
            resolved = path.resolve(strict=True)
            resolved.relative_to(root)
        except (OSError, ValueError) as exc:
            raise ValueError(f"{role} 文件缺失或超出任务目录") from exc
        if _tree_has_symlink(resolved if resolved.is_dir() else resolved.parent):
            raise ValueError(f"{role} 路径包含符号链接")


def _validate_artifact(role: str, path: Path) -> None:
    if role in {"layout_pdf", "reader_pdf"}:
        try:
            with fitz.open(path) as pdf:
                if pdf.page_count < 1:
                    raise ValueError("PDF 没有页面")
                for page in pdf:
                    _ = page.rect
        except Exception as exc:
            raise ValueError(f"{role} PDF 无法读取：{exc}") from exc
    elif role == "source":
        _validate_source_document(path)
    elif role == "editable_docx":
        if not zipfile.is_zipfile(path):
            raise ValueError("可编辑 Word 不是有效的 DOCX")
        try:
            Document(path)
        except Exception as exc:
            raise ValueError(f"可编辑 Word 无法读取：{exc}") from exc
    elif role == "images":
        mapping = path / "image-map.json"
        try:
            data = json.loads(mapping.read_text(encoding="utf-8"))
            if not isinstance(data.get("images"), list):
                raise ValueError("images 必须为数组")
        except Exception as exc:
            raise ValueError(f"图片清单无效：{exc}") from exc
    elif role == "bilingual_web":
        _validate_offline_web(path)
    elif role == "quality_json":
        data = json.loads(path.read_text(encoding="utf-8"))
        _assert_public_safe(data)
    elif role == "quality_html":
        if "<html" not in path.read_text(encoding="utf-8").lower():
            raise ValueError("质量报告 HTML 无效")
    elif role == "translated_markdown":
        try:
            path.read_text(encoding="utf-8")
        except UnicodeDecodeError as exc:
            raise ValueError("中文译文 Markdown 不是 UTF-8") from exc
        _validate_markdown_images(path)


def _validate_source_document(path: Path) -> None:
    """Validate the original artifact according to the accepted library type."""
    suffix = path.suffix.lower()
    if suffix == ".pdf":
        try:
            with fitz.open(path) as pdf:
                if pdf.page_count < 1:
                    raise ValueError("PDF 没有页面")
        except Exception as exc:
            raise ValueError(f"source PDF 无法读取：{exc}") from exc
    elif suffix == ".docx":
        try:
            Document(path)
        except Exception as exc:
            raise ValueError(f"source DOCX 无法读取：{exc}") from exc
    elif suffix == ".doc":
        validate_legacy_doc(path)
    elif suffix in {".txt", ".md", ".markdown"}:
        try:
            path.read_text(encoding="utf-8")
        except UnicodeDecodeError as exc:
            raise ValueError("source TXT/Markdown 不是 UTF-8") from exc
    else:
        raise ValueError("source 文档类型不受支持")


def _validate_offline_web(directory: Path) -> None:
    index = directory / "index.html"
    content = index.read_text(encoding="utf-8")
    for target in re.findall(r"(?:src|href)\s*=\s*['\"]([^'\"]+)['\"]", content, re.IGNORECASE):
        if target.startswith(("#", "data:")):
            continue
        relative = Path(target)
        if relative.is_absolute() or ".." in relative.parts or _ADDRESS.search(target):
            raise ValueError(f"离线网页引用了非本地资源：{target}")
        if not (index.parent / relative).is_file():
            raise ValueError(f"离线网页资源缺失：{target}")


_MARKDOWN_IMAGE = re.compile(r"!\[([^]]*)]\(([^)]+)\)")


def _copy_translated_markdown(source: Path, target: Path, images: Path, root: Path) -> None:
    content = Path(source).read_text(encoding="utf-8")
    try:
        image_map = json.loads((images / "image-map.json").read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        image_map = {"images": []}
    slots = [
        record
        for record in image_map.get("images") or []
        if isinstance(record, dict)
    ]
    legacy_index = 0

    def trusted_candidate(candidate: Path) -> Path | None:
        resolved = candidate.resolve()
        try:
            resolved.relative_to(root.resolve())
        except ValueError:
            return None
        return resolved if resolved.is_file() else None

    def rewrite(match: re.Match) -> str:
        nonlocal legacy_index
        alt, raw_url = match.group(1), unquote(match.group(2).strip())
        canonical = raw_url.startswith("../images/original/")
        candidate = trusted_candidate(target.parent / raw_url)
        if candidate is None and not canonical:
            record = slots[legacy_index] if legacy_index < len(slots) else None
            legacy_index += 1
            if record and record.get("status") == "ok" and record.get("original"):
                candidate = trusted_candidate(images / str(record["original"]))
        if candidate is None:
            return "> ⚠ 原始图片资源不可用"
        relative = Path("..") / candidate.relative_to(root.resolve())
        return f"![{alt}]({quote(relative.as_posix(), safe='/')})"

    target.write_text(_MARKDOWN_IMAGE.sub(rewrite, content), encoding="utf-8")


def _validate_markdown_images(path: Path) -> None:
    content = path.read_text(encoding="utf-8")
    root = path.parent.parent.resolve()
    for _alt, raw_url in _MARKDOWN_IMAGE.findall(content):
        relative = Path(unquote(raw_url.strip()))
        if relative.is_absolute() or ".." not in relative.parts:
            raise ValueError("中文译文 Markdown 图片路径无效")
        candidate = (path.parent / relative).resolve()
        try:
            candidate.relative_to(root)
        except ValueError as exc:
            raise ValueError("中文译文 Markdown 图片路径越界") from exc
        if not candidate.is_file():
            raise ValueError("中文译文 Markdown 图片缺失")


def _render_quality_html(quality: dict, versions: dict, destination: Path) -> None:
    environment = Environment(
        loader=FileSystemLoader(Path(__file__).parents[1] / "web" / "templates"),
        autoescape=select_autoescape(["html"]),
    )
    template = environment.get_template("quality_report.html")
    destination.write_text(
        template.render(quality=quality, versions=versions), encoding="utf-8",
    )


def _public_copy(value):
    if isinstance(value, dict):
        return {
            str(key): _public_copy(item)
            for key, item in value.items()
            if not _SENSITIVE_KEY.search(str(key))
        }
    if isinstance(value, (list, tuple)):
        return [_public_copy(item) for item in value]
    if isinstance(value, str) and _ADDRESS.search(value):
        return "[已移除内部地址]"
    if isinstance(value, Path):
        return value.name
    return value


def _assert_public_safe(value, path: str = "root") -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            if _SENSITIVE_KEY.search(str(key)):
                raise ValueError(f"公开结果包含敏感字段：{path}.{key}")
            _assert_public_safe(item, f"{path}.{key}")
    elif isinstance(value, list):
        for index, item in enumerate(value):
            _assert_public_safe(item, f"{path}[{index}]")
    elif isinstance(value, str) and _ADDRESS.search(value):
        raise ValueError(f"公开结果包含服务地址：{path}")


def _hash_path(path: Path) -> str:
    digest = hashlib.sha256()
    if path.is_file():
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest()
    for item in sorted(p for p in path.rglob("*") if p.is_file()):
        relative = item.relative_to(path).as_posix().encode("utf-8")
        digest.update(relative)
        digest.update(b"\0")
        digest.update(bytes.fromhex(_hash_path(item)))
    return digest.hexdigest()


def _path_size(path: Path) -> int:
    return path.stat().st_size if path.is_file() else sum(
        item.stat().st_size for item in path.rglob("*") if item.is_file()
    )


def _tree_has_symlink(path: Path) -> bool:
    return path.is_symlink() or (path.is_dir() and any(item.is_symlink() for item in path.rglob("*")))


def _safe_stem(name: str) -> str:
    value = re.sub(r"[^\w\u3400-\u9fff.-]+", "-", Path(name).stem, flags=re.UNICODE).strip(".-")
    return value[:80] or "document"


def _write_deterministic_zip(root: Path, destination: Path) -> None:
    files = sorted(
        item for item in root.rglob("*")
        if item.is_file() and item.resolve() != destination.resolve()
    )
    with zipfile.ZipFile(destination, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as archive:
        for path in files:
            info = zipfile.ZipInfo(path.relative_to(root).as_posix(), date_time=(1980, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o100644 << 16
            archive.writestr(info, path.read_bytes(), compress_type=zipfile.ZIP_DEFLATED, compresslevel=9)
