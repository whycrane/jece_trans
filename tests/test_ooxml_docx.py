from __future__ import annotations

import asyncio
import base64
import copy
import json
import zipfile
from pathlib import Path

import pytest
from docx import Document
from lxml import etree as ET

from core.engineering_context import DomainProfile, TaskTerm, TaskTermPlan
from core.engineering_excel_translator import match_locked_engineering_terms, safe_term_observation
from core.layout_docx_translator import translate_layout_docx
from core.ooxml_docx import XML_SPACE, normalise_relationship_target, patch_docx, scan_docx


W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
V = "urn:schemas-microsoft-com:vml"


@pytest.fixture
def layout_docx(tmp_path: Path) -> Path:
    path = tmp_path / "layout.docx"
    doc = Document()
    paragraph = doc.add_paragraph()
    first = paragraph.add_run("D/P Differential ")
    first.bold = True
    paragraph.add_run("Pressure")
    doc.add_paragraph("DCS")  # pure engineering code: not a translation item
    doc.add_paragraph("DESIGN PRESSURE")
    doc.add_paragraph("SERVICE")
    doc.add_paragraph("PIPING")
    doc.add_paragraph("Critical Service")
    doc.add_paragraph("FC-101")
    doc.add_paragraph("D/P")
    doc.add_paragraph("PAGE ").add_run().add_break()
    table = doc.add_table(rows=1, cols=1)
    table.cell(0, 0).text = "Design Pressure 1.6 MPa"
    doc.sections[0].header.paragraphs[0].text = "Project Header"
    doc.sections[0].footer.paragraphs[0].text = "Project Footer"
    image = tmp_path / "tiny.png"
    image.write_bytes(base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="))
    doc.add_picture(str(image))
    doc.save(path)

    with zipfile.ZipFile(path) as source:
        entries = [(info, source.read(info)) for info in source.infolist()]
    rewritten = []
    for info, data in entries:
        if info.filename == "word/document.xml":
            root = ET.fromstring(data)
            body = root.find(f"{{{W}}}body")
            outer = ET.Element(f"{{{W}}}p")
            run = ET.SubElement(outer, f"{{{W}}}r")
            pict = ET.SubElement(run, f"{{{W}}}pict")
            shape = ET.SubElement(pict, f"{{{V}}}shape")
            textbox = ET.SubElement(shape, f"{{{V}}}textbox")
            content = ET.SubElement(textbox, f"{{{W}}}txbxContent")
            inner = ET.SubElement(content, f"{{{W}}}p")
            inner_run = ET.SubElement(inner, f"{{{W}}}r")
            ET.SubElement(inner_run, f"{{{W}}}t").text = "Flow Measurement Notes"
            body.insert(len(body) - 1, outer)
            data = ET.tostring(root, xml_declaration=True, encoding="UTF-8", standalone=True)
        rewritten.append((info, data))
    with zipfile.ZipFile(path, "w") as target:
        for info, data in rewritten:
            target.writestr(info, data)
    return path


def test_scan_includes_textboxes_headers_footers_and_tables(layout_docx: Path):
    scan = scan_docx(layout_docx)
    assert {item.part for item in scan.items} >= {"word/document.xml", "word/header1.xml", "word/footer1.xml"}
    assert any(item.in_textbox and item.text == "Flow Measurement Notes" for item in scan.items)
    assert sum(item.text == "Flow Measurement Notes" for item in scan.items) == 1
    assert any("Design Pressure" in item.text for item in scan.items)
    assert sum(item.text == "D/P Differential Pressure" for item in scan.items) == 1
    assert all(item.text != "DCS" for item in scan.items)
    assert {"DESIGN PRESSURE", "SERVICE"} <= {item.text for item in scan.items}
    assert not {"FC-101", "D/P"} & {item.text for item in scan.items}
    assert len(scan.snapshot.image_relationships) == 1


def test_patch_preserves_structure_runs_and_non_target_bytes(layout_docx: Path, tmp_path: Path):
    scan = scan_docx(layout_docx)
    output = tmp_path / "translated.docx"
    values = {item.id: f" 中文 {item.paragraph_index} " for item in scan.items}
    with zipfile.ZipFile(layout_docx) as source:
        before = {info.filename: source.read(info) for info in source.infolist()}
    patch_docx(layout_docx, output, values)
    after_scan = scan_docx(output)
    assert after_scan.snapshot == scan.snapshot
    with zipfile.ZipFile(output) as result:
        after = {info.filename: result.read(info) for info in result.infolist()}
        root = ET.fromstring(after["word/document.xml"])
    assert before["docProps/core.xml"] == after["docProps/core.xml"]
    nodes = root.findall(f".//{{{W}}}t")
    assert any(node.text and node.text.startswith(" 中文") and node.get(XML_SPACE) == "preserve" for node in nodes)
    first_paragraph = root.find(f".//{{{W}}}body/{{{W}}}p")
    assert len(first_paragraph.findall(f"{{{W}}}r")) == 2
    assert first_paragraph.find(f"{{{W}}}r/{{{W}}}rPr/{{{W}}}b") is not None


def test_patch_strict_ids_and_atomic_output(layout_docx: Path, tmp_path: Path):
    scan = scan_docx(layout_docx)
    output = tmp_path / "existing.docx"
    output.write_bytes(b"old")
    with pytest.raises(ValueError, match="ID"):
        patch_docx(layout_docx, output, {scan.items[0].id: "中文"})
    assert output.read_bytes() == b"old"


def test_rejects_macro_path_traversal_and_xxe(layout_docx: Path, tmp_path: Path):
    for name, payload in (("bad.docm", layout_docx.read_bytes()),):
        path = tmp_path / name; path.write_bytes(payload)
        with pytest.raises(ValueError): scan_docx(path)
    bad = tmp_path / "bad.docx"
    with zipfile.ZipFile(bad, "w") as archive:
        archive.writestr("[Content_Types].xml", "<Types/>")
        archive.writestr("word/document.xml", '<!DOCTYPE x [<!ENTITY e "x">]><x>&e;</x>')
        archive.writestr("../escape", b"x")
    with pytest.raises(ValueError): scan_docx(bad)


def test_scan_notes_and_skips_fields_hidden_and_deleted(layout_docx: Path, tmp_path: Path):
    path = tmp_path / "stories.docx"
    with zipfile.ZipFile(layout_docx) as source:
        entries = [(copy.copy(info), source.read(info)) for info in source.infolist()]
    document = next(data for info, data in entries if info.filename == "word/document.xml")
    root = ET.fromstring(document); body = root.find(f"{{{W}}}body")
    field = ET.Element(f"{{{W}}}p")
    run = ET.SubElement(field, f"{{{W}}}r"); ET.SubElement(run, f"{{{W}}}fldChar").set(f"{{{W}}}fldCharType", "begin")
    run = ET.SubElement(field, f"{{{W}}}r"); ET.SubElement(run, f"{{{W}}}instrText").text = " PAGE "
    run = ET.SubElement(field, f"{{{W}}}r"); ET.SubElement(run, f"{{{W}}}fldChar").set(f"{{{W}}}fldCharType", "separate")
    run = ET.SubElement(field, f"{{{W}}}r"); ET.SubElement(run, f"{{{W}}}t").text = "Page English Result"
    run = ET.SubElement(field, f"{{{W}}}r"); ET.SubElement(run, f"{{{W}}}fldChar").set(f"{{{W}}}fldCharType", "end")
    hidden = ET.Element(f"{{{W}}}p"); run = ET.SubElement(hidden, f"{{{W}}}r"); rpr = ET.SubElement(run, f"{{{W}}}rPr"); ET.SubElement(rpr, f"{{{W}}}vanish"); ET.SubElement(run, f"{{{W}}}t").text = "Hidden English"
    deleted = ET.Element(f"{{{W}}}p"); deletion = ET.SubElement(deleted, f"{{{W}}}del"); run = ET.SubElement(deletion, f"{{{W}}}r"); ET.SubElement(run, f"{{{W}}}t").text = "Deleted English"
    for paragraph in (field, hidden, deleted): body.insert(len(body) - 1, paragraph)
    refs = ET.Element(f"{{{W}}}p"); ref_run = ET.SubElement(refs, f"{{{W}}}r")
    ref_pr = ET.SubElement(ref_run, f"{{{W}}}rPr"); ET.SubElement(ref_pr, f"{{{W}}}vanish").set(f"{{{W}}}val", "false")
    ET.SubElement(ref_run, f"{{{W}}}footnoteReference").set(f"{{{W}}}id", "1")
    ET.SubElement(ref_run, f"{{{W}}}endnoteReference").set(f"{{{W}}}id", "1")
    body.insert(len(body) - 1, refs)
    patched_entries = []
    for info, data in entries:
        if info.filename == "word/document.xml":
            data = ET.tostring(root, xml_declaration=True, encoding="UTF-8")
        elif info.filename == "word/_rels/document.xml.rels":
            rels = ET.fromstring(data)
            for rid, kind, target_name in (("rFoot", "footnotes", "footnotes.xml"), ("rEnd", "endnotes", "endnotes.xml")):
                rel = ET.SubElement(rels, "{http://schemas.openxmlformats.org/package/2006/relationships}Relationship")
                rel.set("Id", rid); rel.set("Type", f"http://schemas.openxmlformats.org/officeDocument/2006/relationships/{kind}"); rel.set("Target", target_name)
            data = ET.tostring(rels, xml_declaration=True, encoding="UTF-8")
        patched_entries.append((info, data))
    entries = patched_entries
    note_xml = lambda root_name, text: (f'<w:{root_name} xmlns:w="{W}"><w:{root_name[:-1]} w:id="1"><w:p><w:r><w:t>{text}</w:t></w:r></w:p></w:{root_name[:-1]}></w:{root_name}>').encode()
    with zipfile.ZipFile(path, "w") as target:
        for info, data in entries: target.writestr(info, data)
        target.writestr("word/footnotes.xml", note_xml("footnotes", "Footnote English"))
        target.writestr("word/endnotes.xml", note_xml("endnotes", "Endnote English"))
    texts = {item.text for item in scan_docx(path).items}
    assert {"Footnote English", "Endnote English"} <= texts
    assert not {"Page English Result", "Hidden English", "Deleted English"} & texts


def test_stale_source_id_is_rejected_without_overwrite(layout_docx: Path, tmp_path: Path):
    scan = scan_docx(layout_docx)
    changed = tmp_path / "changed.docx"
    with zipfile.ZipFile(layout_docx) as source, zipfile.ZipFile(changed, "w") as target:
        for info in source.infolist():
            data = source.read(info)
            if info.filename == "word/document.xml": data = data.replace(b"Differential", b"DifferentXXX")
            target.writestr(info, data)
    output = tmp_path / "existing.docx"; output.write_bytes(b"old")
    with pytest.raises(ValueError, match="ID"):
        patch_docx(changed, output, {item.id: "中文" for item in scan.items})
    assert output.read_bytes() == b"old"


def test_rejects_duplicate_macro_and_independent_xxe(tmp_path: Path):
    content = '<Types><Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/></Types>'
    duplicate = tmp_path / "duplicate.docx"
    with pytest.warns(UserWarning), zipfile.ZipFile(duplicate, "w") as archive:
        archive.writestr("[Content_Types].xml", content); archive.writestr("word/document.xml", f'<w:document xmlns:w="{W}"/>'); archive.writestr("word/document.xml", f'<w:document xmlns:w="{W}"/>')
    with pytest.raises(ValueError, match="重复"): scan_docx(duplicate)
    xxe = tmp_path / "xxe.docx"
    with zipfile.ZipFile(xxe, "w") as archive:
        archive.writestr("[Content_Types].xml", content)
        archive.writestr("word/document.xml", f'<!DOCTYPE x [<!ENTITY e "boom">]><w:document xmlns:w="{W}">&e;</w:document>')
    with pytest.raises(ValueError, match="DTD|实体"): scan_docx(xxe)
    macro = tmp_path / "macro.docx"
    with zipfile.ZipFile(macro, "w") as archive:
        archive.writestr("[Content_Types].xml", content.replace("wordprocessingml.document.main+xml", "wordprocessingml.document.macroEnabled.main+xml"))
        archive.writestr("word/document.xml", f'<w:document xmlns:w="{W}"/>')
    with pytest.raises(ValueError, match="宏"): scan_docx(macro)

    renamed = tmp_path / "renamed-vba.docx"
    with zipfile.ZipFile(renamed, "w") as archive:
        archive.writestr("[Content_Types].xml", content.replace("</Types>", '<Override PartName="/word/evil.bin" ContentType="application/vnd.ms-office.vbaProject"/></Types>'))
        archive.writestr("word/document.xml", f'<w:document xmlns:w="{W}"/>')
        archive.writestr("word/_rels/document.xml.rels", '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rEvil" Type="http://schemas.microsoft.com/office/2006/relationships/vbaProject" Target="evil.bin"/></Relationships>')
        archive.writestr("word/evil.bin", b"macro")
    with pytest.raises(ValueError, match="宏"): scan_docx(renamed)
    existing = tmp_path / "unchanged.docx"; existing.write_bytes(b"old-output")
    with pytest.raises(ValueError, match="宏"): patch_docx(renamed, existing, {})
    assert existing.read_bytes() == b"old-output"

    relation_only = tmp_path / "relation-macro.docx"
    with zipfile.ZipFile(relation_only, "w") as archive:
        archive.writestr("[Content_Types].xml", content)
        archive.writestr("word/document.xml", f'<w:document xmlns:w="{W}"/>')
        archive.writestr("word/_rels/document.xml.rels", '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rEvil" Type="urn:vendor:macroPayload" Target="evil.bin"/></Relationships>')
        archive.writestr("word/evil.bin", b"macro")
    with pytest.raises(ValueError, match="宏"): scan_docx(relation_only)


class FakeServices:
    memory_enabled = False
    memory_write_enabled = False

    async def detect_domain(self, _samples):
        return DomainProfile("chemical", ("仪表与自控",), "说明", (), 0.9, (), "仪表")

    def locked_terms(self): return {}
    async def memory_terms(self, _profile, _texts): return ()
    async def plan_terms(self, _texts, _profile, _locked, _memory):
        return TaskTermPlan((TaskTerm("Differential Pressure", "差压", "instrument", 0.99),), {})

    async def translate_batch(self, items, **_kwargs):
        result = {}
        for key, value in items.items():
            translated = value.replace("Differential Pressure", "差压")
            translated = translated.replace("Design Pressure", "设计压力")
            translated = translated.replace("Flow Measurement Notes", "流量测量说明")
            translated = translated.replace("Project Header", "项目页眉").replace("Project Footer", "项目页脚")
            result[key] = translated
        return result

    async def observe_terms(self, *_args): return None


def test_translate_preserves_abbreviations_and_textboxes(layout_docx: Path, tmp_path: Path):
    output = tmp_path / "中文.docx"
    result = asyncio.run(translate_layout_docx(layout_docx, output, services=FakeServices(), soffice="missing-soffice", batch_size=2))
    with zipfile.ZipFile(output) as archive:
        visible = " ".join(node.text or "" for name in archive.namelist() if name.startswith("word/") and name.endswith(".xml") for node in ET.fromstring(archive.read(name)).iter(f"{{{W}}}t"))
    assert "D/P" in visible and "DCS" in visible and "差压" in visible
    assert result.report["textboxes_before"] == result.report["textboxes_after"] == 1
    assert result.report["render_check"]["status"] == "warning"
    report_text = result.report_path.read_text()
    assert "Differential Pressure" not in report_text and "Flow Measurement Notes" not in report_text


def test_cancel_before_scan_keeps_existing_outputs(layout_docx: Path, tmp_path: Path):
    output = tmp_path / "out.docx"; report = tmp_path / "report.json"
    output.write_bytes(b"old-output"); report.write_text(json.dumps({"old": True}))
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(translate_layout_docx(layout_docx, output, report_path=report, services=FakeServices(), cancelled=lambda: True))
    assert output.read_bytes() == b"old-output"


def test_translation_failure_isolated_and_source_retained(layout_docx: Path, tmp_path: Path):
    class Partial(FakeServices):
        async def translate_batch(self, items, **kwargs):
            if len(items) > 1:
                return {}
            key, value = next(iter(items.items()))
            if "Flow Measurement Notes" in value:
                raise RuntimeError("private endpoint unavailable")
            return await super().translate_batch(items, **kwargs)

    result = asyncio.run(translate_layout_docx(
        layout_docx, tmp_path / "partial.docx", services=Partial(),
        soffice="missing-soffice", batch_size=50, max_retries=2,
    ))
    with zipfile.ZipFile(result.output_path) as archive:
        text = " ".join(node.text or "" for node in ET.fromstring(archive.read("word/document.xml")).iter(f"{{{W}}}t"))
    assert "Flow Measurement Notes" in text
    assert result.report["failed_paragraphs"] == 1
    assert result.report["translated_paragraphs"] == len(scan_docx(layout_docx).items) - 1
    assert result.report["skipped_paragraphs"] >= 3
    assert result.report["failures"][0]["id"].startswith("word/document.xml:p")


def test_quality_term_boundaries_and_safe_observation(layout_docx: Path, tmp_path: Path):
    class Terms(FakeServices):
        def __init__(self): self.observed = []
        async def plan_terms(self, *_args):
            return TaskTermPlan((
                TaskTerm("Differential Pressure", "差压", "instrument", 0.99),
                TaskTerm("Pressure", "压强", "instrument", 0.99),
                TaskTerm("Flow Measurement", "流量测量", "instrument", 0.4, ambiguous=True),
                TaskTerm("IN", "在", "other", 0.99),
                TaskTerm("Flow Measurement Notes", "流量测量说明", "document", 0.99),
            ), {})
        async def observe_terms(self, _discipline, values): self.observed.extend(values)

    services = Terms()
    result = asyncio.run(translate_layout_docx(layout_docx, tmp_path / "terms.docx", services=services, soffice="missing", batch_size=50))
    report = result.report
    assert report["low_confidence_paragraph_count"] == 1
    assert report["term_issue_count"] >= 1
    assert all(row["reason"] == "术语未采用" and set(row) == {"id", "reason"} for row in report["term_issues"])
    # Token-boundary matching: IN must not match the uppercase prose PIPING.
    piping = next(item for item in scan_docx(layout_docx).items if item.text == "PIPING")
    piping_id = f"{piping.part}:p{piping.paragraph_index}:s{piping.segment_index}:textbox{int(piping.in_textbox)}"
    assert not any(row["id"] == piping_id for row in report["term_issues"])
    observed_sources = {row["source"] for row in services.observed}
    assert "Differential Pressure" in observed_sources
    assert "Flow Measurement Notes" not in observed_sources


def test_shared_term_memory_gate_rejects_context_and_protected_content():
    safe = TaskTerm("control valve", "控制阀", "equipment", 0.95)
    assert safe_term_observation(safe, full_values=set(), context_values=set(), conflict_keys=set(), used=True)
    assert not safe_term_observation(
        safe, full_values=set(), context_values={"proprietary control valve schedule"},
        conflict_keys=set(), used=True, reject_context_containment=True,
    )
    assert not safe_term_observation(
        TaskTerm("FI-101", "仪表", "instrument", 0.99), full_values=set(),
        context_values=set(), conflict_keys=set(), used=True,
    )
    assert not safe_term_observation(
        TaskTerm("one two three four five six seven eight nine", "长术语", "other", 0.99),
        full_values=set(), context_values=set(), conflict_keys=set(), used=True,
    )


def test_locked_term_survives_five_hundred_irrelevant_model_terms(layout_docx: Path, tmp_path: Path):
    class Crowded(FakeServices):
        def __init__(self): self.prompt_terms = []
        def locked_terms(self): return {"Critical Service": "关键服务"}
        async def plan_terms(self, *_args):
            return TaskTermPlan(tuple(
                TaskTerm(f"Unrelated Term {index}", f"无关{index}", "other", 0.9)
                for index in range(500)
            ), {})
        async def translate_batch(self, items, **kwargs):
            self.prompt_terms.extend(kwargs["terms"])
            return {key: value.replace("Critical Service", "关键服务") for key, value in items.items()}

    services = Crowded()
    result = asyncio.run(translate_layout_docx(
        layout_docx, tmp_path / "locked.docx", services=services,
        soffice="missing", batch_size=50,
    ))
    assert any(term.protected and term.source == "Critical Service" for term in services.prompt_terms)
    assert result.report["failed_paragraphs"] == 0
    with zipfile.ZipFile(result.output_path) as archive:
        text = " ".join(node.text or "" for node in ET.fromstring(archive.read("word/document.xml")).iter(f"{{{W}}}t"))
    assert "关键服务" in text and "Critical Service" not in text


def test_locked_prefilter_uses_token_boundaries_not_substrings():
    locked = {f"ord{index:03d}": f"术语{index}" for index in range(251)}
    locked["Critical Service"] = "关键服务"
    texts = [f"word{index:03d}" for index in range(251)] + ["Critical Service"]
    assert match_locked_engineering_terms(locked, texts) == {"Critical Service": "关键服务"}


def test_hyperlink_is_a_separate_segment_and_keeps_relationship(layout_docx: Path, tmp_path: Path):
    path = tmp_path / "hyperlink.docx"
    with zipfile.ZipFile(layout_docx) as source, zipfile.ZipFile(path, "w") as target:
        for info in source.infolist():
            data = source.read(info)
            if info.filename == "word/document.xml":
                root = ET.fromstring(data); paragraph = root.find(f".//{{{W}}}body/{{{W}}}p")
                for child in list(paragraph): paragraph.remove(child)
                run = ET.SubElement(paragraph, f"{{{W}}}r"); ET.SubElement(run, f"{{{W}}}t").text = "See "
                link = ET.SubElement(paragraph, f"{{{W}}}hyperlink"); link.set("{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id", "rLink")
                run = ET.SubElement(link, f"{{{W}}}r"); ET.SubElement(run, f"{{{W}}}t").text = "Project Link"
                run = ET.SubElement(paragraph, f"{{{W}}}r"); ET.SubElement(run, f"{{{W}}}t").text = " for details"
                data = ET.tostring(root, xml_declaration=True, encoding="UTF-8")
            elif info.filename == "word/_rels/document.xml.rels":
                rels = ET.fromstring(data); rel = ET.SubElement(rels, "{http://schemas.openxmlformats.org/package/2006/relationships}Relationship")
                rel.set("Id", "rLink"); rel.set("Type", "http://schemas.openxmlformats.org/officeDocument/2006/relationships/hyperlink"); rel.set("Target", "https://internal.invalid"); rel.set("TargetMode", "External")
                data = ET.tostring(rels, xml_declaration=True, encoding="UTF-8")
            target.writestr(info, data)
    scan = scan_docx(path)
    paragraph_items = [item for item in scan.items if item.part == "word/document.xml" and item.paragraph_index == 0]
    assert [item.text for item in paragraph_items] == ["See ", "Project Link", " for details"]
    output = tmp_path / "hyperlink-zh.docx"
    values = {item.id: item.text for item in scan.items}
    for item, value in zip(paragraph_items, ("参见", "项目链接", "了解详情")): values[item.id] = value
    patch_docx(path, output, values)
    with zipfile.ZipFile(output) as archive:
        root = ET.fromstring(archive.read("word/document.xml"))
        link = root.find(f".//{{{W}}}hyperlink")
        assert "".join(node.text or "" for node in link.iter(f"{{{W}}}t")) == "项目链接"
        assert link.get("{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id") == "rLink"


def test_reference_marker_flushes_segments_and_stays_in_place(layout_docx: Path, tmp_path: Path):
    path = tmp_path / "marker.docx"
    with zipfile.ZipFile(layout_docx) as source, zipfile.ZipFile(path, "w") as target:
        for info in source.infolist():
            data = source.read(info)
            if info.filename == "word/document.xml":
                root = ET.fromstring(data); paragraph = root.find(f".//{{{W}}}body/{{{W}}}p")
                for child in list(paragraph): paragraph.remove(child)
                run = ET.SubElement(paragraph, f"{{{W}}}r"); ET.SubElement(run, f"{{{W}}}t").text = "Before"
                run = ET.SubElement(paragraph, f"{{{W}}}r"); ET.SubElement(run, f"{{{W}}}footnoteReference").set(f"{{{W}}}id", "9")
                run = ET.SubElement(paragraph, f"{{{W}}}r"); ET.SubElement(run, f"{{{W}}}t").text = "After"
                data = ET.tostring(root, xml_declaration=True, encoding="UTF-8")
            target.writestr(info, data)
    scan = scan_docx(path); segments = [item for item in scan.items if item.part == "word/document.xml" and item.paragraph_index == 0]
    assert [item.text for item in segments] == ["Before", "After"]
    output = tmp_path / "marker-zh.docx"; values = {item.id: item.text for item in scan.items}
    values[segments[0].id] = "之前"; values[segments[1].id] = "之后"; patch_docx(path, output, values)
    with zipfile.ZipFile(output) as archive:
        paragraph = ET.fromstring(archive.read("word/document.xml")).find(f".//{{{W}}}body/{{{W}}}p")
        assert [child[0].tag.rsplit("}", 1)[-1] if len(child) else "" for child in paragraph] == ["t", "footnoteReference", "t"]


def test_absolute_internal_story_target_and_relationship_safety(layout_docx: Path, tmp_path: Path):
    absolute = tmp_path / "absolute-header.docx"
    with zipfile.ZipFile(layout_docx) as source, zipfile.ZipFile(absolute, "w") as target:
        for info in source.infolist():
            data = source.read(info)
            if info.filename == "word/_rels/document.xml.rels":
                root = ET.fromstring(data)
                header = next(rel for rel in root if rel.get("Type", "").endswith("/header"))
                header.set("Target", "/word/header1.xml")
                data = ET.tostring(root, xml_declaration=True, encoding="UTF-8")
            target.writestr(info, data)
    assert any(item.part == "word/header1.xml" for item in scan_docx(absolute).items)
    assert normalise_relationship_target("word/document.xml", "header1.xml") == "word/header1.xml"
    assert normalise_relationship_target("word/document.xml", "/word/header1.xml") == "word/header1.xml"
    with pytest.raises(ValueError): normalise_relationship_target("word/document.xml", "../../escape.xml")
    with pytest.raises(ValueError): normalise_relationship_target("word/document.xml", "https://internal/header.xml")
