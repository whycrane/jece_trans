"""Strict, privacy-safe validation of engineering translator quality reports."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping


@dataclass(frozen=True)
class QualityDecision:
    status: str
    failed_units: int
    structural_change_count: int
    residual_count: int
    term_issue_count: int
    low_confidence_count: int


def _count(value: Any) -> int | None:
    return value if type(value) is int and value >= 0 else None


def _empty_list(value: Any) -> bool:
    return isinstance(value, list) and not value


def validate_quality_report(kind: str, report: Mapping[str, Any]) -> QualityDecision:
    if not isinstance(report, Mapping):
        return QualityDecision("FAIL", -1, -1, -1, -1, -1)
    render = report.get("render_check")
    render_ok = (
        isinstance(render, Mapping) and render.get("status") == "ok"
        and type(render.get("pages")) is int and render["pages"] > 0
    )
    structural = report.get("structural_changes")
    structural_ok = _empty_list(structural)
    if kind == "xlsx":
        failed = _count(report.get("failed_cells"))
        formula = _count(report.get("formula_changes"))
        residual_values = report.get("english_residual_cells")
        term_values = report.get("term_issues")
        low_values = report.get("low_confidence_cells")
        low = _count(report.get("low_confidence_cell_count"))
        required_ok = (
            failed == 0 and formula == 0 and structural_ok and render_ok
            and _empty_list(residual_values) and _empty_list(term_values)
            and isinstance(low_values, list) and low is not None and len(low_values) <= low
        )
        residual_count = len(residual_values) if isinstance(residual_values, list) else -1
        term_count = len(term_values) if isinstance(term_values, list) else -1
    elif kind == "docx":
        failed = _count(report.get("failed_segments"))
        residual_count = _count(report.get("english_residual_paragraph_count"))
        term_count = _count(report.get("term_issue_count"))
        low = _count(report.get("low_confidence_paragraph_count"))
        before, after = report.get("textboxes_before"), report.get("textboxes_after")
        boxes_ok = type(before) is int and type(after) is int and before >= 0 and before == after
        required_ok = (
            failed == 0 and residual_count == 0 and term_count == 0
            and low is not None and structural_ok and render_ok and boxes_ok
        )
    else:
        return QualityDecision("FAIL", -1, -1, -1, -1, -1)
    if not required_ok:
        status = "FAIL"
    else:
        status = "WARN" if low else "PASS"
    return QualityDecision(
        status,
        failed if failed is not None else -1,
        len(structural) if isinstance(structural, list) else -1,
        residual_count if isinstance(residual_count, int) else -1,
        term_count if isinstance(term_count, int) else -1,
        low if low is not None else -1,
    )
