from __future__ import annotations

import asyncio
import json
import stat
import threading
from pathlib import Path

import pytest

import core.content_list_translation as content_list_translation
from core.content_list_translation import translate_content_list
from pdf_trans.errors import TranslationContentError


class FakeTranslator:
    def __init__(self, translations: dict[str, object]):
        self.translations = translations
        self.received: list[str] = []

    def translate(self, text: str, *, response_format=None) -> str:
        self.received.append(text)
        if response_format is not None:
            request = json.loads(text)
            return json.dumps(
                {
                    "cells": [
                        {
                            "cell_id": cell["cell_id"],
                            "translated_text": self.translations.get(
                                cell["text"], f"中译：{cell['text']}"
                            ),
                        }
                        for cell in request["cells"]
                    ]
                },
                ensure_ascii=False,
            )
        result = self.translations.get(text, f"中译：{text}")
        if isinstance(result, BaseException):
            raise result
        assert isinstance(result, str)
        return result


def _write(path: Path, items: list[dict]) -> None:
    path.write_text(json.dumps(items, ensure_ascii=False), encoding="utf-8")


def _read(path: Path) -> list[dict]:
    return json.loads(path.read_text(encoding="utf-8"))


def _source_items() -> list[dict]:
    return [
        {
            "source_id": "title-1",
            "type": "text",
            "text": "System Overview",
            "text_level": 1,
            "source_anchor": {"story_part": "word/document.xml", "paragraph_index": 0},
            "translatable": True,
        },
        {
            "source_id": "text-1",
            "type": "text",
            "text": "Pressure is $p = 1.0\\,MPa$.",
            "source_anchor": {"story_part": "word/document.xml", "paragraph_index": 1},
            "translatable": True,
        },
        {
            "source_id": "marker-1",
            "type": "text",
            "text": "FC-101",
            "source_anchor": {"story_part": "word/document.xml", "paragraph_index": 2},
            "translatable": False,
        },
        {
            "source_id": "table-1",
            "type": "table",
            "table_body": "<table><tbody><tr><td>Flow rate</td><td>$Q$</td></tr></tbody></table>",
            "rows": [
                {
                    "source_id": "row-1",
                    "cells": [
                        {
                            "source_id": "cell-1", "text": "Flow rate",
                            "source_anchor": {"cell": 0}, "translatable": True,
                            "writeback_safe": True,
                        },
                        {
                            "source_id": "cell-2", "text": "$Q$",
                            "source_anchor": {"cell": 1}, "translatable": False,
                            "writeback_safe": False,
                        },
                    ],
                }
            ],
            "source_anchor": {"story_part": "word/document.xml", "table_index": 0},
            "translatable": True,
        },
        {
            "source_id": "image-1",
            "type": "image",
            "image_ref": "assets/private-figure.png",
            "image_caption": ["Pump curve"],
            "image_footnote": ["See FC-101"],
            "source_anchor": {"relationship_id": "rId7"},
            "translatable": False,
        },
        {
            "source_id": "equation-1",
            "type": "equation",
            "equation": "E = mc^2",
            "source_anchor": {"equation_index": 0},
            "translatable": False,
        },
        {"source_id": "other-1", "type": "drawing", "opaque": {"keep": True}},
    ]


def test_translates_eligible_content_and_preserves_local_structure(tmp_path: Path):
    source = tmp_path / "content_list.json"
    output = tmp_path / "translated_content_list.json"
    original = _source_items()
    _write(source, original)
    translator = FakeTranslator(
        {
            "System Overview": "系统概述",
            "Pressure is ⟪PDFTRANS_FORMULA": "unreachable",
            "Flow rate": "流量",
            "Pump curve": "泵曲线",
            "See FC-101": "见 FC-101",
        }
    )

    result = translate_content_list(
        source,
        output,
        translator=translator,
        concurrency=1,
        max_retries=1,
    )

    translated = _read(output)
    assert result.source_path == source
    assert result.translated_path == output
    assert result.stats.total_count == len(original)
    assert result.stats.equation_count == 1
    assert result.stats.table_count == 1
    assert result.stats.skipped_count == 4
    assert translated[0]["translated_text"] == "系统概述"
    assert translated[0]["translation_status"] == "success"
    assert translated[0]["source_id"] == original[0]["source_id"]
    assert translated[0]["source_anchor"] == original[0]["source_anchor"]
    assert translated[1]["translation_status"] == "success"
    assert "$p = 1.0\\,MPa$" in translated[1]["translated_text"]
    assert translated[2]["translation_status"] == "skipped"
    assert translated[2]["translated_text"] is None
    assert translated[3]["rows"] == original[3]["rows"]
    assert translated[3]["translated_table_body"].count("<td>") == 2
    assert "$Q$" in translated[3]["translated_table_body"]
    assert translated[4]["image_ref"] == "assets/private-figure.png"
    assert translated[4]["translated_image_caption"] == ["泵曲线"]
    assert translated[4]["translated_image_footnote"] == ["中译：See FC-101"]
    assert translated[4]["auxiliary_translation"]["image_caption"][0]["translation_status"] == "success"
    assert translated[5]["equation"] == original[5]["equation"]
    assert translated[5]["translation_status"] == "skipped"
    assert translated[6]["opaque"] == original[6]["opaque"]
    assert translated[6]["translation_status"] == "skipped"
    assert "FC-101" not in translator.received
    assert "assets/private-figure.png" not in "\n".join(translator.received)


def test_partial_failures_are_safe_and_auxiliary_slots_stay_aligned(tmp_path: Path):
    source = tmp_path / "content_list.json"
    output = tmp_path / "translated_content_list.json"
    items = _source_items()
    items[0]["text"] = "Will fail"
    items[4]["image_caption"] = ["Good caption", "Bad caption"]
    _write(source, items)
    translator = FakeTranslator(
        {"Will fail": RuntimeError("api_key=very-secret Will fail"), "Good caption": "好标题", "Bad caption": RuntimeError("timeout")}
    )

    result = translate_content_list(
        source, output, translator=translator, concurrency=1, max_retries=1
    )

    translated = _read(output)
    failed = translated[0]
    assert failed["translation_status"] == "failed"
    assert failed["translated_text"] is None
    assert len(failed["translation_error"]) <= 160
    assert "very-secret" not in failed["translation_error"]
    image = translated[4]
    assert image["translated_image_caption"] == ["好标题", None]
    assert [entry["translation_status"] for entry in image["auxiliary_translation"]["image_caption"]] == ["success", "failed"]
    assert result.stats.failed_count >= 2


def test_success_cannot_echo_source_text_and_unknown_status_is_normalized(tmp_path: Path):
    source = tmp_path / "content_list.json"
    output = tmp_path / "translated_content_list.json"
    items = _source_items()
    items[-1]["translation_status"] = {"not": "a status"}
    items[1]["text"] = "Echo source"
    _write(source, items)

    translate_content_list(
        source,
        output,
        translator=FakeTranslator({"System Overview": "系统概述", "Echo source": "Echo source"}),
        concurrency=1,
        max_retries=1,
    )

    translated = _read(output)
    assert translated[0]["translation_status"] == "success"
    assert translated[1]["translation_status"] == "failed"
    assert translated[1]["translated_text"] is None
    assert "原文" in translated[1]["translation_error"]
    assert translated[-1]["translation_status"] == "unknown"


def test_stale_source_translation_results_are_never_published_for_inactive_items(tmp_path: Path):
    source = tmp_path / "content_list.json"
    output = tmp_path / "translated_content_list.json"
    items = _source_items()
    for item in items[2:]:
        item.update(
            {
                "translation_status": "success",
                "translated_text": "LEAKED SOURCE TRANSLATION",
                "translation_error": "api_key=source-secret",
            }
        )
    items[4]["translated_image_caption"] = ["LEAKED SOURCE TRANSLATION"]
    items[4]["auxiliary_translation"] = {
        "image_caption": [{"translation_status": "success", "translation_error": None}]
    }
    _write(source, items)

    translate_content_list(
        source,
        output,
        translator=FakeTranslator({"System Overview": "系统概述", "Pump curve": "泵曲线", "See FC-101": "见 FC-101"}),
        concurrency=1,
        max_retries=1,
    )

    translated = _read(output)
    assert translated[2]["translation_status"] == "skipped"
    assert translated[2]["translated_text"] is None
    assert translated[3]["translation_status"] == "success"
    assert translated[4]["translation_status"] == "skipped"
    assert translated[4]["translated_image_caption"] == ["泵曲线"]
    assert translated[5]["translation_status"] == "skipped"
    assert translated[6]["translation_status"] == "skipped"
    assert "LEAKED SOURCE TRANSLATION" not in output.read_text(encoding="utf-8")
    assert "source-secret" not in output.read_text(encoding="utf-8")


def test_fallback_is_known_but_pending_is_not_a_completed_output_status():
    fallback = {"translation_status": "fallback"}
    pending = {"translation_status": "pending"}

    content_list_translation._normalise_statuses(fallback)
    content_list_translation._normalise_statuses(pending)

    assert fallback["translation_status"] == "fallback"
    assert pending["translation_status"] == "unknown"


@pytest.mark.parametrize(
    "mutate",
    [
        lambda items: items[3]["rows"][0].update(source_id=""),
        lambda items: items[3]["rows"][0]["cells"][0].update(source_id=""),
        lambda items: items[3]["rows"][0]["cells"][0].update(text=7),
        lambda items: items[3].update(table_body="<table><tr><td>unclosed</tr></table>"),
        lambda items: items[3].update(table_body="<table><tr><td><script>x</script></td></tr></table>"),
        lambda items: items[3].update(table_body="<table>&amp;<tr><td>Flow rate</td><td>$Q$</td></tr></table>"),
    ],
)
def test_rejects_malformed_local_table_structure_before_model_calls(tmp_path: Path, mutate):
    source = tmp_path / "content_list.json"
    output = tmp_path / "translated_content_list.json"
    items = _source_items()
    mutate(items)
    _write(source, items)
    translator = FakeTranslator({})

    with pytest.raises(TranslationContentError):
        translate_content_list(source, output, translator=translator, concurrency=1, max_retries=1)

    assert translator.received == []
    assert not output.exists()


def test_malformed_kernel_table_output_fails_closed_without_publish(tmp_path: Path, monkeypatch):
    source = tmp_path / "content_list.json"
    output = tmp_path / "translated_content_list.json"
    _write(source, _source_items())

    def malformed_kernel(kernel_source, kernel_output, *_args, **_kwargs):
        produced = _read(kernel_source)
        table = next(item for item in produced if item["type"] == "table")
        table.update(
            {
                "translation_status": "success",
                "translated_table_body": "<table><tr><td>malformed</tr></table>",
            }
        )
        _write(kernel_output, produced)
        return content_list_translation.TranslationStats(0, 0, 0, 0, 0, 0)

    monkeypatch.setattr(content_list_translation, "translate_content_list_file", malformed_kernel)

    with pytest.raises(TranslationContentError):
        translate_content_list(source, output, translator=FakeTranslator({}), concurrency=1, max_retries=1)

    assert not output.exists()


def test_engineering_tokens_are_protected_for_text_tables_and_auxiliary_slots(tmp_path: Path):
    source = tmp_path / "content_list.json"
    output = tmp_path / "translated_content_list.json"
    items = _source_items()
    items[0]["text"] = "Pump FC-101 operates at 12.5 MPa"
    items[3]["table_body"] = "<table><tbody><tr><td>Valve FV-201 at 8 kW</td><td>$Q$</td></tr></tbody></table>"
    items[3]["rows"][0]["cells"][0]["text"] = "Valve FV-201 at 8 kW"
    items[4]["image_caption"] = ["P&ID FC-101 https://example.invalid/pid"]
    _write(source, items)

    class EngineeringMutator(FakeTranslator):
        def translate(self, text: str, *, response_format=None) -> str:
            self.received.append(text)
            if response_format is not None:
                request = json.loads(text)
                return json.dumps(
                    {"cells": [{"cell_id": cell["cell_id"], "translated_text": "已改写 FV-202 9 kW"} for cell in request["cells"]]},
                    ensure_ascii=False,
                )
            return "已改写 FC-102 13 MPa"

    translator = EngineeringMutator({})
    translate_content_list(source, output, translator=translator, concurrency=1, max_retries=1)

    translated = _read(output)
    assert translated[0]["translation_status"] == "failed"
    assert translated[0]["translated_text"] is None
    assert translated[3]["translation_status"] == "failed"
    image = translated[4]
    assert image["translated_image_caption"] == [None]
    assert image["auxiliary_translation"]["image_caption"][0]["translation_status"] == "failed"
    submitted = "\n".join(translator.received)
    assert "FC-101" not in submitted and "FV-201" not in submitted and "12.5 MPa" not in submitted


def test_table_engineering_tokens_cannot_move_between_cells(tmp_path: Path):
    source = tmp_path / "content_list.json"
    output = tmp_path / "translated_content_list.json"
    items = _source_items()
    items[3]["table_body"] = "<table><tbody><tr><td>FC-101 pump</td><td>FV-201 valve</td></tr></tbody></table>"
    items[3]["rows"][0]["cells"][0]["text"] = "FC-101 pump"
    items[3]["rows"][0]["cells"][1]["text"] = "FV-201 valve"
    _write(source, items)

    class CrossCellMutator(FakeTranslator):
        def translate(self, text: str, *, response_format=None) -> str:
            self.received.append(text)
            if response_format is None:
                return f"中译：{text}"
            request = json.loads(text)
            cells = request["cells"]
            return json.dumps(
                {
                    "cells": [
                        {"cell_id": cells[0]["cell_id"], "translated_text": f"泵 {cells[1]['text']}"},
                        {"cell_id": cells[1]["cell_id"], "translated_text": f"阀 {cells[0]['text']}"},
                    ]
                },
                ensure_ascii=False,
            )

    translate_content_list(source, output, translator=CrossCellMutator({}), concurrency=1, max_retries=1)
    table = next(item for item in _read(output) if item["type"] == "table")
    assert table["translation_status"] == "failed"
    assert "translated_table_body" not in table


def test_rejects_oversized_or_overdeep_content_lists_before_model_calls(tmp_path: Path, monkeypatch):
    source = tmp_path / "content_list.json"
    output = tmp_path / "translated_content_list.json"
    _write(source, _source_items())
    translator = FakeTranslator({})

    monkeypatch.setattr(content_list_translation, "_MAX_CONTENT_LIST_BYTES", 1)
    with pytest.raises(TranslationContentError):
        translate_content_list(source, output, translator=translator, concurrency=1, max_retries=1)
    assert translator.received == [] and not output.exists()

    monkeypatch.setattr(content_list_translation, "_MAX_CONTENT_LIST_BYTES", 16 * 1024 * 1024)
    monkeypatch.setattr(content_list_translation, "_MAX_CONTENT_LIST_DEPTH", 4)
    items = _source_items()
    nested: object = "leaf"
    for _ in range(5):
        nested = {"nested": nested}
    items[-1]["opaque"] = nested
    _write(source, items)
    with pytest.raises(TranslationContentError):
        translate_content_list(source, output, translator=translator, concurrency=1, max_retries=1)
    assert translator.received == [] and not output.exists()


def test_table_metadata_is_whitelisted_and_fallback_errors_are_sanitized(tmp_path: Path, monkeypatch):
    source = tmp_path / "content_list.json"
    output = tmp_path / "translated_content_list.json"
    items = _source_items()
    items[4].pop("image_caption")
    items[4].pop("image_footnote")
    _write(source, items)

    def kernel_with_metadata(kernel_source, kernel_output, *_args, **_kwargs):
        produced = _read(kernel_source)
        table = next(item for item in produced if item["type"] == "table")
        table.update(
            {
                "translation_status": "success",
                "translated_table_body": "<table><tbody><tr><td>流量</td><td>$Q$</td></tr></tbody></table>",
                "table_translation_partial": True,
                "table_translation_success_cell_count": 1,
                "table_translation_fallback_cell_count": 1,
                "table_translation_fallbacks": [{"cell_id": "cell-0001", "error": "api_key=private"}],
                "raw_model_response": "do-not-publish",
            }
        )
        _write(kernel_output, produced)
        return content_list_translation.TranslationStats(0, 0, 0, 0, 0, 0)

    monkeypatch.setattr(content_list_translation, "translate_content_list_file", kernel_with_metadata)
    translate_content_list(source, output, translator=FakeTranslator({}), concurrency=1, max_retries=1)

    table = next(item for item in _read(output) if item["type"] == "table")
    assert table["table_translation_fallbacks"] == [{"cell_id": "cell-0001", "error": "[已隐藏]"}]
    assert "raw_model_response" not in table
    assert "api_key=private" not in output.read_text(encoding="utf-8")


@pytest.mark.parametrize("kernel_reports_fallback", [False, True])
def test_unsafe_table_cell_forces_single_cell_fallback_and_deduplicates_kernel_fallback(
    tmp_path: Path, monkeypatch, kernel_reports_fallback: bool,
):
    source = tmp_path / "content_list.json"
    output = tmp_path / "translated_content_list.json"
    items = _source_items()
    items[4].pop("image_caption")
    items[4].pop("image_footnote")
    table = items[3]
    table["table_body"] = (
        "<table><tbody><tr><td>English description FC-101</td>"
        "<td>Service description</td></tr></tbody></table>"
    )
    first, second = table["rows"][0]["cells"]
    first.update(
        text="English description FC-101",
        translatable=True,
        writeback_safe=False,
    )
    second.update(
        text="Service description",
        translatable=True,
        writeback_safe=True,
    )
    _write(source, items)

    def kernel(kernel_source, kernel_output, *_args, **_kwargs):
        produced = _read(kernel_source)
        produced_table = next(item for item in produced if item["type"] == "table")
        protected_body = produced_table["table_body"]
        produced_table.update(
            translation_status="success",
            translated_table_body=(
                protected_body
                .replace("English description", "中文说明")
                .replace("Service description", "介质说明")
            ),
            table_translation_partial=kernel_reports_fallback,
            table_translation_success_cell_count=(1 if kernel_reports_fallback else 2),
            table_translation_fallback_cell_count=(1 if kernel_reports_fallback else 0),
            table_translation_fallbacks=(
                [{"cell_id": "cell-0001", "error": "kernel timeout"}]
                if kernel_reports_fallback else []
            ),
        )
        _write(kernel_output, produced)
        return content_list_translation.TranslationStats(2, 2, 0, 1, 0, 0)

    monkeypatch.setattr(content_list_translation, "translate_content_list_file", kernel)
    result = translate_content_list(
        source, output, translator=FakeTranslator({}), concurrency=1, max_retries=1,
    )
    translated = next(item for item in _read(output) if item["type"] == "table")

    assert "<td>English description FC-101</td>" in translated["translated_table_body"]
    assert "<td>介质说明</td>" in translated["translated_table_body"]
    assert translated["table_translation_partial"] is True
    assert translated["table_translation_success_cell_count"] == 1
    assert translated["table_translation_fallback_cell_count"] == 1
    assert [entry["cell_id"] for entry in translated["table_translation_fallbacks"]] == [
        "cell-0001"
    ]
    assert len(translated["table_translation_fallbacks"]) == 1
    assert result.stats.fallback_count == 1
    if not kernel_reports_fallback:
        assert translated["table_translation_fallbacks"][0]["error"] == (
            "单元格无法安全回写，已保留原文"
        )


def test_all_unsafe_table_cells_remain_a_successful_partial_table(
    tmp_path: Path, monkeypatch,
):
    source = tmp_path / "content_list.json"
    output = tmp_path / "translated_content_list.json"
    items = _source_items()
    items[4].pop("image_caption")
    items[4].pop("image_footnote")
    table = items[3]
    table["table_body"] = (
        "<table><tbody><tr><td>English description FC-101</td></tr></tbody></table>"
    )
    table["rows"][0]["cells"] = [
        {
            "source_id": "cell-1",
            "text": "English description FC-101",
            "source_anchor": {"cell": 0},
            "translatable": True,
            "writeback_safe": False,
        }
    ]
    _write(source, items)

    def kernel(kernel_source, kernel_output, *_args, **_kwargs):
        produced = _read(kernel_source)
        produced_table = next(item for item in produced if item["type"] == "table")
        produced_table.update(
            translation_status="success",
            translated_table_body=produced_table["table_body"].replace(
                "English description", "中文说明"
            ),
            table_translation_partial=False,
            table_translation_success_cell_count=1,
            table_translation_fallback_cell_count=0,
            table_translation_fallbacks=[],
        )
        _write(kernel_output, produced)
        return content_list_translation.TranslationStats(1, 1, 0, 1, 0, 0)

    monkeypatch.setattr(content_list_translation, "translate_content_list_file", kernel)
    translate_content_list(
        source, output, translator=FakeTranslator({}), concurrency=1, max_retries=1,
    )
    translated = next(item for item in _read(output) if item["type"] == "table")

    assert translated["translation_status"] == "success"
    assert translated["translated_table_body"] == table["table_body"]
    assert translated["table_translation_partial"] is True
    assert translated["table_translation_success_cell_count"] == 0
    assert translated["table_translation_fallback_cell_count"] == 1


@pytest.mark.parametrize(
    "mutate",
    [
        lambda cell: cell.pop("writeback_safe"),
        lambda cell: cell.__setitem__("writeback_safe", "yes"),
        lambda cell: cell.update(translatable=False, writeback_safe=True),
    ],
)
def test_rejects_invalid_table_cell_writeback_contract_before_model_calls(
    tmp_path: Path, mutate,
):
    source = tmp_path / "content_list.json"
    output = tmp_path / "translated_content_list.json"
    items = _source_items()
    mutate(items[3]["rows"][0]["cells"][0])
    _write(source, items)
    translator = FakeTranslator({})

    with pytest.raises(TranslationContentError, match="回写合同"):
        translate_content_list(
            source, output, translator=translator, concurrency=1, max_retries=1,
        )

    assert translator.received == []
    assert not output.exists()


def test_rejects_table_metadata_with_unexpected_fallback_cell_id(tmp_path: Path, monkeypatch):
    source = tmp_path / "content_list.json"
    output = tmp_path / "translated_content_list.json"
    items = _source_items()
    items[4].pop("image_caption")
    items[4].pop("image_footnote")
    _write(source, items)

    def kernel_with_bad_metadata(kernel_source, kernel_output, *_args, **_kwargs):
        produced = _read(kernel_source)
        table = next(item for item in produced if item["type"] == "table")
        table.update(
            {
                "translation_status": "success",
                "translated_table_body": "<table><tbody><tr><td>流量</td><td>$Q$</td></tr></tbody></table>",
                "table_translation_partial": True,
                "table_translation_success_cell_count": 1,
                "table_translation_fallback_cell_count": 1,
                "table_translation_fallbacks": [{"cell_id": "cell-9999", "error": "bad"}],
            }
        )
        _write(kernel_output, produced)
        return content_list_translation.TranslationStats(0, 0, 0, 0, 0, 0)

    monkeypatch.setattr(content_list_translation, "translate_content_list_file", kernel_with_bad_metadata)
    with pytest.raises(TranslationContentError):
        translate_content_list(source, output, translator=FakeTranslator({}), concurrency=1, max_retries=1)
    assert not output.exists()


def test_rejects_aliases_symlinks_and_special_paths_and_publishes_private_file(tmp_path: Path):
    source = tmp_path / "content_list.json"
    output = tmp_path / "translated_content_list.json"
    _write(source, _source_items())
    (tmp_path / "nested").mkdir()
    alias = tmp_path / "nested" / ".." / "content_list.json"

    with pytest.raises(TranslationContentError):
        translate_content_list(alias, source, translator=FakeTranslator({}), concurrency=1, max_retries=1)

    source_link = tmp_path / "source-link.json"
    source_link.symlink_to(source)
    with pytest.raises(TranslationContentError):
        translate_content_list(source_link, output, translator=FakeTranslator({}), concurrency=1, max_retries=1)

    output_link = tmp_path / "output-link.json"
    protected_target = tmp_path / "protected.json"
    protected_target.write_text("keep", encoding="utf-8")
    output_link.symlink_to(protected_target)
    with pytest.raises(TranslationContentError):
        translate_content_list(source, output_link, translator=FakeTranslator({}), concurrency=1, max_retries=1)
    assert protected_target.read_text(encoding="utf-8") == "keep"

    linked_parent = tmp_path / "linked-parent"
    linked_parent.symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(TranslationContentError):
        translate_content_list(source, linked_parent / "nested-output.json", translator=FakeTranslator({}), concurrency=1, max_retries=1)

    directory_output = tmp_path / "directory-output"
    directory_output.mkdir()
    with pytest.raises(TranslationContentError):
        translate_content_list(source, directory_output, translator=FakeTranslator({}), concurrency=1, max_retries=1)

    translate_content_list(source, output, translator=FakeTranslator({}), concurrency=1, max_retries=1)
    assert stat.S_IMODE(output.stat().st_mode) == 0o600


@pytest.mark.parametrize("prior", [None, b"previous-verified-output\n"])
def test_directory_sync_failure_rolls_back_published_output(tmp_path: Path, monkeypatch, prior: bytes | None):
    source = tmp_path / "content_list.json"
    output = tmp_path / "translated_content_list.json"
    _write(source, _source_items())
    if prior is not None:
        output.write_bytes(prior)

    def fail_directory_sync(_path: Path) -> None:
        raise TranslationContentError("译文目录无法安全同步")

    monkeypatch.setattr(content_list_translation, "_fsync_directory", fail_directory_sync)

    with pytest.raises(TranslationContentError, match="目录无法安全同步"):
        translate_content_list(source, output, translator=FakeTranslator({}), concurrency=1, max_retries=1)

    if prior is None:
        assert not output.exists()
    else:
        assert output.read_bytes() == prior


@pytest.mark.parametrize("prior", [None, b"previous-verified-output\n"])
def test_cancellation_after_directory_sync_rolls_back_published_output(tmp_path: Path, monkeypatch, prior: bytes | None):
    source = tmp_path / "content_list.json"
    output = tmp_path / "translated_content_list.json"
    _write(source, _source_items())
    if prior is not None:
        output.write_bytes(prior)
    synced = threading.Event()

    def complete_directory_sync(_path: Path) -> None:
        synced.set()

    monkeypatch.setattr(content_list_translation, "_fsync_directory", complete_directory_sync)

    with pytest.raises(asyncio.CancelledError):
        translate_content_list(
            source,
            output,
            translator=FakeTranslator({}),
            concurrency=1,
            max_retries=1,
            cancelled=synced.is_set,
        )

    assert synced.is_set()
    if prior is None:
        assert not output.exists()
    else:
        assert output.read_bytes() == prior


def test_rollback_failure_retains_private_backup_and_marks_cleanup_pending(tmp_path: Path, monkeypatch):
    source = tmp_path / "content_list.json"
    output = tmp_path / "translated_content_list.json"
    _write(source, _source_items())
    output.write_bytes(b"previous-verified-output\n")

    def fail_directory_sync(_path: Path) -> None:
        raise TranslationContentError("译文目录无法安全同步")

    def fail_rollback(_output: Path, _backup: Path | None) -> None:
        raise TranslationContentError("无法安全回滚译文")

    monkeypatch.setattr(content_list_translation, "_fsync_directory", fail_directory_sync)
    monkeypatch.setattr(content_list_translation, "_rollback_published_output", fail_rollback)

    with pytest.raises(TranslationContentError, match="目录无法安全同步") as raised:
        translate_content_list(source, output, translator=FakeTranslator({}), concurrency=1, max_retries=1)

    assert getattr(raised.value, "cleanup_pending") is True
    stages = list(tmp_path.glob(".translated_content_list.json.translation-*"))
    assert len(stages) == 1
    assert (stages[0] / "previous-output.json").read_bytes() == b"previous-verified-output\n"
    assert (stages[0] / "retained_cleanup_pending").read_text(encoding="utf-8") == "rollback_cleanup_pending\n"


@pytest.mark.parametrize("concurrency,max_retries", [(0, 1), (1, 0), (True, 1), (1, True)])
def test_rejects_non_positive_limits_without_creating_output(tmp_path: Path, concurrency, max_retries):
    source = tmp_path / "content_list.json"
    output = tmp_path / "translated_content_list.json"
    _write(source, _source_items())

    with pytest.raises(TranslationContentError):
        translate_content_list(source, output, translator=FakeTranslator({}), concurrency=concurrency, max_retries=max_retries)

    assert not output.exists()


def test_malformed_input_and_cancel_leave_no_partial_output(tmp_path: Path):
    source = tmp_path / "content_list.json"
    output = tmp_path / "translated_content_list.json"
    source.write_text('{"not": "a list"}', encoding="utf-8")
    with pytest.raises(TranslationContentError):
        translate_content_list(source, output, translator=FakeTranslator({}), concurrency=1, max_retries=1)
    assert not output.exists()


def test_cancellation_during_in_flight_translation_drains_without_publish(tmp_path: Path):
    source = tmp_path / "content_list.json"
    output = tmp_path / "translated_content_list.json"
    _write(source, _source_items())
    started = threading.Event()

    class InFlightTranslator(FakeTranslator):
        def translate(self, text: str, *, response_format=None) -> str:
            started.set()
            return super().translate(text, response_format=response_format)

    with pytest.raises(asyncio.CancelledError):
        translate_content_list(
            source,
            output,
            translator=InFlightTranslator({}),
            concurrency=1,
            max_retries=1,
            cancelled=started.is_set,
        )

    assert started.is_set()
    assert not output.exists()

    _write(source, _source_items())
    with pytest.raises(asyncio.CancelledError):
        translate_content_list(
            source,
            output,
            translator=FakeTranslator({}),
            concurrency=1,
            max_retries=1,
            cancelled=lambda: True,
        )
    assert not output.exists()
