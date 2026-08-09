import json
import os
from pathlib import Path

import fitz
import pytest

from core.delivery_projection import (
    DeliveryProjectionError,
    build_pdf_source_map,
    project_pdf_delivery,
)


FALLBACK = "本页未提取到有效内容，当前显示原始页面，未翻译"


def _pdf(path: Path, pages: int = 3) -> Path:
    document = fitz.open()
    for _ in range(pages):
        document.new_page(width=200, height=300)
    document.save(path)
    document.close()
    return path


def _json(path: Path, value) -> Path:
    path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
    return path


def _map(tmp_path: Path, source, normalized, candidates):
    return build_pdf_source_map(
        source_pdf=_pdf(tmp_path / "source.pdf"),
        source_content_list=_json(tmp_path / "source.json", source),
        normalized_content_list=_json(tmp_path / "normalized.json", normalized),
        candidates_path=_json(tmp_path / "candidates.json", candidates),
    )


def test_source_map_chain_is_complete_and_duplicate_text_ids_are_stable(tmp_path: Path):
    source = [
        {"type": "text", "text": "Repeat", "page_idx": 0, "bbox": [1, 2, 3, 4]},
        {"type": "text", "text": "Repeat", "page_idx": 1, "bbox": [1, 2, 3, 4]},
        {"type": "text", "text": "Repeat", "page_idx": 2, "bbox": [1, 2, 3, 4]},
    ]
    normalized = [{
        "type": "text", "text": "Repeat Repeat Repeat", "page_idx": 0,
        "bbox": [1, 2, 3, 4], "source_page_indices": [0, 1, 2],
        "source_bboxes": [[1, 2, 3, 4]] * 3, "merged_cross_page": True,
    }]
    candidates = [{"previous_index": 0, "next_index": 1}, {"previous_index": 1, "next_index": 2}]

    first = _map(tmp_path, source, normalized, candidates)
    second = _map(tmp_path, source, normalized, candidates)

    ids = first["units"][0]["source_ids"]
    assert ids == second["units"][0]["source_ids"]
    assert len(ids) == len(set(ids)) == 3
    assert first["units"][0]["source_page_indices"] == [0, 1, 2]


def test_source_map_converts_cleaned_candidate_indexes_back_to_raw_ids(tmp_path: Path):
    source = [
        {"type": "header", "text": "Header", "page_idx": 0, "bbox": [1, 2, 3, 4]},
        {"type": "text", "text": "First", "page_idx": 0, "bbox": [1, 2, 3, 4]},
        {"type": "text", "text": "Second", "page_idx": 1, "bbox": [1, 2, 3, 4]},
    ]
    normalized = [{"type": "text", "text": "First Second", "page_idx": 0, "bbox": [1, 2, 3, 4], "source_page_indices": [0, 1], "source_bboxes": [[1, 2, 3, 4], [1, 2, 3, 4]], "merged_cross_page": True}]
    source_map = _map(tmp_path, source, normalized, [{"previous_index": 0, "next_index": 1}])

    assert source_map["units"][0]["original_indices"] == [1, 2]


def test_source_map_rejects_tampered_normalized_metadata(tmp_path: Path):
    source = [{"type": "image", "img_path": "assets/a.png", "image_caption": ["Source caption"], "page_idx": 0, "bbox": [1, 2, 3, 4]}]
    normalized = [{**source[0], "image_caption": ["Tampered caption"]}]
    with pytest.raises(DeliveryProjectionError, match="不一致"):
        _map(tmp_path, source, normalized, [])

    chain_source = [
        {"type": "text", "text": "First", "page_idx": 0, "bbox": [1, 2, 3, 4]},
        {"type": "text", "text": "Second", "page_idx": 1, "bbox": [5, 6, 7, 8]},
    ]
    malformed = [{"type": "text", "text": "First Second", "page_idx": 1, "bbox": [1, 2, 3, 4], "source_page_indices": [0, 1], "source_bboxes": [[1, 2, 3, 4], [5, 6, 7, 8]], "merged_cross_page": "yes"}]
    with pytest.raises(DeliveryProjectionError, match="不一致"):
        _map(tmp_path, chain_source, malformed, [{"previous_index": 0, "next_index": 1}])


def test_project_delivery_projects_structures_and_marks_failed_content(tmp_path: Path):
    source = [
        {"type": "text", "text": "Pump inlet", "text_level": 1, "page_idx": 0, "bbox": [1, 2, 3, 4]},
        {"type": "table", "table_body": "<table><tr><th>Name</th><th>Value</th></tr></table>", "page_idx": 1, "bbox": [1, 2, 3, 4]},
        {"type": "image", "img_path": "assets/plot.png", "image_caption": ["Pump curve"], "page_idx": 1, "bbox": [1, 2, 3, 4]},
        {"type": "equation", "text": "E=mc^2", "page_idx": 2, "bbox": [1, 2, 3, 4]},
        {"type": "text", "text": "Broken", "page_idx": 2, "bbox": [1, 2, 3, 4]},
    ]
    source_map = _map(tmp_path, source, source, [])
    assets = tmp_path / "assets"
    assets.mkdir()
    (assets / "plot.png").write_bytes(b"png")
    items = [
        {**source[0], "translated_text": "泵入口", "translation_status": "success"},
        {**source[1], "translated_table_body": "<table><tr><td>名称</td><td>值</td></tr></table>", "translation_status": "success"},
        {**source[2], "translated_image_caption": ["泵曲线"], "auxiliary_translation": {"image_caption": [{"translation_status": "success", "translation_error": None}]}},
        {**source[3], "translation_status": "success"},
        {**source[4], "translation_status": "failed"},
    ]

    ir = project_pdf_delivery(
        source_pdf=tmp_path / "source.pdf", source_hash="a" * 64,
        translated_items=items, source_map=source_map, asset_root=tmp_path,
    )

    title, table, image, equation, failed = ir.blocks
    assert ir.parser_name == "pdf-trans"
    assert title.type == "title" and title.translation == "泵入口"
    assert table.structured_content["source_rows"] == [["Name", "Value"]]
    assert table.structured_content["translated_rows"] == [["名称", "值"]]
    assert image.asset_ref == "assets/plot.png"
    assert image.structured_content["translated_caption"] == ["泵曲线"]
    assert equation.type == "equation" and equation.source_content == "E=mc^2"
    assert failed.translation == "" and "翻译失败" in failed.warnings


def test_auxiliary_translation_keeps_source_indexes_and_equation_defaults_to_exact(tmp_path: Path):
    source = [
        {"type": "image", "img_path": "assets/plot.png", "image_caption": ["First", "Second"], "page_idx": 0, "bbox": [1, 2, 3, 4]},
        {"type": "equation", "text": "x^2+y^2=z^2", "page_idx": 1, "bbox": [1, 2, 3, 4]},
    ]
    source_map = _map(tmp_path, source, source, [])
    assets = tmp_path / "assets"
    assets.mkdir()
    (assets / "plot.png").write_bytes(b"png")
    ir = project_pdf_delivery(
        source_pdf=tmp_path / "source.pdf", source_hash="a" * 64,
        translated_items=[
            {**source[0], "translated_image_caption": [None, "第二"], "auxiliary_translation": {"image_caption": [{"translation_status": "failed", "translation_error": "safe"}, {"translation_status": "success", "translation_error": None}]}},
            {**source[1], "translated_text": "TAMPERED"},
        ], source_map=source_map, asset_root=tmp_path,
    )
    assert ir.blocks[0].structured_content["translated_caption"] == ["", "第二"]
    assert ir.blocks[1].translation_status == "success"
    assert ir.blocks[1].translation == "x^2+y^2=z^2"


@pytest.mark.parametrize("status", ["failed", "skipped", "pending", "unknown"])
def test_only_success_publishes_translation(tmp_path: Path, status: str):
    source = [{"type": "text", "text": "English", "page_idx": 0, "bbox": [1, 2, 3, 4]}]
    result = project_pdf_delivery(
        source_pdf=tmp_path / "source.pdf", source_hash="a" * 64,
        translated_items=[{**source[0], "translated_text": "中文", "translation_status": status}],
        source_map=_map(tmp_path, source, source, []), asset_root=tmp_path,
    )
    assert result.blocks[0].translation == ""
    assert result.blocks[0].source_content == "English"
    assert result.blocks[0].warnings


def test_unknown_translation_status_is_sanitized(tmp_path: Path):
    source = [{"type": "text", "text": "English", "page_idx": 0, "bbox": [1, 2, 3, 4]}]
    result = project_pdf_delivery(
        source_pdf=tmp_path / "source.pdf", source_hash="a" * 64,
        translated_items=[{**source[0], "translated_text": "中文", "translation_status": "/private/model-error"}],
        source_map=_map(tmp_path, source, source, []), asset_root=tmp_path,
    )
    assert result.blocks[0].translation_status == "unknown"
    assert "/private/" not in str(result.blocks[0])

    result = project_pdf_delivery(
        source_pdf=tmp_path / "source.pdf", source_hash="a" * 64,
        translated_items=[{**source[0], "translation_status": ["success"]}],
        source_map=_map(tmp_path, source, source, []), asset_root=tmp_path,
    )
    assert result.blocks[0].translation_status == "unknown"


def test_project_fills_unextracted_pages_and_rejects_untrusted_assets(tmp_path: Path):
    source = [{"type": "image", "img_path": "../escape.png", "page_idx": 0, "bbox": [1, 2, 3, 4]}]
    source_map = _map(tmp_path, source, source, [])
    ir = project_pdf_delivery(
        source_pdf=tmp_path / "source.pdf", source_hash="a" * 64,
        translated_items=source, source_map=source_map, asset_root=tmp_path,
    )
    assert ir.blocks[0].asset_ref == ""
    assert any(block.source_content == FALLBACK for block in ir.blocks)
    assert ir.pages[1].parse_status == "failed"

    for bad in ("/absolute.png", "../escape.png", "assets/link.png"):
        data = [{"type": "image", "img_path": bad, "page_idx": 0, "bbox": [1, 2, 3, 4]}]
        if bad.endswith("link.png"):
            (tmp_path / "assets").mkdir(exist_ok=True)
            os.symlink(tmp_path / "source.pdf", tmp_path / "assets" / "link.png")
        result = project_pdf_delivery(
            source_pdf=tmp_path / "source.pdf", source_hash="a" * 64,
            translated_items=data, source_map=_map(tmp_path, data, data, []), asset_root=tmp_path,
        )
        assert result.blocks[0].asset_ref == ""


def test_rejects_malformed_or_inconsistent_content_lists(tmp_path: Path):
    source_pdf = _pdf(tmp_path / "source.pdf")
    _json(tmp_path / "source.json", [{"type": "text", "text": "A", "page_idx": 0, "bbox": [1, 2, 3, 4]}])
    _json(tmp_path / "normalized.json", [{"type": "text", "text": "wrong", "page_idx": 0, "bbox": [1, 2, 3, 4]}])
    _json(tmp_path / "candidates.json", [])
    with pytest.raises(DeliveryProjectionError, match="不一致"):
        build_pdf_source_map(source_pdf=source_pdf, source_content_list=tmp_path / "source.json", normalized_content_list=tmp_path / "normalized.json", candidates_path=tmp_path / "candidates.json")
