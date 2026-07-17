import asyncio

import fitz
import httpx
import pytest

import core.document_sources as sources_module
from core.document_ir import DocumentIR, PageProfile
from core.document_sources import collect_primary_sources, plan_unlimited_groups


def test_unlimited_groups_use_density_budget_not_fixed_page_count():
    profiles = [
        PageProfile(0, "native_text", 200, 0.1),
        PageProfile(1, "native_text", 9000, 0.1),
        PageProfile(2, "scan", 0, 1.0),
        PageProfile(3, "native_text", 100, 0.0),
    ]

    assert plan_unlimited_groups(profiles, budget=10000) == [[0], [1], [2, 3]]


def test_primary_sources_start_in_parallel(tmp_path, monkeypatch):
    started = set()
    both_started = asyncio.Event()

    async def mineru(*args, **kwargs):
        started.add("mineru")
        if len(started) == 2:
            both_started.set()
        await asyncio.wait_for(both_started.wait(), 0.2)
        return DocumentIR("mineru", "1", "hash", 0)

    async def unlimited(*args, **kwargs):
        started.add("unlimited")
        if len(started) == 2:
            both_started.set()
        await asyncio.wait_for(both_started.wait(), 0.2)
        return [{"pages": [0], "text": "Pump P-101", "raw_ref": "raw_responses/u.json"}]

    monkeypatch.setattr(sources_module, "parse_document", mineru)
    monkeypatch.setattr(sources_module, "_collect_unlimited", unlimited)

    result = asyncio.run(collect_primary_sources(
        tmp_path / "source.pdf", tmp_path, "hash", {}, [],
    ))

    assert result.mineru is not None
    assert result.unlimited[0]["pages"] == [0]


def test_primary_source_failure_records_actual_fallback(tmp_path, monkeypatch):
    async def mineru(*args, **kwargs):
        raise RuntimeError("service unavailable")

    async def unlimited(*args, **kwargs):
        return [{"pages": [0], "text": "Pump P-101", "raw_ref": "raw_responses/u.json"}]

    monkeypatch.setattr(sources_module, "parse_document", mineru)
    monkeypatch.setattr(sources_module, "_collect_unlimited", unlimited)

    result = asyncio.run(collect_primary_sources(
        tmp_path / "source.pdf", tmp_path, "hash", {}, [],
    ))

    assert result.failures[0].service == "MinerU"
    assert result.failures[0].fallback == "Unlimited-OCR + PyMuPDF几何"
    assert "调用失败" in result.failures[0].message


def test_primary_source_failure_records_type_when_exception_message_is_empty(
    tmp_path, monkeypatch,
):
    async def mineru(*args, **kwargs):
        raise httpx.ReadTimeout("")

    async def unlimited(*args, **kwargs):
        return [{"pages": [0], "text": "Pump P-101", "raw_ref": "raw_responses/u.json"}]

    monkeypatch.setattr(sources_module, "parse_document", mineru)
    monkeypatch.setattr(sources_module, "_collect_unlimited", unlimited)

    result = asyncio.run(collect_primary_sources(
        tmp_path / "source.pdf", tmp_path, "hash", {}, [],
    ))

    message = result.failures[0].message
    assert "ReadTimeout" in message
    assert not message.endswith("：")


def test_both_primary_sources_failed_stops_parsing(tmp_path, monkeypatch):
    async def failed(*args, **kwargs):
        raise RuntimeError("offline")

    monkeypatch.setattr(sources_module, "parse_document", failed)
    monkeypatch.setattr(sources_module, "_collect_unlimited", failed)

    with pytest.raises(RuntimeError, match="均未返回"):
        asyncio.run(collect_primary_sources(
            tmp_path / "source.pdf", tmp_path, "hash", {}, [],
        ))


def test_collect_unlimited_renders_300_dpi_and_saves_relative_raw_ref(tmp_path, monkeypatch):
    source = tmp_path / "source.pdf"
    pdf = fitz.open()
    pdf.new_page(width=72, height=72).insert_text((5, 20), "Pump")
    pdf.save(source)
    pdf.close()
    seen = {}

    async def unlimited(images, cfg):
        pix = fitz.Pixmap(images[0])
        seen["size"] = (pix.width, pix.height)
        return {"text": "Pump", "raw": "<|ref|>Pump<|/ref|>", "pages": 1}

    monkeypatch.setattr(sources_module, "unlimited_pages", unlimited)
    profiles = [PageProfile(0, "native_text", 4, 0.0)]

    groups = asyncio.run(sources_module._collect_unlimited(
        source, tmp_path / "unlimited", {}, profiles,
    ))

    assert seen["size"] == (300, 300)
    assert groups[0]["raw_ref"].startswith("raw_responses/")
    assert (tmp_path / "unlimited" / groups[0]["raw_ref"]).is_file()
