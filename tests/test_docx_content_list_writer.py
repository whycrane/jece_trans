from __future__ import annotations

import copy
import base64
import json
import stat
import zipfile
from pathlib import Path

import pytest
from docx import Document
from lxml import etree as ET

from core.docx_content_list import build_docx_content_list
from core.docx_content_list_writer import write_translated_docx
from core.ooxml_docx import patch_docx, scan_docx


W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
M = "http://schemas.openxmlformats.org/officeDocument/2006/math"


def _source_docx(path: Path) -> Path:
    document = Document()
    document.add_paragraph("First English")
    document.add_paragraph("Second English")
    document.add_table(rows=1, cols=1).cell(0, 0).text = "Cell English"
    document.sections[0].header.paragraphs[0].text = "Header English"
    document.sections[0].footer.paragraphs[0].text = "Footer English"
    image = path.with_suffix(".png")
    image.write_bytes(base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
    ))
    document.add_picture(str(image))
    document.save(path)
    with zipfile.ZipFile(path) as source:
        members = [(info, source.read(info)) for info in source.infolist()]
    with zipfile.ZipFile(path, "w") as target:
        for info, data in members:
            if info.filename == "word/document.xml":
                root = ET.fromstring(data)
                body = root.find(f"{{{W}}}body")
                paragraph = ET.Element(f"{{{W}}}p")
                math = ET.SubElement(paragraph, f"{{{M}}}oMath")
                run = ET.SubElement(math, f"{{{M}}}r")
                ET.SubElement(run, f"{{{M}}}t").text = "x + 1"
                body.insert(len(body) - 1, paragraph)
                data = ET.tostring(root, xml_declaration=True, encoding="UTF-8")
            target.writestr(info, data)
    return path


def _mixed_table_docx(path: Path) -> Path:
    document = Document()
    table = document.add_table(rows=1, cols=2)
    table.cell(0, 0).text = "English description"
    table.cell(0, 0).add_paragraph("FC-101")
    table.cell(0, 1).text = "Service English"
    document.save(path)
    return path


def _translated_items(source: Path, work_dir: Path) -> tuple[list[dict], Path]:
    built = build_docx_content_list(source, work_dir)
    items = copy.deepcopy(list(built.items))
    first = next(item for item in items if item.get("text") == "First English")
    second = next(item for item in items if item.get("text") == "Second English")
    first.update(translation_status="success", translated_text="第一中文")
    second.update(translation_status="failed", translated_text=None)
    table = next(item for item in items if item.get("type") == "table")
    table.update(
        translation_status="success",
        translated_table_body=table["table_body"].replace("Cell English", "单元格中文"),
    )
    for item in items:
        item.setdefault("translation_status", "skipped")
    return items, built.snapshot_path


def _member_bytes(path: Path) -> dict[str, bytes]:
    with zipfile.ZipFile(path) as archive:
        return {info.filename: archive.read(info) for info in archive.infolist()}


def test_writes_successes_keeps_failures_and_preserves_docx_snapshot(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    source = _source_docx(tmp_path / "source.docx")
    items, snapshot = _translated_items(source, tmp_path / "work")
    destination = Path("translated.docx")
    before = _member_bytes(source)

    assert write_translated_docx(source, items, snapshot, destination) == destination.absolute()

    with zipfile.ZipFile(destination) as archive:
        document_xml = archive.read("word/document.xml")
    assert "第一中文" in "".join(ET.fromstring(document_xml).itertext())
    assert "Second English" in "".join(ET.fromstring(document_xml).itertext())
    assert "单元格中文" in "".join(ET.fromstring(document_xml).itertext())
    assert scan_docx(destination).snapshot == scan_docx(source).snapshot
    after = _member_bytes(destination)
    for name in ("word/styles.xml", "word/_rels/document.xml.rels", "word/media/image1.png", "docProps/core.xml"):
        assert after[name] == before[name]


@pytest.mark.parametrize("mutation, message", [
    (lambda items: items.pop(), "缺少"),
    (lambda items: items.append(copy.deepcopy(items[0])), "重复"),
    (lambda items: items.__setitem__(0, {**items[0], "translation_status": "nonsense"}), "状态"),
])
def test_writer_rejects_bad_result_items_without_replacing_destination(tmp_path: Path, monkeypatch, mutation, message: str):
    monkeypatch.chdir(tmp_path)
    source = _source_docx(tmp_path / "source.docx")
    items, snapshot = _translated_items(source, tmp_path / "work")
    mutation(items)
    destination = Path("existing.docx")
    destination.write_bytes(b"old destination")

    with pytest.raises(ValueError, match=message):
        write_translated_docx(source, items, snapshot, destination)
    assert destination.read_bytes() == b"old destination"


def test_writer_fails_closed_for_mismatch_unsafe_destination_cancellation_and_rollback(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    source = _source_docx(tmp_path / "source.docx")
    items, snapshot = _translated_items(source, tmp_path / "work")
    destination = Path("existing.docx")
    destination.write_bytes(b"old destination")
    changed = tmp_path / "changed.docx"
    changed.write_bytes(source.read_bytes() + b"changed")
    with pytest.raises(ValueError, match="哈希"):
        write_translated_docx(changed, items, snapshot, destination)
    assert destination.read_bytes() == b"old destination"

    link = Path("link.docx")
    link.symlink_to(destination)
    with pytest.raises(ValueError, match="符号链接"):
        write_translated_docx(source, items, snapshot, link)
    assert destination.read_bytes() == b"old destination"

    with pytest.raises(ValueError, match="不安全"):
        write_translated_docx(source, items, snapshot, Path("safe") / ".." / "escape.docx")
    assert destination.read_bytes() == b"old destination"

    with pytest.raises(ValueError, match="不安全"):
        write_translated_docx(source, items, snapshot, tmp_path / "absolute.docx")
    assert destination.read_bytes() == b"old destination"

    corrupted = snapshot.parent / "corrupted_snapshot.json"
    saved = json.loads(snapshot.read_text(encoding="utf-8"))
    saved["structural_hash"] = "0" * 64
    corrupted.write_text(json.dumps(saved), encoding="utf-8")
    with pytest.raises(ValueError, match="结构快照"):
        write_translated_docx(source, items, corrupted, destination)
    assert destination.read_bytes() == b"old destination"

    with pytest.raises(InterruptedError):
        write_translated_docx(source, items, snapshot, destination, cancelled=lambda: True)
    assert destination.read_bytes() == b"old destination"

    import core.docx_content_list_writer as writer

    def broken_patch(*_args, **_kwargs):
        raise RuntimeError("injected publication failure")

    monkeypatch.setattr(writer, "patch_docx", broken_patch)
    with pytest.raises(ValueError, match="回写"):
        write_translated_docx(source, items, snapshot, destination)
    assert destination.read_bytes() == b"old destination"


def test_writer_accepts_only_a_relative_filename_below_explicit_trusted_root(tmp_path: Path):
    source = _source_docx(tmp_path / "source.docx")
    items, snapshot = _translated_items(source, tmp_path / "work")
    trusted = tmp_path / "private-version"
    trusted.mkdir()

    result = write_translated_docx(
        source, items, snapshot, Path("translated.docx"), destination_root=trusted,
    )

    assert result == trusted / "translated.docx"
    assert result.is_file()
    with pytest.raises(ValueError, match="不安全"):
        write_translated_docx(
            source, items, snapshot, tmp_path / "absolute.docx",
            destination_root=trusted,
        )
    with pytest.raises(ValueError, match="不安全"):
        write_translated_docx(
            source, items, snapshot, Path("nested/translated.docx"),
            destination_root=trusted,
        )

def test_writer_retains_path_free_cleanup_marker(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    source = _source_docx(tmp_path / "source.docx")
    items, snapshot = _translated_items(source, tmp_path / "work")
    import core.docx_content_list_writer as writer
    monkeypatch.setattr(writer.shutil, "rmtree", lambda _path: (_ for _ in ()).throw(OSError("injected")))
    assert write_translated_docx(source, items, snapshot, Path("result.docx")).is_file()
    stages = list(tmp_path.glob(".result.docx.write-*"))
    assert len(stages) == 1
    assert (stages[0] / "retained_cleanup_pending").read_text() == "cleanup_pending\n"


@pytest.mark.parametrize("kind", ["equation", "image"])
def test_writer_rejects_non_skipped_equation_and_image(tmp_path: Path, monkeypatch, kind: str):
    monkeypatch.chdir(tmp_path)
    source = _source_docx(tmp_path / "source.docx")
    items, snapshot = _translated_items(source, tmp_path / "work")
    item = next(value for value in items if value["type"] == kind)
    item["translation_status"] = "success"

    with pytest.raises(ValueError, match="跳过"):
        write_translated_docx(source, items, snapshot, Path("translated.docx"))
    assert not (tmp_path / "translated.docx").exists()


def test_writer_rejects_multi_paragraph_table_cell_and_change_after_anchor_read(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    source = _source_docx(tmp_path / "source.docx")
    document = Document(source)
    cell = document.tables[0].cell(0, 0)
    cell.add_paragraph("FC-101")
    cell.add_paragraph("Other prose")
    document.save(source)
    items, snapshot = _translated_items(source, tmp_path / "work")
    table = next(item for item in items if item.get("type") == "table")
    table["translated_table_body"] = table["table_body"].replace("Cell English FC-101 Other prose", "全部中文")
    destination = Path("existing.docx"); destination.write_bytes(b"old")
    with pytest.raises(ValueError, match="表格单元格"):
        write_translated_docx(source, items, snapshot, destination)
    assert destination.read_bytes() == b"old"


def test_writer_falls_back_only_ambiguous_cell_and_never_duplicates_marker(
    tmp_path: Path, monkeypatch,
):
    monkeypatch.chdir(tmp_path)
    source = _mixed_table_docx(tmp_path / "source.docx")
    built = build_docx_content_list(source, tmp_path / "work")
    items = copy.deepcopy(list(built.items))
    table = next(item for item in items if item["type"] == "table")
    first, second = table["rows"][0]["cells"]
    assert first["writeback_safe"] is False
    assert second["writeback_safe"] is True
    table.update(
        translation_status="success",
        translated_table_body=table["table_body"].replace(
            "Service English", "介质说明"
        ),
        table_translation_partial=True,
        table_translation_success_cell_count=1,
        table_translation_fallback_cell_count=1,
        table_translation_fallbacks=[{
            "cell_id": "cell-0001",
            "error": "单元格无法安全回写，已保留原文",
        }],
    )
    for item in items:
        item.setdefault("translation_status", "skipped")

    output = write_translated_docx(
        source, items, built.snapshot_path, Path("translated.docx")
    )
    rendered = Document(output)
    values = [
        paragraph.text
        for cell in rendered.tables[0].rows[0].cells
        for paragraph in cell.paragraphs
    ]
    assert values.count("FC-101") == 1
    assert "English description" in values
    assert "介质说明" in values


def test_writer_rejects_changed_unsafe_cell_even_with_one_translatable_scan_item(
    tmp_path: Path, monkeypatch,
):
    monkeypatch.chdir(tmp_path)
    source = _mixed_table_docx(tmp_path / "source.docx")
    built = build_docx_content_list(source, tmp_path / "work")
    items = copy.deepcopy(list(built.items))
    table = next(item for item in items if item["type"] == "table")
    table.update(
        translation_status="success",
        translated_table_body=table["table_body"].replace(
            "English description FC-101", "中文说明 FC-101"
        ),
    )
    for item in items:
        item.setdefault("translation_status", "skipped")
    destination = Path("existing.docx")
    destination.write_bytes(b"old")

    with pytest.raises(ValueError, match="表格单元格"):
        write_translated_docx(source, items, built.snapshot_path, destination)

    assert destination.read_bytes() == b"old"

    table["rows"][0]["cells"][0]["writeback_safe"] = True
    with pytest.raises(ValueError, match="快照源内容"):
        write_translated_docx(source, items, built.snapshot_path, destination)
    assert destination.read_bytes() == b"old"


def test_ooxml_rejects_unix_symlink_member_before_scan_or_patch(tmp_path: Path, monkeypatch):
    source = _source_docx(tmp_path / "source.docx")
    malicious = tmp_path / "special.docx"
    with zipfile.ZipFile(source) as archive, zipfile.ZipFile(malicious, "w") as target:
        for info in archive.infolist():
            copied = zipfile.ZipInfo(info.filename)
            copied.compress_type = info.compress_type
            copied.external_attr = (stat.S_IFLNK | 0o777) << 16 if info.filename == "word/document.xml" else info.external_attr
            target.writestr(copied, archive.read(info))
    existing = tmp_path / "existing.docx"; existing.write_bytes(b"old")
    with pytest.raises(ValueError, match="特殊成员"):
        scan_docx(malicious)
    with pytest.raises(ValueError, match="特殊成员"):
        patch_docx(malicious, existing, {})
    assert existing.read_bytes() == b"old"
