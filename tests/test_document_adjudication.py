import asyncio

import fitz
import pytest

import core.document_adjudication as adjudication
from core.document_adjudication import adjudicate_document, assert_lockable
from core.document_ir import (
    BlockCandidate,
    BlockIR,
    ConflictRecord,
    DocumentIR,
)


def _source_pdf(path):
    pdf = fitz.open()
    pdf.new_page(width=100, height=100).insert_text((10, 20), "FV-101 OPEN")
    pdf.save(path)
    pdf.close()
    return path


def _conflicted_ir(block_type="paragraph"):
    return DocumentIR(
        "four-model-fusion",
        "1",
        "hash",
        1,
        blocks=[BlockIR(
            "b1",
            block_type,
            0,
            0,
            [0, 0, 1000, 1000],
            source_content="FV-101 OPEN",
            locked=False,
            confidence_level="low",
            candidates=[
                BlockCandidate("mineru", "FV-101 OPEN", [0, 0, 1000, 1000]),
                BlockCandidate("unlimited_ocr", "FV-107 OPEN", []),
            ],
        )],
        conflicts=[ConflictRecord(
            "b1", "protected_token", ["mineru", "unlimited_ocr"], "open"
        )],
    )


def test_high_confidence_blocks_do_not_call_enhancers(monkeypatch):
    ir = DocumentIR("four-model-fusion", "1", "hash", 1, blocks=[
        BlockIR(
            "b1", "paragraph", 0, 0, [0, 0, 1, 1],
            source_content="Pump", locked=True, confidence_level="high",
        )
    ])

    async def forbidden(*args, **kwargs):
        raise AssertionError("高置信块不应调用增强模型")

    monkeypatch.setattr(adjudication, "paddle_region", forbidden)
    monkeypatch.setattr(adjudication, "vision_adjudicate", forbidden)
    result = asyncio.run(adjudicate_document(ir, None, None, cfg={}))

    assert result.blocks[0].locked is True


def test_retired_visual_profile_cannot_activate_adjudication(monkeypatch, tmp_path):
    ir = _conflicted_ir()
    calls = []

    async def invalid(*args, **kwargs):
        calls.append("vision")
        return {
            "candidate": "invented",
            "corrected_text": "NEW TEXT",
            "reason": "guess",
            "evidence": [],
        }

    monkeypatch.setattr(adjudication, "vision_adjudicate", invalid)
    result = asyncio.run(adjudicate_document(
        ir,
        _source_pdf(tmp_path / "source.pdf"),
        tmp_path,
        {"model_profiles": {"vision_review_model": {
            "enabled": True, "base_url": "http://vision/v1", "model": "qwen3.6",
        }}},
    ))

    assert result.blocks[0].confidence_level == "low"
    assert result.blocks[0].source_content != "NEW TEXT"
    assert result.blocks[0].locked is False
    assert calls == []
    assert result.fallback_events == []


def test_retired_visual_profile_cannot_lock_a_conflicted_block(monkeypatch, tmp_path):
    ir = _conflicted_ir()
    calls = []

    async def choose(*args, **kwargs):
        calls.append("vision")
        return {
            "candidate": "c0",
            "corrected_text": "FV-101 OPEN",
            "reason": "visible characters",
            "evidence": ["crop"],
            "confidence": "high",
        }

    monkeypatch.setattr(adjudication, "vision_adjudicate", choose)
    result = asyncio.run(adjudicate_document(
        ir,
        _source_pdf(tmp_path / "source.pdf"),
        tmp_path,
        {"model_profiles": {"vision_review_model": {
            "enabled": True, "base_url": "http://vision/v1", "model": "qwen3.6",
        }}},
    ))

    assert result.blocks[0].source_content == "FV-101 OPEN"
    assert result.blocks[0].final_source == ""
    assert result.blocks[0].locked is False
    assert result.conflicts[0].status == "open"
    assert calls == []


def test_retired_ocr_and_visual_profiles_cannot_activate_table_enhancement(monkeypatch, tmp_path):
    ir = _conflicted_ir("table")
    calls = []

    async def paddle(*args, **kwargs):
        calls.append("paddle")
        return {"data": {"rows": [["FV-101", "OPEN"]]}, "raw": "table"}

    async def qwen(*args, **kwargs):
        calls.append("qwen")
        return {"candidate": "c2", "corrected_text": "FV-101 | OPEN", "reason": "table", "evidence": []}

    monkeypatch.setattr(adjudication, "paddle_region", paddle)
    monkeypatch.setattr(adjudication, "vision_adjudicate", qwen)
    cfg = {"model_profiles": {
        "paddle_ocr_vl": {"enabled": True, "base_url": "http://paddle", "model": ""},
        "vision_review_model": {"enabled": True, "base_url": "http://vision/v1", "model": "qwen3.6"},
    }}

    result = asyncio.run(adjudicate_document(
        ir, _source_pdf(tmp_path / "source.pdf"), tmp_path, cfg,
    ))

    assert calls == []
    assert result.blocks[0].locked is False


def test_assert_lockable_rejects_empty_failed_block():
    ir = DocumentIR("four-model-fusion", "1", "hash", 1, blocks=[
        BlockIR(
            "b1", "paragraph", 0, 0, [0, 0, 1, 1],
            source_content="", locked=False, confidence_level="failed",
        )
    ])

    with pytest.raises(RuntimeError, match="第 1 页"):
        assert_lockable(ir)


def test_restricted_recovery_marks_single_source_as_low_confidence():
    ir = DocumentIR("four-model-fusion", "1", "hash", 1, blocks=[
        BlockIR(
            "b1", "paragraph", 0, 0, [0, 0, 1, 1],
            source_content="FV-101 OPEN", locked=False, confidence_level="low",
            candidates=[BlockCandidate("unlimited_ocr", "FV-101 OPEN")],
        )
    ])

    result = asyncio.run(adjudicate_document(
        ir, None, None,
        cfg={"four_model_workflow": {
            "restricted_recovery": True, "qwen_adjudication": False,
        }},
    ))

    assert result.blocks[0].locked is True
    assert result.blocks[0].confidence_level == "low"
    assert "仅有一个识别来源" in result.blocks[0].warnings[0]
    assert result.fallback_events[0].capability == "单一来源恢复"
