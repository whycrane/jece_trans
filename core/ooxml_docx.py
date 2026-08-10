"""Secure, lossless discovery and patching of visible DOCX text.

Only WordprocessingML text nodes in explicitly supported visible story parts are
changed.  Every other OPC member is copied byte-for-byte and structural
fingerprints make accidental layout changes a hard failure.
"""
from __future__ import annotations

import codecs
import copy
import hashlib
import os
import stat
import posixpath
import re
import tempfile
import unicodedata
import zipfile
import zlib
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Callable, Mapping
from urllib.parse import unquote, urlsplit

from lxml import etree as ET

from core.engineering_protection import protect_engineering_text


W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
R = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
PKG_R = "http://schemas.openxmlformats.org/package/2006/relationships"
XML_SPACE = "{http://www.w3.org/XML/1998/namespace}space"
NS = {"w": W, "r": R}
_STORY = re.compile(r"^word/(?:document|header[^/]*|footer[^/]*|footnotes|endnotes)\.xml$")
_PLACEHOLDER = re.compile(r"\{\{P\d{4,}\}\}")
_MAX_MEMBERS = 10_000
_MAX_MEMBER = 256 * 1024 * 1024
_MAX_TOTAL = 1024 * 1024 * 1024
_MAX_RATIO = 1_000
_MAX_XML = 32 * 1024 * 1024
_MAX_XML_TOTAL = 128 * 1024 * 1024
_READ_ERRORS = (zipfile.BadZipFile, RuntimeError, EOFError, zlib.error)
CancelledCb = Callable[[], bool]


def _cancelled(callback: CancelledCb | None) -> None:
    if callback is not None and callback():
        raise InterruptedError("DOCX 包处理已取消")


@dataclass(frozen=True)
class DocxTextItem:
    id: str
    part: str
    paragraph_index: int
    segment_index: int
    text: str
    in_textbox: bool
    run_count: int
    context: tuple[str, ...] = ()


@dataclass(frozen=True)
class DocxSnapshot:
    parts: tuple[str, ...]
    non_text_member_hashes: tuple[tuple[str, str], ...]
    story_structure_hashes: tuple[tuple[str, str], ...]
    preserved_text_hashes: tuple[tuple[str, str], ...]
    textbox_count: int
    image_relationships: tuple[tuple[str, str, str, str, str], ...]
    section_break_count: int
    page_break_count: int
    non_text_xml_node_count: int
    paragraph_count: int
    run_count: int
    external_relationship_count: int


@dataclass(frozen=True)
class DocxScan:
    items: tuple[DocxTextItem, ...]
    snapshot: DocxSnapshot
    skipped_visible_paragraphs: int
    total_visible_paragraphs: int = 0
    skipped_reasons: tuple[tuple[str, int], ...] = ()
    skipped_paragraph_keys: tuple[tuple[str, int], ...] = ()


def _lname(tag: object) -> str:
    return tag.rsplit("}", 1)[-1] if isinstance(tag, str) else ""


def _xml_encoding(data: bytes) -> str:
    if data.startswith((b"\xff\xfe\x00\x00", b"\x00\x00\xfe\xff")):
        return "utf-32"
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return "utf-16"
    if data.startswith(b"\x00\x00\x00<"):
        return "utf-32-be"
    if data.startswith(b"<\x00\x00\x00"):
        return "utf-32-le"
    if len(data) >= 4 and data[0] == 0 and data[2] == 0:
        return "utf-16-be"
    if len(data) >= 4 and data[1] == 0 and data[3] == 0:
        return "utf-16-le"
    head = data[:256].decode("ascii", "ignore")
    match = re.search(r"encoding\s*=\s*['\"]([^'\"]+)", head, re.I)
    return match.group(1) if match else "utf-8-sig" if data.startswith(b"\xef\xbb\xbf") else "utf-8"


def _reject_dtd(data: bytes, part: str) -> None:
    try:
        decoder = codecs.getincrementaldecoder(_xml_encoding(data))(errors="strict")
        tail = ""
        for offset in range(0, len(data), 65536):
            value = tail + decoder.decode(data[offset:offset + 65536], final=False)
            if "<!DOCTYPE" in value.upper() or "<!ENTITY" in value.upper():
                raise ValueError(f"DOCX XML 不安全（禁止 DTD/实体）：{part}")
            tail = value[-16:]
        value = tail + decoder.decode(b"", final=True)
        if "<!DOCTYPE" in value.upper() or "<!ENTITY" in value.upper():
            raise ValueError(f"DOCX XML 不安全（禁止 DTD/实体）：{part}")
    except (LookupError, UnicodeDecodeError) as exc:
        raise ValueError(f"DOCX XML 编码无效：{part}") from exc


def _parse(data: bytes, part: str) -> ET._Element:
    _reject_dtd(data, part)
    try:
        root = ET.fromstring(data, parser=ET.XMLParser(resolve_entities=False, load_dtd=False, no_network=True, huge_tree=False))
    except ET.XMLSyntaxError as exc:
        raise ValueError(f"DOCX XML 损坏：{part}") from exc
    info = root.getroottree().docinfo
    dtds = (info.internalDTD, info.externalDTD)
    if info.doctype or any(d is not None for d in dtds) or any(d is not None and tuple(d.iterentities()) for d in dtds):
        raise ValueError(f"DOCX XML 不安全（禁止 DOCTYPE/实体声明）：{part}")
    return root


def _member_name(name: str) -> None:
    path = PurePosixPath(name.replace("\\", "/"))
    if not name or name.startswith(("/", "\\")) or "\\" in name or ".." in path.parts:
        raise ValueError("DOCX 包含非法成员路径")


def normalise_relationship_target(source_part: str, target: str) -> str:
    """Resolve an internal OPC relationship target to a safe ZIP member key."""
    if not isinstance(target, str) or not target or "\\" in target:
        raise ValueError("DOCX 关系目标路径无效")
    parsed = urlsplit(target)
    if parsed.scheme or parsed.netloc or parsed.query or parsed.fragment:
        raise ValueError("DOCX 内部关系不得使用外部 URI")
    try:
        path = unquote(parsed.path, errors="strict")
    except (UnicodeError, ValueError) as exc:
        raise ValueError("DOCX 关系目标编码无效") from exc
    if not path or path.endswith("/") or "\\" in path:
        raise ValueError("DOCX 关系目标路径无效")
    if path.startswith("/"):
        resolved = posixpath.normpath(path.lstrip("/"))
    else:
        resolved = posixpath.normpath(posixpath.join(posixpath.dirname(source_part), path))
    if not resolved or resolved in {".", ".."} or resolved.startswith("../") or resolved.startswith("/"):
        raise ValueError("DOCX 关系目标越界")
    _member_name(resolved)
    return resolved


def _open_checked(path: Path) -> tuple[zipfile.ZipFile, tuple[zipfile.ZipInfo, ...]]:
    if path.suffix.lower() != ".docx":
        raise ValueError("仅支持 .docx 文件（禁止 .docm/宏文档）")
    try:
        archive = zipfile.ZipFile(path)
        infos = tuple(archive.infolist())
    except _READ_ERRORS as exc:
        raise ValueError("DOCX 文件损坏或已加密") from exc
    names: set[str] = set()
    total = 0
    if len(infos) > _MAX_MEMBERS:
        archive.close(); raise ValueError("DOCX 成员数量超过安全上限")
    for info in infos:
        _member_name(info.filename)
        member_mode = info.external_attr >> 16
        member_kind = stat.S_IFMT(member_mode)
        if member_kind not in {0, stat.S_IFREG}:
            archive.close(); raise ValueError("DOCX 包含不安全的特殊成员")
        if info.filename in names:
            archive.close(); raise ValueError("DOCX 包含重复成员")
        names.add(info.filename)
        if info.flag_bits & 0x1:
            archive.close(); raise ValueError("DOCX 已加密，无法处理")
        if info.file_size > _MAX_MEMBER:
            archive.close(); raise ValueError("DOCX 成员超过安全上限")
        total += info.file_size
        if total > _MAX_TOTAL:
            archive.close(); raise ValueError("DOCX 展开大小超过安全上限")
        if info.file_size and info.compress_size == 0:
            archive.close(); raise ValueError("DOCX 压缩信息异常")
        if info.compress_size and info.file_size / info.compress_size > _MAX_RATIO:
            archive.close(); raise ValueError("DOCX 压缩比超过安全上限")
    if "[Content_Types].xml" not in names or "word/document.xml" not in names:
        archive.close(); raise ValueError("不是有效的 DOCX 文件")
    if any("vbaproject" in name.casefold() for name in names):
        archive.close(); raise ValueError("禁止处理含宏的 DOCX")
    return archive, infos


def _read_member(archive: zipfile.ZipFile, info: zipfile.ZipInfo, *, limit: int | None = None, cancelled: CancelledCb | None = None) -> tuple[bytes, str]:
    digest = hashlib.sha256()
    chunks: list[bytes] = []
    size = 0
    try:
        with archive.open(info) as stream:
            while chunk := stream.read(65536):
                _cancelled(cancelled)
                size += len(chunk)
                if limit is not None and size > limit:
                    raise ValueError(f"DOCX XML 部件超过安全上限：{info.filename}")
                digest.update(chunk); chunks.append(chunk)
    except _READ_ERRORS as exc:
        raise ValueError(f"DOCX 成员校验失败：{info.filename}") from exc
    data = b"".join(chunks)
    if len(data) != info.file_size:
        raise ValueError(f"DOCX 成员长度不一致：{info.filename}")
    return data, digest.hexdigest()


def _hash_member(archive: zipfile.ZipFile, info: zipfile.ZipInfo, cancelled: CancelledCb | None = None) -> str:
    digest = hashlib.sha256()
    size = 0
    try:
        with archive.open(info) as stream:
            while chunk := stream.read(65536):
                _cancelled(cancelled)
                size += len(chunk); digest.update(chunk)
    except _READ_ERRORS as exc:
        raise ValueError(f"DOCX 成员校验失败：{info.filename}") from exc
    if size != info.file_size:
        raise ValueError(f"DOCX 成员长度不一致：{info.filename}")
    return digest.hexdigest()


def _copy_member(archive: zipfile.ZipFile, target: zipfile.ZipFile, info: zipfile.ZipInfo, cancelled: CancelledCb | None = None) -> None:
    size = 0
    try:
        with archive.open(info) as source, target.open(copy.copy(info), "w") as destination:
            while chunk := source.read(65536):
                _cancelled(cancelled)
                size += len(chunk); destination.write(chunk)
    except _READ_ERRORS as exc:
        raise ValueError(f"DOCX 成员校验失败：{info.filename}") from exc
    if size != info.file_size:
        raise ValueError(f"DOCX 成员长度不一致：{info.filename}")


def _property_on(node: ET._Element) -> bool:
    return node.get(f"{{{W}}}val", "true").lower() not in {"0", "false", "off", "no"}


def _is_hidden_or_deleted(node: ET._Element, paragraph: ET._Element, *, ignore_alternate: bool = False) -> bool:
    current = node.getparent()
    while current is not None and current is not paragraph:
        name = _lname(current.tag)
        if name in {"del", "moveFrom", "fldSimple"}:
            return True
        if name == "r":
            rpr = next((child for child in current if _lname(child.tag) == "rPr"), None)
            if rpr is not None:
                for child in rpr:
                    if _lname(child.tag) in {"vanish", "webHidden"} and _property_on(child):
                        return True
        current = current.getparent()
    if ignore_alternate: return False
    for branch in node.iterancestors():
        if _lname(branch.tag) not in {"Choice", "Fallback"}: continue
        alternate = branch.getparent()
        if alternate is None or _lname(alternate.tag) != "AlternateContent": continue
        choices = [child for child in alternate if _lname(child.tag) == "Choice"]
        selected = choices[0] if choices else next((child for child in alternate if _lname(child.tag) == "Fallback"), None)
        if branch is not selected: return True
    return False


def _is_bound_sdt(node: ET._Element, paragraph: ET._Element) -> bool:
    for parent in node.iterancestors():
        if _lname(parent.tag) == "sdt":
            sdt_pr = next((child for child in parent if _lname(child.tag) == "sdtPr"), None)
            if sdt_pr is not None and any(_lname(child.tag) == "dataBinding" for child in sdt_pr.iter()):
                return True
    return False


def _visible_reference(node: ET._Element) -> bool:
    paragraph = _nearest_paragraph(node)
    for parent in node.iterancestors():
        if _lname(parent.tag) in {"del", "moveFrom", "sectPrChange", "fldSimple"}:
            return False
        if _lname(parent.tag) == "r":
            rpr = next((child for child in parent if _lname(child.tag) == "rPr"), None)
            if rpr is not None and any(_lname(child.tag) in {"vanish", "webHidden"} and _property_on(child) for child in rpr):
                return False
        if _lname(parent.tag) in {"Choice", "Fallback"}:
            alternate = parent.getparent()
            if alternate is not None and _lname(alternate.tag) == "AlternateContent":
                choices = [child for child in alternate if _lname(child.tag) == "Choice"]
                selected = choices[0] if choices else next((child for child in alternate if _lname(child.tag) == "Fallback"), None)
                if parent is not selected: return False
    return not _is_bound_sdt(node, paragraph if paragraph is not None else node)


def _nearest_paragraph(node: ET._Element) -> ET._Element | None:
    current = node.getparent()
    while current is not None:
        if _lname(current.tag) == "p":
            return current
        current = current.getparent()
    return None


def _text_nodes(paragraph: ET._Element, *, ignore_alternate: bool = False) -> tuple[ET._Element, ...]:
    result: list[ET._Element] = []
    field_depth = 0
    field_result = False
    for node in paragraph.iter():
        if node is paragraph or _nearest_paragraph(node) is not paragraph:
            continue
        name = _lname(node.tag)
        if name == "fldChar":
            kind = node.get(f"{{{W}}}fldCharType", "")
            if kind == "begin": field_depth += 1; field_result = False
            elif kind == "separate" and field_depth: field_result = True
            elif kind == "end" and field_depth: field_depth -= 1; field_result = False
        elif name == "t" and not field_depth and not field_result and not _is_hidden_or_deleted(node, paragraph, ignore_alternate=ignore_alternate) and not _is_bound_sdt(node, paragraph):
            result.append(node)
    return tuple(result)


def _in_textbox(paragraph: ET._Element) -> bool:
    return any(_lname(parent.tag) == "txbxContent" for parent in paragraph.iterancestors())


def _source_id(part: str, index: int, segment: int, textbox: bool, text: str) -> str:
    digest = hashlib.sha256(unicodedata.normalize("NFC", text).encode()).hexdigest()
    return f"{part}#p={index}#s={segment}#textbox={int(textbox)}#source={digest}"


def _is_translatable(text: str) -> bool:
    stripped = text.strip()
    if not stripped or not re.search(r"[A-Za-z]", stripped):
        return False
    protected = protect_engineering_text(stripped)
    remainder = _PLACEHOLDER.sub("", protected.text)
    # A code is skippable only when the shared protection layer recognised all
    # of it. Uppercase prose (DESIGN PRESSURE, SERVICE) remains translatable.
    if not re.search(r"[A-Za-z]", remainder):
        return False
    return True


def _paragraph_segments(paragraph: ET._Element, *, ignore_alternate: bool = False) -> tuple[tuple[ET._Element, ...], ...]:
    groups: list[list[ET._Element]] = []
    last_owner: object = object()
    ordered = list(paragraph.iter())
    positions = {id(node): index for index, node in enumerate(ordered)}
    previous: ET._Element | None = None
    boundaries = {"tab", "br", "cr", "drawing", "pict", "object", "sym", "fldChar", "instrText"}
    for node in _text_nodes(paragraph, ignore_alternate=ignore_alternate):
        owner: object = "normal"
        for parent in node.iterancestors():
            if parent is paragraph: break
            if _lname(parent.tag) in {"hyperlink", "ins", "moveTo", "sdtContent"}:
                owner = parent; break
        separated = False
        if previous is not None:
            between = ordered[positions[id(previous)] + 1:positions[id(node)]]
            structural = {"r", "rPr", "pPr", "hyperlink", "ins", "moveTo", "sdt", "sdtContent", "t"}
            # Word extensions add new marker elements regularly. Anything that
            # is not a known transparent text container is a semantic boundary.
            def property_node(value: ET._Element) -> bool:
                return any(_lname(parent.tag).endswith("Pr") for parent in (value, *value.iterancestors()) if parent is not paragraph)
            separated = any(
                not property_node(value) and (
                _lname(value.tag) in boundaries
                or _lname(value.tag) not in structural
                or (_lname(value.tag) == "t" and _is_bound_sdt(value, paragraph))
                ) for value in between
            )
        if owner is not last_owner or separated:
            groups.append([]); last_owner = owner
        groups[-1].append(node)
        previous = node
    return tuple(tuple(group) for group in groups)


def _paragraph_allowed(paragraph: ET._Element, allowed_note_ids: set[str] | None) -> bool:
    if allowed_note_ids is None: return True
    note = next((parent for parent in paragraph.iterancestors() if _lname(parent.tag) in {"footnote", "endnote"}), None)
    return note is not None and note.get(f"{{{W}}}id", "") in allowed_note_ids


def _story_items(part: str, root: ET._Element, allowed_note_ids: set[str] | None = None) -> tuple[DocxTextItem, ...]:
    raw: list[tuple[int, int, str, bool, int]] = []
    for index, paragraph in enumerate(root.iter(f"{{{W}}}p")):
        if not _paragraph_allowed(paragraph, allowed_note_ids): continue
        for segment, nodes in enumerate(_paragraph_segments(paragraph)):
            text = "".join(node.text or "" for node in nodes)
            if _is_translatable(text):
                runs = {node.getparent() for node in nodes if node.getparent() is not None}
                raw.append((index, segment, text, _in_textbox(paragraph), len(runs)))
    items: list[DocxTextItem] = []
    for pos, (index, segment, text, textbox, runs) in enumerate(raw):
        context = tuple(value[2][:120] for value in raw[max(0, pos - 1):pos] + raw[pos + 1:pos + 2])
        items.append(DocxTextItem(_source_id(part, index, segment, textbox, text), part, index, segment, text, textbox, runs, context))
    return tuple(items)


def _structure_digest(root: ET._Element) -> str:
    clone = copy.deepcopy(root)
    for node in clone.iter(f"{{{W}}}t"):
        node.text = None
        node.attrib.pop(XML_SPACE, None)
    return hashlib.sha256(ET.tostring(clone, method="c14n", with_comments=True)).hexdigest()


def _rel_source(part: str) -> str:
    if "/_rels/" not in part or not part.endswith(".rels"):
        return ""
    directory, filename = part.rsplit("/_rels/", 1)
    return posixpath.join(directory, filename[:-5])


def _snapshot(
    parts: tuple[str, ...], digests: Mapping[str, str],
    roots: Mapping[str, ET._Element], relationship_roots: Mapping[str, ET._Element],
) -> DocxSnapshot:
    story = tuple(sorted(roots))
    opaque = tuple(sorted((name, value) for name, value in digests.items() if name not in story))
    structure = tuple((name, _structure_digest(roots[name])) for name in story)
    preserved: list[tuple[str, str]] = []
    for name in story:
        root = roots[name]
        mutable: set[ET._Element] = set()
        for paragraph in root.iter(f"{{{W}}}p"):
            nodes = _text_nodes(paragraph)
            # Eligibility can change after English becomes Chinese, so the
            # structural gate identifies mutable locations by visibility, not
            # by their current language. Hidden/deleted/field-result text is
            # absent from ``_text_nodes`` and remains fingerprinted below.
            mutable.update(nodes)
        for alternate in (node for node in root.iter() if _lname(node.tag) == "AlternateContent"):
            mutable.update(alternate.iter(f"{{{W}}}t"))
        values = tuple(
            (node.text or "", node.get(XML_SPACE, ""))
            for node in root.iter(f"{{{W}}}t") if node not in mutable
        )
        preserved.append((name, hashlib.sha256(repr(values).encode("utf-8")).hexdigest()))
    paragraphs = sum(len(root.findall(f".//{{{W}}}p")) for root in roots.values())
    runs = sum(len(root.findall(f".//{{{W}}}r")) for root in roots.values())
    textboxes = 0
    for root in roots.values():
        for textbox in root.findall(f".//{{{W}}}txbxContent"):
            active = False
            for paragraph in textbox.iter(f"{{{W}}}p"):
                if any(_nearest_paragraph(node) is paragraph and not _is_hidden_or_deleted(node, paragraph)
                       for node in paragraph.iter(f"{{{W}}}t")):
                    active = True; break
            textboxes += int(active)
    sections = sum(len(root.findall(f".//{{{W}}}sectPr")) for root in roots.values())
    page_breaks = sum(1 for root in roots.values() for br in root.findall(f".//{{{W}}}br") if br.get(f"{{{W}}}type") == "page")
    non_text = sum(1 for root in roots.values() for node in root.iter() if _lname(node.tag) != "t")
    images: list[tuple[str, str, str, str, str]] = []
    external_relationships = 0
    for name, root in relationship_roots.items():
        external_relationships += sum(1 for rel in root if rel.get("TargetMode", "").casefold() == "external")
        for rel in root:
            if _lname(rel.tag) == "Relationship" and rel.get("Type", "").rstrip("/").endswith("/image"):
                images.append((_rel_source(name), rel.get("Id", ""), rel.get("Type", ""), rel.get("Target", ""), rel.get("TargetMode", "")))
    return DocxSnapshot(tuple(parts), opaque, structure, tuple(preserved), textboxes, tuple(sorted(images)), sections, page_breaks, non_text, paragraphs, runs, external_relationships)


def scan_docx(path: str | os.PathLike[str], *, cancelled: CancelledCb | None = None) -> DocxScan:
    source = Path(path)
    archive, infos = _open_checked(source)
    roots: dict[str, ET._Element] = {}
    relationship_roots: dict[str, ET._Element] = {}
    digests: dict[str, str] = {}
    xml_total = 0
    items: list[DocxTextItem] = []
    skipped_visible = 0
    valid_main_content_type = False
    try:
        for info in infos:
            _cancelled(cancelled)
            is_xml = info.filename.endswith((".xml", ".rels"))
            if is_xml:
                if info.file_size > _MAX_XML: raise ValueError("DOCX XML 部件超过安全上限")
                xml_total += info.file_size
                if xml_total > _MAX_XML_TOTAL: raise ValueError("DOCX XML 总大小超过安全上限")
                data, digest = _read_member(archive, info, limit=_MAX_XML, cancelled=cancelled)
            else:
                data = b""
                digest = _hash_member(archive, info, cancelled)
            digests[info.filename] = digest
            if is_xml:
                root = _parse(data, info.filename)
                if _STORY.fullmatch(info.filename):
                    roots[info.filename] = root
                elif info.filename.endswith(".rels"):
                    relationship_roots[info.filename] = root
                    if any(
                        _lname(node.tag) == "Relationship"
                        and any(marker in node.get("Type", "").casefold() for marker in ("vbaproject", "macro"))
                        for node in root
                    ):
                        raise ValueError("禁止处理含宏关系的 DOCX")
                if info.filename == "[Content_Types].xml":
                    content_values = [value for node in (root, *root) for value in node.attrib.values()]
                    if any(any(marker in value.casefold() for marker in ("macroenabled", "vba")) for value in content_values):
                        raise ValueError("禁止处理含宏的 DOCX")
                    valid_main_content_type = any(
                        node.get("PartName") == "/word/document.xml"
                        and "wordprocessingml.document.main+xml" in node.get("ContentType", "")
                        for node in root
                    )
        if not valid_main_content_type:
            raise ValueError("DOCX 主文档内容类型无效")
        allowed = {"word/document.xml"}
        document_root = roots["word/document.xml"]
        story_rel_ids = {
            node.get(f"{{{R}}}id") for node in document_root.iter()
            if _lname(node.tag) in {"headerReference", "footerReference"}
            and _visible_reference(node)
        }
        footnote_ids = {node.get(f"{{{W}}}id", "") for node in document_root.iter(f"{{{W}}}footnoteReference") if _visible_reference(node)}
        endnote_ids = {node.get(f"{{{W}}}id", "") for node in document_root.iter(f"{{{W}}}endnoteReference") if _visible_reference(node)}
        document_rels = relationship_roots.get("word/_rels/document.xml.rels")
        if document_rels is not None:
            for rel in document_rels:
                if rel.get("TargetMode", "").casefold() == "external": continue
                kind = rel.get("Type", "").rstrip("/").rsplit("/", 1)[-1]
                referenced = (
                    kind in {"header", "footer"} and rel.get("Id") in story_rel_ids
                    or kind == "footnotes" and bool(footnote_ids)
                    or kind == "endnotes" and bool(endnote_ids)
                )
                if referenced:
                    target = normalise_relationship_target("word/document.xml", rel.get("Target", ""))
                    if target in roots: allowed.add(target)
        roots = {name: root for name, root in roots.items() if name in allowed}
        reasons: dict[str, int] = {}
        skipped_keys: set[tuple[str, int]] = set()
        total_visible = 0
        for name, root in roots.items():
            note_ids = footnote_ids if name.endswith("footnotes.xml") else endnote_ids if name.endswith("endnotes.xml") else None
            items.extend(_story_items(name, root, note_ids))
            item_paragraph_keys = {(item.part, item.paragraph_index) for item in items}
            for paragraph_index, paragraph in enumerate(root.iter(f"{{{W}}}p")):
                _cancelled(cancelled)
                if not _paragraph_allowed(paragraph, note_ids): continue
                visible = [node for node in paragraph.iter(f"{{{W}}}t") if _nearest_paragraph(node) is paragraph and not _is_hidden_or_deleted(node, paragraph)]
                if not visible: continue
                total_visible += 1
                if any(_is_bound_sdt(node, paragraph) for node in visible):
                    skipped_keys.add((name, paragraph_index)); reasons["data_binding"] = reasons.get("data_binding", 0) + 1
                elif (name, paragraph_index) not in item_paragraph_keys:
                    skipped_keys.add((name, paragraph_index)); reasons["non_translatable_or_field"] = reasons.get("non_translatable_or_field", 0) + 1
        skipped_visible = len(skipped_keys)
        return DocxScan(tuple(items), _snapshot(tuple(info.filename for info in infos), digests, roots, relationship_roots), skipped_visible, total_visible, tuple(sorted(reasons.items())), tuple(sorted(skipped_keys)))
    finally:
        archive.close()


def docx_snapshot(path: str | os.PathLike[str]) -> DocxSnapshot:
    return scan_docx(path).snapshot


def _serialize(root: ET._Element) -> bytes:
    info = root.getroottree().docinfo
    return ET.tostring(root, encoding=info.encoding or "UTF-8", xml_declaration=True, standalone=info.standalone if info.standalone in (True, False) else None)


def _sync_alternate_equivalent(node: ET._Element, source: str, value: str) -> None:
    branch = next((parent for parent in node.iterancestors() if _lname(parent.tag) in {"Choice", "Fallback"}), None)
    if branch is None or branch.getparent() is None or _lname(branch.getparent().tag) != "AlternateContent": return
    active_paragraph = _nearest_paragraph(node)
    if active_paragraph is None: return
    branch_paragraphs = list(branch.iter(f"{{{W}}}p"))
    try:
        paragraph_ordinal = branch_paragraphs.index(active_paragraph)
        segment_ordinal = next(
            index for index, group in enumerate(_paragraph_segments(active_paragraph, ignore_alternate=True))
            if node in group
        )
    except (ValueError, StopIteration):
        return
    for sibling in branch.getparent():
        if sibling is branch: continue
        paragraphs = list(sibling.iter(f"{{{W}}}p"))
        if paragraph_ordinal >= len(paragraphs): continue
        segments = _paragraph_segments(paragraphs[paragraph_ordinal], ignore_alternate=True)
        if segment_ordinal >= len(segments): continue
        nodes = segments[segment_ordinal]
        if "".join(item.text or "" for item in nodes) != source: continue
        nodes[0].text = value
        if value[:1].isspace() or value[-1:].isspace(): nodes[0].set(XML_SPACE, "preserve")
        else: nodes[0].attrib.pop(XML_SPACE, None)
        for extra in nodes[1:]: extra.text = None; extra.attrib.pop(XML_SPACE, None)


def patch_docx(source: str | os.PathLike[str], output: str | os.PathLike[str], translations: Mapping[str, str], *, scan: DocxScan | None = None, cancelled: CancelledCb | None = None) -> DocxSnapshot:
    source_path, output_path = Path(source), Path(output)
    if source_path.resolve() == output_path.resolve():
        raise ValueError("DOCX 输出不能覆盖源文件")
    if not isinstance(translations, Mapping) or any(not isinstance(k, str) or not isinstance(v, str) for k, v in translations.items()):
        raise ValueError("DOCX 翻译必须是 ID 到字符串的映射")
    scan = scan or scan_docx(source_path, cancelled=cancelled)
    expected = {item.id for item in scan.items}
    if set(translations) != expected or len(translations) != len(expected):
        raise ValueError("DOCX 翻译 ID 集与扫描结果不一致")
    output_path.parent.mkdir(parents=True, exist_ok=True)
    temp: Path | None = None
    archive, infos = _open_checked(source_path)
    xml_total = 0
    for info in infos:
        if info.filename.endswith((".xml", ".rels")):
            if info.file_size > _MAX_XML: archive.close(); raise ValueError("DOCX XML 部件超过安全上限")
            xml_total += info.file_size
            if xml_total > _MAX_XML_TOTAL: archive.close(); raise ValueError("DOCX XML 总大小超过安全上限")
    by_part: dict[str, list[DocxTextItem]] = {}
    for item in scan.items: by_part.setdefault(item.part, []).append(item)
    try:
        with tempfile.NamedTemporaryFile(prefix=f".{output_path.name}.", suffix=".docx", dir=output_path.parent, delete=False) as handle:
            temp = Path(handle.name)
        with zipfile.ZipFile(temp, "w") as target:
            target.comment = archive.comment
            for info in infos:
                _cancelled(cancelled)
                if info.filename in by_part:
                    data, _ = _read_member(archive, info, limit=_MAX_XML, cancelled=cancelled)
                    root = _parse(data, info.filename)
                    paragraphs = list(root.iter(f"{{{W}}}p"))
                    for item in by_part[info.filename]:
                        _cancelled(cancelled)
                        if item.paragraph_index >= len(paragraphs): raise ValueError("DOCX 源文结构已变化")
                        paragraph = paragraphs[item.paragraph_index]
                        segments = _paragraph_segments(paragraph)
                        if item.segment_index >= len(segments): raise ValueError("DOCX 源文结构已变化")
                        nodes = segments[item.segment_index]
                        current = "".join(node.text or "" for node in nodes)
                        if _source_id(item.part, item.paragraph_index, item.segment_index, item.in_textbox, current) != item.id:
                            raise ValueError("DOCX 源文已变化，拒绝回填")
                        if not nodes: raise ValueError("DOCX 源文结构已变化")
                        value = translations[item.id]
                        _sync_alternate_equivalent(nodes[0], current, value)
                        nodes[0].text = value
                        if value[:1].isspace() or value[-1:].isspace(): nodes[0].set(XML_SPACE, "preserve")
                        else: nodes[0].attrib.pop(XML_SPACE, None)
                        for node in nodes[1:]:
                            node.text = None; node.attrib.pop(XML_SPACE, None)
                    data = _serialize(root)
                    target.writestr(copy.copy(info), data)
                else:
                    _copy_member(archive, target, info, cancelled)
        after = scan_docx(temp, cancelled=cancelled).snapshot
        if scan.snapshot != after:
            changed = [field for field in scan.snapshot.__dataclass_fields__ if getattr(scan.snapshot, field) != getattr(after, field)]
            raise ValueError("DOCX 结构校验失败：" + ", ".join(changed))
        _cancelled(cancelled)
        os.replace(temp, output_path); temp = None
        return after
    except _READ_ERRORS as exc:
        raise ValueError("DOCX 文件损坏或已加密") from exc
    finally:
        archive.close()
        if temp is not None: temp.unlink(missing_ok=True)


__all__ = ["DocxScan", "DocxSnapshot", "DocxTextItem", "docx_snapshot", "normalise_relationship_target", "patch_docx", "scan_docx"]
