from __future__ import annotations

import asyncio
from pathlib import Path

from openpyxl import Workbook

import core.engineering_excel_translator as translator
from core.ooxml_excel import scan_workbook, workbook_snapshot


def _workbook(path: Path) -> None:
    book = Workbook()
    sheet = book.active
    sheet.title = "Data"
    sheet["A1"] = "Maximum flow FI-120"
    sheet["A2"] = "Cooling Water"
    sheet["B2"] = "=SUM(1,2)"
    sheet.merge_cells("A4:B4")
    sheet["A4"] = "Drawing No. ETIC-B-1400-10"
    book.save(path)


def test_excel_fast_path_uses_only_translation_model_and_preserves_structure(tmp_path, monkeypatch):
    source, output = tmp_path / "source.xlsx", tmp_path / "translated.xlsx"
    _workbook(source)
    before = workbook_snapshot(source)
    calls = []

    class FakeLLM:
        async def translate_engineering_batch(self, items, _prompt="", *, cfg=None):
            calls.append((dict(items), cfg))
            return [
                (key, value.replace("Maximum flow", "最大流量").replace("Cooling Water", "循环水").replace("Drawing No.", "图号"))
                for key, value in items.items()
            ]

    cfg = {
        "use_mock": False,
        "model_profiles": {
            "translation_model": {
                "enabled": True, "base_url": "http://translation/v1",
                "api_key": "secret", "model": "multimodal",
            },
            "engineering_context_model": {
                "enabled": True, "base_url": "http://retired/v1", "model": "retired",
            },
        },
    }
    monkeypatch.setattr(translator, "llm", FakeLLM())
    monkeypatch.setattr(translator.config_store, "get", lambda: cfg)

    result = asyncio.run(translator.translate_engineering_excel(source, output, batch_size=50))

    assert len(calls) == 1
    assert calls[0][1] is cfg
    assert result.report["structural_changes"] == []
    assert "domain" not in result.report and "term_plan" not in result.report
    assert workbook_snapshot(output) == before
    values = {(item.sheet_name, item.cell_ref): item.text for item in scan_workbook(output).items}
    assert values[("Data", "A1")] == "最大流量 FI-120"
    assert values[("Data", "A2")] == "循环水"


def test_excel_fast_path_retries_invalid_batch_per_stable_cell_id(tmp_path):
    source, output = tmp_path / "source.xlsx", tmp_path / "translated.xlsx"
    _workbook(source)
    calls = []

    class FakeServices:
        async def translate_batch(self, items):
            calls.append(tuple(items))
            if len(items) > 1:
                return []
            key, value = next(iter(items.items()))
            return [(key, value.replace("Cooling Water", "循环水").replace("Maximum flow", "最大流量"))]

    result = asyncio.run(translator.translate_engineering_excel(
        source, output, services=FakeServices(), batch_size=50, max_retries=2,
    ))

    assert len(calls) > 1
    assert result.report["failed_cells"] == 0
    assert result.report["translated_cells"] == 2


def test_engineering_excel_ui_and_upload_api_have_no_domain_override():
    root = Path(__file__).resolve().parents[1]
    assert "domain_override" not in (root / "engineering_excel_api.py").read_text(encoding="utf-8")
    assert "domain-override" not in (root / "web/templates/engineering_excel.html").read_text(encoding="utf-8")
    assert "domain_override" not in (root / "web/static/engineering_excel.js").read_text(encoding="utf-8")
