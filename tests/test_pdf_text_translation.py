import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from core.document_ir import BlockIR, DocumentIR, PageIR
import core.pdf_text_translation as pdf_translation
from core.translation_scope import IMAGE_ONLY_SKIPPED_PAGE


def _cfg(concurrency=3):
    return {
        "use_mock": False,
        "model_profiles": {
            "translation_model": {"enabled": True, "concurrency": concurrency},
        },
    }


def _ir(*blocks):
    return DocumentIR(
        "mineru", "1", "hash", 2,
        pages=[PageIR(0, 612, 792), PageIR(1, 612, 792)],
        blocks=list(blocks),
    )


class TextOnlyFake:
    def __init__(self, fail_text=""):
        self.calls = []
        self.batch_calls = []
        self.fail_text = fail_text

    def _translate(self, text):
        replacements = {
            "Pump": "泵",
            "station": "站",
            "Valve": "阀门",
            "pressure": "压力",
            "Figure": "图",
            "caption": "标题",
            "footnote": "脚注",
            "Page one": "第一页",
            "Page zero": "第零页",
            " title": "标题",
            " body": "正文",
            " at ": " 位于 ",
            "Table value": "表格值",
            "Broken unit": "损坏单元",
            "Good unit": "正常单元",
        }
        out = text
        for source, target in replacements.items():
            out = out.replace(source, target)
        return out

    async def translate_batch(self, items, prompt="", **kwargs):
        self.batch_calls.append((dict(items), prompt, kwargs))
        if self.fail_text and any(self.fail_text in text for text in items.values()):
            raise RuntimeError("batch model failed")
        result = {key: self._translate(text) for key, text in items.items()}
        raw_cb = kwargs.get("raw_cb")
        if raw_cb:
            raw_cb(json.dumps(result, ensure_ascii=False))
        return result

    async def translate_text(self, text, prompt="", **kwargs):
        self.calls.append((text, prompt, kwargs))
        if self.fail_text and self.fail_text in text:
            raise RuntimeError("model failed")
        out = self._translate(text)
        raw_cb = kwargs.get("raw_cb")
        if raw_cb:
            raw_cb(out)
        return out


def test_translate_pdf_ir_batches_stable_ids_and_preserves_tokens(monkeypatch):
    fake = TextOnlyFake()
    monkeypatch.setattr(pdf_translation, "llm", fake)
    ir = _ir(
        BlockIR("p0-b0", "paragraph", 0, 0, [0, 0, 1, 1], source_content="Pump P-101 at 1.6 MPa"),
        BlockIR(
            "p1-t0", "table", 1, 0, [0, 0, 1, 1],
            structured_content={"rows": [["Table value", "P-101"], ["Valve pressure", "1.6 MPa"]]},
        ),
    )

    translated, stats = asyncio.run(pdf_translation.translate_pdf_ir(ir, cfg=_cfg()))

    assert translated.blocks[0].translation == "泵 P-101 位于 1.6 MPa"
    rows = translated.blocks[1].structured_content["translated_rows"]
    assert rows == [["表格值", "P-101"], ["阀门 压力", "1.6 MPa"]]
    assert stats["total"] == 5
    assert stats["failed"] == 0
    assert stats["untranslated"] == 0
    assert stats["batch_count"] == 1
    assert stats["cross_page_groups"] == 0
    assert len(fake.batch_calls) == 1
    assert "列标题" in fake.batch_calls[0][1]
    assert "当前行" in fake.batch_calls[0][1]
    assert fake.calls == []


def test_cross_page_diagnostics_describe_accepted_and_rejected_neighbors():
    tail = BlockIR(
        "tail", "paragraph", 0, 0, [80, 820, 900, 980], source_content="Continue",
    )
    head = BlockIR(
        "head", "paragraph", 1, 0, [82, 40, 900, 180], source_content="on next page",
    )
    ended = BlockIR(
        "ended", "paragraph", 3, 0, [82, 40, 900, 180], source_content="Finished.",
    )

    report = pdf_translation.cross_page_candidates(_ir(tail, head, ended))

    assert report == [
        {
            "left_id": "tail", "right_id": "head", "left_page": 1,
            "right_page": 2, "accepted": True,
            "reason": "adjacent_pages_open_sentence_geometry",
            "left_text": "Continue", "right_text": "on next page",
        },
        {
            "left_id": "head", "right_id": "ended", "left_page": 2,
            "right_page": 4, "accepted": False, "reason": "not_adjacent_pages",
            "left_text": "on next page", "right_text": "Finished.",
        },
    ]


def test_batch_prompt_marks_cross_page_continuation(monkeypatch):
    fake = TextOnlyFake()
    monkeypatch.setattr(pdf_translation, "llm", fake)
    ir = _ir(
        BlockIR(
            "p0-tail", "paragraph", 0, 0, [80, 820, 900, 980],
            source_content="The operator shall ensure all isolation",
        ),
        BlockIR(
            "p1-head", "paragraph", 1, 0, [82, 40, 900, 180],
            source_content="valves are open before starting the Pump station.",
        ),
    )

    _translated, stats = asyncio.run(pdf_translation.translate_pdf_ir(ir, cfg=_cfg()))

    assert stats["cross_page_groups"] == 1
    assert len(fake.batch_calls) == 1
    prompt = fake.batch_calls[0][1]
    assert "跨页下文" in prompt
    assert "跨页上文" in prompt
    assert "每个 ID 的返回键必须保持独立" in prompt


def test_one_failed_unit_keeps_source_and_other_units_continue(monkeypatch):
    fake = TextOnlyFake(fail_text="Broken unit")
    monkeypatch.setattr(pdf_translation, "llm", fake)
    ir = _ir(
        BlockIR("bad", "paragraph", 0, 0, [0, 0, 1, 1], source_content="Broken unit"),
        BlockIR("good", "paragraph", 0, 1, [0, 0, 1, 1], source_content="Good unit"),
    )

    translated, stats = asyncio.run(pdf_translation.translate_pdf_ir(ir, cfg=_cfg()))

    assert translated.blocks[0].translation == "Broken unit"
    assert translated.blocks[0].translation_status == "warning"
    assert "翻译失败，已保留原文" in translated.blocks[0].warnings
    assert translated.blocks[1].translation == "正常单元"
    assert stats["failed_units"] == [{
        "id": "bad", "issues": ["translation_failed"],
        "reason": "translation_model:RuntimeError",
    }]
    assert stats["untranslated_units"] == ["bad"]
    assert stats["partial_delivery"] is True
    assert any("未得到可靠译文" in value for value in translated.warnings)


def test_figure_caption_and_footnote_translate_but_unparsed_page_skips_calls(monkeypatch):
    fake = TextOnlyFake()
    context_inputs = []

    async def capture_task_context(units, _glossary, _cfg):
        context_inputs.append(dict(units))
        return "", {
            "domain": {"prompt_profile": "化工通用工程", "confidence": 0.0},
            "term_plan": {"term_count": 0, "conflict_count": 0},
        }

    monkeypatch.setattr(pdf_translation, "llm", fake)
    monkeypatch.setattr(
        pdf_translation,
        "build_task_translation_context",
        capture_task_context,
    )
    normal = BlockIR(
        "fig", "figure", 0, 0, [0, 0, 1, 1],
        structured_content={"caption": ["Figure caption"], "footnote": ["Figure footnote"]},
    )
    fallback = BlockIR(
        "fallback", "figure", 1, 0, [0, 0, 1, 1],
        structured_content={"unparsed_page": True, "caption": ["Page one failed"]},
    )

    translated, stats = asyncio.run(pdf_translation.translate_pdf_ir(_ir(normal, fallback), cfg=_cfg()))

    assert translated.blocks[0].structured_content["translated_caption"] == ["图 标题"]
    assert translated.blocks[0].structured_content["translated_footnote"] == ["图 脚注"]
    assert translated.blocks[1].structured_content["caption"] == ["Page one failed"]
    assert "translated_caption" not in translated.blocks[1].structured_content
    assert context_inputs == [{
        "fig:caption:0": "Figure caption",
        "fig:footnote:0": "Figure footnote",
    }]
    assert len(fake.batch_calls) == 1
    assert all(
        "Page one failed" not in source
        for payload, _prompt, _kwargs in fake.batch_calls
        for source in payload.values()
    )
    assert fake.calls == []
    assert stats["total"] == 2
    assert stats["failed"] == 0


def test_model_payload_uses_shared_allowlist_and_skips_image_only_ocr(monkeypatch):
    fake = TextOnlyFake()
    monkeypatch.setattr(pdf_translation, "llm", fake)
    ir = _ir(
        BlockIR(
            "body",
            "paragraph",
            0,
            0,
            [0, 0, 1, 1],
            source_content="Pump body",
        ),
        BlockIR(
            "figure",
            "figure",
            0,
            1,
            [0, 0, 1, 1],
            source_content="FIGURE INTERNAL VISUAL TEXT",
            structured_content={
                "caption": ["Figure caption"],
                "footnote": ["Figure footnote"],
                "labels": [{"text": "INLET"}],
                "analysis": "pump-diagram analysis",
            },
        ),
        BlockIR(
            "image-ocr",
            "paragraph",
            1,
            0,
            [0, 0, 1, 1],
            source_content="OCR-like pump diagram",
        ),
    )
    ir.pages[1].translation_disposition = IMAGE_ONLY_SKIPPED_PAGE

    translated, stats = asyncio.run(
        pdf_translation.translate_pdf_ir(ir, cfg=_cfg())
    )

    assert len(fake.batch_calls) == 1
    payload = fake.batch_calls[0][0]
    assert payload == {
        "body": "Pump body",
        "figure:caption:0": "Figure caption",
        "figure:footnote:0": "Figure footnote",
    }
    assert "INLET" not in payload.values()
    assert "pump-diagram analysis" not in payload.values()
    prompts = [prompt for _payload, prompt, _kwargs in fake.batch_calls]
    assert any("Pump body" in prompt for prompt in prompts)
    assert all("OCR-like pump diagram" not in prompt for prompt in prompts)
    assert all("FIGURE INTERNAL VISUAL TEXT" not in prompt for prompt in prompts)
    assert all("INLET" not in prompt for prompt in prompts)
    assert all("pump-diagram analysis" not in prompt for prompt in prompts)
    assert fake.calls == []
    assert translated.blocks[2].translation == ""
    assert stats["total"] == 3


def test_split_source_sentence_packing_and_hard_split():
    assert pdf_translation.split_source("One. Two three. ABCDEFG", 10) == [
        "One.", "Two three.", "ABCDEFG",
    ]
    assert pdf_translation.split_source("ABCDEFG", 3) == ["ABC", "DEF", "G"]
    assert pdf_translation.split_source("  ", 3) == []


def test_page_context_uses_neighbor_suffix_and_prefix_only():
    previous = "P" * 220
    following = "N" * 220
    current = BlockIR("table", "table", 1, 1, [0, 0, 1, 1], structured_content={"rows": [["Pump"]]})
    ir = _ir(
        BlockIR("prev", "paragraph", 1, 0, [0, 0, 1, 1], source_content=previous),
        current,
        BlockIR("next", "title", 1, 2, [0, 0, 1, 1], source_content=following),
    )

    context = pdf_translation.page_context(ir, current)

    assert previous[-200:] in context
    assert following[:200] in context
    assert "只用于消歧" in context


def test_raw_reply_files_are_version_local_and_deterministic(monkeypatch, tmp_path):
    fake = TextOnlyFake()
    monkeypatch.setattr(pdf_translation, "llm", fake)
    block = BlockIR("unit/with spaces", "paragraph", 0, 0, [0, 0, 1, 1], source_content="Pump station")

    asyncio.run(pdf_translation.translate_pdf_ir(_ir(block), raw_dir=tmp_path, cfg=_cfg()))

    files = list(tmp_path.glob("translation-batch-*.txt"))
    assert len(files) == 1
    assert json.loads(files[0].read_text(encoding="utf-8")) == {
        "unit/with spaces": "泵 站",
    }


def test_translate_pdf_ir_writes_version_local_cross_page_diagnostics(monkeypatch, tmp_path):
    fake = TextOnlyFake()
    monkeypatch.setattr(pdf_translation, "llm", fake)
    ir = _ir(
        BlockIR("tail", "paragraph", 0, 0, [80, 820, 900, 980], source_content="Pump"),
        BlockIR("head", "paragraph", 1, 0, [82, 40, 900, 180], source_content="station"),
    )

    asyncio.run(pdf_translation.translate_pdf_ir(ir, raw_dir=tmp_path, cfg=_cfg()))

    report = json.loads((tmp_path / "cross_page_candidates.json").read_text(encoding="utf-8"))
    assert report["schema_version"] == 1
    assert report["candidates"][0]["accepted"] is True
    assert report["candidates"][0]["left_id"] == "tail"
    assert len(fake.batch_calls) == 1


def test_cancellation_during_assignment_propagates(monkeypatch):
    fake = TextOnlyFake()
    monkeypatch.setattr(pdf_translation, "llm", fake)
    checks = 0

    def cancelled():
        nonlocal checks
        checks += 1
        return checks >= 3

    ir = _ir(
        BlockIR("one", "paragraph", 0, 0, [0, 0, 1, 1], source_content="Pump station"),
        BlockIR("two", "paragraph", 0, 1, [0, 0, 1, 1], source_content="Valve pressure"),
    )

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(pdf_translation.translate_pdf_ir(ir, cancelled=cancelled, cfg=_cfg()))


def test_forced_chunk_boundary_never_splits_or_loses_protected_token(monkeypatch):
    class BoundaryFake:
        def __init__(self):
            self.calls = []

        async def translate_text(self, text, _prompt="", **_kwargs):
            self.calls.append(text)
            return text.replace("AAAA", "设备").replace("Pump", "泵")

    fake = BoundaryFake()
    monkeypatch.setattr(pdf_translation, "llm", fake)
    monkeypatch.setattr(pdf_translation, "settings", SimpleNamespace(doc_chunk_chars=8))
    ir = _ir(BlockIR(
        "token-boundary", "paragraph", 0, 0, [0, 0, 1, 1],
        source_content="AAAA P-101 Pump",
    ))

    translated, stats = asyncio.run(pdf_translation.translate_pdf_ir(ir, cfg=_cfg()))

    assert translated.blocks[0].translation == "设备 P-101 泵"
    assert translated.blocks[0].translation.count("P-101") == 1
    assert stats["failed"] == 0
    assert any("⟦KEEP_0000⟧" in call for call in fake.calls)


@pytest.mark.parametrize("mode", ["duplicate", "reorder"])
def test_corrupted_placeholder_sequence_falls_back_to_locked_source(
    monkeypatch, mode,
):
    class CorruptingFake:
        async def translate_text(self, text, _prompt="", **_kwargs):
            if mode == "duplicate":
                return "泵 ⟦KEEP_0000⟧ ⟦KEEP_0000⟧，压力 ⟦KEEP_0001⟧"
            return "泵 ⟦KEEP_0001⟧，压力 ⟦KEEP_0000⟧"

    monkeypatch.setattr(pdf_translation, "llm", CorruptingFake())
    source = "Pump P-101 at 1.6 MPa"
    ir = _ir(BlockIR(
        "protected-order", "paragraph", 0, 0, [0, 0, 1, 1],
        source_content=source,
    ))

    translated, stats = asyncio.run(pdf_translation.translate_pdf_ir(ir, cfg=_cfg()))

    assert translated.blocks[0].translation == source
    assert translated.blocks[0].translation_status == "warning"
    assert "翻译失败，已保留原文" in translated.blocks[0].warnings
    assert stats["untranslated_units"] == ["protected-order"]
    assert stats["failed_units"][0]["reason"] == "translation_model:quality_gate"


def test_non_chinese_or_empty_model_reply_falls_back_to_source(
    monkeypatch,
):
    class MixedReplyFake:
        async def translate_text(self, text, _prompt="", **_kwargs):
            return "" if "Empty reply" in text else "Pump station"

    monkeypatch.setattr(pdf_translation, "llm", MixedReplyFake())
    ir = _ir(
        BlockIR("english", "paragraph", 0, 0, [0, 0, 1, 1], source_content="Pump station"),
        BlockIR("empty", "paragraph", 0, 1, [0, 0, 1, 1], source_content="Empty reply"),
    )

    translated, stats = asyncio.run(pdf_translation.translate_pdf_ir(ir, cfg=_cfg()))

    assert translated.blocks[0].translation == "Pump station"
    assert "翻译失败，已保留原文" in translated.blocks[0].warnings
    assert translated.blocks[1].translation == "Empty reply"
    assert "翻译失败，已保留原文" in translated.blocks[1].warnings
    assert stats["untranslated_units"] == ["english", "empty"]
    assert stats["review_units"] == []


def test_cancellation_stops_calls_waiting_for_role_limit(monkeypatch):
    state = {"cancelled": False}

    class CancellingFake:
        def __init__(self):
            self.calls = 0

        async def translate_text(self, text, _prompt="", **_kwargs):
            self.calls += 1
            state["cancelled"] = True
            return "泵站"

    fake = CancellingFake()
    monkeypatch.setattr(pdf_translation, "llm", fake)
    ir = _ir(
        BlockIR("one", "paragraph", 0, 0, [0, 0, 1, 1], source_content="Pump station"),
        BlockIR("two", "paragraph", 0, 1, [0, 0, 1, 1], source_content="Pump station"),
    )

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(pdf_translation.translate_pdf_ir(
            ir,
            cancelled=lambda: state["cancelled"],
            cfg=_cfg(concurrency=1),
        ))

    assert fake.calls == 1


def test_cancellation_after_progress_callback_propagates(monkeypatch):
    fake = TextOnlyFake()
    monkeypatch.setattr(pdf_translation, "llm", fake)
    state = {"cancelled": False}

    async def progress(_stage, _done, _total):
        state["cancelled"] = True

    ir = _ir(BlockIR(
        "one", "paragraph", 0, 0, [0, 0, 1, 1], source_content="Pump station",
    ))

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(pdf_translation.translate_pdf_ir(
            ir,
            progress=progress,
            cancelled=lambda: state["cancelled"],
            cfg=_cfg(),
        ))
