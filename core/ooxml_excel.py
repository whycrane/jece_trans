"""Lossless XLSX text discovery and OOXML-level translation patching.

The module deliberately does not use a spreadsheet object model.  An XLSX is an
OPC ZIP package, and preserving engineering workbooks requires leaving opaque
parts (drawings, external links, vendor extensions, and so on) byte-for-byte
unchanged.
"""

from __future__ import annotations

import bisect
import codecs
import copy
import hashlib
import os
import posixpath
import re
import shutil
import tempfile
import unicodedata
import zipfile
import zlib
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Mapping
from lxml import etree as ET


_XML_SPACE = "{http://www.w3.org/XML/1998/namespace}space"
_MAIN_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_MAX_CONTEXT_ITEMS = 4
_MAX_CONTEXT_CHARS = 120
_MAX_ZIP_MEMBERS = 10_000
_MAX_ZIP_MEMBER_SIZE = 256 * 1024 * 1024
_MAX_ZIP_TOTAL_SIZE = 1024 * 1024 * 1024
_MAX_ZIP_COMPRESSION_RATIO = 1_000
_MAX_XML_PART_SIZE = 32 * 1024 * 1024
_MAX_XML_TOTAL_SIZE = 128 * 1024 * 1024
_CELL_RE = re.compile(r"^\$?([A-Za-z]{1,3})\$?([1-9][0-9]*)$")
_SAFE_SHEET_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.]*$")


@dataclass(frozen=True)
class ExcelTextItem:
    id: str
    sheet_name: str
    cell_ref: str
    text: str
    shared_string_id: int | None
    row_context: tuple[str, ...]
    column_context: tuple[str, ...]


@dataclass(frozen=True)
class WorkbookSnapshot:
    sheet_order: tuple[str, ...]
    sheet_states: tuple[tuple[str, str], ...]
    formulas: tuple[tuple[str, str, tuple[object, ...]], ...]
    formula_values: tuple[tuple[str, str, str | None], ...]
    nontext_values: tuple[tuple[str, str, str, str], ...]
    merge_ranges: tuple[tuple[str, tuple[str, ...]], ...]
    workbook_relationships: tuple[tuple[str, str, str, str], ...]
    worksheet_relationships: tuple[tuple[str, tuple[tuple[str, str, str, str], ...]], ...]
    named_ranges: tuple[tuple[tuple[str, str], ...], ...]
    print_settings: tuple[tuple[str, tuple[object, ...]], ...]
    drawing_parts: tuple[str, ...]
    media_parts: tuple[str, ...]
    drawing_part_digests: tuple[tuple[str, str], ...]
    media_part_digests: tuple[tuple[str, str], ...]
    drawing_relationship_digests: tuple[tuple[str, str], ...]
    worksheet_relationship_digests: tuple[tuple[str, str], ...]

    @property
    def sheets(self) -> tuple[str, ...]:
        """Compatibility alias emphasizing that order is significant."""
        return self.sheet_order

    @property
    def drawing_count(self) -> int:
        return len(self.drawing_parts)

    @property
    def media_count(self) -> int:
        return len(self.media_parts)


@dataclass(frozen=True)
class WorkbookScan:
    items: tuple[ExcelTextItem, ...]
    snapshot: WorkbookSnapshot


@dataclass(frozen=True)
class PatchResult:
    translated_ids: tuple[str, ...]
    missing_ids: tuple[str, ...]


@dataclass
class _CellText:
    sheet_name: str
    sheet_part: str
    cell_ref: str
    text: str
    shared_id: int | None
    kind: str
    element: object | None

    @property
    def item_id(self) -> str:
        reference = f"shared={self.shared_id}" if self.shared_id is not None else "inline"
        source_text = unicodedata.normalize("NFC", self.text)
        source_digest = hashlib.sha256(source_text.encode("utf-8")).hexdigest()
        return f"{_escape_sheet_name(self.sheet_name)}!{self.cell_ref}#{reference}#source={source_digest}"


@dataclass
class _Package:
    path: Path
    infos: tuple[zipfile.ZipInfo, ...]
    parts: dict[str, bytes]
    namespaces: dict[str, tuple[tuple[str, str], ...]]
    xml_parts: frozenset[str]
    member_digests: dict[str, str]
    comment: bytes
    workbook_part: str
    workbook_root: ET.Element
    workbook_rels_part: str
    workbook_rels_root: ET.Element
    sheets: tuple[tuple[str, str, str], ...]  # name, state, worksheet part
    shared_part: str | None
    shared_root: ET.Element | None


def _local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if isinstance(tag, str) else ""


def _children(element: ET.Element, name: str):
    return (child for child in element if _local_name(child.tag) == name)


def _descendants(element: ET.Element, name: str):
    return (child for child in element.iter() if _local_name(child.tag) == name)


def _first_child(element: ET.Element, name: str) -> ET.Element | None:
    return next(_children(element, name), None)


def _qualified_like(element: ET.Element, local: str) -> str:
    if element.tag.startswith("{"):
        return element.tag.split("}", 1)[0] + "}" + local
    return local


def _relationship_id(element: ET.Element) -> str | None:
    for key, value in element.attrib.items():
        if key == "r:id" or (key.startswith("{") and key.endswith("}id")):
            return value
    return None


def _xml_encoding(data: bytes) -> str:
    if data.startswith((b"\xff\xfe\x00\x00", b"\x00\x00\xfe\xff")):
        encoding = "utf-32"
    elif data.startswith((b"\xff\xfe", b"\xfe\xff")):
        encoding = "utf-16"
    elif data.startswith(b"\x00\x00\x00<"):
        encoding = "utf-32-be"
    elif data.startswith(b"<\x00\x00\x00"):
        encoding = "utf-32-le"
    elif len(data) >= 4 and data[0] == 0 and data[1] != 0 and data[2] == 0:
        encoding = "utf-16-be"
    elif len(data) >= 4 and data[0] != 0 and data[1] == 0 and data[2] != 0 and data[3] == 0:
        encoding = "utf-16-le"
    elif data.startswith(b"\xef\xbb\xbf"):
        encoding = "utf-8-sig"
    else:
        declaration = data[:256].decode("ascii", errors="ignore")
        match = re.search(r"encoding\s*=\s*['\"]([^'\"]+)", declaration, re.IGNORECASE)
        encoding = match.group(1) if match else "utf-8"
    return encoding


def _reject_unsafe_xml(data: bytes, part: str) -> None:
    encoding = _xml_encoding(data)
    try:
        decoder = codecs.getincrementaldecoder(encoding)(errors="strict")
        tail = ""
        view = memoryview(data)
        for offset in range(0, len(data), 64 * 1024):
            text = tail + decoder.decode(view[offset : offset + 64 * 1024], final=False)
            upper = text.upper()
            if "<!DOCTYPE" in upper or "<!ENTITY" in upper:
                raise ValueError(f"工作簿 XML 不安全（禁止 DTD/实体）：{part}")
            tail = text[-16:]
        final_text = tail + decoder.decode(b"", final=True)
        upper = final_text.upper()
        if "<!DOCTYPE" in upper or "<!ENTITY" in upper:
            raise ValueError(f"工作簿 XML 不安全（禁止 DTD/实体）：{part}")
    except (LookupError, UnicodeDecodeError) as exc:
        raise ValueError(f"工作簿 XML 编码无效：{part}") from exc


def _parse_xml_details(data: bytes, part: str) -> tuple[ET.Element, tuple[tuple[str, str], ...]]:
    _reject_unsafe_xml(data, part)
    try:
        parser = ET.XMLParser(resolve_entities=False, load_dtd=False, no_network=True, huge_tree=False)
        root = ET.fromstring(data, parser=parser)
    except (ET.XMLSyntaxError, ValueError) as exc:
        raise ValueError(f"工作簿 XML 损坏：{part}") from exc
    docinfo = root.getroottree().docinfo
    dtds = (docinfo.internalDTD, docinfo.externalDTD)
    has_entities = any(dtd is not None and any(dtd.iterentities()) for dtd in dtds)
    if docinfo.doctype or any(dtd is not None for dtd in dtds) or has_entities:
        raise ValueError(f"工作簿 XML 不安全（禁止 DOCTYPE/实体声明）：{part}")
    namespaces = []
    for element in root.iter():
        for prefix, uri in element.nsmap.items():
            pair = (prefix or "", uri)
            if pair not in namespaces:
                namespaces.append(pair)
    return root, tuple(namespaces)


def _parse_xml(data: bytes, part: str) -> ET.Element:
    return _parse_xml_details(data, part)[0]


def _normalise_target(source_part: str, target: str) -> str:
    if target.startswith("/"):
        result = posixpath.normpath(target.lstrip("/"))
    else:
        result = posixpath.normpath(posixpath.join(posixpath.dirname(source_part), target))
    if result == ".." or result.startswith("../") or result.startswith("/"):
        raise ValueError("工作簿关系包含非法路径")
    return result


def _rels_part(part: str) -> str:
    return posixpath.join(posixpath.dirname(part), "_rels", posixpath.basename(part) + ".rels")


def _relationships(root: ET.Element) -> tuple[tuple[str, str, str, str], ...]:
    rows = []
    for rel in _children(root, "Relationship"):
        rows.append(
            (
                rel.attrib.get("Id", ""),
                rel.attrib.get("Type", ""),
                rel.attrib.get("Target", ""),
                rel.attrib.get("TargetMode", ""),
            )
        )
    return tuple(rows)


def _find_rel(root: ET.Element, *, rel_id: str | None = None, type_suffix: str | None = None) -> ET.Element | None:
    for rel in _children(root, "Relationship"):
        if rel_id is not None and rel.attrib.get("Id") != rel_id:
            continue
        if type_suffix is not None and not rel.attrib.get("Type", "").rstrip("/").endswith("/" + type_suffix):
            continue
        return rel
    return None


def _validate_member_name(name: str) -> None:
    path = PurePosixPath(name.replace("\\", "/"))
    if name.startswith(("/", "\\")) or "\\" in name or ".." in path.parts:
        raise ValueError("XLSX 包含非法成员路径")


_ZIP_READ_ERRORS = (zipfile.BadZipFile, RuntimeError, EOFError, zlib.error)


def _validate_all_member_crc(
    archive: zipfile.ZipFile, infos: tuple[zipfile.ZipInfo, ...]
) -> dict[str, str]:
    digests: dict[str, str] = {}
    try:
        for info in infos:
            digest = hashlib.sha256()
            with archive.open(info, "r") as member:
                for chunk in iter(lambda: member.read(1024 * 1024), b""):
                    digest.update(chunk)
            digests[info.filename] = digest.hexdigest()
    except _ZIP_READ_ERRORS + (OSError,) as exc:
        raise ValueError(f"XLSX ZIP 成员损坏或 CRC 校验失败：{info.filename}") from exc
    return digests


def _load_package(path: str | os.PathLike[str]) -> _Package:
    source = Path(path)
    if source.suffix.lower() != ".xlsx":
        raise ValueError("仅支持未加密的 .xlsx 文件，不支持 .xls/.xlsm")
    try:
        with source.open("rb") as raw_file:
            signature = raw_file.read(8)
        if signature.startswith(b"\xd0\xcf\x11\xe0"):
            raise ValueError("文件可能已加密，或不是有效的 .xlsx 文件")
        archive = zipfile.ZipFile(source, "r")
    except ValueError:
        raise
    except (OSError, zipfile.BadZipFile) as exc:
        raise ValueError("XLSX 文件损坏或不是有效的 ZIP/OOXML 文件") from exc
    with archive:
        infos = tuple(archive.infolist())
        if len(infos) > _MAX_ZIP_MEMBERS:
            raise ValueError("XLSX ZIP 成员数量超过安全限制")
        names = [info.filename for info in infos]
        if len(names) != len(set(names)):
            raise ValueError("XLSX 包含重复的 ZIP 成员")
        total_size = 0
        with source.open("rb") as raw_file:
            for info in infos:
                _validate_member_name(info.filename)
                total_size += info.file_size
                if info.file_size > _MAX_ZIP_MEMBER_SIZE:
                    raise ValueError(f"XLSX ZIP 成员大小超过安全限制：{info.filename}")
                if total_size > _MAX_ZIP_TOTAL_SIZE:
                    raise ValueError("XLSX ZIP 解压后总大小超过安全限制")
                if info.file_size and (
                    info.compress_size == 0 or info.file_size / info.compress_size > _MAX_ZIP_COMPRESSION_RATIO
                ):
                    raise ValueError(f"XLSX ZIP 成员压缩比超过安全限制：{info.filename}")
                raw_file.seek(info.header_offset)
                local_header = raw_file.read(8)
                local_encrypted = (
                    local_header[:4] == b"PK\x03\x04"
                    and len(local_header) == 8
                    and bool(int.from_bytes(local_header[6:8], "little") & 1)
                )
                if info.flag_bits & 1 or local_encrypted:
                    raise ValueError("XLSX 文件已加密，无法读取")
        name_set = set(names)
        info_by_name = {info.filename: info for info in infos}
        member_digests = _validate_all_member_crc(archive, infos)
        parts: dict[str, bytes] = {}
        namespaces: dict[str, tuple[tuple[str, str], ...]] = {}
        xml_parts: set[str] = set()
        xml_total_size = 0

        def reserve_xml(part: str) -> None:
            nonlocal xml_total_size
            if part in xml_parts:
                return
            if part not in info_by_name:
                raise ValueError(f"XLSX OOXML 部件缺失：{part}")
            size = info_by_name[part].file_size
            if size > _MAX_XML_PART_SIZE:
                raise ValueError(f"XLSX XML 部件超过解析内存限制：{part}")
            xml_total_size += size
            if xml_total_size > _MAX_XML_TOTAL_SIZE:
                raise ValueError("XLSX 待解析 XML 总大小超过内存限制")
            xml_parts.add(part)

        def read_part(part: str) -> bytes:
            if part not in name_set:
                raise ValueError(f"XLSX OOXML 部件缺失：{part}")
            if part not in parts:
                try:
                    parts[part] = archive.read(part)
                except _ZIP_READ_ERRORS + (OSError,) as exc:
                    raise ValueError(f"XLSX 文件损坏，无法读取部件：{part}") from exc
            return parts[part]

        def read_xml(part: str) -> ET.Element:
            reserve_xml(part)
            root, prefix_map = _parse_xml_details(read_part(part), part)
            namespaces[part] = prefix_map
            parts.pop(part, None)
            return root

        if "[Content_Types].xml" not in name_set or "_rels/.rels" not in name_set:
            raise ValueError("XLSX OOXML 结构不完整")
        content_types = read_xml("[Content_Types].xml")
        root_rels = read_xml("_rels/.rels")
        office_rel = _find_rel(root_rels, type_suffix="officeDocument")
        if office_rel is None or office_rel.attrib.get("TargetMode") == "External":
            raise ValueError("XLSX 缺少工作簿关系")
        workbook_part = _normalise_target("", office_rel.attrib.get("Target", ""))
        workbook_content_type = None
        for override in _children(content_types, "Override"):
            if override.attrib.get("PartName", "").lstrip("/") == workbook_part:
                workbook_content_type = override.attrib.get("ContentType", "")
                break
        if workbook_content_type is None:
            raise ValueError("XLSX 内容类型未声明工作簿主部件")
        if "macroEnabled" in workbook_content_type:
            raise ValueError("不支持含宏的工作簿（.xlsm），仅支持 .xlsx")
        if not workbook_content_type.endswith("spreadsheetml.sheet.main+xml"):
            raise ValueError("文件不是标准 .xlsx 工作簿")
        workbook_rels_part = _rels_part(workbook_part)
        workbook_root = read_xml(workbook_part)
        workbook_rels_root = read_xml(workbook_rels_part)

        sheet_rows: list[tuple[str, str, str]] = []
        seen_names: set[str] = set()
        seen_parts: set[str] = set()
        for sheet in _descendants(workbook_root, "sheet"):
            name = sheet.attrib.get("name", "")
            if not name or name in seen_names:
                raise ValueError("工作簿包含空白或重复工作表名称")
            seen_names.add(name)
            sheet_rel_id = _relationship_id(sheet)
            if not sheet_rel_id:
                raise ValueError(f"工作表关系无效：{name}")
            rel = _find_rel(workbook_rels_root, rel_id=sheet_rel_id)
            if rel is None or not rel.attrib.get("Type", "").rstrip("/").endswith("/worksheet"):
                raise ValueError(f"工作表关系无效：{name}")
            part = _normalise_target(workbook_part, rel.attrib.get("Target", ""))
            if part not in name_set:
                raise ValueError(f"工作表部件缺失：{name}")
            if part in seen_parts:
                raise ValueError(f"多个工作表引用同一部件：{name}")
            seen_parts.add(part)
            sheet_rows.append((name, sheet.attrib.get("state", "visible"), part))

        shared_rel = _find_rel(workbook_rels_root, type_suffix="sharedStrings")
        shared_part = None
        shared_root = None
        if shared_rel is not None:
            if shared_rel.attrib.get("TargetMode") == "External":
                raise ValueError("共享字符串关系不能指向外部资源")
            shared_part = _normalise_target(workbook_part, shared_rel.attrib.get("Target", ""))
            shared_root = read_xml(shared_part)
        elif "xl/sharedStrings.xml" in name_set:
            shared_part = "xl/sharedStrings.xml"
            shared_root = read_xml(shared_part)

        for _, _, part in sheet_rows:
            reserve_xml(part)
            rel_part = _rels_part(part)
            if rel_part in name_set:
                reserve_xml(rel_part)
                read_part(rel_part)
        comment = archive.comment
    return _Package(
        source, infos, parts, namespaces, frozenset(xml_parts), member_digests,
        comment, workbook_part, workbook_root,
        workbook_rels_part, workbook_rels_root, tuple(sheet_rows),
        shared_part, shared_root,
    )


def _load_xml_part(package: _Package, part: str) -> tuple[ET.Element, tuple[tuple[str, str], ...]]:
    if part not in package.xml_parts:
        raise ValueError(f"XML 部件未纳入解析预算：{part}")
    try:
        with zipfile.ZipFile(package.path, "r") as archive:
            data = archive.read(part)
    except _ZIP_READ_ERRORS + (OSError,) as exc:
        raise ValueError(f"XLSX ZIP 成员损坏或 CRC 校验失败：{part}") from exc
    return _parse_xml_details(data, part)


def _display_text_nodes(container: ET.Element) -> list[ET.Element]:
    """Return visible string nodes, excluding optional phonetic annotations."""
    nodes: list[ET.Element] = []
    for child in container:
        local = _local_name(child.tag)
        if local == "t":
            nodes.append(child)
        elif local == "r":
            nodes.extend(grandchild for grandchild in child if _local_name(grandchild.tag) == "t")
    return nodes


def _text_content(container: ET.Element) -> str:
    return "".join(node.text or "" for node in _display_text_nodes(container))


def _shared_entries(package: _Package) -> tuple[ET.Element, ...]:
    if package.shared_root is None:
        return ()
    return tuple(_children(package.shared_root, "si"))


def _cell_ref(cell: ET.Element) -> str | None:
    ref = cell.attrib.get("r", "").replace("$", "").upper()
    return ref if _CELL_RE.fullmatch(ref) else None


def _collect_cells_from_root(
    package: _Package,
    sheet_name: str,
    part: str,
    root: ET.Element,
    *,
    keep_elements: bool,
    include_empty: bool = False,
) -> tuple[_CellText, ...]:
    shared = _shared_entries(package)
    result: list[_CellText] = []
    seen_refs: set[str] = set()
    for cell in _descendants(root, "c"):
        ref = _cell_ref(cell)
        if ref is None:
            continue
        if ref in seen_refs:
            raise ValueError(f"工作表包含重复单元格引用：{sheet_name}!{ref}")
        seen_refs.add(ref)
        if _first_child(cell, "f") is not None:
            continue
        kind = cell.attrib.get("t", "")
        shared_id: int | None = None
        if kind == "s":
            value = _first_child(cell, "v")
            try:
                shared_id = int((value.text if value is not None else "") or "")
                if shared_id < 0:
                    raise IndexError
                container = shared[shared_id]
            except (ValueError, IndexError):
                raise ValueError(f"共享字符串索引无效：{sheet_name}!{ref}") from None
            text = _text_content(container)
        elif kind == "inlineStr":
            container = _first_child(cell, "is")
            if container is None:
                raise ValueError(f"行内字符串结构无效：{sheet_name}!{ref}")
            text = _text_content(container)
        else:
            continue
        if include_empty or text.strip():
            result.append(_CellText(sheet_name, part, ref, text, shared_id, kind, cell if keep_elements else None))
    return tuple(result)


def _shared_reference_counts_in_root(package: _Package, root: ET.Element, sheet_name: str) -> dict[int, int]:
    counts: dict[int, int] = {}
    shared_count = len(_shared_entries(package))
    for cell in _descendants(root, "c"):
        if cell.attrib.get("t") != "s":
            continue
        value = _first_child(cell, "v")
        try:
            shared_id = int((value.text if value is not None else "") or "")
        except ValueError:
            ref = _cell_ref(cell) or "?"
            raise ValueError(f"共享字符串索引无效：{sheet_name}!{ref}") from None
        if not 0 <= shared_id < shared_count:
            ref = _cell_ref(cell) or "?"
            raise ValueError(f"共享字符串索引无效：{sheet_name}!{ref}")
        counts[shared_id] = counts.get(shared_id, 0) + 1
    return counts


def _scan_cells(package: _Package) -> tuple[tuple[_CellText, ...], dict[int, int]]:
    result: list[_CellText] = []
    counts: dict[int, int] = {}
    for sheet_name, _, part in package.sheets:
        root, _ = _load_xml_part(package, part)
        result.extend(_collect_cells_from_root(package, sheet_name, part, root, keep_elements=False))
        for shared_id, count in _shared_reference_counts_in_root(package, root, sheet_name).items():
            counts[shared_id] = counts.get(shared_id, 0) + count
    return tuple(result), counts


def _escape_sheet_name(name: str) -> str:
    if _SAFE_SHEET_RE.fullmatch(name) and "!" not in name:
        return name
    return "'" + name.replace("'", "''") + "'"


def _coordinates(ref: str) -> tuple[int, int]:
    match = _CELL_RE.fullmatch(ref)
    assert match is not None
    col = 0
    for character in match.group(1).upper():
        col = col * 26 + ord(character) - 64
    return int(match.group(2)), col


def _context_value(cell: _CellText) -> str:
    text = cell.text
    if len(text) > _MAX_CONTEXT_CHARS:
        text = text[: _MAX_CONTEXT_CHARS - 1] + "…"
    return f"{cell.cell_ref}: {text}"


def scan_workbook(path: str | os.PathLike[str]) -> WorkbookScan:
    package = _load_package(path)
    cells, _ = _scan_cells(package)
    coordinates = {id(cell): _coordinates(cell.cell_ref) for cell in cells}
    rows: dict[tuple[str, int], list[tuple[int, _CellText]]] = {}
    columns: dict[tuple[str, int], list[tuple[int, _CellText]]] = {}
    for cell in cells:
        row, col = coordinates[id(cell)]
        rows.setdefault((cell.sheet_name, row), []).append((col, cell))
        columns.setdefault((cell.sheet_name, col), []).append((row, cell))
    for entries in rows.values():
        entries.sort(key=lambda entry: entry[0])
    for entries in columns.values():
        entries.sort(key=lambda entry: entry[0])
    items: list[ExcelTextItem] = []
    for cell in cells:
        row, col = coordinates[id(cell)]
        row_candidates = rows[(cell.sheet_name, row)][:_MAX_CONTEXT_ITEMS + 1]
        row_peers = [other for _, other in row_candidates if other is not cell][:_MAX_CONTEXT_ITEMS]
        column_entries = columns[(cell.sheet_name, col)]
        position = bisect.bisect_left(column_entries, row, key=lambda entry: entry[0])
        left = position - 1
        right = position + 1
        column_peers: list[_CellText] = []
        while len(column_peers) < _MAX_CONTEXT_ITEMS and (left >= 0 or right < len(column_entries)):
            left_distance = row - column_entries[left][0] if left >= 0 else float("inf")
            right_distance = column_entries[right][0] - row if right < len(column_entries) else float("inf")
            if left_distance <= right_distance:
                column_peers.append(column_entries[left][1])
                left -= 1
            else:
                column_peers.append(column_entries[right][1])
                right += 1
        items.append(
            ExcelTextItem(
                cell.item_id, cell.sheet_name, cell.cell_ref, cell.text, cell.shared_id,
                tuple(map(_context_value, row_peers)), tuple(map(_context_value, column_peers)),
            )
        )
    return WorkbookScan(tuple(items), _snapshot(package))


def _freeze_element(element: ET.Element) -> tuple[object, ...]:
    return (
        _local_name(element.tag),
        tuple(sorted((_local_name(key), value) for key, value in element.attrib.items())),
        (element.text or "").strip(),
        tuple(_freeze_element(child) for child in element),
    )


def _freeze_xml_element(element: ET.Element) -> tuple[object, ...]:
    """Capture a complete element without discarding namespaced attributes."""
    return (
        element.tag,
        tuple(sorted(element.attrib.items())),
        element.text or "",
        tuple(_freeze_xml_element(child) for child in element),
    )


def _part_digests(package: _Package, names: tuple[str, ...]) -> tuple[tuple[str, str], ...]:
    return tuple((name, package.member_digests[name]) for name in names)


def _snapshot(package: _Package) -> WorkbookSnapshot:
    formulas: list[tuple[str, str, tuple[object, ...]]] = []
    formula_values: list[tuple[str, str, str | None]] = []
    nontext: list[tuple[str, str, str, str]] = []
    merges: list[tuple[str, tuple[str, ...]]] = []
    worksheet_rels = []
    print_settings = []
    printable = {"printOptions", "pageMargins", "pageSetup", "headerFooter", "rowBreaks", "colBreaks", "sheetPr"}
    for sheet_name, _, part in package.sheets:
        root, _ = _load_xml_part(package, part)
        for cell in _descendants(root, "c"):
            ref = _cell_ref(cell)
            if ref is None:
                continue
            formula = _first_child(cell, "f")
            value = _first_child(cell, "v")
            raw = value.text if value is not None else None
            if formula is not None:
                formulas.append((sheet_name, ref, _freeze_xml_element(formula)))
                formula_values.append((sheet_name, ref, raw))
            elif cell.attrib.get("t", "") not in {"s", "inlineStr", "str"} and raw is not None:
                nontext.append((sheet_name, ref, cell.attrib.get("t", "n"), raw))
        merge_refs = tuple(node.attrib.get("ref", "") for node in _descendants(root, "mergeCell"))
        merges.append((sheet_name, merge_refs))
        rel_part = _rels_part(part)
        rels = _relationships(_parse_xml(package.parts[rel_part], rel_part)) if rel_part in package.parts else ()
        worksheet_rels.append((sheet_name, rels))
        print_settings.append((sheet_name, tuple(_freeze_element(child) for child in root if _local_name(child.tag) in printable)))

    defined_names = []
    for node in _descendants(package.workbook_root, "definedName"):
        attrs = tuple(sorted((key, value) for key, value in node.attrib.items()))
        defined_names.append(attrs + (("#text", node.text or ""),))
    package_names = {info.filename for info in package.infos}
    drawing_parts = tuple(sorted(name for name in package_names if name.startswith("xl/drawings/") and "/_rels/" not in name))
    media_parts = tuple(sorted(name for name in package_names if name.startswith("xl/media/") and not name.endswith("/")))
    drawing_rels = tuple(sorted(name for name in package_names if name.startswith("xl/drawings/_rels/") and not name.endswith("/")))
    worksheet_rels_parts = tuple(
        sorted(_rels_part(part) for _, _, part in package.sheets if _rels_part(part) in package_names)
    )
    return WorkbookSnapshot(
        tuple(name for name, _, _ in package.sheets),
        tuple((name, state) for name, state, _ in package.sheets),
        tuple(formulas), tuple(formula_values), tuple(nontext), tuple(merges),
        _relationships(package.workbook_rels_root), tuple(worksheet_rels), tuple(defined_names),
        tuple(print_settings), drawing_parts, media_parts,
        _part_digests(package, drawing_parts), _part_digests(package, media_parts),
        _part_digests(package, drawing_rels), _part_digests(package, worksheet_rels_parts),
    )


def workbook_snapshot(path: str | os.PathLike[str]) -> WorkbookSnapshot:
    return _snapshot(_load_package(path))


def _set_translation(container: ET.Element, translation: str) -> None:
    visible_nodes = _display_text_nodes(container)
    if not visible_nodes:
        visible_nodes = [ET.SubElement(container, _qualified_like(container, "t"))]
    # Phonetic annotation text is not part of the visible source string, but it
    # must not retain stale English after the visible runs are translated.
    other_nodes = [node for node in _descendants(container, "t") if node not in visible_nodes]
    for index, node in enumerate(visible_nodes + other_nodes):
        value = translation if index == 0 else ""
        node.text = value
        if value[:1].isspace() or value[-1:].isspace():
            node.set(_XML_SPACE, "preserve")
        else:
            node.attrib.pop(_XML_SPACE, None)


def _convert_shared_cell_to_inline(cell: _CellText, source_si: ET.Element, translation: str) -> None:
    assert cell.element is not None
    for child in list(cell.element):
        if _local_name(child.tag) in {"v", "is"}:
            cell.element.remove(child)
    cell.element.set("t", "inlineStr")
    inline = ET.SubElement(cell.element, _qualified_like(cell.element, "is"))
    for child in source_si:
        inline.append(copy.deepcopy(child))
    _set_translation(inline, translation)


def _serialise(root: ET.Element, _namespaces: tuple[tuple[str, str], ...]) -> bytes:
    # lxml retains each element's scoped nsmap, including legal nested prefix
    # rebindings and namespace declarations referenced only by mc:Ignorable.
    return ET.tostring(root, encoding="utf-8", xml_declaration=True)


def patch_workbook(
    src: str | os.PathLike[str],
    out: str | os.PathLike[str],
    translations: Mapping[str, str],
) -> PatchResult:
    package = _load_package(src)
    cells, all_shared_ref_counts = _scan_cells(package)
    known = {cell.item_id: cell for cell in cells}
    if any(not isinstance(item_id, str) for item_id in translations):
        raise ValueError("译文单元格 ID 必须是字符串")
    provided_ids = set(translations)
    known_ids = set(known)
    unknown = sorted(provided_ids - known_ids)
    missing = sorted(known_ids - provided_ids)
    if unknown or missing:
        details = []
        if missing:
            details.append("缺少：" + "、".join(missing))
        if unknown:
            details.append("未知：" + "、".join(unknown))
        raise ValueError("译文 ID 集与当前工作簿扫描结果不一致（" + "；".join(details) + "）")
    for item_id, value in translations.items():
        if not isinstance(value, str):
            raise ValueError(f"单元格 {item_id} 的译文必须是字符串")

    shared = _shared_entries(package)
    shared_refs: dict[int, list[_CellText]] = {}
    for cell in cells:
        if cell.shared_id is not None:
            shared_refs.setdefault(cell.shared_id, []).append(cell)

    shared_in_place: set[int] = set()
    for shared_id, refs in shared_refs.items():
        values = {translations[cell.item_id] for cell in refs}
        if len(refs) == all_shared_ref_counts.get(shared_id, 0) and len(values) == 1:
            _set_translation(shared[shared_id], next(iter(values)))
            shared_in_place.add(shared_id)

    replacements: dict[str, bytes] = {}
    if shared_in_place:
        assert package.shared_part is not None and package.shared_root is not None
        replacements[package.shared_part] = _serialise(
            package.shared_root, package.namespaces.get(package.shared_part, ())
        )
    for sheet_name, _, part in package.sheets:
        root, namespaces = _load_xml_part(package, part)
        live_cells = _collect_cells_from_root(package, sheet_name, part, root, keep_elements=True)
        changed = False
        for cell in live_cells:
            assert cell.element is not None
            if cell.shared_id is None:
                inline = _first_child(cell.element, "is")
                assert inline is not None
                _set_translation(inline, translations[cell.item_id])
                changed = True
            elif cell.shared_id not in shared_in_place:
                _convert_shared_cell_to_inline(cell, shared[cell.shared_id], translations[cell.item_id])
                changed = True
        if changed:
            replacements[part] = _serialise(root, namespaces)

    destination = Path(out)
    destination.parent.mkdir(parents=True, exist_ok=True)
    temp_name: str | None = None
    try:
        with tempfile.NamedTemporaryFile(prefix=f".{destination.name}.", suffix=".tmp", dir=destination.parent, delete=False) as temp:
            temp_name = temp.name
        current_member = "<archive>"
        try:
            with zipfile.ZipFile(package.path, "r") as source_archive, zipfile.ZipFile(temp_name, "w") as target:
                target.comment = package.comment
                for info in package.infos:
                    current_member = info.filename
                    output_info = copy.copy(info)
                    if info.filename in replacements:
                        target.writestr(output_info, replacements[info.filename])
                    else:
                        with source_archive.open(info, "r") as source_member, target.open(output_info, "w") as target_member:
                            shutil.copyfileobj(source_member, target_member, length=1024 * 1024)
        except _ZIP_READ_ERRORS as exc:
            raise ValueError(f"XLSX ZIP 成员损坏或 CRC 校验失败：{current_member}") from exc
        os.replace(temp_name, destination)
        temp_name = None
    except Exception:
        if temp_name is not None:
            try:
                os.unlink(temp_name)
            except FileNotFoundError:
                pass
        raise

    translated_ids = tuple(cell.item_id for cell in cells)
    return PatchResult(translated_ids, ())


__all__ = [
    "ExcelTextItem", "WorkbookScan", "WorkbookSnapshot", "PatchResult",
    "scan_workbook", "patch_workbook", "workbook_snapshot",
]
