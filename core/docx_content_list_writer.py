"""Fail-closed writer for DOCX content-list translation results.

The content-list JSON is an untrusted task artifact.  This module verifies the
immutable snapshot emitted by :mod:`core.docx_content_list` before asking the
OOXML patcher to make any change.  The patcher remains the final authority for
visible-text IDs and package-structure preservation.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import tempfile
import zipfile
from copy import deepcopy
from html.parser import HTMLParser
from pathlib import Path
from typing import Callable

from lxml import etree as ET

from core.docx_content_list import _canonical_hash
from core.ooxml_docx import _open_checked, _parse, _read_member, patch_docx, scan_docx


CancelledCb = Callable[[], bool]
_STATUSES = frozenset({"success", "failed", "fallback", "skipped", "unknown"})
_DYNAMIC_FIELDS = frozenset({
    "translation_status", "translation_error", "auxiliary_translation",
    "table_translation_partial", "table_translation_success_cell_count",
    "table_translation_fallback_cell_count", "table_translation_fallbacks",
})
_W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"


class _TableParser(HTMLParser):
    """Parse only the table markup emitted by the local content-list builder."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.stack: list[str] = []
        self.rows: list[list[str]] = []
        self._current: list[str] | None = None
        self._cell: list[str] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if attrs or tag not in {"table", "tbody", "tr", "td"}:
            raise ValueError("DOCX 表格译文格式无效")
        parents = {"table": (), "tbody": ("table",), "tr": ("tbody",), "td": ("tr",)}
        if (tag == "table" and self.stack) or (tag != "table" and (not self.stack or self.stack[-1] not in parents[tag])):
            raise ValueError("DOCX 表格译文结构无效")
        self.stack.append(tag)
        if tag == "tr": self._current = []
        if tag == "td": self._cell = []

    def handle_endtag(self, tag: str) -> None:
        if not self.stack or self.stack[-1] != tag:
            raise ValueError("DOCX 表格译文结构无效")
        self.stack.pop()
        if tag == "td":
            assert self._cell is not None and self._current is not None
            self._current.append("".join(self._cell)); self._cell = None
        elif tag == "tr":
            assert self._current is not None
            self.rows.append(self._current); self._current = None

    def handle_data(self, data: str) -> None:
        if self._cell is None: raise ValueError("DOCX 表格译文结构无效")
        self._cell.append(data)

    def close(self) -> None:
        super().close()
        if self.stack or not self.rows:
            raise ValueError("DOCX 表格译文结构无效")


def _table_cells(value: object) -> list[list[str]]:
    if not isinstance(value, str): raise ValueError("DOCX 表格译文无效")
    parser = _TableParser()
    try:
        parser.feed(value); parser.close()
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError("DOCX 表格译文无效") from exc
    return parser.rows


def _cancelled(callback: CancelledCb | None) -> None:
    if callback is not None and callback():
        raise InterruptedError("DOCX 回写已取消")


def _regular(path: Path, label: str) -> os.stat_result:
    try:
        entry = path.lstat()
    except OSError as exc:
        raise ValueError(f"{label}无法安全读取") from exc
    if stat.S_ISLNK(entry.st_mode) or not stat.S_ISREG(entry.st_mode):
        raise ValueError(f"{label}必须是非符号链接的常规文件")
    return entry


def _safe_directory(path: Path, label: str) -> Path:
    value = Path(path)
    if ".." in value.parts:
        raise ValueError(f"{label}路径不得包含上级目录")
    current = value.absolute()
    while True:
        try:
            entry = current.lstat()
        except OSError as exc:
            raise ValueError(f"{label}目录无法安全访问") from exc
        if stat.S_ISLNK(entry.st_mode) or not stat.S_ISDIR(entry.st_mode):
            raise ValueError(f"{label}目录不得包含符号链接或特殊文件")
        if current == current.parent:
            return value.absolute()
        current = current.parent


def _sha256(path: Path, cancelled: CancelledCb | None) -> str:
    digest = hashlib.sha256()
    descriptor: int | None = None
    try:
        descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0))
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise ValueError("DOCX 源文件必须是非符号链接的常规文件")
        with os.fdopen(descriptor, "rb", closefd=True) as stream:
            descriptor = None
            while chunk := stream.read(65536):
                _cancelled(cancelled)
                digest.update(chunk)
    except OSError as exc:
        raise ValueError("DOCX 源文件无法安全读取") from exc
    finally:
        if descriptor is not None:
            os.close(descriptor)
    return digest.hexdigest()


def _load_snapshot(path: Path) -> tuple[dict, list[dict]]:
    _regular(path, "DOCX 快照")
    try:
        raw = json.loads(
            path.read_text(encoding="utf-8"),
            parse_constant=lambda _value: (_ for _ in ()).throw(ValueError("非有限数值")),
        )
    except (OSError, UnicodeError, ValueError, json.JSONDecodeError) as exc:
        raise ValueError("DOCX 快照无效") from exc
    required = {
        "schema_version", "source_hash", "scan_snapshot", "structural_hash",
        "source_text_hash", "anchors", "assets", "content_list_hash",
    }
    if not isinstance(raw, dict) or set(raw) != required or raw.get("schema_version") != 1:
        raise ValueError("DOCX 快照无效")
    if not isinstance(raw["source_hash"], str) or len(raw["source_hash"]) != 64:
        raise ValueError("DOCX 快照无效")
    if not isinstance(raw["structural_hash"], str) or len(raw["structural_hash"]) != 64:
        raise ValueError("DOCX 快照无效")
    if not isinstance(raw["anchors"], dict) or not raw["anchors"]:
        raise ValueError("DOCX 快照锚点无效")
    if not isinstance(raw["assets"], list) or not isinstance(raw["scan_snapshot"], dict):
        raise ValueError("DOCX 快照无效")
    for source_id, anchor in raw["anchors"].items():
        if not isinstance(source_id, str) or not source_id or not isinstance(anchor, dict):
            raise ValueError("DOCX 快照锚点无效")
    for asset in raw["assets"]:
        if not isinstance(asset, dict) or set(asset) != {"image_ref", "sha256"}:
            raise ValueError("DOCX 快照资源无效")
        ref, digest = asset["image_ref"], asset["sha256"]
        parts = Path(ref).parts if isinstance(ref, str) else ()
        if not isinstance(ref, str) or Path(ref).is_absolute() or ".." in parts or parts[:1] != ("assets",) or len(parts) != 2:
            raise ValueError("DOCX 快照资源路径不安全")
        if not isinstance(digest, str) or len(digest) != 64:
            raise ValueError("DOCX 快照资源无效")
    content_list = path.parent / "content_list.json"
    _regular(content_list, "DOCX 内容清单")
    try:
        payload = content_list.read_bytes()
        if hashlib.sha256(payload).hexdigest() != raw["content_list_hash"]:
            raise ValueError("DOCX 内容清单哈希与快照不一致")
        baseline = json.loads(payload.decode("utf-8"), parse_constant=lambda _value: (_ for _ in ()).throw(ValueError("非有限数值")))
    except (OSError, UnicodeError, ValueError, json.JSONDecodeError) as exc:
        raise ValueError("DOCX 内容清单无效") from exc
    if not isinstance(baseline, list) or not all(isinstance(item, dict) for item in baseline):
        raise ValueError("DOCX 内容清单无效")
    source_texts: list[tuple[str, str]] = []
    for item in baseline:
        if item.get("type") == "text" and isinstance(item.get("source_id"), str) and isinstance(item.get("text"), str):
            source_texts.append((item["source_id"], item["text"]))
        if item.get("type") == "table":
            for row in item.get("rows", []):
                for cell in row.get("cells", []) if isinstance(row, dict) else []:
                    if isinstance(cell, dict) and isinstance(cell.get("source_id"), str) and isinstance(cell.get("text"), str) and cell["text"]:
                        source_texts.append((cell["source_id"], cell["text"]))
    if _canonical_hash(sorted(source_texts)) != raw["source_text_hash"]:
        raise ValueError("DOCX 源文本哈希与快照不一致")
    assets_root = path.parent / "assets"
    _safe_directory(assets_root, "DOCX 图片资源")
    for asset in raw["assets"]:
        asset_path = assets_root / Path(asset["image_ref"]).name
        if _sha256(_regular_asset(asset_path), None) != asset["sha256"]:
            raise ValueError("DOCX 图片资源哈希与快照不一致")
    return raw, baseline


def _regular_asset(path: Path) -> Path:
    _regular(path, "DOCX 图片资源")
    return path


def _validate_snapshot_for_source(snapshot: dict, source: Path, cancelled: CancelledCb | None):
    if _sha256(source, cancelled) != snapshot["source_hash"]:
        raise ValueError("DOCX 源文件哈希与快照不一致")
    scan = scan_docx(source, cancelled=cancelled)
    scan_snapshot = snapshot["scan_snapshot"]
    if (
        scan_snapshot.get("story_structure_hashes") != [list(value) for value in scan.snapshot.story_structure_hashes]
        or scan_snapshot.get("non_text_member_hashes") != [list(value) for value in scan.snapshot.non_text_member_hashes]
    ):
        raise ValueError("DOCX 结构快照不一致")
    structural = _canonical_hash({
        "story_structure_hashes": scan_snapshot["story_structure_hashes"],
        "non_text_member_hashes": scan_snapshot["non_text_member_hashes"],
        "anchors": snapshot["anchors"],
    })
    if structural != snapshot["structural_hash"]:
        raise ValueError("DOCX 结构快照不一致")
    return scan


def _register(seen: dict[str, dict], source_id: object, anchor: object, expected: dict[str, dict]) -> None:
    if not isinstance(source_id, str) or not source_id:
        raise ValueError("译文内容清单缺少 source_id")
    if source_id in seen:
        raise ValueError("译文内容清单包含重复 source_id")
    if source_id not in expected:
        raise ValueError("译文内容清单包含未知 source_id")
    if anchor is not None and anchor != expected[source_id]:
        raise ValueError("译文内容清单锚点与快照不一致")
    seen[source_id] = expected[source_id]


def _static_item(item: dict) -> dict:
    result = deepcopy(item)
    for key in list(result):
        if key in _DYNAMIC_FIELDS or key.startswith("translated_"):
            result.pop(key)
    return result


def _validate_id_inventory(items: list[dict], expected: dict[str, dict]) -> None:
    seen: set[str] = set()
    def add(value: object) -> None:
        if not isinstance(value, str) or not value:
            raise ValueError("译文内容清单缺少 source_id")
        if value in seen: raise ValueError("译文内容清单包含重复 source_id")
        seen.add(value)
    for item in items:
        if not isinstance(item, dict): raise ValueError("译文内容清单项目无效")
        add(item.get("source_id"))
        if item.get("type") == "table":
            for row in item.get("rows", []):
                if not isinstance(row, dict): raise ValueError("DOCX 表格译文无效")
                add(row.get("source_id"))
                for cell in row.get("cells", []):
                    if not isinstance(cell, dict): raise ValueError("DOCX 表格译文无效")
                    add(cell.get("source_id"))
    if seen != set(expected): raise ValueError("译文内容清单缺少或多出 source_id")


def _table_scan_items(source: Path, scan, expected: dict[str, dict]) -> dict[str, tuple]:
    """Map immutable table-cell anchors to the scanner's paragraph segment IDs."""
    by_anchor = {
        (anchor.get("story_part"), anchor.get("table_index"), anchor.get("row_index"), anchor.get("cell_index")): source_id
        for source_id, anchor in expected.items()
        if {"story_part", "table_index", "row_index", "cell_index"} <= set(anchor)
    }
    mapped: dict[str, list] = {}
    scans_by_paragraph: dict[tuple[str, int], list] = {}
    for item in scan.items:
        scans_by_paragraph.setdefault((item.part, item.paragraph_index), []).append(item)
    archive = None
    try:
        archive, _infos = _open_checked(source)
        for part in {key[0] for key in by_anchor}:
            info = archive.getinfo(part)
            data, _digest = _read_member(archive, info, limit=32 * 1024 * 1024)
            root = _parse(data, part)
            paragraphs = list(root.iter(f"{{{_W}}}p"))
            indexes = {node: index for index, node in enumerate(paragraphs)}
            for table_index, table in enumerate(root.iter(f"{{{_W}}}tbl")):
                for row_index, row in enumerate(table.findall(f"{{{_W}}}tr")):
                    for cell_index, cell in enumerate(row.findall(f"{{{_W}}}tc")):
                        source_id = by_anchor.get((part, table_index, row_index, cell_index))
                        if source_id is None: continue
                        for paragraph in cell.iter(f"{{{_W}}}p"):
                            nearest_table = next((parent for parent in paragraph.iterancestors() if parent.tag == f"{{{_W}}}tbl"), None)
                            if nearest_table is not table: continue
                            mapped.setdefault(source_id, []).extend(scans_by_paragraph.get((part, indexes[paragraph]), ()))
    except (KeyError, OSError, zipfile.BadZipFile, ET.XMLSyntaxError, ValueError) as exc:
        raise ValueError("DOCX 表格锚点无法安全读取") from exc
    finally:
        if archive is not None: archive.close()
    return {source_id: tuple(values) for source_id, values in mapped.items()}


def _validate_items(items: list[dict], snapshot: dict, baseline: list[dict], source: Path, scan) -> dict[str, str]:
    if not isinstance(items, list):
        raise ValueError("译文内容清单必须是对象数组")
    expected: dict[str, dict] = snapshot["anchors"]
    _validate_id_inventory(items, expected)
    if [_static_item(item) if isinstance(item, dict) else item for item in items] != baseline:
        raise ValueError("译文内容清单与快照源内容不一致")
    seen: dict[str, dict] = {}
    replacements: dict[str, str] = {}
    expected_assets = {asset["image_ref"] for asset in snapshot["assets"]}
    for item in items:
        if not isinstance(item, dict):
            raise ValueError("译文内容清单项目无效")
        source_id, kind = item.get("source_id"), item.get("type")
        if not isinstance(kind, str):
            raise ValueError("译文内容清单项目类型无效")
        _register(seen, source_id, item.get("source_anchor"), expected)
        status = item.get("translation_status")
        if not isinstance(status, str) or status not in _STATUSES:
            raise ValueError("译文内容清单翻译状态无效")
        if item.get("translatable") is False and status != "skipped":
            raise ValueError("DOCX 不可翻译内容必须保持跳过状态")
        if kind in {"equation", "image"} and status != "skipped":
            raise ValueError("DOCX 公式和图片必须保持跳过状态")
        if kind == "image":
            ref = item.get("image_ref")
            if not isinstance(ref, str) or ref not in expected_assets:
                raise ValueError("DOCX 图片资源引用与快照不一致")
        if kind == "text" and status == "success":
            value = item.get("translated_text")
            if not isinstance(value, str):
                raise ValueError("成功译文缺少 translated_text")
            replacements[source_id] = value
        if kind == "table":
            rows = item.get("rows")
            if not isinstance(rows, list):
                raise ValueError("DOCX 表格译文无效")
            for row in rows:
                if not isinstance(row, dict):
                    raise ValueError("DOCX 表格译文无效")
                _register(seen, row.get("source_id"), None, expected)
                cells = row.get("cells")
                if not isinstance(cells, list):
                    raise ValueError("DOCX 表格译文无效")
                for cell in cells:
                    if not isinstance(cell, dict):
                        raise ValueError("DOCX 表格译文无效")
                    _register(seen, cell.get("source_id"), cell.get("source_anchor"), expected)
            if status == "success":
                source_cells = _table_cells(item.get("table_body"))
                translated_cells = _table_cells(item.get("translated_table_body"))
                if [len(row) for row in source_cells] != [len(row) for row in translated_cells]:
                    raise ValueError("DOCX 表格译文维度不一致")
                flat_cells = [cell for row in item["rows"] for cell in row["cells"]]
                flat_translated = [cell for row in translated_cells for cell in row]
                if len(flat_cells) != len(flat_translated):
                    raise ValueError("DOCX 表格译文维度不一致")
                table_scans = _table_scan_items(source, scan, expected)
                for cell, translated in zip(flat_cells, flat_translated):
                    scan_items = table_scans.get(cell["source_id"], ())
                    if translated != cell.get("text", ""):
                        if (
                            cell.get("writeback_safe") is not True
                            or len(scan_items) != 1
                        ):
                            raise ValueError("DOCX 表格单元格无法安全回写")
                        replacements[scan_items[0].id] = translated
    if set(seen) != set(expected):
        raise ValueError("译文内容清单缺少或多出 source_id")
    return replacements


def _safe_destination(
    source: Path, destination: Path, destination_root: Path | None = None,
) -> Path:
    value = Path(destination)
    if value.is_absolute() or value.suffix.casefold() != ".docx" or ".." in value.parts:
        raise ValueError("DOCX 输出路径不安全")
    if destination_root is not None:
        if len(value.parts) != 1:
            raise ValueError("DOCX 输出路径不安全")
        parent = _safe_directory(Path(destination_root), "DOCX 输出")
    else:
        parent = _safe_directory(value.parent, "DOCX 输出")
    result = parent / value.name
    try:
        entry = result.lstat()
    except FileNotFoundError:
        entry = None
    except OSError as exc:
        raise ValueError("DOCX 输出路径无法安全访问") from exc
    if entry is not None and (stat.S_ISLNK(entry.st_mode) or not stat.S_ISREG(entry.st_mode)):
        raise ValueError("DOCX 输出路径必须是非符号链接的常规文件")
    try:
        if source.resolve(strict=True) == result.resolve(strict=False):
            raise ValueError("DOCX 输出不能覆盖源文件")
    except OSError as exc:
        raise ValueError("DOCX 输出路径无法安全解析") from exc
    return result


def _cleanup_stage(stage: Path) -> None:
    try:
        shutil.rmtree(stage)
    except OSError:
        try:
            marker = stage / "retained_cleanup_pending"
            fd = os.open(marker, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
            os.write(fd, b"cleanup_pending\n"); os.fsync(fd); os.close(fd)
        except OSError:
            pass


def write_translated_docx(
    source_docx: Path,
    translated_items: list[dict],
    snapshot_path: Path,
    destination: Path,
    *,
    cancelled: CancelledCb | None = None,
    destination_root: Path | None = None,
) -> Path:
    """Patch successful source IDs atomically and verify the original snapshot."""
    source = Path(source_docx)
    if source.suffix.casefold() != ".docx":
        raise ValueError("仅支持 .docx 源文件")
    _regular(source, "DOCX 源文件")
    _safe_directory(source.parent, "DOCX 源")
    output = _safe_destination(source, Path(destination), destination_root)
    _cancelled(cancelled)
    snapshot, baseline = _load_snapshot(Path(snapshot_path))
    scan = _validate_snapshot_for_source(snapshot, source, cancelled)
    replacements = _validate_items(translated_items, snapshot, baseline, source, scan)
    # Table anchors require a second, independently checked package read.  Do
    # not publish if the source changed between the snapshot check and that
    # lookup (including a same-name replace attack).
    scan = _validate_snapshot_for_source(snapshot, source, cancelled)
    _cancelled(cancelled)
    values = {item.id: replacements.get(item.id, item.text) for item in scan.items}
    stage: Path | None = None
    parent_fd: int | None = None
    stage_fd: int | None = None
    try:
        stage = Path(tempfile.mkdtemp(prefix=f".{output.name}.write-", dir=output.parent))
        parent_fd = os.open(output.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0))
        stage_fd = os.open(stage, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0))
        staged_output = stage / output.name
        patch_docx(source, staged_output, values, scan=scan, cancelled=cancelled)
        _cancelled(cancelled)
        os.replace(output.name, output.name, src_dir_fd=stage_fd, dst_dir_fd=parent_fd)
        return output
    except InterruptedError:
        raise
    except ValueError:
        raise
    except (OSError, RuntimeError) as exc:
        raise ValueError("DOCX 回写失败") from exc
    finally:
        if stage_fd is not None: os.close(stage_fd)
        if parent_fd is not None: os.close(parent_fd)
        if stage is not None:
            _cleanup_stage(stage)


__all__ = ["write_translated_docx"]
