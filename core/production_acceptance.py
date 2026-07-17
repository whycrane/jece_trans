"""Deterministic machine-truth corpus for production-side model acceptance."""
from __future__ import annotations

import hashlib
import json
import logging
import random
import re
import statistics
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from difflib import SequenceMatcher
from pathlib import Path
from typing import Callable

import fitz

from core.document_quality import PublicationBlocked
from core.versioned_translation import TranslationIncomplete


@dataclass(frozen=True)
class AcceptanceCorpus:
    root: Path
    manifest_path: Path
    manifest: dict


@dataclass
class ServiceReadiness:
    ok: bool
    checks: dict

    def as_failed_result(self) -> "AcceptanceResult":
        now = datetime.now(timezone.utc).isoformat()
        return AcceptanceResult(
            "failed", "", now, now, {"services": self.checks}, {}, [], {},
        )


@dataclass
class AcceptanceRun:
    started_at: str
    finished_at: str
    documents: list[Path]
    metrics: dict
    public_fallbacks: list[dict]
    case_failures: list[dict] = field(default_factory=list)
    parsed_documents: list[Path] = field(default_factory=list)


@dataclass
class AcceptanceResult:
    status: str
    fingerprint: str
    started_at: str
    finished_at: str
    checks: dict
    metrics: dict
    fallbacks: list[dict]
    baseline: dict

    def to_dict(self) -> dict:
        return {
            "status": self.status, "fingerprint": self.fingerprint,
            "started_at": self.started_at, "finished_at": self.finished_at,
            "tested_at": self.finished_at, "checks": self.checks,
            "metrics": self.metrics, "fallbacks": self.fallbacks,
            "baseline": self.baseline, "error": "",
        }


async def run_acceptance(
    cfg: dict, work_dir: Path, *, pipeline=None,
) -> AcceptanceResult:
    pipeline = pipeline or run_acceptance_pipeline
    services = verify_required_capability_results(cfg)
    if not services.ok:
        return services.as_failed_result()
    corpus = build_acceptance_corpus(work_dir / "corpus", seed=20260715)
    outputs = await pipeline(corpus, work_dir / "runs", cfg)
    checks = compare_outputs_to_truth(outputs, corpus.manifest)
    checks["case_execution"] = _case_execution_check(outputs.case_failures)
    checks["services"] = {"ok": True, "details": services.checks}
    checks["artifacts"] = verify_all_manifests(outputs)
    checks["silent_fallbacks"] = verify_fallback_visibility(outputs)
    metrics = aggregate_runtime_metrics(outputs)
    baseline = make_or_compare_baseline(
        cfg, metrics, establish=all_required_checks_pass(checks),
    )
    checks["performance_regression"] = {
        "ok": bool(baseline.get("regression_ok", True)),
        "value": metrics.get("p95_ms", 0),
    }
    status = "passed" if all_required_checks_pass(checks) else "failed"
    return AcceptanceResult(
        status, acceptance_fingerprint(cfg, corpus.manifest),
        outputs.started_at, outputs.finished_at, checks, metrics,
        list(outputs.public_fallbacks), baseline,
    )


def verify_required_capability_results(cfg: dict) -> ServiceReadiness:
    import config_store
    from core.model_profiles import get_profile

    labels = {
        "translation_model": "翻译模型结构化翻译能力",
        "general_vision_model": "Qwen视觉读图与表格能力",
        "mineru_api": "MinerU PDF解析能力",
        "paddle_ocr_vl": "PaddleOCR-VL版面解析能力",
        "unlimited_ocr": "Unlimited-OCR单页与多页能力",
    }
    checks = {}
    for role, label in labels.items():
        profile = get_profile(role, cfg)
        view = config_store.service_test_view(role, profile)
        ok = bool(profile.get("enabled")) and view.get("status") == "connected"
        checks[role] = {
            "ok": ok,
            "message": f"{label}{'已通过' if ok else '未通过'}",
        }
    return ServiceReadiness(all(item["ok"] for item in checks.values()), checks)


async def run_acceptance_pipeline(
    corpus: AcceptanceCorpus, out_dir: Path, cfg: dict,
) -> AcceptanceRun:
    """Run the same production parser, translator, exporters and package builder."""
    started = datetime.now(timezone.utc).isoformat()
    out_dir.mkdir(parents=True, exist_ok=True)
    documents: list[Path] = []
    parsed_documents: list[Path] = []
    fallbacks: list[dict] = []
    durations: list[float] = []
    case_failures: list[dict] = []
    cases = dict(corpus.manifest["cases"])
    for index, descriptor in enumerate(corpus.manifest.get("variants") or []):
        if not isinstance(descriptor, dict) or not descriptor.get("path"):
            continue
        cases[f"variant_{index}_{descriptor.get('transform', 'input')}"] = {
            "path": descriptor["path"], "kind": "variant", "pages": 1,
        }
    for case_name, descriptor in cases.items():
        source = corpus.root / descriptor["path"]
        case_dir = out_dir / case_name
        tick = time.perf_counter()
        stage = "parse"

        def set_stage(value: str) -> None:
            nonlocal stage
            stage = value

        try:
            case_dir.mkdir(parents=True, exist_ok=True)
            case_fallbacks = await _execute_acceptance_case(
                source, case_dir, corpus.root.parent, cfg, set_stage,
            )
        except (
            TranslationIncomplete,
            PublicationBlocked,
            RuntimeError,
            ValueError,
            OSError,
        ) as err:
            failure = _public_case_failure(case_name, stage, err)
            case_failures.append(failure)
            logging.getLogger("uvicorn.error").warning(
                "自动验收案例失败 case=%s stage=%s type=%s reason=%s",
                failure["case"],
                failure["stage"],
                failure["type"],
                failure["reason"],
            )
            fallbacks.extend(_case_fallbacks_from_ir(case_dir))
        else:
            documents.append(case_dir)
            durations.append((time.perf_counter() - tick) * 1000)
            fallbacks.extend(case_fallbacks)
        if (case_dir / "locked_english_ir.json").is_file():
            parsed_documents.append(case_dir)
    finished = datetime.now(timezone.utc).isoformat()
    return AcceptanceRun(
        started,
        finished,
        documents,
        {"document_ms": durations, "package_count": len(documents)},
        fallbacks,
        case_failures,
        parsed_documents,
    )


async def _execute_acceptance_case(
    source: Path,
    case_dir: Path,
    source_root: Path,
    cfg: dict,
    set_stage: Callable[[str], None],
) -> list[dict]:
    from core.document_export import (
        export_bilingual_web, export_editable_docx, export_fixed_layout_pdf,
        export_reader_pdf,
    )
    from core.document_images import export_image_pairs
    from core.document_package import PackageInput, build_package
    from core.document_pipeline import build_document_ir
    from core.document_quality import evaluate_release
    from core.versioned_translation import translate_ir

    set_stage("parse")
    source_hash = hashlib.sha256(source.read_bytes()).hexdigest()
    ir = await build_document_ir(source, case_dir, source_hash, cfg)

    set_stage("translation")
    translated, _stats = await translate_ir(
        ir, raw_dir=case_dir / "raw_responses", cfg=cfg, glossary={},
    )
    translated.save(case_dir / "translated_ir.json")

    set_stage("export")
    layout = export_fixed_layout_pdf(translated, source, case_dir / "fixed.pdf")
    reader = export_reader_pdf(translated, case_dir / "reader.pdf", base_dir=case_dir)
    word = export_editable_docx(
        translated, case_dir / "translated.docx", base_dir=case_dir,
    )
    images = export_image_pairs(translated, case_dir / "images", base_dir=case_dir)
    web = export_bilingual_web(translated, case_dir / "web", base_dir=case_dir)
    artifacts = {
        "layout_pdf": layout.path,
        "reader_pdf": reader,
        "editable_docx": word,
        "images": images.image_map,
        "bilingual_web": web,
    }

    set_stage("quality")
    quality = evaluate_release(translated, required_artifacts=artifacts)

    set_stage("package")
    build_package(PackageInput(
        source_name=source.name,
        source_root=source_root,
        artifacts={"source": source, **artifacts},
        quality=quality,
        versions={"workflow": "production-acceptance"},
    ), case_dir / "package")
    return [{
        "service": event.service,
        "capability": event.capability,
        "fallback": event.fallback,
        "page": event.page,
    } for event in translated.fallback_events]


_PUBLIC_CASE_RULES = frozenset({
    "translation_failed",
    "numbers_changed",
    "tags_changed",
    "protected_tokens_missing",
    "quality_gate_failed",
    "pipeline_failed",
    "infrastructure_error",
})
_SAFE_CASE_PART = re.compile(r"[^A-Za-z0-9_.:-]+")
_CASE_STAGES = frozenset({"parse", "translation", "export", "quality", "package"})
_UNLOCKED_REASON = re.compile(
    r"^第\s*([0-9、]+)\s*页仍有无法锁定的英文内容"
)
_CORE_CASES = frozenset({
    "native_text",
    "multi_column",
    "table",
    "formula",
    "scan",
    "pid_labels",
    "flowchart",
    "large_drawing",
})
_ADVISORY_CASES = frozenset({"low_contrast", "rotated"})


def _is_advisory_case(case_name: str) -> bool:
    value = str(case_name or "")
    return value in _ADVISORY_CASES or value.startswith("variant_")


def _case_execution_check(failures: list[dict]) -> dict:
    items = list(failures)
    blocking = [
        item for item in items
        if not _is_advisory_case(str(item.get("case") or ""))
    ]
    advisory = [
        item for item in items
        if _is_advisory_case(str(item.get("case") or ""))
    ]
    return {
        "ok": not blocking,
        "failed_count": len(items),
        "blocking_count": len(blocking),
        "advisory_count": len(advisory),
        "blocking_items": blocking,
        "advisory_items": advisory,
        "items": items,
    }


def _case_fallbacks_from_ir(case_dir: Path) -> list[dict]:
    from core.document_ir import DocumentIR

    path = case_dir / "locked_english_ir.json"
    if not path.is_file():
        return []
    try:
        ir = DocumentIR.load(path)
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        return []
    return [{
        "service": event.service,
        "capability": event.capability,
        "fallback": event.fallback,
        "page": event.page,
    } for event in ir.fallback_events]


def _safe_case_name(value: object) -> str:
    return _SAFE_CASE_PART.sub("_", str(value or ""))[:64] or "unknown"


def _safe_unit_id(value: object) -> str:
    return _SAFE_CASE_PART.sub("_", str(value or ""))[:128]


def _safe_case_reason(stage: str, err: Exception) -> str:
    if isinstance(err, TranslationIncomplete):
        return "翻译单元未通过完整性校验"
    if isinstance(err, PublicationBlocked):
        return "质量门禁或结果包完整性检查未通过"
    if isinstance(err, OSError):
        return "验收文件读写失败（OSError）"
    raw = " ".join(str(err).split())
    match = _UNLOCKED_REASON.match(raw)
    if match:
        return f"第 {match.group(1)} 页仍有无法锁定的英文内容"
    if raw.startswith("MinerU 与 Unlimited-OCR 均未返回可用解析结果"):
        return "MinerU 与 Unlimited-OCR 均未返回可用解析结果"
    stage_label = {
        "parse": "解析",
        "translation": "翻译",
        "export": "导出",
        "quality": "质量校验",
        "package": "打包",
    }.get(stage, "案例")
    return f"{stage_label}流程失败（{type(err).__name__}）"


def _public_case_failure(case_name: str, stage: str, err: Exception) -> dict:
    unit_ids: list[str] = []
    rules: list[str]
    if isinstance(err, TranslationIncomplete):
        visible_ids = err.failed_ids[:10]
        unit_ids = [_safe_unit_id(value) for value in visible_ids]
        rules = [
            rule
            for unit_id in visible_ids
            for rule in err.failure_rules.get(unit_id, ("translation_failed",))
        ]
        error_type = "TranslationIncomplete"
    elif isinstance(err, PublicationBlocked):
        rules = ["quality_gate_failed"]
        error_type = "PublicationBlocked"
    elif isinstance(err, OSError):
        rules = ["infrastructure_error"]
        error_type = "OSError"
    elif isinstance(err, ValueError):
        rules = ["pipeline_failed"]
        error_type = "ValueError"
    else:
        rules = ["pipeline_failed"]
        error_type = "RuntimeError"
    safe_stage = stage if stage in _CASE_STAGES else "parse"
    return {
        "case": _safe_case_name(case_name),
        "stage": safe_stage,
        "type": error_type,
        "unit_ids": [value for value in unit_ids if value],
        "rules": list(dict.fromkeys(
            rule if rule in _PUBLIC_CASE_RULES else "quality_gate_failed"
            for rule in rules
        )),
        "reason": _safe_case_reason(safe_stage, err),
    }


def compare_outputs_to_truth(outputs: AcceptanceRun, manifest: dict) -> dict:
    truth = manifest["truth"]
    expected_by_case: dict[str, list[dict]] = {}
    for item in truth["source_blocks"]:
        expected_by_case.setdefault(item["case"], []).append(item)
    scores: list[float] = []
    order_scores: list[float] = []
    found_tokens: set[str] = set()
    table_ok = False
    blank_pages = sum(
        1
        for directory in outputs.documents
        if not _is_advisory_case(directory.name)
        and not (directory / "locked_english_ir.json").is_file()
    )
    parsed_documents = outputs.parsed_documents or outputs.documents
    for directory in parsed_documents:
        if _is_advisory_case(directory.name):
            continue
        ir_path = directory / "locked_english_ir.json"
        if not ir_path.is_file():
            continue
        from core.document_ir import DocumentIR
        ir = DocumentIR.load(ir_path)
        recognized = " ".join(block.source_content for block in ir.blocks if block.source_content)
        expected = " ".join(item["text"] for item in expected_by_case.get(directory.name, []))
        if expected:
            scores.append(SequenceMatcher(None, _canonical(expected), _canonical(recognized)).ratio())
            expected_ids = [item["id"] for item in expected_by_case[directory.name]]
            # IDs differ between parsers; compare normalized text as an ordered subsequence.
            expected_texts = [_canonical(item["text"]) for item in expected_by_case[directory.name]]
            actual_texts = [_canonical(block.source_content) for block in sorted(ir.blocks, key=lambda item: item.order)]
            cursor = 0
            matched = 0
            for expected_text in expected_texts:
                while cursor < len(actual_texts):
                    actual = actual_texts[cursor]
                    cursor += 1
                    if expected_text and expected_text in actual:
                        matched += 1
                        break
            order_scores.append(matched / len(expected_ids) if expected_ids else 1.0)
        for token in truth["protected_tokens"]:
            if token in recognized:
                found_tokens.add(token)
        if directory.name == "table":
            expected_grid = truth["table_grids"]["table"]
            table_ok = any(block.structured_content.get("rows") == expected_grid for block in ir.blocks)
    source_accuracy = sum(scores) / len(scores) if scores else 0.0
    order_accuracy = sum(order_scores) / len(order_scores) if order_scores else 0.0
    token_rate = len(found_tokens) / len(truth["protected_tokens"]) if truth["protected_tokens"] else 1.0
    thresholds = manifest["thresholds"]
    return {
        "source_character_accuracy": {"ok": source_accuracy >= thresholds["source_character_accuracy"], "value": source_accuracy},
        "reading_order_accuracy": {"ok": order_accuracy >= thresholds["reading_order_accuracy"], "value": order_accuracy},
        "table_structure_accuracy": {"ok": table_ok, "value": 1.0 if table_ok else 0.0},
        "protected_token_retention": {"ok": token_rate >= thresholds["protected_token_retention"], "value": token_rate},
        "blank_result_pages": {"ok": blank_pages <= thresholds["blank_result_pages"], "value": blank_pages},
    }


def verify_all_manifests(outputs: AcceptanceRun) -> dict:
    from core.document_package import verify_manifest, verify_zip_against_manifest

    blocking_failures = []
    advisory_failures = []
    for directory in outputs.documents:
        manifest = directory / "package" / "manifest.json"
        zips = list((directory / "package").glob("*翻译结果包.zip"))
        if not verify_manifest(manifest).ok or len(zips) != 1 or not verify_zip_against_manifest(zips[0], manifest).ok:
            target = (
                advisory_failures
                if _is_advisory_case(directory.name)
                else blocking_failures
            )
            target.append(directory.name)
    return {
        "ok": not blocking_failures,
        "failed_documents": blocking_failures,
        "advisory_failed_documents": advisory_failures,
    }


def verify_fallback_visibility(outputs: AcceptanceRun) -> dict:
    required = {"service", "capability", "fallback"}
    invalid = [index for index, event in enumerate(outputs.public_fallbacks) if not required <= set(event)]
    return {"ok": not invalid, "invalid_indexes": invalid, "count": len(outputs.public_fallbacks)}


def aggregate_runtime_metrics(outputs: AcceptanceRun) -> dict:
    values = [float(value) for value in outputs.metrics.get("document_ms", []) if isinstance(value, (int, float))]
    if not values:
        return {key: value for key, value in outputs.metrics.items() if isinstance(value, (int, float))}
    ordered = sorted(values)
    p95_index = min(len(ordered) - 1, max(0, int(round((len(ordered) - 1) * 0.95))))
    return {
        "document_count": len(values), "median_ms": statistics.median(values),
        "p95_ms": ordered[p95_index], "max_ms": max(values),
        "observations_ms": values,
    }


def all_required_checks_pass(checks: dict) -> bool:
    def ok(value):
        if isinstance(value, dict) and "ok" in value:
            return bool(value["ok"])
        if isinstance(value, dict):
            return all(ok(item) for item in value.values())
        return True
    return all(ok(value) for value in checks.values())


def acceptance_fingerprint(cfg: dict, manifest: dict) -> str:
    import config_store
    # workflow_fingerprint includes the corpus generator hash and fixed seed;
    # this keeps state checks cheap while invalidating every corpus change.
    return config_store.workflow_fingerprint(cfg)


def make_or_compare_baseline(
    cfg: dict, metrics: dict, *, establish: bool = True,
) -> dict:
    stored = cfg.get("production_acceptance") if isinstance(cfg.get("production_acceptance"), dict) else {}
    previous = stored.get("baseline") if stored.get("status") == "passed" and isinstance(stored.get("baseline"), dict) else {}
    observations = [float(value) for value in metrics.get("observations_ms", []) if isinstance(value, (int, float))]
    if previous:
        upper = float((previous.get("document_ms") or {}).get("upper_bound", float("inf")))
        return {**previous, "regression_ok": float(metrics.get("p95_ms", 0)) <= upper}
    if not establish or not observations:
        return {}
    median = statistics.median(observations)
    deviations = [abs(value - median) for value in observations]
    mad = statistics.median(deviations)
    upper = median + 3 * mad if mad else max(observations)
    return {"document_ms": {"median": median, "mad": mad, "upper_bound": upper}, "regression_ok": True}


def _canonical(value: str) -> str:
    return " ".join(str(value or "").casefold().split())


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
