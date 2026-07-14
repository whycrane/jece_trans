from __future__ import annotations

import json
import socket
import zipfile
from pathlib import Path

import pytest
from docx import Document
from openpyxl import Workbook

from scripts import qa_engineering_outputs as qa
from scripts import translate_engineering_samples as translate


def test_private_endpoint_rejects_public_literal_and_public_dns():
    with pytest.raises(translate.PreflightBlocked, match="公网"):
        translate.validate_private_endpoint("https://8.8.8.8/v1")

    def public_dns(_host, _port, *, type):
        assert type == socket.SOCK_STREAM
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("203.0.113.9", 443))]

    with pytest.raises(translate.PreflightBlocked, match="公网"):
        translate.validate_private_endpoint("https://models.internal/v1", resolver=public_dns)


def test_private_endpoint_accepts_loopback_rfc1918_and_ula():
    for url in (
        "http://127.0.0.1:8000/v1",
        "http://10.20.30.40/v1",
        "http://172.16.5.8/v1",
        "http://192.168.1.9/v1",
        "http://[fd00::1]:8000/v1",
    ):
        result = translate.validate_private_endpoint(url)
        assert result.address_class in {"loopback", "private"}


def test_preflight_rejects_mock_before_network_or_output(tmp_path: Path, monkeypatch):
    source = tmp_path / "source.xlsx"
    source.write_bytes(b"input")
    monkeypatch.setattr(translate, "SAMPLE_SPECS", (
        translate.SampleSpec("one", source, "out.xlsx", "report.json", "xlsx"),
    ))
    monkeypatch.setattr(translate.config_store, "get", lambda: {
        "use_mock": True,
        "model_profiles": {},
    })
    with pytest.raises(translate.PreflightBlocked, match="mock"):
        translate.preflight(tmp_path / "outputs")
    assert not (tmp_path / "outputs").exists()


def test_main_classifies_private_model_runtime_failure_as_blocked(monkeypatch, capsys):
    def unavailable(_coroutine):
        _coroutine.close()
        raise RuntimeError("sensitive endpoint detail")

    monkeypatch.setattr(translate.asyncio, "run", unavailable)
    assert translate.main() == 2
    captured = capsys.readouterr()
    assert "BLOCKED" in captured.err
    assert "sensitive" not in captured.err


def _xlsx(path: Path) -> None:
    book = Workbook()
    sheet = book.active
    sheet.title = "SheetA"
    sheet["A1"] = "Flow at FI-101 is 12 MPa"
    sheet["A2"] = 12
    sheet["A3"] = "=A2*2"
    sheet.merge_cells("A4:B4")
    book.save(path)


def test_excel_qa_detects_formula_change_and_protected_token_loss(tmp_path: Path):
    source = tmp_path / "source.xlsx"
    output = tmp_path / "output.xlsx"
    _xlsx(source)
    _xlsx(output)

    clean = qa.compare_xlsx(source, output)
    assert clean["status"] == "PASS"
    assert clean["counts"]["protected_token_mismatches"] == 0

    book = qa.load_workbook(output, data_only=False)
    sheet = book["SheetA"]
    sheet["A1"] = "流量为 12 MPa"
    sheet["A3"] = "=A2*3"
    book.save(output)
    failed = qa.compare_xlsx(source, output)
    assert failed["status"] == "FAIL"
    failed_names = {item["name"] for item in failed["checks"] if item["status"] == "FAIL"}
    assert {"formulas", "engineering_tokens"} <= failed_names
    assert all("Flow at" not in json.dumps(item, ensure_ascii=False) for item in failed["checks"])


def test_docx_qa_reports_expected_and_actual_textboxes(tmp_path: Path):
    source = tmp_path / "source.docx"
    output = tmp_path / "output.docx"
    Document().save(source)
    output.write_bytes(source.read_bytes())

    result = qa.compare_docx(source, output, expected_textboxes=42)
    assert result["status"] == "WARN"
    textbox = next(item for item in result["checks"] if item["name"] == "expected_textboxes")
    assert textbox["expected"] == 42 and textbox["actual"] == 0

    with zipfile.ZipFile(output) as archive:
        members = [(info, archive.read(info)) for info in archive.infolist()]
    with zipfile.ZipFile(output, "w") as archive:
        for info, payload in members:
            if info.filename == "word/_rels/document.xml.rels":
                payload = payload.replace(b"styles.xml", b"numbering.xml")
            archive.writestr(info, payload)
    failed = qa.compare_docx(source, output, expected_textboxes=42)
    assert failed["status"] == "FAIL"
    assert any(item["name"] == "relationships" and item["status"] == "FAIL" for item in failed["checks"])
