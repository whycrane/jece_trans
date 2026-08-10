from __future__ import annotations

import base64
import hashlib
import json
import multiprocessing
import os
import stat
import zipfile
from pathlib import Path

import pytest
from docx import Document
from lxml import etree as ET

import core.docx_content_list as content_list_module
from core.docx_content_list import _omml_display_text, build_docx_content_list
from core.ooxml_docx import scan_docx


W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
R = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
REL = "http://schemas.openxmlformats.org/package/2006/relationships"
M = "http://schemas.openxmlformats.org/officeDocument/2006/math"


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("<m:f><m:num><m:r><m:t>1</m:t></m:r></m:num><m:den><m:r><m:t>2</m:t></m:r></m:den></m:f>", "(1)/(2)"),
        ("<m:sSup><m:e><m:r><m:t>x</m:t></m:r></m:e><m:sup><m:r><m:t>2</m:t></m:r></m:sup></m:sSup>", "x^(2)"),
        ("<m:sSub><m:e><m:r><m:t>x</m:t></m:r></m:e><m:sub><m:r><m:t>i</m:t></m:r></m:sub></m:sSub>", "x_(i)"),
        ("<m:m><m:mr><m:e><m:r><m:t>a</m:t></m:r></m:e><m:e><m:r><m:t>b</m:t></m:r></m:e></m:mr><m:mr><m:e><m:r><m:t>c</m:t></m:r></m:e><m:e><m:r><m:t>d</m:t></m:r></m:e></m:mr></m:m>", "[a, b; c, d]"),
    ],
)
def test_omml_display_preserves_formula_structure(body: str, expected: str):
    equation = ET.fromstring(f'<m:oMath xmlns:m="{M}">{body}</m:oMath>')
    assert _omml_display_text(equation) == expected
V = "urn:schemas-microsoft-com:vml"
A = "http://schemas.openxmlformats.org/drawingml/2006/main"
PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)


def _hold_content_work_lock(work_dir: str, ready, release) -> None:
    lock = content_list_module._acquire_work_lock(Path(work_dir))
    try:
        ready.set()
        release.wait(10)
    finally:
        lock.release()


def _content_types() -> str:
    return """<?xml version="1.0" encoding="UTF-8"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
 <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
 <Default Extension="xml" ContentType="application/xml"/>
 <Default Extension="png" ContentType="image/png"/>
 <Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>
 <Override PartName="/word/header1.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.header+xml"/>
 <Override PartName="/word/footer1.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.footer+xml"/>
 <Override PartName="/word/footnotes.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.footnotes+xml"/>
 <Override PartName="/word/endnotes.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.endnotes+xml"/>
 <Override PartName="/word/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.styles+xml"/>
</Types>"""


def _fixture_members() -> dict[str, bytes | str]:
    document = f"""<?xml version="1.0" encoding="UTF-8"?>
<w:document xmlns:w="{W}" xmlns:r="{R}" xmlns:m="{M}" xmlns:v="{V}" xmlns:a="{A}"><w:body>
 <w:p><w:pPr><w:pStyle w:val="Heading2"/></w:pPr><w:r><w:t>System </w:t></w:r><w:r><w:t>Overview</w:t></w:r></w:p>
 <w:p><w:r><w:t>Repeated Text</w:t></w:r></w:p>
 <w:p><w:r><w:t>Repeated Text</w:t></w:r></w:p>
 <w:p><w:r><w:t>See </w:t></w:r><w:hyperlink r:id="rLink"><w:r><w:t>Project Link</w:t></w:r></w:hyperlink></w:p>
 <w:tbl><w:tr><w:tc><w:p><w:r><w:t>Flow &lt;Rate&gt;</w:t></w:r></w:p></w:tc><w:tc><w:p><w:r><w:t>Design Pressure</w:t></w:r></w:p></w:tc></w:tr></w:tbl>
 <w:p><w:r><w:pict><v:shape><v:textbox><w:txbxContent><w:p><w:r><w:t>Textbox Notes</w:t></w:r></w:p></w:txbxContent></v:textbox></v:shape></w:pict></w:r></w:p>
 <w:p><w:r><w:footnoteReference w:id="1"/><w:endnoteReference w:id="2"/></w:r></w:p>
 <w:p><w:r><w:t>Before image</w:t></w:r><w:r><w:drawing><a:blip r:embed="rImage"/></w:drawing></w:r><w:r><w:t>After image</w:t></w:r></w:p>
 <w:p><w:pPr><w:pStyle w:val="Caption"/></w:pPr><w:r><w:t>Figure Caption</w:t></w:r></w:p>
 <w:p><w:r><w:t>Before formula </w:t></w:r><m:oMath><m:r><m:t>x + 1</m:t></m:r></m:oMath><w:r><w:t> after formula</w:t></w:r></w:p>
 <w:p><w:r><w:drawing><a:blip r:embed="rImage"/></w:drawing></w:r></w:p>
 <w:p><w:bookmarkStart w:id="44" r:id="rOrphan"/></w:p>
 <w:p><w:r><w:t>FC-101</w:t></w:r></w:p>
 <w:p><w:r><w:t>中文说明 123</w:t></w:r></w:p>
 <w:p><w:r><w:rPr><w:vanish/></w:rPr><w:t>Secret Hidden</w:t><w:drawing><a:blip r:embed="rHidden"/></w:drawing></w:r></w:p>
 <w:p><w:del><w:r><w:t>Deleted Result</w:t></w:r></w:del></w:p>
 <w:p><w:del><w:r><w:drawing><a:blip r:embed="rDeleted"/></w:drawing></w:r></w:del></w:p>
 <w:p><w:r><w:fldChar w:fldCharType="begin"/></w:r><w:r><w:instrText>DOCPROPERTY X</w:instrText></w:r><w:r><w:fldChar w:fldCharType="separate"/></w:r><w:r><w:t>Field Result</w:t></w:r><w:r><w:fldChar w:fldCharType="end"/></w:r></w:p>
 <w:p><w:r><w:fldChar w:fldCharType="begin"/></w:r><w:r><w:fldChar w:fldCharType="separate"/></w:r><w:r><w:drawing><a:blip r:embed="rField"/></w:drawing></w:r><w:r><w:fldChar w:fldCharType="end"/></w:r></w:p>
 <w:sectPr><w:headerReference r:id="rHeader"/><w:footerReference r:id="rFooter"/></w:sectPr>
</w:body></w:document>"""
    rels = f"""<Relationships xmlns="{REL}">
 <Relationship Id="rHeader" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/header" Target="header1.xml"/>
 <Relationship Id="rFooter" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/footer" Target="footer1.xml"/>
 <Relationship Id="rFoot" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/footnotes" Target="footnotes.xml"/>
 <Relationship Id="rEnd" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/endnotes" Target="endnotes.xml"/>
 <Relationship Id="rImage" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image" Target="media/image1.png"/>
 <Relationship Id="rHidden" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image" Target="media/hidden.png"/>
 <Relationship Id="rOrphan" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image" Target="media/orphan.png"/>
 <Relationship Id="rDeleted" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image" Target="media/deleted.png"/>
 <Relationship Id="rField" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image" Target="media/field.png"/>
 <Relationship Id="rLink" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/hyperlink" Target="https://example.invalid" TargetMode="External"/>
</Relationships>"""
    return {
        "[Content_Types].xml": _content_types(),
        "word/document.xml": document,
        "word/_rels/document.xml.rels": rels,
        "word/header1.xml": f'<w:hdr xmlns:w="{W}"><w:p><w:r><w:t>Project Header</w:t></w:r></w:p></w:hdr>',
        "word/footer1.xml": f'<w:ftr xmlns:w="{W}"><w:p><w:r><w:t>Project Footer</w:t></w:r></w:p></w:ftr>',
        "word/footnotes.xml": f'<w:footnotes xmlns:w="{W}"><w:footnote w:id="1"><w:p><w:r><w:t>Footnote Detail</w:t></w:r></w:p></w:footnote><w:footnote w:id="9"><w:p><w:r><w:t>Orphan Footnote</w:t></w:r></w:p></w:footnote></w:footnotes>',
        "word/endnotes.xml": f'<w:endnotes xmlns:w="{W}"><w:endnote w:id="2"><w:p><w:r><w:t>Endnote Detail</w:t></w:r></w:p></w:endnote></w:endnotes>',
        "word/styles.xml": f'''<w:styles xmlns:w="{W}">
          <w:style w:type="paragraph" w:styleId="Heading2"><w:name w:val="heading 2"/></w:style>
          <w:style w:type="paragraph" w:styleId="Caption"><w:name w:val="caption"/></w:style>
        </w:styles>''',
        "word/media/image1.png": PNG,
        "word/media/hidden.png": PNG,
        "word/media/orphan.png": PNG,
        "word/media/deleted.png": PNG,
        "word/media/field.png": PNG,
    }


def _write_docx(path: Path, members: dict[str, bytes | str] | None = None) -> Path:
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, data in (members or _fixture_members()).items():
            archive.writestr(name, data)
    return path


@pytest.fixture
def rich_docx(tmp_path: Path) -> Path:
    return _write_docx(tmp_path / "rich.docx")


def test_build_maps_supported_content_without_leaking_skipped_text(rich_docx: Path, tmp_path: Path):
    result = build_docx_content_list(rich_docx, tmp_path / "work")
    items = list(result.items)
    texts = [item for item in items if item["type"] == "text"]

    heading = next(item for item in texts if item["text"] == "System Overview")
    assert heading["text_level"] == 2
    assert heading["source_anchor"] == {
        "story_part": "word/document.xml", "paragraph_index": 0,
        "segment_index": 0, "in_textbox": False,
    }
    assert {item["text"] for item in texts} >= {
        "Project Link", "Textbox Notes", "Project Header", "Project Footer",
        "Footnote Detail", "Figure Caption",
        "Endnote Detail", "Before formula ", " after formula", "FC-101", "中文说明 123",
    }
    rendered = json.dumps(items, ensure_ascii=False)
    assert "Secret Hidden" not in rendered
    assert "Deleted Result" not in rendered
    assert "Field Result" not in rendered
    assert "Orphan Footnote" not in rendered
    assert all(item.get("text") != "x + 1" for item in items)
    assert next(item for item in texts if item["text"] == "FC-101")["translatable"] is False
    assert next(item for item in texts if item["text"] == "中文说明 123")["translatable"] is False

    table = next(item for item in items if item["type"] == "table")
    assert table["table_body"] == "<table><tbody><tr><td>Flow &lt;Rate&gt;</td><td>Design Pressure</td></tr></tbody></table>"
    assert len(table["rows"]) == 1 and len(table["rows"][0]["cells"]) == 2
    assert not ({"Flow <Rate>", "Design Pressure"} & {item["text"] for item in texts})
    equation = next(item for item in items if item["type"] == "equation")
    assert equation["translatable"] is False and "text" not in equation
    assert equation["formula_text"] == "x + 1"

    caption = next(item for item in texts if item["text"] == "Figure Caption")
    image = next(item for item in items if item["type"] == "image")
    assert caption["role"] == "caption"
    assert caption["associated_source_id"] == image["source_id"]
    footnote = next(item for item in texts if item["text"] == "Footnote Detail")
    endnote = next(item for item in texts if item["text"] == "Endnote Detail")
    assert (footnote["role"], footnote["story_kind"]) == ("footnote", "footnote")
    assert (endnote["role"], endnote["story_kind"]) == ("endnote", "endnote")
    assert footnote["associated_source_id"] != endnote["associated_source_id"]


def test_ids_are_deterministic_and_unique_for_repeated_text(rich_docx: Path, tmp_path: Path):
    first = build_docx_content_list(rich_docx, tmp_path / "one")
    second = build_docx_content_list(rich_docx, tmp_path / "two")
    first_ids = [item["source_id"] for item in first.items]
    assert first_ids == [item["source_id"] for item in second.items]
    assert len(first_ids) == len(set(first_ids))
    repeated = [item["source_id"] for item in first.items if item.get("text") == "Repeated Text"]
    assert len(repeated) == 2 and repeated[0] != repeated[1]


def test_snapshot_hashes_anchors_and_private_image_asset(rich_docx: Path, tmp_path: Path):
    result = build_docx_content_list(rich_docx, tmp_path / "work")
    assert result.source_hash == hashlib.sha256(rich_docx.read_bytes()).hexdigest()
    assert result.content_list_path == tmp_path / "work" / "content_list.json"
    assert result.snapshot_path == tmp_path / "work" / "docx_snapshot.json"
    assert result.asset_root == tmp_path / "work" / "assets"
    assert json.loads(result.content_list_path.read_text("utf-8")) == list(result.items)

    snapshot = json.loads(result.snapshot_path.read_text("utf-8"))
    assert set(snapshot) == {
        "schema_version", "source_hash", "scan_snapshot", "structural_hash",
        "source_text_hash", "content_list_hash", "anchors", "assets",
    }
    assert snapshot["source_hash"] == result.source_hash
    assert snapshot["content_list_hash"] == hashlib.sha256(result.content_list_path.read_bytes()).hexdigest()
    assert "word/document.xml" in snapshot["scan_snapshot"]["parts"]
    assert snapshot["scan_snapshot"]["non_text_member_hashes"]
    assert len(snapshot["source_text_hash"]) == 64
    assert set(snapshot["anchors"]) >= {item["source_id"] for item in result.items}
    image = next(item for item in result.items if item["type"] == "image")
    images = [item for item in result.items if item["type"] == "image"]
    assert len(images) == 2
    assert len({item["source_id"] for item in images}) == 2
    assert all(item["source_anchor"]["relationship_id"] == "rImage" for item in images)
    inline_paragraph = next(
        item["source_anchor"]["paragraph_index"]
        for item in result.items if item.get("text") == "Before image"
    )
    inline = [
        item["text"] if item["type"] == "text" else item["type"]
        for item in result.items
        if item["source_anchor"].get("story_part") == "word/document.xml"
        and item["source_anchor"].get("paragraph_index") == inline_paragraph
    ]
    assert inline == ["Before image", "image", "After image"]
    assert image["image_ref"].startswith("assets/")
    assert image["image_ref"] == f"assets/{hashlib.sha256(PNG).hexdigest()}.png"
    assert ".." not in Path(image["image_ref"]).parts
    assert not Path(image["image_ref"]).is_absolute()
    copied = tmp_path / "work" / image["image_ref"]
    assert copied.read_bytes() == PNG
    assert len(list(result.asset_root.iterdir())) == 1
    assert snapshot["assets"] == [{
        "image_ref": image["image_ref"],
        "sha256": hashlib.sha256(PNG).hexdigest(),
    }]
    serialized = result.content_list_path.read_bytes() + result.snapshot_path.read_bytes()
    assert PNG not in serialized
    assert str(rich_docx.resolve()).encode() not in serialized


def test_json_items_use_strict_type_specific_fields(rich_docx: Path, tmp_path: Path):
    result = build_docx_content_list(rich_docx, tmp_path / "work")
    allowed = {
        "text": {"source_id", "type", "text", "text_level", "page_idx", "story_index", "source_anchor", "translatable", "role", "story_kind", "associated_source_id"},
        "table": {"source_id", "type", "table_body", "rows", "page_idx", "story_index", "source_anchor", "translatable"},
        "equation": {"source_id", "type", "formula_text", "page_idx", "story_index", "source_anchor", "translatable"},
        "image": {"source_id", "type", "image_ref", "page_idx", "story_index", "source_anchor", "translatable"},
    }
    for item in result.items:
        assert set(item) <= allowed[item["type"]]
        if item["type"] == "table":
            for row in item["rows"]:
                assert set(row) == {"source_id", "cells"}
                for cell in row["cells"]:
                    assert set(cell) == {
                        "source_id", "text", "source_anchor", "translatable",
                        "writeback_safe",
                    }
        json.dumps(item, ensure_ascii=False, allow_nan=False)


def test_table_cells_publish_static_writeback_capability(tmp_path: Path):
    source = tmp_path / "mixed-table.docx"
    document = Document()
    table = document.add_table(rows=1, cols=2)
    table.cell(0, 0).text = "English description"
    table.cell(0, 0).add_paragraph("FC-101")
    table.cell(0, 1).text = "Service description FC-102"
    document.save(source)

    built = build_docx_content_list(source, tmp_path / "work")
    table_item = next(item for item in built.items if item["type"] == "table")
    first, second = table_item["rows"][0]["cells"]

    assert first["translatable"] is True
    assert first["writeback_safe"] is False
    assert second["translatable"] is True
    assert second["writeback_safe"] is True
    persisted = json.loads(built.content_list_path.read_text(encoding="utf-8"))
    assert persisted == list(built.items)


def test_heading_level_requires_verified_styles_definition(rich_docx: Path, tmp_path: Path):
    members = _fixture_members()
    members["word/styles.xml"] = f'''<w:styles xmlns:w="{W}">
      <w:style w:type="paragraph" w:styleId="Heading2"><w:name w:val="ordinary body"/></w:style>
      <w:style w:type="paragraph" w:styleId="Caption"><w:name w:val="caption"/></w:style>
    </w:styles>'''
    source = _write_docx(tmp_path / "fake-heading.docx", members)
    result = build_docx_content_list(source, tmp_path / "work")
    heading = next(item for item in result.items if item.get("text") == "System Overview")
    assert "text_level" not in heading


def test_source_mutation_after_scan_cannot_change_loaded_package(rich_docx: Path, tmp_path: Path, monkeypatch):
    original_hash = hashlib.sha256(rich_docx.read_bytes()).hexdigest()
    real_scan = scan_docx

    def scan_then_mutate(path, *, cancelled=None):
        result = real_scan(path, cancelled=cancelled)
        rich_docx.write_bytes(b"mutated after scan")
        return result

    monkeypatch.setattr(content_list_module, "scan_docx", scan_then_mutate)
    result = build_docx_content_list(rich_docx, tmp_path / "work")
    assert result.source_hash == original_hash
    assert any(item.get("text") == "System Overview" for item in result.items)


def test_snapshot_uses_resolved_relationships_and_never_raw_targets(tmp_path: Path):
    members = _fixture_members()
    members["word/_rels/document.xml.rels"] = str(members["word/_rels/document.xml.rels"]).replace(
        'Target="media/image1.png"', 'Target="media/../media/image1.png"', 1,
    )
    source = _write_docx(tmp_path / "normalised.docx", members)
    result = build_docx_content_list(source, tmp_path / "work")
    snapshot_bytes = result.snapshot_path.read_bytes()
    assert b"media/../media" not in snapshot_bytes
    assert b"https://example.invalid" not in snapshot_bytes
    snapshot = json.loads(snapshot_bytes)
    image_relationships = snapshot["scan_snapshot"]["image_relationships"]
    assert image_relationships[0]["resolved_part"].startswith("word/media/")


def test_visible_image_requires_safe_allowlisted_extension_and_mime(tmp_path: Path):
    members = _fixture_members()
    members["word/_rels/document.xml.rels"] = str(members["word/_rels/document.xml.rels"]).replace(
        'Target="media/image1.png"', 'Target="media/image1.svg"', 1,
    )
    members["word/media/image1.svg"] = b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>'
    del members["word/media/image1.png"]
    members["[Content_Types].xml"] = str(members["[Content_Types].xml"]).replace(
        "</Types>", '<Default Extension="svg" ContentType="image/svg+xml"/></Types>',
    )
    source = _write_docx(tmp_path / "unsafe-image.docx", members)
    with pytest.raises(ValueError, match="图片类型"):
        build_docx_content_list(source, tmp_path / "work")


def test_duplicate_encrypted_unsafe_relationship_and_symlink_outputs_are_rejected(rich_docx: Path, tmp_path: Path):
    members = _fixture_members()
    duplicate = tmp_path / "duplicate.docx"
    with pytest.warns(UserWarning), zipfile.ZipFile(duplicate, "w") as archive:
        for name, data in members.items():
            archive.writestr(name, data)
        archive.writestr("word/document.xml", members["word/document.xml"])
    encrypted = tmp_path / "encrypted.docx"
    encrypted.write_bytes(rich_docx.read_bytes())
    payload = bytearray(encrypted.read_bytes())
    for signature, offset in ((b"PK\x03\x04", 6), (b"PK\x01\x02", 8)):
        start = 0
        while (marker := payload.find(signature, start)) >= 0:
            flags = int.from_bytes(payload[marker + offset:marker + offset + 2], "little") | 1
            payload[marker + offset:marker + offset + 2] = flags.to_bytes(2, "little")
            start = marker + 4
    encrypted.write_bytes(payload)
    unsafe_members = _fixture_members()
    unsafe_members["word/_rels/document.xml.rels"] = str(unsafe_members["word/_rels/document.xml.rels"]).replace(
        "</Relationships>", '<Relationship Id="rUnsafe" Type="urn:vendor:data" Target="../../../private.txt"/></Relationships>',
    )
    unsafe = _write_docx(tmp_path / "unsafe-rel.docx", unsafe_members)
    for source in (duplicate, encrypted, unsafe):
        with pytest.raises(ValueError):
            build_docx_content_list(source, tmp_path / f"work-{source.stem}")

    outside = tmp_path / "outside"
    outside.mkdir()
    linked_work = tmp_path / "linked-work"
    linked_work.symlink_to(outside, target_is_directory=True)
    with pytest.raises(ValueError, match="符号链接"):
        build_docx_content_list(rich_docx, linked_work)
    work = tmp_path / "output-link-work"
    work.mkdir()
    victim = tmp_path / "victim.json"
    victim.write_bytes(b"victim")
    (work / "content_list.json").symlink_to(victim)
    with pytest.raises(ValueError, match="符号链接"):
        build_docx_content_list(rich_docx, work)
    assert victim.read_bytes() == b"victim"


def test_install_failure_rolls_back_all_old_outputs_and_removes_private_staging(rich_docx: Path, tmp_path: Path, monkeypatch):
    work = tmp_path / "work"
    assets = work / "assets"
    assets.mkdir(parents=True)
    (work / "content_list.json").write_bytes(b"old-list")
    (work / "docx_snapshot.json").write_bytes(b"old-snapshot")
    (assets / "old.bin").write_bytes(b"old-asset")
    real_replace = content_list_module.os.replace

    def fail_mid_install(source, destination):
        source_path = Path(source)
        if source_path.name == "docx_snapshot.json" and ".docx-content-stage-" in source_path.parent.name:
            raise OSError("injected")
        return real_replace(source, destination)

    monkeypatch.setattr(content_list_module.os, "replace", fail_mid_install)
    with pytest.raises(ValueError, match="构建失败"):
        build_docx_content_list(rich_docx, work)
    assert (work / "content_list.json").read_bytes() == b"old-list"
    assert (work / "docx_snapshot.json").read_bytes() == b"old-snapshot"
    assert {path.name: path.read_bytes() for path in assets.iterdir()} == {"old.bin": b"old-asset"}
    assert not any(path.name.startswith(".docx-content-") for path in work.iterdir())


def test_existing_content_addressed_asset_conflict_is_rejected_without_mutation(rich_docx: Path, tmp_path: Path):
    work = tmp_path / "work"
    assets = work / "assets"
    assets.mkdir(parents=True)
    content = work / "content_list.json"
    snapshot = work / "docx_snapshot.json"
    content.write_bytes(b"old-list")
    snapshot.write_bytes(b"old-snapshot")
    asset_name = f"{hashlib.sha256(PNG).hexdigest()}.png"
    old_asset = assets / asset_name
    old_asset.write_bytes(b"old-colliding-asset")
    os.chmod(old_asset, 0o600)
    before = {
        "content": content.read_bytes(),
        "snapshot": snapshot.read_bytes(),
        "asset": old_asset.read_bytes(),
    }
    with pytest.raises(ValueError, match="哈希冲突"):
        build_docx_content_list(rich_docx, work)
    assert content.read_bytes() == before["content"]
    assert snapshot.read_bytes() == before["snapshot"]
    assert old_asset.read_bytes() == before["asset"]
    assert not any(path.name.startswith(".docx-content-") for path in work.iterdir())


def test_asset_install_failure_never_mutates_existing_assets_or_public_files(rich_docx: Path, tmp_path: Path, monkeypatch):
    work = tmp_path / "work"
    assets = work / "assets"
    assets.mkdir(parents=True)
    content = work / "content_list.json"
    snapshot = work / "docx_snapshot.json"
    content.write_bytes(b"old-list")
    snapshot.write_bytes(b"old-snapshot")
    old_asset = assets / "old.bin"
    old_asset.write_bytes(b"old-asset")
    real_link = content_list_module.os.link

    def fail_stage_asset_link(source, destination, *args, **kwargs):
        if Path(source).parent.name == "assets" and Path(source).parent.parent.name.startswith(".docx-content-stage-"):
            raise OSError("injected asset publish failure")
        return real_link(source, destination, *args, **kwargs)

    monkeypatch.setattr(content_list_module.os, "link", fail_stage_asset_link)
    with pytest.raises(ValueError, match="构建失败"):
        build_docx_content_list(rich_docx, work)
    assert content.read_bytes() == b"old-list"
    assert snapshot.read_bytes() == b"old-snapshot"
    assert old_asset.read_bytes() == b"old-asset"


def test_asset_directory_fsync_failure_rolls_back_before_public_commit(rich_docx: Path, tmp_path: Path, monkeypatch):
    work = tmp_path / "work"
    assets = work / "assets"
    assets.mkdir(parents=True)
    content = work / "content_list.json"
    snapshot = work / "docx_snapshot.json"
    content.write_bytes(b"old-list")
    snapshot.write_bytes(b"old-snapshot")
    (assets / "old.bin").write_bytes(b"old-asset")
    real_fsync_dir = content_list_module._fsync_directory

    def fail_assets_directory(path):
        if Path(path) == assets:
            raise OSError("injected fsync failure")
        return real_fsync_dir(path)

    monkeypatch.setattr(content_list_module, "_fsync_directory", fail_assets_directory)
    with pytest.raises(ValueError, match="构建失败"):
        build_docx_content_list(rich_docx, work)
    assert content.read_bytes() == b"old-list"
    assert snapshot.read_bytes() == b"old-snapshot"
    assert {path.name: path.read_bytes() for path in assets.iterdir()} == {"old.bin": b"old-asset"}


def test_work_dir_lock_excludes_concurrent_build_then_allows_retry(rich_docx: Path, tmp_path: Path):
    work = tmp_path / "work"
    work.mkdir()
    context = multiprocessing.get_context("spawn")
    ready = context.Event()
    release = context.Event()
    holder = context.Process(target=_hold_content_work_lock, args=(str(work), ready, release))
    holder.start()
    try:
        assert ready.wait(10)
        with pytest.raises(ValueError, match="正在被其他任务使用"):
            build_docx_content_list(rich_docx, work)
    finally:
        release.set()
        holder.join(10)
    assert holder.exitcode == 0
    assert build_docx_content_list(rich_docx, work).cleanup_pending is False
    lock_path = work / ".docx-content.lock"
    assert lock_path.is_file() and stat.S_IMODE(lock_path.stat().st_mode) == 0o600


def test_backup_cleanup_failure_returns_success_with_retention_marker(rich_docx: Path, tmp_path: Path, monkeypatch):
    work = tmp_path / "work"
    build_docx_content_list(rich_docx, work)
    real_rmtree = content_list_module.shutil.rmtree

    def fail_only_backup(path, *args, **kwargs):
        if Path(path).name.startswith(".docx-content-backup-"):
            raise OSError("injected backup cleanup failure")
        return real_rmtree(path, *args, **kwargs)

    monkeypatch.setattr(content_list_module.shutil, "rmtree", fail_only_backup)
    result = build_docx_content_list(rich_docx, work)
    assert result.cleanup_pending is True
    retained = [path for path in work.iterdir() if path.name.startswith(".docx-content-backup-")]
    assert len(retained) == 1
    assert json.loads((retained[0] / ".retention.json").read_text("utf-8")) == {
        "schema_version": 1, "state": "committed_backup_cleanup_pending",
    }


def test_post_commit_stage_cleanup_failure_returns_committed_result_with_marker(rich_docx: Path, tmp_path: Path, monkeypatch):
    work = tmp_path / "work"
    real_rmtree = content_list_module.shutil.rmtree

    def fail_only_stage(path, *args, **kwargs):
        if Path(path).name.startswith(".docx-content-stage-"):
            raise OSError("injected stage cleanup failure")
        return real_rmtree(path, *args, **kwargs)

    monkeypatch.setattr(content_list_module.shutil, "rmtree", fail_only_stage)
    result = build_docx_content_list(rich_docx, work)
    assert result.cleanup_pending is True
    assert (work / "content_list.json").is_file()
    assert (work / "docx_snapshot.json").is_file()
    retained = [path for path in work.iterdir() if path.name.startswith(".docx-content-stage-")]
    assert len(retained) == 1
    assert (retained[0] / "source.docx").is_file()
    assert json.loads((retained[0] / ".retention.json").read_text("utf-8")) == {
        "schema_version": 1, "state": "committed_cleanup_pending",
    }


def test_cancellation_remains_primary_when_stage_cleanup_also_fails(rich_docx: Path, tmp_path: Path, monkeypatch):
    work = tmp_path / "work"
    real_rmtree = content_list_module.shutil.rmtree

    def fail_only_stage(path, *args, **kwargs):
        if Path(path).name.startswith(".docx-content-stage-"):
            raise OSError("injected stage cleanup failure")
        return real_rmtree(path, *args, **kwargs)

    monkeypatch.setattr(content_list_module.shutil, "rmtree", fail_only_stage)
    with pytest.raises(InterruptedError):
        build_docx_content_list(rich_docx, work, cancelled=lambda: True)
    retained = [path for path in work.iterdir() if path.name.startswith(".docx-content-stage-")]
    assert len(retained) == 1
    assert json.loads((retained[0] / ".retention.json").read_text("utf-8")) == {
        "schema_version": 1, "state": "uncommitted_cleanup_pending",
    }


def test_rejects_oversized_and_non_regular_sources_before_staging(rich_docx: Path, tmp_path: Path):
    oversized = tmp_path / "oversized.docx"
    oversized.touch()
    with oversized.open("r+b") as stream:
        stream.truncate(content_list_module._MAX_FROZEN_SOURCE_BYTES + 1)
    for source in (oversized, tmp_path):
        work = tmp_path / f"work-{source.name or 'directory'}"
        with pytest.raises(ValueError, match="安全上限|常规文件"):
            build_docx_content_list(source, work)
        assert not work.exists()

    symlink = tmp_path / "linked.docx"
    symlink.symlink_to(rich_docx)
    with pytest.raises(ValueError, match="常规文件"):
        build_docx_content_list(symlink, tmp_path / "work-symlink")

    fifo = tmp_path / "source.fifo"
    try:
        __import__("os").mkfifo(fifo)
    except (AttributeError, OSError):
        pytest.skip("当前平台不支持 FIFO 测试")
    with pytest.raises(ValueError, match="常规文件"):
        build_docx_content_list(fifo, tmp_path / "work-fifo")


def test_commit_journal_recovers_new_list_with_old_snapshot(tmp_path: Path):
    work = tmp_path / "work"
    work.mkdir()
    content = work / "content_list.json"
    snapshot = work / "docx_snapshot.json"
    content.write_bytes(b"[]")
    new_hash = hashlib.sha256(content.read_bytes()).hexdigest()
    snapshot.write_text(json.dumps({"content_list_hash": "old"}), "utf-8")
    committed_snapshot = json.dumps({"content_list_hash": new_hash, "schema_version": 1}).encode("utf-8")
    journal = {
        "schema_version": 1,
        "content_list_hash": new_hash,
        "snapshot_b64": base64.b64encode(committed_snapshot).decode("ascii"),
    }
    (work / ".docx-content-commit.json").write_text(json.dumps(journal), "utf-8")

    content_list_module._recover_pending_commit(work, content, snapshot)

    assert json.loads(snapshot.read_text("utf-8"))["content_list_hash"] == new_hash
    assert not (work / ".docx-content-commit.json").exists()


def test_cancellation_at_commit_preserves_all_old_outputs(rich_docx: Path, tmp_path: Path):
    work = tmp_path / "work"
    assets = work / "assets"
    assets.mkdir(parents=True)
    (work / "content_list.json").write_bytes(b"old-list")
    (work / "docx_snapshot.json").write_bytes(b"old-snapshot")
    (assets / "old.bin").write_bytes(b"old-asset")

    def cancelled() -> bool:
        return any(
            (candidate / "docx_snapshot.json").exists()
            for candidate in work.glob(".docx-content-stage-*")
        )

    with pytest.raises(InterruptedError):
        build_docx_content_list(rich_docx, work, cancelled=cancelled)
    assert (work / "content_list.json").read_bytes() == b"old-list"
    assert (work / "docx_snapshot.json").read_bytes() == b"old-snapshot"
    assert (assets / "old.bin").read_bytes() == b"old-asset"
    assert not any(path.name.startswith(".docx-content-") for path in work.iterdir())


def test_cancellation_immediately_before_snapshot_commit_rolls_back(rich_docx: Path, tmp_path: Path):
    work = tmp_path / "work"
    assets = work / "assets"
    assets.mkdir(parents=True)
    content = work / "content_list.json"
    snapshot = work / "docx_snapshot.json"
    content.write_bytes(b"old-list")
    snapshot.write_bytes(b"old-snapshot")
    (assets / "old.bin").write_bytes(b"old-asset")

    def cancelled() -> bool:
        return content.exists() and content.read_bytes() != b"old-list"

    with pytest.raises(InterruptedError):
        build_docx_content_list(rich_docx, work, cancelled=cancelled)
    assert content.read_bytes() == b"old-list"
    assert snapshot.read_bytes() == b"old-snapshot"
    assert (assets / "old.bin").read_bytes() == b"old-asset"
    assert not any(path.name.startswith(".docx-content-") for path in work.iterdir())


def test_failure_message_does_not_disclose_source_name_path_or_literal(tmp_path: Path):
    source = tmp_path / "PRIVATE-SOURCE-NAME.docx"
    source.write_bytes(b"literal-confidential-document-text")
    with pytest.raises(ValueError) as caught:
        build_docx_content_list(source, tmp_path / "work")
    message = str(caught.value)
    assert source.name not in message
    assert str(source.resolve()) not in message
    assert "literal-confidential" not in message


def test_external_hyperlink_is_allowed_but_external_image_is_rejected(rich_docx: Path, tmp_path: Path):
    build_docx_content_list(rich_docx, tmp_path / "hyperlink-ok")
    members = _fixture_members()
    members["word/_rels/document.xml.rels"] = str(members["word/_rels/document.xml.rels"]).replace(
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image" Target="media/image1.png"',
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image" Target="https://evil.invalid/pixel" TargetMode="External"',
    )
    bad = _write_docx(tmp_path / "external-image.docx", members)
    with pytest.raises(ValueError, match="外部关系"):
        build_docx_content_list(bad, tmp_path / "bad-work")
    assert not (tmp_path / "bad-work" / "content_list.json").exists()
    assert not (tmp_path / "bad-work" / "docx_snapshot.json").exists()
    assert not (tmp_path / "bad-work" / "assets").exists()


@pytest.mark.parametrize("variant", ["macro", "dtd", "traversal"])
def test_scan_security_failures_leave_no_outputs(variant: str, tmp_path: Path):
    members = _fixture_members()
    if variant == "macro":
        members["word/vbaProject.bin"] = b"not-a-real-macro"
    elif variant == "dtd":
        members["word/document.xml"] = f'<!DOCTYPE x [<!ENTITY secret "leak">]><w:document xmlns:w="{W}"><w:body><w:p><w:r><w:t>&secret;</w:t></w:r></w:p></w:body></w:document>'
    else:
        members["../escape.bin"] = b"escape"
    source = _write_docx(tmp_path / f"{variant}.docx", members)
    work = tmp_path / "work"
    with pytest.raises(ValueError):
        build_docx_content_list(source, work)
    assert not (work / "content_list.json").exists()
    assert not (work / "docx_snapshot.json").exists()
    assert not (work / "assets").exists()


def test_failure_and_cancellation_preserve_existing_outputs(rich_docx: Path, tmp_path: Path):
    work = tmp_path / "work"
    assets = work / "assets"
    assets.mkdir(parents=True)
    (work / "content_list.json").write_bytes(b"old-list")
    (work / "docx_snapshot.json").write_bytes(b"old-snapshot")
    (assets / "old.bin").write_bytes(b"old-asset")
    calls = 0

    def cancelled() -> bool:
        nonlocal calls
        calls += 1
        return calls > 2

    with pytest.raises(InterruptedError):
        build_docx_content_list(rich_docx, work, cancelled=cancelled)
    assert (work / "content_list.json").read_bytes() == b"old-list"
    assert (work / "docx_snapshot.json").read_bytes() == b"old-snapshot"
    assert [path.name for path in assets.iterdir()] == ["old.bin"]
