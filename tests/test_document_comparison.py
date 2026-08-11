from __future__ import annotations

import copy
import hashlib
import json

import pytest
from docx import Document
from fastapi import HTTPException

import document_api
from core.document_comparison import (
    DocumentComparisonError,
    MAX_DOCUMENT_COMPARISON_MANIFEST_BYTES,
    build_document_comparison_manifest,
)
from core.docx_content_list import build_docx_content_list


def _items() -> list[dict]:
    return [
        {
            "source_id": "docx-text-001",
            "type": "text",
            "text": "Flow meter",
            "translated_text": "流量计",
            "translation_status": "success",
            "page_idx": 0,
            "story_index": 0,
            "text_level": 2,
            "source_anchor": {
                "story_part": "word/document.xml",
                "paragraph_index": 0,
                "segment_index": 0,
                "in_textbox": False,
            },
        },
        {
            "source_id": "docx-table-001",
            "type": "table",
            "table_body": "<table><tbody><tr><td>Tag</td><td>Service</td></tr></tbody></table>",
            "translated_table_body": "<table><tbody><tr><td>位号</td><td>介质</td></tr></tbody></table>",
            "translation_status": "success",
            "page_idx": 0,
            "story_index": 1,
            "source_anchor": {"story_part": "word/document.xml", "table_index": 0},
            "rows": [{
                "source_id": "docx-row-001",
                "cells": [
                    {"source_id": "docx-cell-001", "text": "Tag", "source_anchor": {"cell_index": 0}},
                    {"source_id": "docx-cell-002", "text": "Service", "source_anchor": {"cell_index": 1}},
                ],
            }],
        },
        {
            "source_id": "docx-equation-001",
            "type": "equation",
            "formula_text": "x + 1",
            "translation_status": "skipped",
            "page_idx": 0,
            "story_index": 2,
            "source_anchor": {
                "story_part": "word/document.xml", "paragraph_index": 2,
                "equation_index": 0,
            },
        },
        {
            "source_id": "docx-image-001",
            "type": "image",
            "image_ref": "assets/" + "a" * 64 + ".png",
            "translation_status": "skipped",
            "page_idx": 0,
            "story_index": 3,
            "source_anchor": {
                "story_part": "word/document.xml", "paragraph_index": 3,
                "relationship_id": "rId7", "occurrence_index": 0,
                "package_part": "word/media/image1.png",
            },
        },
    ]


def _build(items: list[dict] | None = None, *, source_kind: str = "docx") -> dict:
    return build_document_comparison_manifest(
        items or _items(),
        source_kind=source_kind,
        engine="pdf_trans",
        pipeline_version="docx-content-list:1",
    )


def test_builds_path_free_stable_anchor_manifest_with_structured_metadata():
    manifest = _build()

    assert manifest == json.loads(json.dumps(manifest, ensure_ascii=False, allow_nan=False))
    assert manifest["source_kind"] == "docx"
    assert manifest["page_count"] == 1
    assert manifest["pipeline_version"] == "docx-content-list:1"
    assert [unit["id"] for unit in manifest["units"]] == [
        "docx-text-001", "docx-table-001", "docx-equation-001", "docx-image-001",
    ]
    heading, table, equation, image = manifest["units"]
    assert heading["type"] == "title" and heading["translated_content"] == "流量计"
    assert heading["structured_content"]["source_anchor"]["story_part"] == "word/document.xml"
    assert table["structured_content"]["source_rows"] == [["Tag", "Service"]]
    assert table["structured_content"]["translated_rows"] == [["位号", "介质"]]
    assert equation["source_content"] == "x + 1"
    assert equation["structured_content"]["formula"] == {"equation_index": 0, "display_text": "x + 1"}
    assert image["asset_ref"].startswith("assets/")
    assert image["structured_content"]["image"] == {
        "sha256": "a" * 64, "media_type": "image/png",
    }
    rendered = json.dumps(manifest, ensure_ascii=False)
    assert "package_part" not in rendered
    assert "/Users/" not in rendered and "model_response" not in rendered


def _partial_table_items() -> list[dict]:
    table = copy.deepcopy(_items()[1])
    table.update(
        translated_table_body=(
            "<table><tbody><tr><td>位号</td><td>Service</td></tr></tbody></table>"
        ),
        table_translation_partial=True,
        table_translation_success_cell_count=1,
        table_translation_fallback_cell_count=1,
        table_translation_fallbacks=[{
            "cell_id": "cell-0002",
            "error": "单元格翻译失败，已保留原文",
        }],
    )
    return [table]


def test_partial_table_keeps_translated_rows_and_exposes_only_bounded_counts(
    tmp_path,
):
    manifest = _build(_partial_table_items())
    unit = manifest["units"][0]

    assert unit["translation_status"] == "success"
    assert unit["structured_content"]["translated_rows"] == [["位号", "Service"]]
    assert unit["structured_content"]["translation_partial"] is True
    assert unit["structured_content"]["success_cell_count"] == 1
    assert unit["structured_content"]["fallback_cell_count"] == 1
    assert unit["warnings"] == ["表格有 1 个单元格未翻译，已保留原文"]
    assert "单元格翻译失败" not in json.dumps(manifest, ensure_ascii=False)

    path = tmp_path / "comparison_manifest.json"
    path.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    public = document_api.public_comparison_manifest(
        path, "doc", "version", expected_source_kind="docx",
    )
    public_table = public["units"][0]
    assert public_table["structured_content"]["translated_rows"] == [
        ["位号", "Service"]
    ]
    assert public_table["structured_content"]["fallback_cell_count"] == 1
    rendered = json.dumps(public_table, ensure_ascii=False)
    assert "table_translation_fallbacks" not in rendered
    assert "error" not in rendered


@pytest.mark.parametrize(
    "mutate",
    [
        lambda value: value.__setitem__("translation_partial", "yes"),
        lambda value: value.__setitem__("fallback_cell_count", -1),
        lambda value: value.__setitem__("fallback_cell_count", 3),
        lambda value: value.__setitem__("translation_partial", False),
        lambda value: value.__setitem__("success_cell_count", 2),
        lambda value: value.__setitem__(
            "translated_rows", [["位号", "介质"]]
        ),
        lambda value: value.__setitem__("private_partial_detail", "hidden"),
    ],
)
def test_public_manifest_rejects_invalid_partial_table_metadata(
    tmp_path, mutate,
):
    manifest = _build(_partial_table_items())
    mutate(manifest["units"][0]["structured_content"])
    path = tmp_path / "comparison_manifest.json"
    path.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")

    with pytest.raises(HTTPException) as caught:
        document_api.public_comparison_manifest(
            path, "doc", "version", expected_source_kind="docx",
        )

    assert caught.value.status_code == 404


def test_private_manifest_rejects_fallback_id_that_does_not_preserve_source_cell():
    items = _partial_table_items()
    items[0]["table_translation_fallbacks"][0]["cell_id"] = "cell-0001"

    with pytest.raises(DocumentComparisonError, match="保留原文"):
        _build(items)


def test_real_docx_adapter_source_id_is_deterministically_opaque_and_accepted(tmp_path):
    source = tmp_path / "source.docx"
    document = Document()
    document.add_paragraph("Flow meter")
    document.save(source)
    built = build_docx_content_list(source, tmp_path / "work")
    items = [dict(item) for item in built.items]
    text = next(item for item in items if item["type"] == "text")
    raw_source_id = text["source_id"]
    assert "/" in raw_source_id and "#" in raw_source_id and "=" in raw_source_id
    text.update(translation_status="success", translated_text="流量计")

    first = _build(items)
    second = _build(items)

    assert first["units"][0]["id"] == second["units"][0]["id"]
    assert first["units"][0]["id"].startswith("document-source-")
    assert raw_source_id not in json.dumps(first, ensure_ascii=False)


def test_real_empty_table_remains_a_valid_reader_unit(tmp_path):
    source = tmp_path / "empty-table.docx"
    document = Document()
    document.add_table(rows=1, cols=1)
    document.save(source)
    built = build_docx_content_list(source, tmp_path / "work")
    items = copy.deepcopy(list(built.items))
    for item in items:
        item["translation_status"] = "skipped"
    manifest = _build(items)
    table = next(unit for unit in manifest["units"] if unit["type"] == "table")
    assert table["source_content"] == ""
    path = tmp_path / "comparison_manifest.json"
    path.write_text(json.dumps(manifest), encoding="utf-8")
    public = document_api.public_comparison_manifest(
        path, "doc", "version", expected_source_kind="docx",
    )
    assert next(unit for unit in public["units"] if unit["type"] == "table")["source_content"] == ""


def test_preserves_caption_note_semantics_and_opaque_associated_anchors():
    items = _items()
    image_id = items[-1]["source_id"]
    items.append({
        "source_id": "word/document.xml#p=4#s=0#source=" + "b" * 64,
        "type": "text", "text": "Figure caption", "translated_text": "图题",
        "translation_status": "success", "page_idx": 0, "story_index": 4,
        "role": "caption", "story_kind": "body", "associated_source_id": image_id,
        "source_anchor": {"story_part": "word/document.xml", "paragraph_index": 4, "segment_index": 0},
    })
    note_reference = "word/document.xml#note=1#source=" + "c" * 64
    items.append({
        "source_id": "word/footnotes.xml#p=0#s=0#source=" + "d" * 64,
        "type": "text", "text": "Footnote detail", "translated_text": "脚注详情",
        "translation_status": "success", "page_idx": 0, "story_index": 5,
        "role": "footnote", "story_kind": "footnote", "associated_source_id": note_reference,
        "source_anchor": {"story_part": "word/footnotes.xml", "paragraph_index": 0, "segment_index": 0},
    })

    manifest = _build(items)
    caption = next(unit for unit in manifest["units"] if unit["type"] == "caption")
    note = next(unit for unit in manifest["units"] if unit["type"] == "footnote")
    image = next(unit for unit in manifest["units"] if unit["type"] == "image")

    assert caption["structured_content"]["associated_source_id"] == image["id"]
    assert caption["structured_content"]["story_kind"] == "body"
    assert note["structured_content"]["story_kind"] == "footnote"
    assert note["structured_content"]["associated_source_id"].startswith("document-source-")
    assert note_reference not in json.dumps(manifest, ensure_ascii=False)


def test_rejects_manifest_that_would_exceed_reader_publication_limit():
    items = []
    for index in range(22):
        items.append({
            "source_id": f"large-{index}", "type": "text", "text": "A" * 199_000,
            "translated_text": "中" * 199_000, "translation_status": "success",
            "page_idx": 0, "story_index": index,
            "source_anchor": {"story_part": "word/document.xml", "paragraph_index": index},
        })
    with pytest.raises(DocumentComparisonError, match="大小上限"):
        _build(items)
    assert MAX_DOCUMENT_COMPARISON_MANIFEST_BYTES == 4 * 1024 * 1024


@pytest.mark.parametrize("source_kind", ["docx", "doc"])
def test_accepts_only_declared_document_source_kinds(source_kind: str):
    assert _build(source_kind=source_kind)["source_kind"] == source_kind


@pytest.mark.parametrize("status", ["invented", "pending", "unknown", "translated", 1, None])
def test_rejects_unknown_or_pre_terminal_statuses(status):
    items = _items()
    items[0]["translation_status"] = status
    with pytest.raises(DocumentComparisonError, match="状态"):
        _build(items)


@pytest.mark.parametrize("item_index", [2, 3], ids=["equation", "image"])
def test_rejects_non_skipped_status_for_nontranslatable_units(item_index):
    items = _items()
    items[item_index]["translation_status"] = "success"
    with pytest.raises(DocumentComparisonError, match="跳过"):
        _build(items)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("api_key", "sk-private"),
        ("authorization", "Bearer private"),
        ("raw_model_error", "gateway dumped request"),
        ("model_response", {"choices": [{"text": "private"}]}),
        ("raw_response", "private"),
        ("absolute_path", "/private/task/raw.json"),
    ],
)
def test_rejects_secret_raw_model_and_absolute_path_fields(field: str, value):
    items = _items()
    items[0][field] = value
    with pytest.raises(DocumentComparisonError):
        _build(items)


@pytest.mark.parametrize(
    "payload",
    [
        "<script>alert(1)</script>",
        '<img src=x onerror="alert(1)">',
        "<svg onload=alert(1)>",
        "javascript:alert(1)",
    ],
)
def test_rejects_html_or_script_injection_in_public_text(payload: str):
    items = _items()
    items[0]["text"] = payload
    with pytest.raises(DocumentComparisonError, match="不安全"):
        _build(items)


def test_rejects_mismatched_ids_duplicate_ids_and_invalid_asset_paths():
    mismatched = _items()
    mismatched[0]["translated_source_id"] = "other"
    with pytest.raises(DocumentComparisonError, match="source_id"):
        _build(mismatched)

    duplicate = _items()
    duplicate[1]["source_id"] = duplicate[0]["source_id"]
    with pytest.raises(DocumentComparisonError, match="重复"):
        _build(duplicate)

    collision = _items()
    opaque_id = "word/document.xml#p=1#source=opaque"
    collision[0]["source_id"] = opaque_id
    collision[1]["source_id"] = "document-source-" + hashlib.sha256(opaque_id.encode()).hexdigest()
    with pytest.raises(DocumentComparisonError, match="投影后.*重复"):
        _build(collision)

    invalid_asset = _items()
    invalid_asset[-1]["image_ref"] = "/private/image.png"
    with pytest.raises(DocumentComparisonError, match="图片"):
        _build(invalid_asset)


def test_failure_does_not_publish_error_or_stale_translation_and_warnings_are_bounded():
    items = _items()
    items[0].update(
        translation_status="failed",
        translated_text="不应公开",
        translation_error="[已隐藏]",
    )
    manifest = _build(items)

    unit = manifest["units"][0]
    assert unit["translated_content"] == ""
    assert unit["warnings"] == ["翻译失败，未提供译文"]
    assert "sk-private" not in json.dumps(manifest, ensure_ascii=False)


@pytest.mark.parametrize(
    "raw_error",
    [
        "HTTP 500 Authorization: Bearer sk-private raw body",
        "Traceback (most recent call last): private model stack",
        "request failed at /private/task/raw.json",
        "model endpoint https://internal.invalid dumped its response",
    ],
)
def test_rejects_unsanitized_translation_error(raw_error: str):
    items = _items()
    items[0].update(translation_status="failed", translated_text=None, translation_error=raw_error)
    with pytest.raises(DocumentComparisonError, match="模型错误"):
        _build(items)


def test_input_is_not_mutated():
    items = _items()
    before = copy.deepcopy(items)
    _build(items)
    assert items == before
