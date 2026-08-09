import json
from pathlib import Path

import fitz
import pytest

from core.comparison_manifest import (
    ComparisonManifestError,
    build_pdf_comparison_manifest,
    write_comparison_manifest,
)
from core.delivery_projection import build_pdf_source_map, project_pdf_delivery


def _projected_ir(tmp_path: Path):
    pdf = fitz.open()
    pdf.new_page(width=200, height=300)
    pdf.new_page(width=200, height=300)
    source_pdf = tmp_path / "source.pdf"
    pdf.save(source_pdf)
    pdf.close()
    source = [{"type": "text", "text": "Alpha", "page_idx": 0, "bbox": [1, 2, 3, 4]}]
    for name, value in (("source.json", source), ("normalized.json", source), ("candidates.json", [])):
        (tmp_path / name).write_text(json.dumps(value), encoding="utf-8")
    source_map = build_pdf_source_map(source_pdf=source_pdf, source_content_list=tmp_path / "source.json", normalized_content_list=tmp_path / "normalized.json", candidates_path=tmp_path / "candidates.json")
    return project_pdf_delivery(source_pdf=source_pdf, source_hash="a" * 64, translated_items=[{**source[0], "translated_text": "阿尔法", "translation_status": "success"}], source_map=source_map, asset_root=tmp_path)


def test_manifest_is_whitelisted_and_pages_are_one_based(tmp_path: Path):
    ir = _projected_ir(tmp_path)
    ir.blocks[0].structured_content.update({"asset_root": "/private/secrets", "raw_ref": "/private/raw", "api_key": "nope", "unknown": "drop"})
    ir.blocks[0].warnings.append("模型错误：/private/response-with-secret")
    manifest = build_pdf_comparison_manifest(ir, upstream_commit="0257013")

    assert manifest["schema_version"] == 1
    assert manifest["engine"] == "pdf_trans"
    assert manifest["source_kind"] == "pdf"
    assert manifest["units"][0]["source_pages"] == [1]
    assert "/private/" not in json.dumps(manifest, ensure_ascii=False)
    assert "api_key" not in json.dumps(manifest, ensure_ascii=False)
    assert set(manifest["units"][0]) <= {"id", "type", "order", "source_pages", "bbox", "source_content", "translated_content", "translation_status", "warnings", "asset_ref", "structured_content"}


def test_manifest_never_converts_failed_source_to_translation(tmp_path: Path):
    ir = _projected_ir(tmp_path)
    ir.blocks[0].translation = ""
    ir.blocks[0].translation_status = "failed"
    manifest = build_pdf_comparison_manifest(ir, upstream_commit="x")
    assert manifest["units"][0]["source_content"] == "Alpha"
    assert manifest["units"][0]["translated_content"] == ""


def test_manifest_sanitizes_nonstandard_translation_status(tmp_path: Path):
    ir = _projected_ir(tmp_path)
    ir.blocks[0].translation_status = "/private/model-error"
    manifest = build_pdf_comparison_manifest(ir, upstream_commit="x")
    assert manifest["units"][0]["translation_status"] == "unknown"
    assert "/private/" not in json.dumps(manifest, ensure_ascii=False)
    ir.blocks[0].translation_status = {"status": "success"}
    assert build_pdf_comparison_manifest(ir, upstream_commit="x")["units"][0]["translation_status"] == "unknown"


def test_manifest_rejects_nonfinite_or_malformed_geometry(tmp_path: Path):
    ir = _projected_ir(tmp_path)
    ir.blocks[0].bbox = [float("nan"), 0, 1, 2]
    with pytest.raises(ComparisonManifestError, match="坐标"):
        build_pdf_comparison_manifest(ir, upstream_commit="x")
    ir = _projected_ir(tmp_path)
    ir.blocks[0].structured_content["source_page_indices"] = [99]
    with pytest.raises(ComparisonManifestError, match="页码"):
        build_pdf_comparison_manifest(ir, upstream_commit="x")


def test_manifest_keeps_partial_auxiliary_translation_slots(tmp_path: Path):
    source = [{"type": "image", "img_path": "assets/a.png", "image_caption": ["First", "Second"], "page_idx": 0, "bbox": [1, 2, 3, 4]}]
    pdf = fitz.open()
    pdf.new_page(width=200, height=300)
    source_pdf = tmp_path / "auxiliary.pdf"
    pdf.save(source_pdf)
    pdf.close()
    for name, value in (("source.json", source), ("normalized.json", source), ("candidates.json", [])):
        (tmp_path / name).write_text(json.dumps(value), encoding="utf-8")
    (tmp_path / "assets").mkdir()
    (tmp_path / "assets" / "a.png").write_bytes(b"png")
    source_map = build_pdf_source_map(source_pdf=source_pdf, source_content_list=tmp_path / "source.json", normalized_content_list=tmp_path / "normalized.json", candidates_path=tmp_path / "candidates.json")
    ir = project_pdf_delivery(source_pdf=source_pdf, source_hash="a" * 64, source_map=source_map, asset_root=tmp_path, translated_items=[{**source[0], "translated_image_caption": [None, "第二"], "auxiliary_translation": {"image_caption": [{"translation_status": "failed"}, {"translation_status": "success"}]}}])
    manifest = build_pdf_comparison_manifest(ir, upstream_commit="0257013")
    assert manifest["units"][0]["structured_content"]["caption"] == ["First", "Second"]
    assert manifest["units"][0]["structured_content"]["translated_caption"] == ["", "第二"]


def test_manifest_write_is_atomic_and_refuses_unsafe_targets(tmp_path: Path, monkeypatch):
    root = tmp_path / "version"
    root.mkdir()
    destination = root / "comparison_manifest.json"
    destination.write_text("old", encoding="utf-8")
    manifest = {"schema_version": 1, "engine": "pdf_trans", "source_kind": "pdf", "units": []}

    import core.comparison_manifest as module
    original_replace = module.os.replace
    def broken_replace(*_args):
        raise OSError("broken")
    monkeypatch.setattr(module.os, "replace", broken_replace)
    with pytest.raises(ComparisonManifestError, match="写入失败"):
        write_comparison_manifest(destination, manifest)
    assert destination.read_text(encoding="utf-8") == "old"
    assert not list(root.glob(".comparison_manifest.*.tmp"))
    monkeypatch.setattr(module.os, "replace", original_replace)
    assert write_comparison_manifest(destination, manifest) == destination
    assert json.loads(destination.read_text(encoding="utf-8"))["engine"] == "pdf_trans"
    with pytest.raises(ComparisonManifestError, match="版本目录"):
        write_comparison_manifest(tmp_path / "missing" / "manifest.json", manifest)
