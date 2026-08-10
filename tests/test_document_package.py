import base64
import gzip
import json
from pathlib import Path
import re
from urllib.parse import unquote
import zipfile

import fitz
import pytest
from docx import Document

from core.document_export import (
    export_bilingual_web,
    export_editable_docx,
    export_fixed_layout_pdf,
    export_reader_pdf,
)
from core.document_images import export_image_pairs
from core.document_images import export_original_images
from core.document_ir import BlockCandidate, BlockIR, DocumentIR, PageIR
from core.document_package import PackageInput, build_package, validate_legacy_doc, verify_manifest
from core.pdf_markdown import export_translated_markdown


def _ir(*blocks: BlockIR, pages=None) -> DocumentIR:
    return DocumentIR(
        "four-model-fusion",
        "1",
        "hash",
        len(pages or [PageIR(0, 240, 160)]),
        pages or [PageIR(0, 240, 160)],
        list(blocks),
    )


def _legacy_doc_bytes() -> bytes:
    fixture = Path(__file__).with_name("fixtures") / "minimal_word97.doc.gz.b64"
    return gzip.decompress(base64.b64decode(fixture.read_bytes()))


def test_image_export_keeps_original_and_translated_pair(tmp_path):
    assets = tmp_path / "assets"
    assets.mkdir()
    pix = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, 320, 180), False)
    pix.clear_with(255)
    pix.save(assets / "drawing.png")
    ir = _ir(BlockIR(
        "d1", "drawing", 0, 0, [0, 0, 1000, 1000],
        asset_ref="assets/drawing.png", locked=True,
        structured_content={
            "labels": [{"text": "Feed pump", "bbox": [10, 10, 120, 40]}],
            "translated_labels": ["进料泵"],
        },
    ))

    result = export_image_pairs(ir, tmp_path / "images", base_dir=tmp_path)

    assert result.failed == []
    assert (tmp_path / "images/original/drawing.png").is_file()
    assert (tmp_path / "images/translated/drawing.png").is_file()
    mapping = json.loads((tmp_path / "images/image-map.json").read_text(encoding="utf-8"))
    assert mapping["images"][0]["labels"][0] == {
        "english": "Feed pump", "chinese": "进料泵", "protected": False,
    }


def test_image_export_keeps_protected_label_unchanged(tmp_path):
    assets = tmp_path / "assets"
    assets.mkdir()
    pix = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, 160, 80), False)
    pix.clear_with(255)
    pix.save(assets / "tag.png")
    ir = _ir(BlockIR(
        "d1", "drawing", 0, 0, [0, 0, 1000, 1000],
        asset_ref="assets/tag.png", locked=True,
        structured_content={
            "labels": [{"text": "FV-101", "bbox": [10, 10, 80, 30]}],
            "translated_labels": ["FV-101"],
        },
    ))

    export_image_pairs(ir, tmp_path / "images", base_dir=tmp_path)
    mapping = json.loads((tmp_path / "images/image-map.json").read_text(encoding="utf-8"))
    assert mapping["images"][0]["labels"][0]["protected"] is True


def test_word_export_uses_native_table_cells_and_fallback_comment(tmp_path):
    ir = _ir(BlockIR(
        "t1", "table", 0, 0, [0, 0, 1000, 300], locked=True,
        warnings=["表格结构需要复核"],
        structured_content={
            "rows": [["Tag", "Description"], ["FV-101", "Flow control valve"]],
            "translated_rows": [["位号", "说明"], ["FV-101", "流量控制阀"]],
        },
    ))

    path = export_editable_docx(ir, tmp_path / "translated.docx", base_dir=tmp_path)
    doc = Document(path)

    assert doc.tables[0].cell(1, 0).text == "FV-101"
    assert doc.tables[0].cell(1, 1).text == "流量控制阀"
    assert len(doc.comments) == 1
    assert "表格结构需要复核" in next(iter(doc.comments)).text


def test_fixed_layout_pdf_marks_shortened_translation(tmp_path):
    source = tmp_path / "source.pdf"
    pdf = fitz.open()
    pdf.new_page(width=240, height=160).insert_textbox(
        fitz.Rect(10, 10, 80, 30), "Long instruction", fontsize=10,
    )
    pdf.save(source)
    pdf.close()
    ir = _ir(BlockIR(
        "p0-b0", "paragraph", 0, 0, [10, 10, 80, 30],
        source_content="Long instruction",
        translation="这是一个故意超过原始狭小文本框容量的完整中文译文，用于验证明确标记的精简显示。",
        locked=True, translation_status="translated",
    ))

    outputs = export_fixed_layout_pdf(ir, source, tmp_path / "layout.pdf")

    assert outputs.shortened_blocks == ["p0-b0"]
    with fitz.open(outputs.path) as result:
        assert "完整译文见阅读版" in result[0].get_text()


def test_reader_pdf_and_offline_web_contain_full_translation(tmp_path):
    full = "这是完整中文译文，不应被固定版的空间限制截断。"
    ir = _ir(BlockIR(
        "p1", "paragraph", 0, 0, [10, 10, 200, 80],
        source_content="Full source paragraph", translation=full,
        locked=True, translation_status="translated",
    ))

    pdf_path = export_reader_pdf(ir, tmp_path / "reader.pdf", base_dir=tmp_path)
    index = export_bilingual_web(ir, tmp_path / "offline", base_dir=tmp_path)

    assert pdf_path.is_file() and pdf_path.stat().st_size > 0
    page = index.read_text(encoding="utf-8")
    assert full in page
    assert "fetch(" not in (tmp_path / "offline/offline_reader.js").read_text(encoding="utf-8")
    assert (tmp_path / "offline/offline_reader.css").is_file()
    assert "formula_renderer.js" in page
    assert (tmp_path / "offline/formula_renderer.js").is_file()


def test_offline_reader_payload_preserves_duplicate_image_identity_and_marks_missing(tmp_path):
    for directory, payload in (("first", b"first"), ("second", b"second")):
        asset = tmp_path / directory / "same name.png"
        asset.parent.mkdir()
        asset.write_bytes(payload)
    missing_warning = "第2页未提取到有效内容，当前显示原始页面，未翻译"
    ir = _ir(
        BlockIR("first", "figure", 0, 0, [0, 0, 1, 1], asset_ref="first/same name.png"),
        BlockIR("second", "figure", 0, 1, [0, 0, 1, 1], asset_ref="second/same name.png"),
        BlockIR("missing", "figure", 1, 0, [0, 0, 1000, 1000],
                asset_ref="assets/missing.png", warnings=[missing_warning],
                structured_content={"unparsed_page": True}),
        pages=[PageIR(0, 100, 100), PageIR(1, 100, 100, "failed", [missing_warning])],
    )

    index = export_bilingual_web(ir, tmp_path / "offline", base_dir=tmp_path)
    match = re.search(r"window\.__DOCUMENT__ = (.*);</script>", index.read_text(encoding="utf-8"))
    payload = json.loads(match.group(1))
    blocks = {block["id"]: block for block in payload["blocks"]}

    first_ref, second_ref = blocks["first"]["asset_ref"], blocks["second"]["asset_ref"]
    assert first_ref != second_ref
    assert (tmp_path / "offline" / first_ref).read_bytes() == b"first"
    assert (tmp_path / "offline" / second_ref).read_bytes() == b"second"
    assert blocks["missing"]["asset_ref"] == ""
    assert any("图片资源不可用" in warning for warning in blocks["missing"]["warnings"])
    assert ir.blocks[2].asset_ref == "assets/missing.png"


def test_offline_reader_payload_strips_visual_labels_analysis_and_translated_asset(tmp_path):
    asset = tmp_path / "assets" / "drawing.png"
    asset.parent.mkdir()
    asset.write_bytes(b"original-image")
    ir = _ir(BlockIR(
        "visual", "drawing", 0, 0, [0, 0, 1, 1],
        source_content="PRIVATE VISUAL SOURCE",
        final_source="PRIVATE FINAL SOURCE",
        translation="PRIVATE BLOCK TRANSLATION",
        asset_ref="assets/drawing.png",
        warnings=["PUBLIC WARNING"],
        translation_status="not_required",
        confidence_level="high",
        candidates=[BlockCandidate(
            service="PRIVATE CANDIDATE SERVICE",
            content="PRIVATE CANDIDATE CONTENT",
            structured_content={"private": "PRIVATE CANDIDATE DIAGNOSTIC"},
        )],
        structured_content={
            "translated_asset_ref": "assets/translated-drawing.png",
            "labels": [{"text": "PRIVATE LABEL"}],
            "translated_labels": ["私有标签"],
            "analysis": "PRIVATE ANALYSIS",
            "translated_analysis": "私有分析",
            "unknown_visual_diagnostic": {
                "nested": ["PRIVATE UNKNOWN DIAGNOSTIC"],
            },
            "caption": ["Source caption"],
            "translated_caption": ["中文图注"],
            "footnote": ["Source footnote"],
            "translated_footnote": ["中文脚注"],
            "image_only_page": False,
            "unparsed_page": False,
        },
    ))

    index = export_bilingual_web(ir, tmp_path / "offline", base_dir=tmp_path)
    payload = json.loads(re.search(
        r"window\.__DOCUMENT__ = (.*);</script>", index.read_text(encoding="utf-8")
    ).group(1))
    visual = payload["blocks"][0]

    assert visual["asset_ref"].startswith("assets/")
    assert (index.parent / visual["asset_ref"]).read_bytes() == b"original-image"
    assert visual["structured_content"] == {
        "caption": ["Source caption"],
        "translated_caption": ["中文图注"],
        "footnote": ["Source footnote"],
        "translated_footnote": ["中文脚注"],
        "image_only_page": False,
        "unparsed_page": False,
    }
    assert visual["warnings"] == ["PUBLIC WARNING"]
    assert visual["translation_status"] == "not_required"
    assert visual["confidence_level"] == "high"
    public_artifact = json.dumps(visual, ensure_ascii=False, sort_keys=True)
    for private_value in (
        "PRIVATE VISUAL SOURCE",
        "PRIVATE FINAL SOURCE",
        "PRIVATE BLOCK TRANSLATION",
        "PRIVATE CANDIDATE SERVICE",
        "PRIVATE CANDIDATE CONTENT",
        "PRIVATE CANDIDATE DIAGNOSTIC",
        "PRIVATE LABEL",
        "私有标签",
        "PRIVATE ANALYSIS",
        "私有分析",
        "PRIVATE UNKNOWN DIAGNOSTIC",
        "translated-drawing.png",
    ):
        assert private_value not in public_artifact
    assert ir.blocks[0].structured_content["translated_labels"] == ["私有标签"]


def test_asset_backed_table_is_copied_into_offline_reader_and_markdown(tmp_path):
    asset = tmp_path / "assets" / "table scan.png"
    asset.parent.mkdir()
    asset.write_bytes(b"table-image-bytes")
    ir = _ir(BlockIR(
        "table-image", "table", 0, 0, [0, 0, 1, 1],
        asset_ref="assets/table scan.png",
        structured_content={"rows": [], "caption": ["Table scan"]},
    ))

    images = export_original_images(ir, tmp_path / "generated-images", base_dir=tmp_path)
    markdown = export_translated_markdown(ir, tmp_path / "translated.md")
    index = export_bilingual_web(ir, tmp_path / "offline", base_dir=tmp_path)
    payload = json.loads(re.search(
        r"window\.__DOCUMENT__ = (.*);</script>", index.read_text(encoding="utf-8")
    ).group(1))
    table = payload["blocks"][0]

    assert table["asset_ref"].startswith("assets/")
    assert (index.parent / table["asset_ref"]).read_bytes() == b"table-image-bytes"
    assert images.exported == ["table-image"]
    assert "![原始图片]" in markdown.read_text(encoding="utf-8")

    package = _package_input(tmp_path)
    package.artifacts.update(
        bilingual_web=index,
        images=images.image_map,
        translated_markdown=markdown,
    )
    published = build_package(package, tmp_path / "published")
    packaged_markdown = published.root / "outputs/中文译文.md"
    link = re.search(r"!\[原始图片]\(([^)]+)\)", packaged_markdown.read_text(encoding="utf-8")).group(1)
    assert (packaged_markdown.parent / unquote(link)).resolve().read_bytes() == b"table-image-bytes"
    assert (
        published.root / "bilingual-web" / table["asset_ref"]
    ).read_bytes() == b"table-image-bytes"


def _package_input(tmp_path, injected=None, source_suffix=".pdf"):
    artifacts = {
        "source": tmp_path / f"source{source_suffix}",
        "layout_pdf": tmp_path / "layout.pdf",
        "reader_pdf": tmp_path / "reader.pdf",
        "editable_docx": tmp_path / "translated.docx",
        "bilingual_web": tmp_path / "reader/index.html",
        "images": tmp_path / "images/image-map.json",
    }
    for role in ("layout_pdf", "reader_pdf"):
        pdf = fitz.open()
        pdf.new_page().insert_text((20, 40), role)
        pdf.save(artifacts[role])
        pdf.close()
    if source_suffix == ".pdf":
        pdf = fitz.open()
        pdf.new_page().insert_text((20, 40), "source")
        pdf.save(artifacts["source"])
        pdf.close()
    elif source_suffix == ".docx":
        source_document = Document()
        source_document.add_paragraph("Flow meter")
        source_document.save(artifacts["source"])
    elif source_suffix == ".doc":
        artifacts["source"].write_bytes(_legacy_doc_bytes())
    else:
        artifacts["source"].write_text("Flow meter", encoding="utf-8")
    document = Document()
    document.add_paragraph("中文")
    document.save(artifacts["editable_docx"])
    artifacts["bilingual_web"].parent.mkdir(parents=True, exist_ok=True)
    artifacts["bilingual_web"].write_text(
        "<!doctype html><meta charset='utf-8'><link rel='stylesheet' href='offline.css'>中文",
        encoding="utf-8",
    )
    (artifacts["bilingual_web"].parent / "offline.css").write_text("body{}", encoding="utf-8")
    artifacts["images"].parent.mkdir(parents=True, exist_ok=True)
    artifacts["images"].write_text('{"images":[]}', encoding="utf-8")
    return PackageInput(
        source_name=artifacts["source"].name,
        source_root=tmp_path,
        artifacts=artifacts,
        quality={"status": "pass", **(injected or {})},
        versions={"workflow": "1"},
    )


def test_package_contains_required_artifacts_and_verified_hashes(tmp_path):
    result = build_package(_package_input(tmp_path), tmp_path / "publish")
    manifest = json.loads(result.manifest.read_text(encoding="utf-8"))

    assert {item["role"] for item in manifest["artifacts"]} == {
        "source", "layout_pdf", "reader_pdf", "editable_docx", "bilingual_web",
        "images", "quality_html", "quality_json",
    }
    assert verify_manifest(result.manifest).ok is True
    assert result.zip_path.is_file()


def test_package_accepts_utf8_text_as_source_artifact(tmp_path):
    result = build_package(_package_input(tmp_path, source_suffix=".md"), tmp_path / "publish")
    manifest = json.loads(result.manifest.read_text(encoding="utf-8"))

    assert verify_manifest(result.manifest).ok is True
    assert (result.root / "source/source.md").read_text(encoding="utf-8") == "Flow meter"
    assert "translated_markdown" not in {item["role"] for item in manifest["artifacts"]}


def test_package_accepts_converted_docx_source_and_publishes_only_editable_docx(tmp_path):
    result = build_package(_package_input(tmp_path, source_suffix=".docx"), tmp_path / "publish")
    manifest = json.loads(result.manifest.read_text(encoding="utf-8"))

    assert verify_manifest(result.manifest).ok is True
    source = next(item for item in manifest["artifacts"] if item["role"] == "source")
    editable = next(item for item in manifest["artifacts"] if item["role"] == "editable_docx")
    assert source["path"].endswith(".docx")
    assert editable["path"].endswith(".docx")


def test_package_retains_original_doc_source_and_translated_editable_docx(tmp_path):
    result = build_package(_package_input(tmp_path, source_suffix=".doc"), tmp_path / "publish")
    manifest = json.loads(result.manifest.read_text(encoding="utf-8"))
    source = next(item for item in manifest["artifacts"] if item["role"] == "source")
    editable = next(item for item in manifest["artifacts"] if item["role"] == "editable_docx")

    assert verify_manifest(result.manifest).ok is True
    assert source["path"].endswith(".doc")
    assert (result.root / source["path"]).read_bytes() == _legacy_doc_bytes()
    assert editable["path"].endswith(".docx")


def _directory_record_offset(payload: bytearray, name: str) -> int:
    sector_size = 1 << int.from_bytes(payload[30:32], "little")
    directory_sector = int.from_bytes(payload[48:52], "little")
    offset = payload.find(name.encode("utf-16le"), (directory_sector + 1) * sector_size)
    assert offset >= 512 and offset % 128 == 0
    return offset


def _fat_entry_offset(payload: bytearray, sector_id: int) -> int:
    sector_size = 1 << int.from_bytes(payload[30:32], "little")
    fat_sector = int.from_bytes(payload[76:80], "little")
    return (fat_sector + 1) * sector_size + sector_id * 4


def _break_difat_termination(payload: bytearray) -> None:
    payload[68:72] = (0).to_bytes(4, "little")


def _break_fat_marker(payload: bytearray) -> None:
    fat_sector = int.from_bytes(payload[76:80], "little")
    offset = _fat_entry_offset(payload, fat_sector)
    payload[offset : offset + 4] = (0xFFFFFFFE).to_bytes(4, "little")


def _orphan_directory_tree(payload: bytearray) -> None:
    offset = _directory_record_offset(payload, "Root Entry") + 76
    payload[offset : offset + 4] = (0xFFFFFFFF).to_bytes(4, "little")


def _loop_root_stream_chain(payload: bytearray) -> None:
    root = _directory_record_offset(payload, "Root Entry")
    start_sector = int.from_bytes(payload[root + 116 : root + 120], "little")
    offset = _fat_entry_offset(payload, start_sector)
    payload[offset : offset + 4] = start_sector.to_bytes(4, "little")


def _mismatch_word_stream_size(payload: bytearray) -> None:
    word = _directory_record_offset(payload, "WordDocument")
    size = int.from_bytes(payload[word + 120 : word + 128], "little")
    payload[word + 120 : word + 128] = (size + 512).to_bytes(8, "little")


def _break_word_fib(payload: bytearray) -> None:
    offset = payload.find(b"\xec\xa5")
    assert offset >= 0
    payload[offset : offset + 2] = b"\x00\x00"


def _nest_root_word_inventory(payload: bytearray) -> None:
    root = _directory_record_offset(payload, "Root Entry")
    nested = root + 7 * 128
    assert payload[nested + 66] == 0
    encoded = "Nested\x00".encode("utf-16le")
    payload[nested : nested + len(encoded)] = encoded
    payload[nested + 64 : nested + 66] = len(encoded).to_bytes(2, "little")
    payload[nested + 66 : nested + 68] = bytes((1, 1))
    payload[nested + 68 : nested + 76] = (0xFFFFFFFF).to_bytes(4, "little") * 2
    payload[nested + 76 : nested + 80] = payload[root + 76 : root + 80]
    payload[nested + 116 : nested + 120] = (0xFFFFFFFE).to_bytes(4, "little")
    payload[root + 76 : root + 80] = (7).to_bytes(4, "little")


@pytest.mark.parametrize(
    "mutation",
    (
        _break_difat_termination,
        _break_fat_marker,
        _orphan_directory_tree,
        _loop_root_stream_chain,
        _mismatch_word_stream_size,
        _break_word_fib,
        _nest_root_word_inventory,
    ),
    ids=(
        "difat-termination", "fat-marker", "orphan-directory", "fat-loop",
        "stream-size", "word-fib", "nested-word-inventory",
    ),
)
def test_legacy_doc_validator_rejects_malformed_allocation_graphs(tmp_path, mutation):
    payload = bytearray(_legacy_doc_bytes())
    mutation(payload)
    source = tmp_path / "malformed.doc"
    source.write_bytes(payload)

    with pytest.raises(ValueError, match="DOC 文件容器无效"):
        validate_legacy_doc(source)


def test_package_accepts_optional_translated_markdown(tmp_path):
    package = _package_input(tmp_path)
    markdown = tmp_path / "translated.md"
    markdown.write_text("<!-- page:1 -->\n\n## 第 1 页\n\n中文\n", encoding="utf-8")
    package.artifacts["translated_markdown"] = markdown

    result = build_package(package, tmp_path / "publish")
    manifest = json.loads(result.manifest.read_text(encoding="utf-8"))

    assert (result.root / "outputs/中文译文.md").read_text(encoding="utf-8") == markdown.read_text(encoding="utf-8")
    assert "translated_markdown" in {item["role"] for item in manifest["artifacts"]}
    assert verify_manifest(result.manifest).ok is True


def test_packaged_markdown_image_links_resolve_for_spaces_duplicates_and_failed_page(tmp_path):
    assets = tmp_path / "assets"
    nested = tmp_path / "nested"
    assets.mkdir()
    nested.mkdir()
    (assets / "same name.png").write_bytes(b"first")
    (nested / "same name.png").write_bytes(b"second")
    preview = assets / "failed page.png"
    preview.write_bytes(b"preview")
    warning = "第2页未提取到有效内容，当前显示原始页面，未翻译"
    ir = _ir(
        BlockIR("first", "figure", 0, 0, [0, 0, 1, 1], asset_ref="assets/same name.png"),
        BlockIR("second", "chart", 0, 1, [0, 0, 1, 1], asset_ref="nested/same name.png"),
        BlockIR("failed", "figure", 1, 0, [0, 0, 1000, 1000],
                asset_ref="assets/failed page.png", warnings=[warning],
                structured_content={"unparsed_page": True}),
        pages=[PageIR(0, 100, 100), PageIR(1, 100, 100, "failed", [warning])],
    )
    images = export_original_images(ir, tmp_path / "generated-images", base_dir=tmp_path)
    markdown = export_translated_markdown(ir, tmp_path / "generated.md")
    package = _package_input(tmp_path)
    package.artifacts["images"] = images.image_map
    package.artifacts["translated_markdown"] = markdown

    result = build_package(package, tmp_path / "publish")
    packaged_markdown = result.root / "outputs/中文译文.md"
    content = packaged_markdown.read_text(encoding="utf-8")
    links = re.findall(r"!\[[^]]*]\(([^)]+)\)", content)

    assert len(links) == 3
    assert len(set(links)) == 3
    assert any("%20" in link for link in links)
    assert all((packaged_markdown.parent / unquote(link)).resolve().is_file() for link in links)
    assert warning in content


def test_packaged_markdown_does_not_reassign_missing_image_to_next_block(tmp_path):
    asset = tmp_path / "assets" / "available.png"
    asset.parent.mkdir()
    asset.write_bytes(b"available")
    ir = _ir(
        BlockIR("missing", "figure", 0, 0, [0, 0, 1, 1], asset_ref="assets/missing.png"),
        BlockIR("available", "figure", 0, 1, [0, 0, 1, 1], asset_ref="assets/available.png"),
    )
    images = export_original_images(ir, tmp_path / "generated-images", base_dir=tmp_path)
    markdown = export_translated_markdown(ir, tmp_path / "generated.md")
    package = _package_input(tmp_path)
    package.artifacts.update(images=images.image_map, translated_markdown=markdown)

    result = build_package(package, tmp_path / "publish")
    content = (result.root / "outputs/中文译文.md").read_text(encoding="utf-8")

    assert content.count("![原始图片]") == 1
    assert "available.png" in content
    assert "missing.png" not in content
    assert "原始图片资源不可用" in content


def test_legacy_markdown_fallback_consumes_failed_image_map_slot(tmp_path):
    package = _package_input(tmp_path)
    original = package.artifacts["images"].parent / "original"
    original.mkdir()
    (original / "valid.png").write_bytes(b"valid")
    package.artifacts["images"].write_text(json.dumps({
        "schema_version": 2,
        "images": [
            {"block_id": "missing", "original": "", "translated": "", "status": "failed"},
            {"block_id": "valid", "original": "original/valid.png", "translated": "", "status": "ok"},
        ],
    }), encoding="utf-8")
    markdown = tmp_path / "legacy.md"
    markdown.write_text(
        "![原始图片](assets/missing.png)\n\n![原始图片](assets/valid.png)\n",
        encoding="utf-8",
    )
    package.artifacts["translated_markdown"] = markdown

    result = build_package(package, tmp_path / "publish")
    content = (result.root / "outputs/中文译文.md").read_text(encoding="utf-8")

    assert content.count("原始图片资源不可用") == 1
    assert content.count("![原始图片]") == 1
    assert content.index("原始图片资源不可用") < content.index("![原始图片]")
    link = re.search(r"!\[原始图片]\(([^)]+)\)", content).group(1)
    assert (result.root / "outputs" / unquote(link)).resolve().read_bytes() == b"valid"


def test_package_still_rejects_missing_required_and_unknown_roles(tmp_path):
    (tmp_path / "missing").mkdir()
    missing = _package_input(tmp_path / "missing")
    missing.artifacts.pop("images")
    with pytest.raises(ValueError, match="缺少"):
        build_package(missing, tmp_path / "missing-publish")

    (tmp_path / "unknown").mkdir()
    unknown = _package_input(tmp_path / "unknown")
    extra = unknown.source_root / "extra.txt"
    extra.write_text("extra", encoding="utf-8")
    unknown.artifacts["unexpected"] = extra
    with pytest.raises(ValueError, match="未知"):
        build_package(unknown, tmp_path / "unknown-publish")


def test_manifest_verifier_rejects_missing_required_and_unknown_roles(tmp_path):
    missing = build_package(_package_input(tmp_path), tmp_path / "publish-missing")
    data = json.loads(missing.manifest.read_text(encoding="utf-8"))
    data["artifacts"] = [record for record in data["artifacts"] if record["role"] != "images"]
    missing.manifest.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    assert verify_manifest(missing.manifest).ok is False

    unknown_root = tmp_path / "unknown-case"
    unknown_root.mkdir()
    unknown = build_package(_package_input(unknown_root), tmp_path / "publish-unknown")
    data = json.loads(unknown.manifest.read_text(encoding="utf-8"))
    extra = dict(data["artifacts"][0])
    extra["role"] = "unexpected"
    data["artifacts"].append(extra)
    unknown.manifest.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    verification = verify_manifest(unknown.manifest)
    assert verification.ok is False
    assert any("未知角色" in error for error in verification.errors)


def test_manifest_and_report_never_contain_credentials_or_internal_urls(tmp_path):
    result = build_package(_package_input(tmp_path, injected={
        "api_key": "secret-value", "base_url": "http://mineru.internal:8000",
    }), tmp_path / "publish")
    public = (
        result.manifest.read_text(encoding="utf-8")
        + result.quality_json.read_text(encoding="utf-8")
        + result.quality_html.read_text(encoding="utf-8")
    )

    assert "secret-value" not in public
    assert "mineru.internal" not in public
    with zipfile.ZipFile(result.zip_path) as archive:
        assert not any(Path(item.filename).is_absolute() for item in archive.infolist())


def test_manifest_verification_detects_modified_artifact(tmp_path):
    result = build_package(_package_input(tmp_path), tmp_path / "publish")
    manifest = json.loads(result.manifest.read_text(encoding="utf-8"))
    reader = next(item for item in manifest["artifacts"] if item["role"] == "reader_pdf")
    (result.root / reader["path"]).write_bytes(b"changed")

    verification = verify_manifest(result.manifest)

    assert verification.ok is False
    assert any("哈希" in error for error in verification.errors)


def test_package_zip_is_deterministic_for_identical_inputs(tmp_path):
    package = _package_input(tmp_path)
    first = build_package(package, tmp_path / "publish-a")
    second = build_package(package, tmp_path / "publish-b")

    assert first.zip_path.read_bytes() == second.zip_path.read_bytes()
