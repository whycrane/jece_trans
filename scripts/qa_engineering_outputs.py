#!/usr/bin/env python3
"""Golden structural QA and visual-review rendering for engineering samples."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import zipfile
import uuid
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Iterable

from lxml import etree as ET
from openpyxl import load_workbook

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.engineering_protection import protect_engineering_text
from core.ooxml_docx import scan_docx
from core.ooxml_docx import _paragraph_segments
from core.ooxml_excel import scan_workbook, workbook_snapshot
from scripts.translate_engineering_samples import (
    DEFAULT_OUTPUT_DIR, SAMPLE_SPECS, artifact_lock, publish_directory,
    recover_directory_publication,
)
from scripts.engineering_sample_quality import validate_quality_report


EXPECTED_DOCX_TEXTBOXES = 42
EXPECTED_DOCX_CHOICE_TEXTBOXES = 21
EXPECTED_DOCX_FALLBACK_TEXTBOXES = 21
EXPECTED_DOCX_LOGICAL_TEXTBOXES = 21
RENDER_TIMEOUT_SECONDS = 300
REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
SS_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
MC_NS = "http://schemas.openxmlformats.org/markup-compatibility/2006"


@dataclass(frozen=True)
class TextboxCounts:
    raw: int
    choice: int
    fallback: int
    logical: int


def _check(name: str, passed: bool, **details: Any) -> dict[str, Any]:
    return {"name": name, "status": "PASS" if passed else "FAIL", **details}


def _aggregate(checks: Iterable[dict[str, Any]]) -> str:
    statuses = {check["status"] for check in checks}
    return "FAIL" if "FAIL" in statuses else "WARN" if "WARN" in statuses else "PASS"


def _relationships(path: Path) -> tuple[tuple[str, tuple[tuple[str, str, str, str], ...]], ...]:
    result = []
    with zipfile.ZipFile(path) as archive:
        for name in sorted(item for item in archive.namelist() if item.endswith(".rels")):
            root = ET.fromstring(archive.read(name), parser=ET.XMLParser(resolve_entities=False, no_network=True))
            values = tuple(sorted(
                (
                    node.get("Id", ""), node.get("Type", ""), node.get("Target", ""),
                    node.get("TargetMode", ""),
                )
                for node in root
                if ET.QName(node).localname == "Relationship"
            ))
            result.append((name, values))
    return tuple(result)


def _parts(path: Path) -> tuple[str, ...]:
    with zipfile.ZipFile(path) as archive:
        return tuple(sorted(info.filename for info in archive.infolist()))


def textbox_counts(path: Path) -> TextboxCounts:
    raw = choice = fallback = logical = 0
    parser = ET.XMLParser(resolve_entities=False, load_dtd=False, no_network=True)
    with zipfile.ZipFile(path) as archive:
        for name in archive.namelist():
            if not (name.startswith("word/") and name.endswith(".xml")):
                continue
            root = ET.fromstring(archive.read(name), parser=parser)
            boxes = root.findall(f".//{{{W_NS}}}txbxContent")
            raw += len(boxes)
            for box in boxes:
                ancestors = {ET.QName(node).localname for node in box.iterancestors()}
                choice += int("Choice" in ancestors)
                fallback += int("Fallback" in ancestors)
            logical += sum(
                bool(node.findall(f".//{{{W_NS}}}txbxContent"))
                for node in root.findall(f".//{{{MC_NS}}}AlternateContent")
            )
    return TextboxCounts(raw, choice, fallback, logical)


def _excel_token_mismatches(source: Path, output: Path) -> list[dict[str, str]]:
    before = {(item.sheet_name, item.cell_ref): item.text for item in scan_workbook(source).items}
    after = {(item.sheet_name, item.cell_ref): item.text for item in scan_workbook(output).items}
    failures = []
    for location, text in before.items():
        expected = [value for _placeholder, value in protect_engineering_text(text).tokens]
        translated = after.get(location, "")
        if any(translated.count(value) < expected.count(value) for value in set(expected)):
            failures.append({"sheet": location[0], "cell": location[1]})
    return failures[:2000]


def _docx_token_mismatches(source: Path, output: Path) -> list[dict[str, Any]]:
    before = scan_docx(source).items
    parser = ET.XMLParser(resolve_entities=False, load_dtd=False, no_network=True)
    roots: dict[str, ET._Element] = {}
    with zipfile.ZipFile(output) as archive:
        for part in {item.part for item in before}:
            roots[part] = ET.fromstring(archive.read(part), parser=parser)
    failures = []
    for item in before:
        paragraphs = list(roots[item.part].iter(f"{{{W_NS}}}p"))
        translated = ""
        if item.paragraph_index < len(paragraphs):
            segments = _paragraph_segments(paragraphs[item.paragraph_index])
            if item.segment_index < len(segments):
                translated = "".join(node.text or "" for node in segments[item.segment_index])
        expected = [value for _placeholder, value in protect_engineering_text(item.text).tokens]
        if any(translated.count(value) < expected.count(value) for value in set(expected)):
            failures.append({
                "part": item.part,
                "paragraph": item.paragraph_index,
                "segment": item.segment_index,
            })
    return failures[:2000]


def compare_xlsx(source: Path, output: Path) -> dict[str, Any]:
    checks: list[dict[str, Any]] = []
    before = workbook_snapshot(source)
    after = workbook_snapshot(output)
    fields = {
        "sheet_order": "sheet_order",
        "sheet_states": "sheet_states",
        "formulas": "formulas",
        "formula_cached_values": "formula_values",
        "numbers_and_errors": "nontext_values",
        "merged_ranges": "merge_ranges",
        "workbook_relationships": "workbook_relationships",
        "worksheet_relationships": "worksheet_relationships",
        "defined_names": "named_ranges",
        "print_settings": "print_settings",
        "drawing_parts": "drawing_parts",
        "image_parts": "media_parts",
        "drawing_bytes": "drawing_part_digests",
        "image_bytes": "media_part_digests",
        "drawing_relationships": "drawing_relationship_digests",
        "worksheet_relationship_bytes": "worksheet_relationship_digests",
    }
    for name, field in fields.items():
        left, right = getattr(before, field), getattr(after, field)
        checks.append(_check(name, left == right, before_count=len(left), after_count=len(right)))
    before_parts, after_parts = _parts(source), _parts(output)
    checks.append(_check("package_parts", before_parts == after_parts,
                         before_count=len(before_parts), after_count=len(after_parts)))
    before_rels, after_rels = _relationships(source), _relationships(output)
    checks.append(_check("all_relationships", before_rels == after_rels,
                         before_count=len(before_rels), after_count=len(after_rels)))
    token_failures = _excel_token_mismatches(source, output)
    checks.append(_check("engineering_tokens", not token_failures,
                         mismatch_count=len(token_failures), locations=token_failures))
    return {
        "status": _aggregate(checks),
        "checks": checks,
        "counts": {
            "sheets": len(before.sheet_order),
            "formulas": len(before.formulas),
            "numbers_and_errors": len(before.nontext_values),
            "merged_ranges": sum(len(values) for _sheet, values in before.merge_ranges),
            "images": len(before.media_parts),
            "protected_token_mismatches": len(token_failures),
        },
    }


def compare_docx(source: Path, output: Path, *, expected_textboxes: int = EXPECTED_DOCX_TEXTBOXES) -> dict[str, Any]:
    before, after = scan_docx(source).snapshot, scan_docx(output).snapshot
    checks: list[dict[str, Any]] = []
    structural_fields = {
        "parts": "parts",
        "non_text_members": "non_text_member_hashes",
        "story_structure": "story_structure_hashes",
        "preserved_text": "preserved_text_hashes",
        "image_relationships": "image_relationships",
        "section_breaks": "section_break_count",
        "page_breaks": "page_break_count",
        "non_text_xml_nodes": "non_text_xml_node_count",
        "paragraphs": "paragraph_count",
        "runs": "run_count",
        "external_relationships": "external_relationship_count",
        "snapshot_textboxes": "textbox_count",
    }
    for name, field in structural_fields.items():
        left, right = getattr(before, field), getattr(after, field)
        detail = {"before": left, "after": right} if isinstance(left, int) else {
            "before_count": len(left), "after_count": len(right),
        }
        checks.append(_check(name, left == right, **detail))
    before_rels, after_rels = _relationships(source), _relationships(output)
    checks.append(_check("relationships", before_rels == after_rels,
                         before_count=len(before_rels), after_count=len(after_rels)))
    token_failures = _docx_token_mismatches(source, output)
    checks.append(_check("engineering_tokens", not token_failures,
                         mismatch_count=len(token_failures), locations=token_failures))
    source_boxes, output_boxes = textbox_counts(source), textbox_counts(output)
    expected_boxes = TextboxCounts(
        expected_textboxes,
        EXPECTED_DOCX_CHOICE_TEXTBOXES,
        EXPECTED_DOCX_FALLBACK_TEXTBOXES,
        EXPECTED_DOCX_LOGICAL_TEXTBOXES,
    )
    checks.append(_check(
        "alternate_textboxes",
        source_boxes == expected_boxes and output_boxes == expected_boxes,
        expected=asdict(expected_boxes), source=asdict(source_boxes), output=asdict(output_boxes),
    ))
    return {
        "status": _aggregate(checks),
        "checks": checks,
        "counts": {
            "parts": len(before.parts),
            "relationships": sum(len(values) for _part, values in before_rels),
            "textboxes": asdict(source_boxes),
            "images": len(before.image_relationships),
            "protected_token_mismatches": len(token_failures),
        },
    }


def _terminate_process(process: subprocess.Popen) -> None:
    try:
        os.killpg(process.pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        process.wait()


def _run_soffice(source: Path, output_dir: Path, soffice: str, timeout: int) -> Path:
    output_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="jcec-lo-") as temp_name:
        temp = Path(temp_name)
        profile, home, runtime_tmp = temp / "profile", temp / "home", temp / "tmp"
        for folder in (profile, home, runtime_tmp):
            folder.mkdir()
        env = dict(os.environ)
        env.update(HOME=str(home), TMPDIR=str(runtime_tmp))
        process = subprocess.Popen(
            [
                soffice, "--headless", "--nologo", "--nodefault", "--nolockcheck",
                f"-env:UserInstallation={profile.as_uri()}",
                "--convert-to", "pdf", "--outdir", str(output_dir), str(source),
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            start_new_session=True,
        )
        timed_out = False
        try:
            process.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
        finally:
            if process.poll() is None:
                _terminate_process(process)
        if timed_out:
            raise RuntimeError("LibreOffice 渲染超时")
        if process.returncode != 0:
            raise RuntimeError("LibreOffice 渲染失败")
    expected = output_dir / f"{source.stem}.pdf"
    if not expected.is_file() or expected.stat().st_size == 0:
        raise RuntimeError("LibreOffice 未生成有效 PDF")
    return expected


def _pdf_to_pngs(pdf: Path, destination: Path) -> int:
    import fitz

    destination.mkdir(parents=True, exist_ok=True)
    with fitz.open(pdf) as document:
        for index, page in enumerate(document):
            pixmap = page.get_pixmap(matrix=fitz.Matrix(2, 2), alpha=False)
            pixmap.save(destination / f"page-{index + 1:03d}.png")
        return document.page_count


def _single_sheet_copy(source: Path, destination: Path, sheet_index: int) -> None:
    with zipfile.ZipFile(source) as archive:
        members = [(info, archive.read(info)) for info in archive.infolist()]
    with zipfile.ZipFile(destination, "w") as archive:
        archive.comment = b""
        for info, payload in members:
            if info.filename == "xl/workbook.xml":
                root = ET.fromstring(payload, parser=ET.XMLParser(resolve_entities=False, no_network=True))
                sheets = root.findall(f".//{{{SS_NS}}}sheet")
                if not 0 <= sheet_index < len(sheets):
                    raise IndexError("sheet index out of range")
                for index, sheet in enumerate(sheets):
                    if index == sheet_index:
                        sheet.attrib.pop("state", None)
                    else:
                        sheet.set("state", "hidden")
                view = root.find(f".//{{{SS_NS}}}workbookView")
                if view is not None:
                    view.set("activeTab", str(sheet_index))
                payload = ET.tostring(root, xml_declaration=True, encoding="UTF-8", standalone=True)
            archive.writestr(info, payload)


def render_xlsx_sheets(source: Path, destination: Path, soffice: str) -> dict[str, Any]:
    sheet_names = workbook_snapshot(source).sheet_order
    sheet_count = len(sheet_names)
    pages = 0
    sheets = []
    destination.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="jcec-xlsx-render-") as temp_name:
        temp = Path(temp_name)
        for index in range(sheet_count):
            clone = temp / f"sheet-{index + 1:03d}.xlsx"
            _single_sheet_copy(source, clone, index)
            pdf_dir = temp / f"pdf-{index + 1:03d}"
            pdf = _run_soffice(clone, pdf_dir, soffice, RENDER_TIMEOUT_SECONDS)
            sheet_pages = _pdf_to_pngs(pdf, destination / f"sheet-{index + 1:03d}")
            pages += sheet_pages
            sheets.append({"index": index + 1, "name": sheet_names[index], "pages": sheet_pages})
    return {"status": "PASS", "sheet_count": sheet_count, "sheets": sheets, "pages": pages}


def render_docx(source: Path, destination: Path, soffice: str, *, keep_pngs: bool = True) -> int:
    with tempfile.TemporaryDirectory(prefix="jcec-docx-render-") as temp_name:
        pdf = _run_soffice(source, Path(temp_name) / "pdf", soffice, RENDER_TIMEOUT_SECONDS)
        if keep_pngs:
            return _pdf_to_pngs(pdf, destination)
        import fitz
        with fitz.open(pdf) as document:
            return document.page_count


def _quality_summary(path: Path, kind: str) -> dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return {"status": "FAIL", "reason": type(exc).__name__}
    decision = validate_quality_report(kind, payload)
    return {"kind": kind, **asdict(decision)}


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(1024 * 1024): digest.update(chunk)
    return digest.hexdigest()


def _atomic_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, path)
    finally:
        try:
            os.unlink(temp_name)
        except FileNotFoundError:
            pass


def _repair_root_report_from_canonical(output_dir: Path) -> None:
    manifest_path = output_dir / "render-check" / "manifest.json"
    root_path = output_dir / "golden-qa-report.json"
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        canonical = manifest["qa_report"]
        if not isinstance(canonical, dict) or canonical.get("render_run", {}).get("run_id") != manifest.get("run_id"):
            return
    except (OSError, json.JSONDecodeError, KeyError, TypeError):
        return
    try: current = json.loads(root_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError): current = {}
    current_run = current.get("render_run", {})
    if current_run.get("canonical_current") is False and current_run.get("canonical_run_id") == manifest["run_id"]:
        return
    if current_run.get("run_id") != manifest["run_id"]:
        _atomic_json(root_path, canonical)


def _run_locked(output_dir: Path, soffice: str = "soffice") -> dict[str, Any]:
    render_root = output_dir / "render-check"
    if output_dir.exists():
        recover_directory_publication(render_root)
        _repair_root_report_from_canonical(output_dir)
    binary = shutil.which(soffice)
    if not binary:
        raise RuntimeError("LibreOffice/soffice 不可用")
    render_stage = Path(tempfile.mkdtemp(prefix=".render-check-", dir=output_dir))
    try:
        try:
            previous_canonical_run_id = json.loads(
                (render_root / "manifest.json").read_text(encoding="utf-8")
            ).get("run_id")
        except (OSError, json.JSONDecodeError, AttributeError):
            previous_canonical_run_id = None
        run_id = uuid.uuid4().hex
        records = []
        render_complete = True
        rendered_pngs = 0
        for spec in SAMPLE_SPECS:
            output, report_path = output_dir / spec.output_name, output_dir / spec.report_name
            if not output.is_file() or not report_path.is_file():
                records.append({"label": spec.label, "status": "FAIL", "reason": "产物缺失"})
                render_complete = False
                continue
            structure = compare_xlsx(spec.source, output) if spec.kind == "xlsx" else compare_docx(spec.source, output)
            quality = _quality_summary(report_path, spec.kind)
            try:
                if spec.kind == "xlsx":
                    source_render = render_xlsx_sheets(
                        spec.source, render_stage / spec.label / "source", binary,
                    )
                    output_render = render_xlsx_sheets(
                        output, render_stage / spec.label / "output", binary,
                    )
                    same_pages = (
                        source_render["sheet_count"] == output_render["sheet_count"]
                        and source_render["sheets"] == output_render["sheets"]
                        and all(item["pages"] > 0 for item in source_render["sheets"])
                    )
                    render = {
                        "status": "PASS" if same_pages else "FAIL",
                        "source": source_render, "output": output_render,
                    }
                else:
                    source_pages = render_docx(
                        spec.source, render_stage / spec.label / "source", binary,
                    )
                    output_pages = render_docx(
                        output, render_stage / spec.label / "output", binary,
                    )
                    render = {
                        "status": "PASS" if source_pages == output_pages else "FAIL",
                        "source_pages": source_pages, "output_pages": output_pages,
                    }
            except Exception as exc:
                render = {"status": "FAIL", "reason": type(exc).__name__}
                render_complete = False
            if render["status"] == "FAIL":
                render_complete = False
            status = _aggregate((structure, quality, render))
            records.append({
                "label": spec.label, "status": status, "structure": structure,
                "translation_quality": quality, "render": render,
                "digests": {"source_sha256": _sha256(spec.source), "output_sha256": _sha256(output)},
            })
        canonical_current = render_complete
        if render_complete: rendered_pngs = len(list(render_stage.rglob("*.png")))
        manual_review = {
            "status": "WARN",
            "message": (
                "本次 PNG 已发布为当前 canonical；必须逐页人工/视觉复核。"
                if canonical_current else
                "本次渲染失败；保留的旧 canonical 不属于本次运行，不应据此复核本次结果。"
            ),
        }
        report = {
            "status": _aggregate((*records, manual_review)),
            "manual_visual_review": manual_review,
            "render_run": {
                "run_id": run_id, "canonical_current": canonical_current,
                "canonical_run_id": run_id if canonical_current else previous_canonical_run_id,
            },
            "samples": records,
            "counts": {
                "samples": len(records),
                "pass": sum(item["status"] == "PASS" for item in records),
                "warn": sum(item["status"] == "WARN" for item in records),
                "fail": sum(item["status"] == "FAIL" for item in records),
                "rendered_pngs": rendered_pngs,
            },
        }
        if render_complete:
            manifest = {
                "status": "PASS", "run_id": run_id, "canonical_current": True,
                "samples": [
                    {"label": item["label"], "render": item["render"], "digests": item["digests"]}
                    for item in records
                ],
                "qa_report": report,
            }
            _atomic_json(render_stage / "manifest.json", manifest)
            publish_directory(render_stage, render_root)
        _atomic_json(output_dir / "golden-qa-report.json", report)
        return report
    finally:
        if render_stage.exists():
            shutil.rmtree(render_stage)


def run(output_dir: Path, soffice: str = "soffice") -> dict[str, Any]:
    if not output_dir.parent.exists(): raise RuntimeError("输出父目录不存在")
    with artifact_lock(output_dir):
        return _run_locked(output_dir, soffice)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output_dir", nargs="?", type=Path, default=DEFAULT_OUTPUT_DIR)
    args = parser.parse_args(argv)
    try:
        report = run(args.output_dir.resolve())
    except Exception as exc:
        print(f"FAILED: {type(exc).__name__}", file=sys.stderr)
        return 1
    counts = report["counts"]
    print(
        f"{report['status']}: samples={counts['samples']} pass={counts['pass']} "
        f"warn={counts['warn']} fail={counts['fail']} png={counts['rendered_pngs']}"
    )
    print("视觉检查状态：WARN（必须逐页复核 PNG）")
    return 1 if report["status"] == "FAIL" else 0


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = [
    "compare_docx", "compare_xlsx", "load_workbook", "render_docx",
    "render_xlsx_sheets", "run",
]
