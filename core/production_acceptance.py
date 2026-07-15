"""Deterministic machine-truth corpus for production-side model acceptance."""
from __future__ import annotations

import hashlib
import json
import random
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

import fitz


@dataclass(frozen=True)
class AcceptanceCorpus:
    root: Path
    manifest_path: Path
    manifest: dict


def build_acceptance_corpus(root: Path, *, seed: int = 20260715) -> AcceptanceCorpus:
    root = Path(root)
    if root.exists() and any(root.iterdir()):
        raise ValueError("验收语料目录必须为空")
    cases_dir = root / "cases"
    variants_dir = root / "variants"
    cases_dir.mkdir(parents=True, exist_ok=True)
    variants_dir.mkdir(parents=True, exist_ok=True)
    rng = random.Random(seed)
    source_blocks: list[dict] = []
    reading_order: list[str] = []
    regions: dict[str, list[dict]] = {}
    cases: dict[str, dict] = {}

    def add_case(name: str, width: float, height: float, draw: Callable, *, kind="native"):
        path = cases_dir / f"{name}.pdf"
        doc = fitz.open()
        page = doc.new_page(width=width, height=height)
        draw(page)
        _save_pdf(doc, path)
        cases[name] = {"path": path.relative_to(root).as_posix(), "kind": kind, "pages": 1}
        return path

    add_case("native_text", 595, 842, lambda page: _native_text(page, source_blocks, reading_order))
    add_case("multi_column", 595, 842, lambda page: _multi_column(page, source_blocks, reading_order))
    add_case("table", 595, 842, lambda page: _table(page, source_blocks, reading_order))
    add_case("formula", 595, 842, lambda page: _formula(page, source_blocks, reading_order))
    scan_path = cases_dir / "scan.pdf"
    _scan_pdf(scan_path, "SCANNED OPERATING INSTRUCTION\nFV-101 12.5 MPa", dpi=180)
    cases["scan"] = {"path": scan_path.relative_to(root).as_posix(), "kind": "scan", "pages": 1}
    source_blocks.append({"id": "scan-1", "case": "scan", "text": "SCANNED OPERATING INSTRUCTION FV-101 12.5 MPa", "bbox": [70, 100, 520, 210]})
    reading_order.append("scan-1")
    add_case("pid_labels", 842, 595, lambda page: _pid(page, source_blocks, reading_order, regions))
    add_case("flowchart", 595, 842, lambda page: _flowchart(page, source_blocks, reading_order, regions))
    add_case("low_contrast", 595, 842, lambda page: _low_contrast(page, source_blocks, reading_order))
    add_case("rotated", 595, 842, lambda page: _rotated(page, source_blocks, reading_order))
    add_case("large_drawing", 1684, 1191, lambda page: _large_drawing(page, source_blocks, reading_order, regions))

    blur_path = variants_dir / "blur.pdf"
    add_variant_blur(blur_path)
    noise_path = variants_dir / "scan-noise.pdf"
    add_variant_noise(noise_path, rng)
    dpi_path = variants_dir / "dpi.pdf"
    add_variant_dpi(dpi_path)
    variants = [
        {"transform": "rotation", "path": cases["rotated"]["path"], "degrees": 90},
        {"transform": "blur", "path": blur_path.relative_to(root).as_posix(), "radius": 1.5},
        {"transform": "low_contrast", "path": cases["low_contrast"]["path"], "contrast": 0.28},
        {"transform": "scan_noise", "path": noise_path.relative_to(root).as_posix(), "seed": seed},
        {"transform": "dpi", "path": dpi_path.relative_to(root).as_posix(), "values": [72, 150, 300]},
    ]
    manifest = {
        "schema_version": 1,
        "seed": seed,
        "corpus_sha256": "",
        "cases": cases,
        "truth": {
            "source_blocks": source_blocks,
            "reading_order": reading_order,
            "table_grids": {
                "table": [
                    ["Tag", "Description", "Set point"],
                    ["FV-101", "Flow control valve", "12.5 MPa"],
                ],
            },
            "protected_tokens": ["FV-101", "12.5", "MPa", "GB 150-2011", "P-101A"],
            "regions": regions,
        },
        "variants": variants,
        "thresholds": {
            "protected_token_retention": 1.0,
            "blank_result_pages": 0,
            "required_artifacts_ready": 1.0,
            "silent_fallbacks": 0,
            "source_character_accuracy": 0.97,
            "reading_order_accuracy": 0.95,
            "table_structure_accuracy": 0.95,
        },
    }
    manifest["corpus_sha256"] = _corpus_hash(root, manifest)
    manifest_path = root / "manifest.json"
    manifest_path.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8",
    )
    return AcceptanceCorpus(root, manifest_path, manifest)


def _save_pdf(doc: fitz.Document, path: Path) -> None:
    doc.set_metadata({
        "title": "JCEC ProTrans Acceptance Corpus", "author": "JCEC",
        "creationDate": "D:20260715000000+00'00'", "modDate": "D:20260715000000+00'00'",
    })
    doc.save(path, garbage=4, deflate=True, no_new_id=True)
    doc.close()


def _block(page, case, block_id, text, rect, blocks, order, *, size=11, color=(0, 0, 0), rotate=0):
    page.insert_textbox(fitz.Rect(rect), text, fontname="helv", fontsize=size, color=color, rotate=rotate)
    blocks.append({"id": block_id, "case": case, "text": " ".join(text.split()), "bbox": list(rect)})
    order.append(block_id)


def _native_text(page, blocks, order):
    _block(page, "native_text", "native-1", "OPERATING INSTRUCTION", [55, 60, 540, 90], blocks, order, size=18)
    _block(page, "native_text", "native-2", "Flow control valve FV-101 shall open at 12.5 MPa.", [55, 115, 540, 160], blocks, order)
    _block(page, "native_text", "native-3", "Design standard: GB 150-2011.", [55, 175, 540, 215], blocks, order)


def _multi_column(page, blocks, order):
    _block(page, "multi_column", "columns-title", "PROCESS DESCRIPTION", [45, 45, 550, 75], blocks, order, size=16)
    _block(page, "multi_column", "columns-left-1", "Feed enters pump P-101A before heating.", [45, 100, 270, 165], blocks, order)
    _block(page, "multi_column", "columns-left-2", "The design flow is 25 m3/h.", [45, 180, 270, 235], blocks, order)
    _block(page, "multi_column", "columns-right-1", "Product leaves through FV-101.", [320, 100, 550, 165], blocks, order)
    _block(page, "multi_column", "columns-right-2", "Normal pressure is 12.5 MPa.", [320, 180, 550, 235], blocks, order)


def _table(page, blocks, order):
    x = [55, 170, 420, 540]
    y = [90, 130, 175]
    for value in x:
        page.draw_line((value, y[0]), (value, y[-1]), width=0.8)
    for value in y:
        page.draw_line((x[0], value), (x[-1], value), width=0.8)
    rows = [["Tag", "Description", "Set point"], ["FV-101", "Flow control valve", "12.5 MPa"]]
    for ri, row in enumerate(rows):
        for ci, text in enumerate(row):
            page.insert_text((x[ci] + 6, y[ri] + 25), text, fontsize=9)
    blocks.append({"id": "table-1", "case": "table", "text": " | ".join(sum(rows, [])), "bbox": [x[0], y[0], x[-1], y[-1]]})
    order.append("table-1")


def _formula(page, blocks, order):
    _block(page, "formula", "formula-1", "Q = C x A x sqrt(2 x DeltaP / rho)", [55, 95, 540, 135], blocks, order, size=13)
    _block(page, "formula", "formula-2", "Q = 12.5 m3/h; DeltaP = 0.35 MPa", [55, 150, 540, 190], blocks, order)


def _pid(page, blocks, order, regions):
    page.draw_line((70, 290), (770, 290), width=2)
    page.draw_circle((210, 290), 35, width=1.5)
    page.draw_circle((580, 290), 32, width=1.5)
    page.draw_line((420, 250), (420, 330), width=1.5)
    _block(page, "pid_labels", "pid-1", "P-101A", [175, 335, 250, 360], blocks, order)
    _block(page, "pid_labels", "pid-2", "FV-101", [390, 215, 470, 240], blocks, order)
    _block(page, "pid_labels", "pid-3", "FEED 12.5 MPa", [75, 245, 180, 270], blocks, order, size=9)
    regions["pid_labels"] = [{"kind": "equipment", "bbox": [175, 250, 245, 325]}, {"kind": "valve", "bbox": [395, 245, 445, 335]}]


def _flowchart(page, blocks, order, regions):
    boxes = [(160, 100, 430, 155), (160, 230, 430, 285), (160, 360, 430, 415)]
    labels = ["Receive feed", "Check pressure 12.5 MPa", "Open FV-101"]
    for index, (rect, text) in enumerate(zip(boxes, labels), start=1):
        page.draw_rect(fitz.Rect(rect), width=1)
        _block(page, "flowchart", f"flow-{index}", text, [rect[0] + 10, rect[1] + 15, rect[2] - 10, rect[3] - 5], blocks, order)
        if index < len(boxes):
            page.draw_line(((rect[0] + rect[2]) / 2, rect[3]), ((rect[0] + rect[2]) / 2, boxes[index][1]), width=1)
    regions["flowchart"] = [{"kind": "step", "bbox": list(rect)} for rect in boxes]


def _low_contrast(page, blocks, order):
    _block(page, "low_contrast", "contrast-1", "LOW CONTRAST SCAN FV-101", [55, 110, 540, 155], blocks, order, size=13, color=(0.68, 0.68, 0.68))


def _rotated(page, blocks, order):
    _block(page, "rotated", "rotated-1", "ROTATED EQUIPMENT LABEL P-101A", [90, 180, 140, 650], blocks, order, size=12, rotate=90)


def _large_drawing(page, blocks, order, regions):
    for x in range(80, 1600, 140):
        page.draw_line((x, 80), (x, 1100), color=(0.75, 0.75, 0.75), width=0.3)
    for y in range(80, 1100, 120):
        page.draw_line((80, y), (1600, y), color=(0.75, 0.75, 0.75), width=0.3)
    _block(page, "large_drawing", "drawing-1", "LARGE P&ID AREA FV-101 / P-101A", [120, 120, 900, 165], blocks, order, size=16)
    regions["large_drawing"] = [{"kind": "drawing", "bbox": [80, 80, 1600, 1100]}]


def _scan_pdf(path: Path, text: str, dpi: int) -> None:
    native = fitz.open(); page = native.new_page(width=595, height=842)
    page.insert_textbox(fitz.Rect(70, 100, 525, 220), text, fontsize=16, fontname="helv")
    pix = page.get_pixmap(dpi=dpi, alpha=False)
    scan = fitz.open(); out = scan.new_page(width=595, height=842)
    out.insert_image(out.rect, pixmap=pix)
    native.close(); _save_pdf(scan, path)


def add_variant_blur(path: Path) -> None:
    doc = fitz.open(); page = doc.new_page(width=595, height=842)
    for dx, dy in ((-1, 0), (1, 0), (0, -1), (0, 1), (0, 0)):
        page.insert_text((70 + dx, 130 + dy), "BLURRED FV-101 12.5 MPa", fontsize=15, color=(0.45, 0.45, 0.45))
    _save_pdf(doc, path)


def add_variant_noise(path: Path, rng: random.Random) -> None:
    doc = fitz.open(); page = doc.new_page(width=595, height=842)
    page.insert_text((70, 130), "NOISY SCAN FV-101", fontsize=15)
    for _ in range(900):
        x, y = rng.uniform(0, 595), rng.uniform(0, 842)
        shade = rng.uniform(0.55, 0.9)
        page.draw_circle((x, y), rng.uniform(0.15, 0.65), color=(shade, shade, shade), fill=(shade, shade, shade), width=0.1)
    _save_pdf(doc, path)


def add_variant_dpi(path: Path) -> None:
    source = fitz.open(); base = source.new_page(width=595, height=842)
    base.insert_text((70, 130), "DPI VARIANT FV-101", fontsize=15)
    output = fitz.open()
    for dpi in (72, 150, 300):
        pix = base.get_pixmap(dpi=dpi, alpha=False)
        page = output.new_page(width=595, height=842)
        page.insert_image(page.rect, pixmap=pix)
    source.close(); _save_pdf(output, path)


def _corpus_hash(root: Path, manifest: dict) -> str:
    digest = hashlib.sha256()
    safe_manifest = dict(manifest)
    safe_manifest["corpus_sha256"] = ""
    digest.update(json.dumps(safe_manifest, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode())
    for path in sorted(item for item in root.rglob("*") if item.is_file()):
        digest.update(path.relative_to(root).as_posix().encode())
        digest.update(b"\0")
        digest.update(path.read_bytes())
    return digest.hexdigest()
