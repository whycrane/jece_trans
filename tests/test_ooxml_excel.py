from __future__ import annotations

import zipfile
from pathlib import Path

import pytest

from core.ooxml_excel import patch_workbook, scan_workbook, workbook_snapshot


CONTENT_TYPES = b'''<?xml version="1.0" encoding="UTF-8"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
 <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
 <Default Extension="xml" ContentType="application/xml"/>
 <Default Extension="png" ContentType="image/png"/>
 <Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>
 <Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>
 <Override PartName="/xl/worksheets/sheet2.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>
 <Override PartName="/xl/sharedStrings.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sharedStrings+xml"/>
</Types>'''


def _fixture(path: Path) -> dict[str, bytes]:
    members = {
        "[Content_Types].xml": CONTENT_TYPES,
        "_rels/.rels": b'''<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/></Relationships>''',
        "xl/workbook.xml": b'''<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets><sheet name="Process" sheetId="1" r:id="rId1"/><sheet name="Hidden ! Sheet" sheetId="2" state="hidden" r:id="rId2"/></sheets><definedNames><definedName name="_xlnm.Print_Area" localSheetId="0">Process!$A$1:$D$9</definedName><definedName name="TankName">Process!$A$1</definedName></definedNames></workbook>''',
        "xl/_rels/workbook.xml.rels": b'''<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/><Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet2.xml"/><Relationship Id="rId3" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/sharedStrings" Target="sharedStrings.xml"/><Relationship Id="rId9" Type="urn:external" Target="https://internal.invalid/book.xlsx" TargetMode="External"/></Relationships>''',
        "xl/sharedStrings.xml": b'''<?xml version="1.0" encoding="UTF-8" standalone="yes"?><sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" count="4" uniqueCount="3"><si><t>Header</t></si><si><t>Repeated</t></si><si><r><rPr><b/></rPr><t xml:space="preserve"> Rich </t></r><r><t>Text</t></r><rPh sb="0" eb="4"><t>PHONETIC</t></rPh></si></sst>''',
        "xl/worksheets/sheet1.xml": b'''<?xml version="1.0" encoding="UTF-8"?><worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheetData><row r="1"><c r="A1" t="s"><v>0</v></c><c r="B1" t="s"><v>1</v></c><c r="C1" t="s"><v>1</v></c></row><row r="2"><c r="A2" t="inlineStr"><is><r><rPr><i/></rPr><t>Inline</t></r><r><t> Value</t></r></is></c><c r="B2"><v>42</v></c><c r="C2" t="b"><v>1</v></c><c r="D2" t="e"><v>#DIV/0!</v></c></row><row r="3"><c r="A3"><f t="shared" ref="A3:A3" si="2">SUM(B2,1)</f><v>43</v></c><c r="B3" s="1"><v>45292</v></c><c r="C3" t="s"><v>2</v></c></row></sheetData><mergeCells count="1"><mergeCell ref="A4:B4"/></mergeCells><printOptions gridLines="1"/><pageMargins left="0.7" right="0.7" top="0.75" bottom="0.75" header="0.3" footer="0.3"/><pageSetup orientation="landscape"/><drawing r:id="rId1"/></worksheet>''',
        "xl/worksheets/sheet2.xml": b'''<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData><row r="1"><c r="A1" t="s"><v>1</v></c></row></sheetData></worksheet>''',
        "xl/worksheets/_rels/sheet1.xml.rels": b'''<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/drawing" Target="../drawings/drawing1.xml"/></Relationships>''',
        "xl/drawings/drawing1.xml": b"<drawing-placeholder/>",
        "xl/drawings/_rels/drawing1.xml.rels": b'''<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image" Target="../media/image1.png"/></Relationships>''',
        "xl/media/image1.png": b"not-a-real-png-but-an-opaque-part",
        "xl/externalLinks/externalLink1.xml": b"<externalLink>opaque</externalLink>",
    }
    with zipfile.ZipFile(path, "w") as archive:
        archive.comment = b"archive-comment"
        for index, (name, data) in enumerate(members.items()):
            info = zipfile.ZipInfo(name, (2020, 1, 2, 3, 4, 6))
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = (0o100600 + index % 2) << 16
            info.comment = b"member-comment"
            info.extra = b""
            archive.writestr(info, data)
    return members


def _texts(path: Path) -> dict[str, str]:
    return {item.id: item.text for item in scan_workbook(path).items}


def _cell_texts(path: Path) -> dict[tuple[str, str], str]:
    return {(item.sheet_name, item.cell_ref): item.text for item in scan_workbook(path).items}


def _translations(path: Path, **overrides: str) -> dict[str, str]:
    result = {item.id: item.text for item in scan_workbook(path).items}
    by_ref = {f"{item.sheet_name}!{item.cell_ref}": item.id for item in scan_workbook(path).items}
    for ref, translation in overrides.items():
        result[by_ref[ref]] = translation
    return result


def _rewrite_member(source: Path, output: Path, member_name: str, data: bytes) -> None:
    with zipfile.ZipFile(source) as archive:
        entries = [(info, archive.read(info)) for info in archive.infolist()]
        comment = archive.comment
    with zipfile.ZipFile(output, "w") as archive:
        archive.comment = comment
        for info, original in entries:
            archive.writestr(info, data if info.filename == member_name else original)


def test_scan_returns_only_text_constants_and_structural_snapshot(tmp_path: Path):
    source = tmp_path / "input.xlsx"
    _fixture(source)

    scan = scan_workbook(source)

    assert _texts(source) == {
        "Process!A1#shared=0": "Header",
        "Process!B1#shared=1": "Repeated",
        "Process!C1#shared=1": "Repeated",
        "Process!A2#inline": "Inline Value",
        "Process!C3#shared=2": " Rich Text",
        "'Hidden ! Sheet'!A1#shared=1": "Repeated",
    }
    assert all(len(item.row_context) <= 4 for item in scan.items)
    assert all(len(item.column_context) <= 4 for item in scan.items)
    assert scan.snapshot.sheet_order == ("Process", "Hidden ! Sheet")
    assert scan.snapshot.formulas == (
        (
            "Process",
            "A3",
            (
                "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}f",
                (("ref", "A3:A3"), ("si", "2"), ("t", "shared")),
                "SUM(B2,1)",
                (),
            ),
        ),
    )
    assert ("Process", "D2", "e", "#DIV/0!") in scan.snapshot.nontext_values
    assert scan.snapshot.drawing_parts == ("xl/drawings/drawing1.xml",)
    assert scan.snapshot.media_parts == ("xl/media/image1.png",)


def test_patch_handles_shared_same_divergent_and_rich_text_losslessly(tmp_path: Path):
    source = tmp_path / "input.xlsx"
    output = tmp_path / "output.xlsx"
    original = _fixture(source)
    before = workbook_snapshot(source)

    result = patch_workbook(
        source,
        output,
        _translations(
            source,
            **{
                "Process!A1": "标题",
                "Process!B1": "重复甲",
                "Process!C1": "重复乙",
                "Hidden ! Sheet!A1": "重复丙",
                "Process!A2": " 行内 ",
                "Process!C3": " 富文本 ",
            },
        ),
    )

    assert result.missing_ids == ()
    assert _cell_texts(output) == {
        ("Process", "A1"): "标题",
        ("Process", "B1"): "重复甲",
        ("Process", "C1"): "重复乙",
        ("Process", "A2"): " 行内 ",
        ("Process", "C3"): " 富文本 ",
        ("Hidden ! Sheet", "A1"): "重复丙",
    }
    assert workbook_snapshot(output) == before
    with zipfile.ZipFile(source) as src_zip, zipfile.ZipFile(output) as out_zip:
        assert out_zip.comment == src_zip.comment
        changed = {"xl/sharedStrings.xml", "xl/worksheets/sheet1.xml", "xl/worksheets/sheet2.xml"}
        for info in src_zip.infolist():
            other = out_zip.getinfo(info.filename)
            assert (other.date_time, other.compress_type, other.external_attr, other.comment, other.extra) == (
                info.date_time, info.compress_type, info.external_attr, info.comment, info.extra
            )
            if info.filename not in changed:
                assert out_zip.read(info.filename) == original[info.filename]
        assert b"PHONETIC" not in out_zip.read("xl/sharedStrings.xml")


def test_patched_output_opens_with_openpyxl_when_available(tmp_path: Path):
    openpyxl = pytest.importorskip("openpyxl")
    source = tmp_path / "input.xlsx"
    output = tmp_path / "output.xlsx"
    _fixture(source)

    patch_workbook(source, output, _translations(source, **{"Process!A1": "标题", "Process!B1": "译文"}))

    workbook = openpyxl.load_workbook(output, read_only=True, data_only=False)
    assert workbook.sheetnames == ["Process", "Hidden ! Sheet"]
    assert workbook["Process"]["A1"].value == "标题"
    assert workbook["Process"]["B1"].value == "译文"
    workbook.close()


def test_missing_or_unknown_translation_is_rejected_atomically(tmp_path: Path):
    source = tmp_path / "input.xlsx"
    output = tmp_path / "output.xlsx"
    _fixture(source)

    with pytest.raises(ValueError, match="缺少"):
        patch_workbook(source, output, {"Process!B1#shared=1": "仅此一格"})
    assert not output.exists()

    sentinel = b"existing-output"
    output.write_bytes(sentinel)
    translations = _translations(source)
    translations["Process!Z99#inline"] = "bad"
    with pytest.raises(ValueError, match="未知"):
        patch_workbook(source, output, translations)
    assert output.read_bytes() == sentinel


def test_stale_scan_ids_are_rejected_atomically(tmp_path: Path):
    source = tmp_path / "input.xlsx"
    changed = tmp_path / "changed.xlsx"
    output = tmp_path / "output.xlsx"
    _fixture(source)
    stale_translations = _translations(source)
    with zipfile.ZipFile(source) as archive:
        sheet = archive.read("xl/worksheets/sheet1.xml").replace(
            b'<c r="A1" t="s"><v>0</v></c>', b'<c r="A1" t="s"><v>2</v></c>'
        )
    _rewrite_member(source, changed, "xl/worksheets/sheet1.xml", sheet)

    with pytest.raises(ValueError, match="缺少|未知"):
        patch_workbook(changed, output, stale_translations)
    assert not output.exists()


def test_formula_reference_prevents_shared_string_translation_leak(tmp_path: Path):
    source = tmp_path / "input.xlsx"
    output = tmp_path / "output.xlsx"
    members = _fixture(source)
    members["xl/worksheets/sheet2.xml"] = b'''<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData><row r="1"><c r="A1" t="s"><v>1</v></c><c r="B1" t="s"><f>TEXT(1,&quot;0&quot;)</f><v>0</v></c></row></sheetData></worksheet>'''
    with zipfile.ZipFile(source, "w") as archive:
        for name, data in members.items():
            archive.writestr(name, data)

    patch_workbook(source, output, _translations(source, **{"Process!A1": "只改常量"}))

    with zipfile.ZipFile(output) as archive:
        shared = archive.read("xl/sharedStrings.xml")
        sheet2 = archive.read("xl/worksheets/sheet2.xml")
    assert b"Header" in shared
    assert b"TEXT(1" in sheet2
    assert _cell_texts(output)[("Process", "A1")] == "只改常量"


@pytest.mark.parametrize(
    ("member_name", "old", "new"),
    [
        ("xl/worksheets/sheet1.xml", b't="shared"', b't="array"'),
        ("xl/worksheets/sheet1.xml", b'ref="A3:A3"', b'ref="A3:A9"'),
        ("xl/worksheets/sheet1.xml", b'si="2"', b'si="9"'),
        ("xl/drawings/drawing1.xml", b"drawing-placeholder", b"changed-drawing"),
        ("xl/drawings/_rels/drawing1.xml.rels", b"image1.png", b"image9.png"),
        ("xl/media/image1.png", b"opaque-part", b"changed-part"),
    ],
)
def test_snapshot_detects_formula_and_drawing_content_mutations(
    tmp_path: Path, member_name: str, old: bytes, new: bytes
):
    source = tmp_path / "input.xlsx"
    changed = tmp_path / "changed.xlsx"
    _fixture(source)
    with zipfile.ZipFile(source) as archive:
        mutated = archive.read(member_name).replace(old, new)
    _rewrite_member(source, changed, member_name, mutated)

    assert workbook_snapshot(changed) != workbook_snapshot(source)


@pytest.mark.parametrize("suffix", [".xlsm", ".xls"])
def test_rejects_non_xlsx(tmp_path: Path, suffix: str):
    path = tmp_path / f"bad{suffix}"
    path.write_bytes(b"anything")
    with pytest.raises(ValueError, match="xlsx"):
        scan_workbook(path)


def test_rejects_malformed_encrypted_duplicate_and_traversal(tmp_path: Path):
    malformed = tmp_path / "malformed.xlsx"
    malformed.write_bytes(b"not zip")
    with pytest.raises(ValueError, match="损坏|ZIP"):
        scan_workbook(malformed)

    duplicate = tmp_path / "duplicate.xlsx"
    with zipfile.ZipFile(duplicate, "w") as archive:
        archive.writestr("[Content_Types].xml", CONTENT_TYPES)
        archive.writestr("[Content_Types].xml", CONTENT_TYPES)
    with pytest.raises(ValueError, match="重复"):
        scan_workbook(duplicate)

    traversal = tmp_path / "traversal.xlsx"
    with zipfile.ZipFile(traversal, "w") as archive:
        archive.writestr("../evil", b"bad")
    with pytest.raises(ValueError, match="路径"):
        scan_workbook(traversal)

    encrypted = tmp_path / "encrypted.xlsx"
    _fixture(encrypted)
    data = bytearray(encrypted.read_bytes())
    marker = data.find(b"PK\x03\x04")
    data[marker + 6 : marker + 8] = (1).to_bytes(2, "little")
    encrypted.write_bytes(data)
    with pytest.raises(ValueError, match="加密"):
        scan_workbook(encrypted)

    disguised_macro = tmp_path / "macro.xlsx"
    members = _fixture(disguised_macro)
    members["[Content_Types].xml"] = CONTENT_TYPES.replace(
        b"application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml",
        b"application/vnd.ms-excel.sheet.macroEnabled.main+xml",
    )
    with zipfile.ZipFile(disguised_macro, "w") as archive:
        for name, data in members.items():
            archive.writestr(name, data)
    with pytest.raises(ValueError, match="宏|xlsx"):
        scan_workbook(disguised_macro)
