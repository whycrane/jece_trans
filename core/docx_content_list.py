"""Build a secure, deterministic content-list projection of a DOCX package.

The OOXML scanner remains the authority for package validation and visible text
selection.  This module only projects that validated result into JSON and
copies explicitly related embedded images into a private task directory.
"""
from __future__ import annotations

import hashlib
import html
import json
import base64
import errno
import fcntl
import os
import re
import shutil
import stat
import tempfile
import zipfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Callable

from lxml import etree as ET

from core.ooxml_docx import (
    DocxScan,
    _is_translatable,
    _paragraph_segments,
    _visible_reference,
    normalise_relationship_target,
    scan_docx,
)


W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
R = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
A = "http://schemas.openxmlformats.org/drawingml/2006/main"
V = "urn:schemas-microsoft-com:vml"
M = "http://schemas.openxmlformats.org/officeDocument/2006/math"
NS = {"w": W}
CancelledCb = Callable[[], bool]
_HEADING = re.compile(r"heading\s*([1-9])", re.IGNORECASE)
_RELATIONSHIP_ID = re.compile(r"[A-Za-z_][A-Za-z0-9._-]{0,127}")
_NOTE_ID = re.compile(r"-?\d+")
_SAFE_IMAGE_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".bmp": "image/bmp",
    ".tif": "image/tiff",
    ".tiff": "image/tiff",
}
_MAX_FROZEN_SOURCE_BYTES = 1024 * 1024 * 1024
_MAX_OMML_NODES = 10_000
_MAX_OMML_DEPTH = 64
_MAX_OMML_DISPLAY = 20_000


def _omml_display_text(equation: ET._Element) -> str:
    """Serialize bounded OMML into deterministic, readable plain formula text."""
    if sum(1 for _node in equation.iter()) > _MAX_OMML_NODES:
        raise ValueError("DOCX 公式结构超过安全上限")

    def children(node: ET._Element) -> list[ET._Element]:
        return [child for child in node if not _lname(child.tag).endswith("Pr")]

    def child(node: ET._Element | None, name: str) -> ET._Element | None:
        if node is None:
            return None
        return next((value for value in children(node) if _lname(value.tag) == name), None)

    def attribute(node: ET._Element | None, name: str, default: str) -> str:
        if node is None:
            return default
        return next(
            (str(value) for key, value in node.attrib.items() if _lname(key) == name),
            default,
        )

    def bounded(value: str) -> str:
        if len(value) > _MAX_OMML_DISPLAY:
            raise ValueError("DOCX 公式显示文本超过安全上限")
        return value

    def render(node: ET._Element | None, depth: int = 0) -> str:
        if node is None:
            return ""
        if depth > _MAX_OMML_DEPTH:
            raise ValueError("DOCX 公式嵌套超过安全上限")
        tag = _lname(node.tag)
        if tag == "t":
            return bounded(str(node.text or ""))
        if tag.endswith("Pr") or tag == "ctrlPr":
            return ""
        if tag == "f":
            return bounded(f"({render(child(node, 'num'), depth + 1)})/({render(child(node, 'den'), depth + 1)})")
        if tag == "sSup":
            return bounded(f"{render(child(node, 'e'), depth + 1)}^({render(child(node, 'sup'), depth + 1)})")
        if tag == "sSub":
            return bounded(f"{render(child(node, 'e'), depth + 1)}_({render(child(node, 'sub'), depth + 1)})")
        if tag == "sSubSup":
            return bounded(
                f"{render(child(node, 'e'), depth + 1)}_({render(child(node, 'sub'), depth + 1)})"
                f"^({render(child(node, 'sup'), depth + 1)})"
            )
        if tag == "rad":
            degree = render(child(node, "deg"), depth + 1)
            body = render(child(node, "e"), depth + 1)
            return bounded(f"root({degree}, {body})" if degree else f"sqrt({body})")
        if tag == "m":
            rows = []
            for row in (value for value in children(node) if _lname(value.tag) == "mr"):
                rows.append(", ".join(render(value, depth + 1) for value in children(row) if _lname(value.tag) == "e"))
            return bounded("[" + "; ".join(rows) + "]")
        if tag == "d":
            properties = next((value for value in node if _lname(value.tag) == "dPr"), None)
            beginning = attribute(child(properties, "begChr"), "val", "(")
            ending = attribute(child(properties, "endChr"), "val", ")")
            return bounded(beginning + " | ".join(render(value, depth + 1) for value in children(node) if _lname(value.tag) == "e") + ending)
        if tag == "nary":
            properties = next((value for value in node if _lname(value.tag) == "naryPr"), None)
            operator = attribute(child(properties, "chr"), "val", "∑")
            lower = render(child(node, "sub"), depth + 1)
            upper = render(child(node, "sup"), depth + 1)
            body = render(child(node, "e"), depth + 1)
            limits = (f"_({lower})" if lower else "") + (f"^({upper})" if upper else "")
            return bounded(operator + limits + body)
        return bounded("".join(render(value, depth + 1) for value in children(node)))

    result = render(equation).strip()
    if not result:
        raise ValueError("DOCX 公式缺少安全的本地显示文本")
    return result


@dataclass(frozen=True)
class DocxContentListResult:
    source_path: Path
    source_hash: str
    items: tuple[dict, ...]
    content_list_path: Path
    snapshot_path: Path
    asset_root: Path
    cleanup_pending: bool = False


@dataclass
class _WorkLock:
    descriptor: int

    def release(self) -> None:
        try:
            fcntl.flock(self.descriptor, fcntl.LOCK_UN)
        except OSError:
            pass
        try:
            os.close(self.descriptor)
        except OSError:
            pass


def _acquire_work_lock(work_dir: Path) -> _WorkLock:
    path = work_dir / ".docx-content.lock"
    if path.is_symlink():
        raise ValueError("DOCX 工作目录锁不得为符号链接")
    descriptor: int | None = None
    try:
        flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
        descriptor = os.open(path, flags, 0o600)
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise ValueError("DOCX 工作目录锁无效")
        os.chmod(path, 0o600)
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        result = _WorkLock(descriptor)
        descriptor = None
        return result
    except BlockingIOError as exc:
        raise ValueError("DOCX 工作目录正在被其他任务使用") from exc
    except OSError as exc:
        raise ValueError("DOCX 工作目录锁无法安全获取") from exc
    finally:
        if descriptor is not None:
            os.close(descriptor)


def _cancelled(callback: CancelledCb | None) -> None:
    if callback is not None and callback():
        raise InterruptedError("DOCX 内容清单构建已取消")


def _validate_source_entry(path: Path) -> None:
    try:
        entry = path.lstat()
    except OSError as exc:
        raise ValueError("DOCX 源文件无法安全读取") from exc
    if not stat.S_ISREG(entry.st_mode):
        raise ValueError("DOCX 源文件必须为常规文件")
    if entry.st_size > _MAX_FROZEN_SOURCE_BYTES:
        raise ValueError("DOCX 源文件超过安全上限")


def _copy_and_hash_source(path: Path, destination: Path, cancelled: CancelledCb | None) -> str:
    digest = hashlib.sha256()
    copied = 0
    descriptor: int | None = None
    try:
        flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
        descriptor = os.open(path, flags)
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise ValueError("DOCX 源文件必须为常规文件")
        with os.fdopen(descriptor, "rb", closefd=True) as stream, destination.open("xb") as frozen:
            descriptor = None
            while chunk := stream.read(65536):
                _cancelled(cancelled)
                copied += len(chunk)
                if copied > _MAX_FROZEN_SOURCE_BYTES:
                    raise ValueError("DOCX 源文件超过安全上限")
                digest.update(chunk)
                frozen.write(chunk)
            frozen.flush()
            os.fsync(frozen.fileno())
        os.chmod(destination, 0o600)
    except InterruptedError:
        raise
    except OSError as exc:
        raise ValueError("DOCX 源文件无法安全读取") from exc
    finally:
        if descriptor is not None:
            os.close(descriptor)
    return digest.hexdigest()


def _canonical_hash(value: object) -> str:
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _stable_id(kind: str, *parts: object) -> str:
    digest = _canonical_hash([kind, *parts])
    return f"docx-{kind}-{digest}"


def _lname(tag: object) -> str:
    return tag.rsplit("}", 1)[-1] if isinstance(tag, str) else ""


def _safe_parse(data: bytes) -> ET._Element:
    try:
        return ET.fromstring(
            data,
            parser=ET.XMLParser(resolve_entities=False, load_dtd=False, no_network=True, huge_tree=False),
        )
    except ET.XMLSyntaxError as exc:
        raise ValueError("DOCX XML 在安全扫描后发生变化") from exc


def _relationship_source(name: str) -> str:
    if "/_rels/" not in name or not name.endswith(".rels"):
        return ""
    directory, filename = name.rsplit("/_rels/", 1)
    return f"{directory}/{filename[:-5]}" if directory else filename[:-5]


def _paragraph_style(paragraph: ET._Element) -> str:
    style = paragraph.find("w:pPr/w:pStyle", namespaces=NS)
    return style.get(f"{{{W}}}val", "").strip() if style is not None else ""


class _Styles:
    def __init__(self, root: ET._Element | None):
        self._styles: dict[str, ET._Element] = {}
        if root is not None:
            for node in root.findall("w:style", namespaces=NS):
                style_id = node.get(f"{{{W}}}styleId", "")
                if style_id and node.get(f"{{{W}}}type", "paragraph") == "paragraph":
                    self._styles[style_id] = node

    @staticmethod
    def _name(node: ET._Element) -> str:
        name = node.find("w:name", namespaces=NS)
        return name.get(f"{{{W}}}val", "").strip() if name is not None else ""

    @staticmethod
    def _base(node: ET._Element) -> str:
        base = node.find("w:basedOn", namespaces=NS)
        return base.get(f"{{{W}}}val", "").strip() if base is not None else ""

    def heading_level(self, style_id: str) -> int | None:
        seen: set[str] = set()
        current = style_id
        while current and current not in seen:
            seen.add(current)
            node = self._styles.get(current)
            if node is None:
                return None
            id_match = _HEADING.fullmatch(current)
            name_match = _HEADING.fullmatch(self._name(node))
            if id_match and name_match and id_match.group(1) == name_match.group(1):
                return int(id_match.group(1))
            current = self._base(node)
        return None

    def is_caption(self, style_id: str) -> bool:
        seen: set[str] = set()
        current = style_id
        while current and current not in seen:
            seen.add(current)
            node = self._styles.get(current)
            if node is None:
                return False
            if current.casefold() == "caption" and self._name(node).casefold() == "caption":
                return True
            current = self._base(node)
        return False


def _ancestor(node: ET._Element, name: str) -> ET._Element | None:
    return next((parent for parent in node.iterancestors() if _lname(parent.tag) == name), None)


def _in_math(node: ET._Element) -> bool:
    return _lname(node.tag) in {"oMath", "oMathPara"} or any(
        _lname(parent.tag) in {"oMath", "oMathPara"} for parent in node.iterancestors()
    )


def _in_textbox(paragraph: ET._Element) -> bool:
    return any(_lname(parent.tag) == "txbxContent" for parent in paragraph.iterancestors())


def _visible_structural_node(node: ET._Element) -> bool:
    if not _visible_reference(node):
        return False
    paragraph = _ancestor(node, "p")
    if paragraph is None:
        return True
    field_depth = 0
    for current in paragraph.iter():
        if current is node:
            return field_depth == 0
        if _lname(current.tag) != "fldChar":
            continue
        kind = current.get(f"{{{W}}}fldCharType", "")
        if kind == "begin":
            field_depth += 1
        elif kind == "end" and field_depth:
            field_depth -= 1
    return field_depth == 0


def _visible_segments(
    part: str,
    root: ET._Element,
    scan: DocxScan,
) -> tuple[list[ET._Element], dict[int, list[dict[str, object]]]]:
    scan_items = {
        (item.paragraph_index, item.segment_index): item
        for item in scan.items if item.part == part
    }
    paragraphs = list(root.iter(f"{{{W}}}p"))
    result: dict[int, list[dict[str, object]]] = {}
    for paragraph_index, paragraph in enumerate(paragraphs):
        node_ordinals = {node: index for index, node in enumerate(paragraph.iter())}
        values: list[dict[str, object]] = []
        for segment_index, nodes in enumerate(_paragraph_segments(paragraph)):
            regular_nodes = [node for node in nodes if not _in_math(node)]
            text = "".join(node.text or "" for node in regular_nodes)
            if not text:
                continue
            translatable = _is_translatable(text)
            scanned = scan_items.get((paragraph_index, segment_index))
            if scanned is not None and scanned.text == text:
                source_id = scanned.id
            else:
                source_id = _stable_id("text", part, paragraph_index, segment_index, text)
            values.append({
                "source_id": source_id,
                "text": text,
                "translatable": translatable,
                "segment_index": segment_index,
                "node_ordinal": min(node_ordinals[node] for node in regular_nodes),
                "in_textbox": _in_textbox(paragraph),
            })
        if values:
            result[paragraph_index] = values
    return paragraphs, result


def _image_relationship_reference(node: ET._Element) -> tuple[str, str, str] | None:
    if node.tag == f"{{{A}}}blip":
        for attribute in ("embed", "link"):
            relationship_id = node.get(f"{{{R}}}{attribute}", "")
            if relationship_id:
                return relationship_id, "drawingml_blip", attribute
    if node.tag == f"{{{V}}}imagedata":
        relationship_id = node.get(f"{{{R}}}id", "")
        if relationship_id:
            return relationship_id, "vml_imagedata", "id"
    return None


def _story_kind(part: str, in_textbox: bool) -> str:
    if in_textbox:
        return "textbox"
    name = PurePosixPath(part).name
    if name.startswith("header"):
        return "header"
    if name.startswith("footer"):
        return "footer"
    if name == "footnotes.xml":
        return "footnote"
    if name == "endnotes.xml":
        return "endnote"
    return "document"


def _note_id(paragraph: ET._Element, kind: str) -> str:
    owner = next((parent for parent in paragraph.iterancestors() if _lname(parent.tag) == kind), None)
    value = owner.get(f"{{{W}}}id", "") if owner is not None else ""
    return value if _NOTE_ID.fullmatch(value) else ""


def _content_type_for(part: str, root: ET._Element) -> str:
    override_name = f"/{part}"
    for node in root:
        if _lname(node.tag) == "Override" and node.get("PartName") == override_name:
            return node.get("ContentType", "").casefold()
    suffix = PurePosixPath(part).suffix.lstrip(".").casefold()
    for node in root:
        if _lname(node.tag) == "Default" and node.get("Extension", "").casefold() == suffix:
            return node.get("ContentType", "").casefold()
    return ""


def _valid_image_signature(suffix: str, head: bytes) -> bool:
    return {
        ".png": head.startswith(b"\x89PNG\r\n\x1a\n"),
        ".jpg": head.startswith(b"\xff\xd8\xff"),
        ".jpeg": head.startswith(b"\xff\xd8\xff"),
        ".gif": head.startswith((b"GIF87a", b"GIF89a")),
        ".bmp": head.startswith(b"BM"),
        ".tif": head.startswith((b"II*\x00", b"MM\x00*")),
        ".tiff": head.startswith((b"II*\x00", b"MM\x00*")),
    }.get(suffix, False)


def _scan_snapshot_json(scan: DocxScan, relationships: list[dict[str, str]]) -> dict[str, object]:
    snapshot = scan.snapshot
    # Explicit enumeration prevents future scanner fields from silently
    # becoming part of the persistence contract.
    return {
        "parts": list(snapshot.parts),
        "non_text_member_hashes": [list(value) for value in snapshot.non_text_member_hashes],
        "story_structure_hashes": [list(value) for value in snapshot.story_structure_hashes],
        "preserved_text_hashes": [list(value) for value in snapshot.preserved_text_hashes],
        "textbox_count": snapshot.textbox_count,
        "image_relationships": [
            {
                "source_part": rel["source_part"],
                "relationship_id": rel["id"],
                "relationship_type": rel["type"],
                "resolved_part": rel["resolved"],
            }
            for rel in relationships
            if rel["type"].rstrip("/").endswith("/image") and rel["resolved"]
        ],
        "section_break_count": snapshot.section_break_count,
        "page_break_count": snapshot.page_break_count,
        "non_text_xml_node_count": snapshot.non_text_xml_node_count,
        "paragraph_count": snapshot.paragraph_count,
        "run_count": snapshot.run_count,
        "external_relationship_count": snapshot.external_relationship_count,
        "skipped_visible_paragraphs": scan.skipped_visible_paragraphs,
        "total_visible_paragraphs": scan.total_visible_paragraphs,
        "skipped_reasons": [list(value) for value in scan.skipped_reasons],
        "skipped_paragraph_keys": [list(value) for value in scan.skipped_paragraph_keys],
    }


def _load_validated_parts(
    source: Path,
    scan: DocxScan,
) -> tuple[dict[str, ET._Element], list[dict[str, str]], ET._Element | None, ET._Element, zipfile.ZipFile]:
    story_names = {name for name, _digest in scan.snapshot.story_structure_hashes}
    try:
        archive = zipfile.ZipFile(source)
        names = set(archive.namelist())
        roots = {name: _safe_parse(archive.read(name)) for name in story_names}
        styles = _safe_parse(archive.read("word/styles.xml")) if "word/styles.xml" in names else None
        content_types = _safe_parse(archive.read("[Content_Types].xml"))
        relationships: list[dict[str, str]] = []
        for name in sorted(member for member in names if member.endswith(".rels")):
            root = _safe_parse(archive.read(name))
            source_part = _relationship_source(name)
            for rel in root:
                if _lname(rel.tag) != "Relationship":
                    continue
                target = rel.get("Target", "")
                kind = rel.get("Type", "")
                mode = rel.get("TargetMode", "")
                relationship_id = rel.get("Id", "")
                if not _RELATIONSHIP_ID.fullmatch(relationship_id):
                    raise ValueError("DOCX 关系 ID 无效")
                if mode.casefold() == "external":
                    if not kind.rstrip("/").endswith("/hyperlink"):
                        raise ValueError("DOCX 包含不允许的外部关系")
                    resolved = ""
                else:
                    resolved = normalise_relationship_target(source_part, target)
                    if resolved not in names:
                        raise ValueError("DOCX 关系目标不存在")
                relationships.append({
                    "source_part": source_part,
                    "id": relationship_id,
                    "type": kind,
                    "resolved": resolved,
                })
        return roots, relationships, styles, content_types, archive
    except (KeyError, zipfile.BadZipFile, RuntimeError, OSError) as exc:
        try:
            archive.close()  # type: ignore[possibly-undefined]
        except Exception:
            pass
        raise ValueError("DOCX 包在安全扫描后无法读取") from exc
    except Exception:
        try:
            archive.close()  # type: ignore[possibly-undefined]
        except Exception:
            pass
        raise


def _table_item(
    part: str,
    table_index: int,
    table: ET._Element,
    paragraph_indexes: dict[ET._Element, int],
    segments: dict[int, list[dict[str, object]]],
) -> tuple[dict[str, object], dict[str, dict[str, object]], list[tuple[str, str]]]:
    table_id = _stable_id("table", part, table_index)
    table_anchor: dict[str, object] = {"story_part": part, "table_index": table_index}
    anchors: dict[str, dict[str, object]] = {table_id: table_anchor}
    source_texts: list[tuple[str, str]] = []
    rows_json: list[dict[str, object]] = []
    html_rows: list[str] = []
    table_translatable = False
    for row_index, row in enumerate(table.findall("w:tr", namespaces=NS)):
        row_id = _stable_id("table-row", part, table_index, row_index)
        row_anchor = {"story_part": part, "table_index": table_index, "row_index": row_index}
        anchors[row_id] = row_anchor
        cells_json: list[dict[str, object]] = []
        html_cells: list[str] = []
        for cell_index, cell in enumerate(row.findall("w:tc", namespaces=NS)):
            cell_id = _stable_id("table-cell", part, table_index, row_index, cell_index)
            cell_anchor = {
                "story_part": part, "table_index": table_index,
                "row_index": row_index, "cell_index": cell_index,
            }
            anchors[cell_id] = cell_anchor
            values: list[str] = []
            for paragraph in cell.iter(f"{{{W}}}p"):
                paragraph_index = paragraph_indexes.get(paragraph)
                if paragraph_index is None:
                    continue
                # A nested table is emitted as its own structural item.  Its
                # paragraphs must not also be folded into the outer cell.
                if _ancestor(paragraph, "tbl") is not table:
                    continue
                values.extend(value["text"] for value in segments.get(paragraph_index, ()))
            text = " ".join(value for value in values if value)
            translatable = any(
                bool(value["translatable"])
                for paragraph in cell.iter(f"{{{W}}}p")
                if _ancestor(paragraph, "tbl") is table
                for value in segments.get(paragraph_indexes.get(paragraph, -1), ())
            )
            table_translatable = table_translatable or translatable
            if text:
                source_texts.append((cell_id, text))
            cells_json.append({
                "source_id": cell_id,
                "text": text,
                "source_anchor": cell_anchor,
                "translatable": translatable,
            })
            html_cells.append(f"<td>{html.escape(text, quote=True)}</td>")
        rows_json.append({"source_id": row_id, "cells": cells_json})
        html_rows.append(f"<tr>{''.join(html_cells)}</tr>")
    item: dict[str, object] = {
        "source_id": table_id,
        "type": "table",
        "table_body": f"<table><tbody>{''.join(html_rows)}</tbody></table>",
        "rows": rows_json,
        "page_idx": 0,
        "source_anchor": table_anchor,
        "translatable": table_translatable,
    }
    return item, anchors, source_texts


def _copy_image_asset(
    target: str,
    archive: zipfile.ZipFile,
    content_types: ET._Element,
    staged_assets: Path,
    copied: dict[str, tuple[str, str]],
    cancelled: CancelledCb | None,
) -> tuple[str, str, bool]:
    if target in copied:
        image_ref, digest = copied[target]
        return image_ref, digest, False
    if not target.startswith("word/media/") or PurePosixPath(target).parent != PurePosixPath("word/media"):
        raise ValueError("DOCX 图片关系目标不安全")
    suffix = PurePosixPath(target).suffix.casefold()
    if suffix not in _SAFE_IMAGE_TYPES or _content_type_for(target, content_types) != _SAFE_IMAGE_TYPES[suffix]:
        raise ValueError("DOCX 图片类型不在安全白名单")
    temporary = staged_assets / f".asset-{len(copied)}.tmp"
    digest_builder = hashlib.sha256()
    size = 0
    head = b""
    try:
        info = archive.getinfo(target)
        with archive.open(info) as source_stream, temporary.open("xb") as destination_stream:
            while chunk := source_stream.read(65536):
                _cancelled(cancelled)
                if len(head) < 16:
                    head = (head + chunk)[:16]
                size += len(chunk)
                digest_builder.update(chunk)
                destination_stream.write(chunk)
            destination_stream.flush()
            os.fsync(destination_stream.fileno())
        if size != info.file_size:
            raise ValueError("DOCX 图片资源长度不一致")
        if not _valid_image_signature(suffix, head):
            raise ValueError("DOCX 图片内容与声明类型不一致")
    except InterruptedError:
        raise
    except ValueError:
        raise
    except (KeyError, RuntimeError, zipfile.BadZipFile, OSError) as exc:
        raise ValueError("DOCX 图片资源无法安全读取") from exc
    digest = digest_builder.hexdigest()
    filename = f"{digest}{suffix}"
    destination = staged_assets / filename
    newly_installed = not destination.exists()
    if not newly_installed:
        temporary.unlink()
    else:
        os.replace(temporary, destination)
    os.chmod(destination, 0o600)
    image_ref = f"assets/{filename}"
    copied[target] = (image_ref, digest)
    return image_ref, digest, newly_installed


def _build_items(
    roots: dict[str, ET._Element],
    scan: DocxScan,
    relationships: list[dict[str, str]],
    styles_root: ET._Element | None,
    content_types: ET._Element,
    archive: zipfile.ZipFile,
    staged_assets: Path,
    cancelled: CancelledCb | None,
) -> tuple[list[dict[str, object]], dict[str, dict[str, object]], list[dict[str, str]], list[tuple[str, str]]]:
    items: list[dict[str, object]] = []
    anchors: dict[str, dict[str, object]] = {}
    source_texts: list[tuple[str, str]] = []
    assets: list[dict[str, str]] = []
    copied_assets: dict[str, tuple[str, str]] = {}
    styles = _Styles(styles_root)
    relationship_map: dict[tuple[str, str], dict[str, str]] = {}
    for rel in relationships:
        key = (rel["source_part"], rel["id"])
        if key in relationship_map:
            raise ValueError("DOCX 关系 ID 重复")
        relationship_map[key] = rel

    note_associations: dict[tuple[str, str], list[str]] = {}
    document_root = roots.get("word/document.xml")
    if document_root is not None:
        document_paragraphs = list(document_root.iter(f"{{{W}}}p"))
        paragraph_indexes = {paragraph: index for index, paragraph in enumerate(document_paragraphs)}
        reference_index = 0
        for node in document_root.iter():
            kind = _lname(node.tag)
            if kind not in {"footnoteReference", "endnoteReference"} or not _visible_reference(node):
                continue
            note_kind = "footnote" if kind == "footnoteReference" else "endnote"
            note_id = node.get(f"{{{W}}}id", "")
            if not _NOTE_ID.fullmatch(note_id):
                continue
            paragraph = _ancestor(node, "p")
            reference_id = _stable_id("note-reference", note_kind, note_id, reference_index)
            anchor = {
                "story_part": "word/document.xml",
                "paragraph_index": paragraph_indexes.get(paragraph, -1),
                "note_kind": note_kind,
                "note_id": note_id,
                "reference_index": reference_index,
            }
            anchors[reference_id] = anchor
            note_associations.setdefault((note_kind, note_id), []).append(reference_id)
            reference_index += 1

    story_order = [name for name, _digest in scan.snapshot.story_structure_hashes]
    for part in story_order:
        _cancelled(cancelled)
        root = roots[part]
        paragraphs, segments = _visible_segments(part, root, scan)
        paragraph_indexes = {paragraph: index for index, paragraph in enumerate(paragraphs)}
        part_story_kind = _story_kind(part, False)
        allowed_note_ids = {
            note_id for (note_kind, note_id) in note_associations
            if note_kind == part_story_kind
        } if part_story_kind in {"footnote", "endnote"} else None

        def paragraph_retained(paragraph: ET._Element | None) -> bool:
            if paragraph is None:
                return False
            if allowed_note_ids is None:
                return True
            return _note_id(paragraph, part_story_kind) in allowed_note_ids

        if allowed_note_ids is not None:
            segments = {
                index: values for index, values in segments.items()
                if paragraph_retained(paragraphs[index])
            }
        table_paragraphs = {paragraph for paragraph in paragraphs if _ancestor(paragraph, "tbl") is not None}
        candidates: list[tuple[int, int, dict[str, object], dict[str, dict[str, object]], list[tuple[str, str]]]] = []

        image_ids_by_paragraph: dict[int, list[str]] = {}
        occurrence_index = 0
        for node in root.iter():
            if not _visible_structural_node(node):
                continue
            reference = _image_relationship_reference(node)
            if reference is None:
                continue
            relationship_id, carrier_kind, relationship_attribute = reference
            rel = relationship_map.get((part, relationship_id))
            if rel is None or not rel["type"].rstrip("/").endswith("/image"):
                continue
            if not rel["resolved"]:
                raise ValueError("DOCX 包含不允许的外部关系")
            paragraph = _ancestor(node, "p")
            if not paragraph_retained(paragraph):
                continue
            paragraph_index = paragraph_indexes.get(paragraph, len(paragraphs))
            paragraph_nodes = {value: index for index, value in enumerate(paragraph.iter())}
            node_ordinal = paragraph_nodes[node]
            segment_index = sum(
                1 for value in segments.get(paragraph_index, ())
                if int(value["node_ordinal"]) < node_ordinal
            )
            image_ref, digest, newly_copied = _copy_image_asset(
                rel["resolved"], archive, content_types, staged_assets,
                copied_assets, cancelled,
            )
            if newly_copied:
                assets.append({"image_ref": image_ref, "sha256": digest})
            image_id = _stable_id(
                "image", part, relationship_id, paragraph_index,
                segment_index, node_ordinal, occurrence_index,
                carrier_kind, relationship_attribute,
            )
            image_anchor = {
                "story_part": part,
                "paragraph_index": paragraph_index,
                "segment_index": segment_index,
                "node_ordinal": node_ordinal,
                "relationship_id": relationship_id,
                "carrier_kind": carrier_kind,
                "relationship_attribute": relationship_attribute,
                "occurrence_index": occurrence_index,
                "package_part": rel["resolved"],
            }
            image_item: dict[str, object] = {
                "source_id": image_id,
                "type": "image",
                "image_ref": image_ref,
                "page_idx": 0,
                "source_anchor": image_anchor,
                "translatable": False,
            }
            candidates.append((paragraph_index, node_ordinal, image_item, {image_id: image_anchor}, []))
            image_ids_by_paragraph.setdefault(paragraph_index, []).append(image_id)
            occurrence_index += 1

        for paragraph_index, paragraph in enumerate(paragraphs):
            if paragraph in table_paragraphs:
                continue
            for value in segments.get(paragraph_index, ()):
                anchor = {
                    "story_part": part,
                    "paragraph_index": paragraph_index,
                    "segment_index": value["segment_index"],
                    "in_textbox": value["in_textbox"],
                }
                source_id = str(value["source_id"])
                story_kind = _story_kind(part, bool(value["in_textbox"]))
                item: dict[str, object] = {
                    "source_id": source_id,
                    "type": "text",
                    "text": value["text"],
                    "page_idx": 0,
                    "source_anchor": anchor,
                    "translatable": value["translatable"],
                    "story_kind": story_kind,
                }
                level = styles.heading_level(_paragraph_style(paragraph))
                if level is not None:
                    item["text_level"] = level
                if story_kind in {"footnote", "endnote"}:
                    item["role"] = story_kind
                    note_id = _note_id(paragraph, story_kind)
                    references = note_associations.get((story_kind, note_id), [])
                    if len(references) == 1:
                        item["associated_source_id"] = references[0]
                elif styles.is_caption(_paragraph_style(paragraph)):
                    item["role"] = "caption"
                    adjacent = image_ids_by_paragraph.get(paragraph_index - 1, []) + image_ids_by_paragraph.get(paragraph_index + 1, [])
                    if len(adjacent) == 1:
                        item["associated_source_id"] = adjacent[0]
                candidates.append((paragraph_index, int(value["node_ordinal"]), item, {source_id: anchor}, [(source_id, str(value["text"]))]))

        for table_index, table in enumerate(root.iter(f"{{{W}}}tbl")):
            if not _visible_reference(table):
                continue
            retained = [
                paragraph for paragraph in table.iter(f"{{{W}}}p")
                if paragraph in paragraph_indexes and paragraph_retained(paragraph)
            ]
            if not retained:
                continue
            table_item, table_anchors, table_texts = _table_item(
                part, table_index, table, paragraph_indexes, segments,
            )
            contained = [paragraph_indexes[p] for p in retained]
            candidates.append((min(contained, default=len(paragraphs)), -2, table_item, table_anchors, table_texts))

        equation_index = 0
        for equation in root.iter():
            if _lname(equation.tag) not in {"oMath", "oMathPara"}:
                continue
            if any(_lname(parent.tag) in {"oMath", "oMathPara"} for parent in equation.iterancestors()):
                continue
            if not _visible_structural_node(equation):
                continue
            paragraph = _ancestor(equation, "p")
            if not paragraph_retained(paragraph):
                continue
            paragraph_index = paragraph_indexes.get(paragraph, len(paragraphs))
            equation_id = _stable_id("equation", part, equation_index)
            equation_anchor = {
                "story_part": part,
                "paragraph_index": paragraph_index,
                "equation_index": equation_index,
            }
            formula_text = _omml_display_text(equation)
            equation_item: dict[str, object] = {
                "source_id": equation_id,
                "type": "equation",
                "formula_text": formula_text,
                "page_idx": 0,
                "source_anchor": equation_anchor,
                "translatable": False,
            }
            node_ordinal = {value: index for index, value in enumerate(paragraph.iter())}[equation]
            equation_anchor["node_ordinal"] = node_ordinal
            candidates.append((paragraph_index, node_ordinal, equation_item, {equation_id: equation_anchor}, []))
            equation_index += 1

        for _position, _subposition, item, item_anchors, texts in sorted(candidates, key=lambda value: (value[0], value[1])):
            items.append(item)
            for source_id, anchor in item_anchors.items():
                if source_id in anchors:
                    raise ValueError("DOCX 内容清单包含重复 ID")
                anchors[source_id] = anchor
            source_texts.extend(texts)

    for story_index, item in enumerate(items):
        item["story_index"] = story_index
    return items, anchors, assets, source_texts


def _write_json(path: Path, value: object) -> None:
    data = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    with path.open("wb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    os.chmod(path, 0o600)


def _fsync_directory(path: Path) -> None:
    """Best-effort directory durability on platforms that support it."""
    descriptor: int | None = None
    try:
        descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        os.fsync(descriptor)
    except OSError as exc:
        if exc.errno in {errno.EINVAL, errno.ENOTSUP, errno.EOPNOTSUPP}:
            return
        raise
    finally:
        if descriptor is not None:
            os.close(descriptor)


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    descriptor, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.tmp-", dir=path.parent)
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
        _fsync_directory(path.parent)
    except Exception:
        try:
            temporary.unlink()
        except OSError:
            pass
        raise


def _commit_journal_path(work_dir: Path) -> Path:
    return work_dir / ".docx-content-commit.json"


def _write_commit_journal(work_dir: Path, content_list_path: Path, snapshot_stage: Path) -> None:
    payload = {
        "schema_version": 1,
        "content_list_hash": hashlib.sha256(content_list_path.read_bytes()).hexdigest(),
        "snapshot_b64": base64.b64encode(snapshot_stage.read_bytes()).decode("ascii"),
    }
    _atomic_write_bytes(
        _commit_journal_path(work_dir),
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8"),
    )


def _recover_pending_commit(work_dir: Path, content_list_path: Path, snapshot_path: Path) -> None:
    journal = _commit_journal_path(work_dir)
    if not journal.exists():
        return
    if journal.is_symlink():
        raise ValueError("DOCX 提交恢复记录不得为符号链接")
    try:
        payload = json.loads(journal.read_text("utf-8"))
        if set(payload) != {"schema_version", "content_list_hash", "snapshot_b64"} or payload["schema_version"] != 1:
            raise ValueError
        expected_hash = payload["content_list_hash"]
        snapshot_data = base64.b64decode(payload["snapshot_b64"], validate=True)
        snapshot = json.loads(snapshot_data)
        if snapshot.get("content_list_hash") != expected_hash:
            raise ValueError
    except (OSError, ValueError, TypeError, AttributeError, json.JSONDecodeError) as exc:
        raise ValueError("DOCX 提交恢复记录无效") from exc
    actual_hash = hashlib.sha256(content_list_path.read_bytes()).hexdigest() if content_list_path.is_file() else ""
    current_hash = ""
    if snapshot_path.is_file():
        try:
            current_hash = json.loads(snapshot_path.read_text("utf-8")).get("content_list_hash", "")
        except (OSError, json.JSONDecodeError):
            current_hash = ""
    if actual_hash == expected_hash and current_hash != expected_hash:
        _atomic_write_bytes(snapshot_path, snapshot_data)
    elif actual_hash != expected_hash and current_hash != actual_hash:
        raise ValueError("DOCX 提交状态不一致，无法安全恢复")
    try:
        journal.unlink()
        _fsync_directory(work_dir)
    except OSError as exc:
        raise ValueError("DOCX 提交恢复记录清理失败") from exc


def _remove_path(path: Path) -> None:
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    elif path.exists() or path.is_symlink():
        path.unlink()


def _hash_regular_file(path: Path) -> str:
    if path.is_symlink():
        raise ValueError("DOCX 图片资源不得为符号链接")
    descriptor: int | None = None
    digest = hashlib.sha256()
    try:
        descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0))
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("DOCX 图片资源必须为常规文件")
        with os.fdopen(descriptor, "rb", closefd=True) as stream:
            descriptor = None
            while chunk := stream.read(65536):
                digest.update(chunk)
    except OSError as exc:
        raise ValueError("DOCX 图片资源无法安全读取") from exc
    finally:
        if descriptor is not None:
            os.close(descriptor)
    return digest.hexdigest()


def _verify_immutable_asset(target: Path, staged_asset: Path) -> None:
    if target.is_symlink() or not target.is_file():
        raise ValueError("DOCX 图片资源输出无效")
    if stat.S_IMODE(target.stat().st_mode) != 0o600:
        raise ValueError("DOCX 图片资源权限无效")
    if _hash_regular_file(target) != _hash_regular_file(staged_asset):
        raise ValueError("DOCX 图片资源哈希冲突")


def _cleanup_private_stage(path: Path) -> bool:
    """Remove a private staging directory without hiding a retention failure."""
    try:
        shutil.rmtree(path)
    except OSError:
        return False
    return not path.exists()


def _mark_retained_stage(path: Path, state: str) -> None:
    """Best-effort, path-free marker for a hidden private retention."""
    marker = path / ".retention.json"
    try:
        if marker.exists():
            return
        data = json.dumps({"schema_version": 1, "state": state}, separators=(",", ":")).encode("utf-8")
        with marker.open("xb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(marker, 0o600)
    except OSError:
        # The hidden directory itself remains the fallback retention signal.
        return


def _install_transaction(
    work_dir: Path,
    stage: Path,
    content_list_path: Path,
    snapshot_path: Path,
    asset_root: Path,
    cancelled: CancelledCb | None,
) -> bool:
    """Publish assets and list, then atomically publish snapshot as commit marker.

    ``docx_snapshot.json`` contains the content-list hash.  Assets are
    content-addressed and installed additively, so both the prior and next
    generation remain readable until the snapshot commit.  Ordinary failures
    are rolled back completely.
    """
    backup = Path(tempfile.mkdtemp(prefix=".docx-content-backup-", dir=work_dir))
    file_backups: list[tuple[Path, Path | None]] = []
    new_asset_paths: list[Path] = []
    created_asset_root = False
    prior_asset_mode: int | None = None
    journal_written = False
    try:
        for target in (content_list_path, snapshot_path, asset_root):
            if target.is_symlink():
                raise ValueError("DOCX 内容清单输出不得为符号链接")
        if asset_root.exists() and not asset_root.is_dir():
            raise ValueError("DOCX 图片资源输出目录无效")
        _cancelled(cancelled)
        _write_commit_journal(work_dir, stage / "content_list.json", stage / "docx_snapshot.json")
        journal_written = True

        if not asset_root.exists():
            asset_root.mkdir(mode=0o700)
            created_asset_root = True
        else:
            prior_asset_mode = stat.S_IMODE(asset_root.stat().st_mode)
            os.chmod(asset_root, 0o700)
        for staged_asset in sorted((stage / "assets").iterdir(), key=lambda value: value.name):
            target = asset_root / staged_asset.name
            if target.exists():
                _verify_immutable_asset(target, staged_asset)
                staged_asset.unlink()
                continue
            try:
                # A hard-link install is atomic and never overwrites a path
                # another process may have created outside this protocol.
                os.link(staged_asset, target)
                new_asset_paths.append(target)
            except FileExistsError:
                _verify_immutable_asset(target, staged_asset)
            staged_asset.unlink()
        _fsync_directory(asset_root)

        # content_list is replaced before snapshot.  The snapshot is the
        # generation commit marker because it contains content_list_hash.
        for staged, target in (
            (stage / "content_list.json", content_list_path),
            (stage / "docx_snapshot.json", snapshot_path),
        ):
            saved = None
            if target.exists():
                if not target.is_file():
                    raise ValueError("DOCX 内容清单输出文件无效")
                saved = backup / target.name
                os.link(target, saved)
            if target == snapshot_path:
                _cancelled(cancelled)
            os.replace(staged, target)
            _fsync_directory(work_dir)
            file_backups.append((target, saved))
        _commit_journal_path(work_dir).unlink()
        _fsync_directory(work_dir)
        journal_written = False
        if not _cleanup_private_stage(backup):
            _mark_retained_stage(backup, "committed_backup_cleanup_pending")
            return True
        return False
    except Exception:
        for target, saved in reversed(file_backups):
            if saved is None:
                _remove_path(target)
            elif saved.exists():
                os.replace(saved, target)
        for target in reversed(new_asset_paths):
            _remove_path(target)
        if new_asset_paths:
            try:
                _fsync_directory(asset_root)
            except OSError:
                # Preserve the original operation/cancellation exception; a
                # retry under the work lock will observe only stale-free paths.
                pass
        if created_asset_root:
            try:
                asset_root.rmdir()
            except OSError:
                pass
        elif prior_asset_mode is not None:
            os.chmod(asset_root, prior_asset_mode)
        if journal_written:
            try:
                _commit_journal_path(work_dir).unlink()
                _fsync_directory(work_dir)
            except OSError:
                # Recovery sees the old list/snapshot pair and removes it on
                # the next invocation without publishing a mixed generation.
                pass
        if not _cleanup_private_stage(backup):
            _mark_retained_stage(backup, "uncommitted_backup_cleanup_pending")
        raise


def build_docx_content_list(
    source: Path,
    work_dir: Path,
    *,
    cancelled: CancelledCb | None = None,
) -> DocxContentListResult:
    """Validate *source* and atomically build its DOCX content-list artifacts."""
    source_path = Path(source)
    output_root = Path(work_dir)
    content_list_path = output_root / "content_list.json"
    snapshot_path = output_root / "docx_snapshot.json"
    asset_root = output_root / "assets"
    created_root = False
    stage: Path | None = None
    archive: zipfile.ZipFile | None = None
    work_lock: _WorkLock | None = None
    try:
        _validate_source_entry(source_path)
        if output_root.is_symlink():
            raise ValueError("DOCX 内容清单目录不得为符号链接")
        if not output_root.exists():
            output_root.mkdir(parents=True, mode=0o700)
            created_root = True
        if not output_root.is_dir():
            raise ValueError("DOCX 内容清单目录无效")
        root_resolved = output_root.resolve()
        source_resolved = source_path.resolve()
        for target in (content_list_path, snapshot_path, asset_root):
            target.parent.resolve().relative_to(root_resolved)
            if target.is_symlink():
                raise ValueError("DOCX 内容清单输出不得为符号链接")
        work_lock = _acquire_work_lock(output_root)
        _recover_pending_commit(output_root, content_list_path, snapshot_path)
        if source_resolved in {content_list_path.resolve(), snapshot_path.resolve()}:
            raise ValueError("DOCX 源文件不得与输出路径重叠")
        try:
            source_resolved.relative_to(asset_root.resolve())
        except ValueError:
            pass
        else:
            raise ValueError("DOCX 源文件不得位于资源输出目录")

        stage = Path(tempfile.mkdtemp(prefix=".docx-content-stage-", dir=output_root))
        frozen_source = stage / "source.docx"
        _cancelled(cancelled)
        source_hash = _copy_and_hash_source(source_path, frozen_source, cancelled)
        scan = scan_docx(frozen_source, cancelled=cancelled)
        roots, relationships, styles_root, content_types, archive = _load_validated_parts(frozen_source, scan)
        staged_assets = stage / "assets"
        staged_assets.mkdir(mode=0o700)
        items, anchors, assets, source_texts = _build_items(
            roots, scan, relationships, styles_root, content_types,
            archive, staged_assets, cancelled,
        )
        _cancelled(cancelled)

        ids = list(anchors)
        if len(ids) != len(set(ids)):
            raise ValueError("DOCX 内容清单包含重复 ID")
        for item in items:
            if item["source_id"] not in anchors:
                raise ValueError("DOCX 内容清单锚点不完整")
        scan_json = _scan_snapshot_json(scan, relationships)
        structural_payload = {
            "story_structure_hashes": scan_json["story_structure_hashes"],
            "non_text_member_hashes": scan_json["non_text_member_hashes"],
            "anchors": anchors,
        }
        snapshot = {
            "schema_version": 1,
            "source_hash": source_hash,
            "scan_snapshot": scan_json,
            "structural_hash": _canonical_hash(structural_payload),
            "source_text_hash": _canonical_hash(sorted(source_texts)),
            "anchors": anchors,
            "assets": sorted(assets, key=lambda value: value["image_ref"]),
        }
        _write_json(stage / "content_list.json", items)
        snapshot["content_list_hash"] = hashlib.sha256((stage / "content_list.json").read_bytes()).hexdigest()
        _write_json(stage / "docx_snapshot.json", snapshot)
        _cancelled(cancelled)
        if archive is not None:
            archive.close()
            archive = None
        backup_cleanup_pending = _install_transaction(
            output_root, stage, content_list_path, snapshot_path,
            asset_root, cancelled,
        )
        if not _cleanup_private_stage(stage):
            # The generation is committed.  Return a machine-readable success
            # state while retaining a hidden, path-free cleanup marker.
            _mark_retained_stage(stage, "committed_cleanup_pending")
            stage = None
            return DocxContentListResult(
                source_path=source_path,
                source_hash=source_hash,
                items=tuple(items),
                content_list_path=content_list_path,
                snapshot_path=snapshot_path,
                asset_root=asset_root,
                cleanup_pending=True,
            )
        stage = None
        return DocxContentListResult(
            source_path=source_path,
            source_hash=source_hash,
            items=tuple(items),
            content_list_path=content_list_path,
            snapshot_path=snapshot_path,
            asset_root=asset_root,
            cleanup_pending=backup_cleanup_pending,
        )
    except InterruptedError:
        raise
    except ValueError:
        raise
    except (OSError, zipfile.BadZipFile, RuntimeError) as exc:
        raise ValueError("DOCX 内容清单构建失败") from exc
    finally:
        if archive is not None:
            archive.close()
        if stage is not None:
            if not _cleanup_private_stage(stage):
                _mark_retained_stage(stage, "uncommitted_cleanup_pending")
        if work_lock is not None:
            work_lock.release()
        if created_root:
            try:
                output_root.rmdir()
            except OSError:
                pass


__all__ = ["DocxContentListResult", "build_docx_content_list"]
