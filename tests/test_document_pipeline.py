import asyncio
from pathlib import Path

import fitz
import pytest

import core.document_pipeline as pipeline
from core.document_ir import BlockIR, DocumentIR, PageIR


def _pdf(path: Path, pages: int, *, text: str = "") -> Path:
    document = fitz.open()
    for page_number in range(pages):
        page = document.new_page(width=144, height=144)
        if text:
            page.insert_text((12, 36), f"{text} {page_number + 1}")
    document.save(path)
    document.close()
    return path


def _mineru_ir(source_hash: str, pages: int, blocks: list[BlockIR]) -> DocumentIR:
    return DocumentIR(
        "mineru", "test", source_hash, pages,
        [PageIR(index, 144, 144) for index in range(pages)], blocks,
    )


def test_native_text_pdf_calls_mineru_once_for_complete_document(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = _pdf(tmp_path / "native.pdf", 2, text="Pump station inlet")
    output = tmp_path / "output"
    calls = []

    async def parsed(src, parser_dir, source_hash, cfg, **kwargs):
        calls.append((src, parser_dir, source_hash, cfg, kwargs))
        return _mineru_ir(source_hash, 2, [
            BlockIR("p0-text", "paragraph", 0, 0, [0, 0, 1000, 200], source_content="Pump"),
            BlockIR("p1-text", "paragraph", 1, 1, [0, 0, 1000, 200], source_content="Valve"),
        ])

    monkeypatch.setattr(pipeline, "parse_document", parsed)
    ir = asyncio.run(pipeline.build_document_ir(source, output, "sha", {"cfg": True}))

    assert len(calls) == 1
    assert calls[0][:4] == (
        source, output / "mineru-request", "sha", {"cfg": True},
    )
    assert set(calls[0][4]) == {"effort", "cancelled"}
    assert calls[0][4]["effort"] == "medium"
    assert callable(calls[0][4]["cancelled"])
    assert [page.parse_status for page in ir.pages] == ["parsed", "parsed"]


def test_pdf_metadata_preflight_still_reads_only_page_geometry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = _pdf(tmp_path / "native.pdf", 1, text="Native source text")

    def forbidden_text_extraction(*_args, **_kwargs):
        raise AssertionError("metadata preflight must not extract native text")

    monkeypatch.setattr(fitz.Page, "get_text", forbidden_text_extraction)

    metadata = pipeline._read_pdf_metadata(source)

    assert metadata.page_count == 1
    assert [(page.width, page.height) for page in metadata.pages] == [(144, 144)]


def test_successful_two_page_result_is_aligned_parsed_and_locked(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = _pdf(tmp_path / "source.pdf", 2)
    output = tmp_path / "output"
    stages = []

    async def parsed(_src, _parser_dir, source_hash, _cfg, **_kwargs):
        return _mineru_ir(source_hash, 2, [
            BlockIR("p0-b0", "paragraph", 0, 0, [0, 0, 500, 100], source_content="First"),
            BlockIR("p1-b0", "table", 1, 1, [0, 0, 500, 100],
                    structured_content={"rows": [["Tag", "Value"]]}),
        ])

    monkeypatch.setattr(pipeline, "parse_document", parsed)
    ir = asyncio.run(pipeline.build_document_ir(
        source, output, "sha", {}, progress=lambda *values: stages.append(values),
    ))

    assert [page.index for page in ir.pages] == [0, 1]
    assert [(page.width, page.height) for page in ir.pages] == [(144, 144), (144, 144)]
    assert [page.parse_status for page in ir.pages] == ["parsed", "parsed"]
    assert all(block.locked and block.final_source == "mineru" for block in ir.blocks)
    assert ir.parser_name == "mineru-full-document"
    assert ir.stage_versions["parser"] == pipeline.PDF_MINERU_PIPELINE_VERSION
    assert pipeline.FOUR_MODEL_PIPELINE_VERSION == pipeline.PDF_MINERU_PIPELINE_VERSION
    assert {stage for stage, _done, _total in stages} == {
        "准备解析…", "MinerU整篇解析…", "校验原生文字层…", "整理页码与图片…",
    }
    assert ir.stage_versions["native_text"].startswith("pymupdf-native-reconcile:")
    assert (output / "locked_english_ir.json").is_file()
    assert (output / "document_ir.json").is_file()


def test_missing_mineru_page_becomes_failed_original_page_figure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = _pdf(tmp_path / "source.pdf", 2)
    output = tmp_path / "output"

    async def parsed(_src, _parser_dir, source_hash, _cfg, **_kwargs):
        return _mineru_ir(source_hash, 1, [
            BlockIR("p0-b0", "paragraph", 0, 0, [0, 0, 1000, 100], source_content="Valve"),
        ])

    monkeypatch.setattr(pipeline, "parse_document", parsed)
    ir = asyncio.run(pipeline.build_document_ir(source, output, "sha", {}))

    assert [page.parse_status for page in ir.pages] == ["parsed", "failed"]
    assert [page.translation_disposition for page in ir.pages] == [
        "translated", "parse_failed",
    ]
    fallback = next(block for block in ir.blocks if block.page == 1)
    assert fallback.type == "figure"
    assert fallback.source == "pdf_page_fallback"
    assert fallback.structured_content == {"unparsed_page": True, "caption": []}
    assert fallback.confidence_level == "failed"
    assert fallback.bbox == [0.0, 0.0, 1000.0, 1000.0]
    assert fallback.warnings == ["第2页未提取到有效内容，当前显示原始页面，未翻译"]
    asset = output / fallback.asset_ref
    assert asset.name == "unparsed-page-0002.png"
    assert asset.is_file()
    pixmap = fitz.Pixmap(asset)
    assert (pixmap.width, pixmap.height) == (300, 300)


def test_total_mineru_failure_returns_all_failed_original_previews(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = _pdf(tmp_path / "source.pdf", 2)
    output = tmp_path / "output"

    async def failed(*_args, **_kwargs):
        raise RuntimeError("Authorization: Bearer super-secret")

    monkeypatch.setattr(pipeline, "parse_document", failed)
    ir = asyncio.run(pipeline.build_document_ir(source, output, "sha", {}))

    assert [page.parse_status for page in ir.pages] == ["failed", "failed"]
    assert [page.translation_disposition for page in ir.pages] == [
        "parse_failed", "parse_failed",
    ]
    assert len(ir.blocks) == 2
    assert all(block.source == "pdf_page_fallback" for block in ir.blocks)
    assert all((output / block.asset_ref).is_file() for block in ir.blocks)
    assert any("MinerU整篇解析失败" in warning for warning in ir.warnings)
    assert "super-secret" not in " ".join(ir.warnings)
    event = ir.fallback_events[0]
    assert (event.service, event.capability, event.fallback) == (
        "MinerU", "整篇PDF解析", "显示PDF原页",
    )


def test_mixed_page_with_native_text_does_not_bypass_mineru(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = tmp_path / "mixed.pdf"
    image = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, 100, 100), False)
    image.clear_with(220)
    document = fitz.open()
    page = document.new_page(width=144, height=144)
    page.insert_image(fitz.Rect(20, 40, 120, 140), pixmap=image)
    page.insert_text((12, 24), "Pump station inlet control valve")
    document.save(source)
    document.close()
    calls = 0

    async def parsed(_src, _parser_dir, source_hash, _cfg, **_kwargs):
        nonlocal calls
        calls += 1
        return _mineru_ir(source_hash, 1, [
            BlockIR("p0-b0", "paragraph", 0, 0, [0, 0, 1000, 100], source_content="Valve"),
        ])

    monkeypatch.setattr(pipeline, "parse_document", parsed)
    ir = asyncio.run(pipeline.build_document_ir(source, tmp_path / "output", "sha", {}))

    assert calls == 1
    assert ir.pages[0].translation_disposition == "translated"
    assert [block.id for block in ir.blocks] == ["p0-b0"]
    assert {block.source for block in ir.blocks} == {"mineru"}


def test_out_of_range_blocks_are_dropped(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = _pdf(tmp_path / "source.pdf", 1)

    async def parsed(_src, _parser_dir, source_hash, _cfg, **_kwargs):
        return _mineru_ir(source_hash, 4, [
            BlockIR("valid", "paragraph", 0, 0, [0, 0, 10, 10], source_content="Valid"),
            BlockIR("invalid", "paragraph", 3, 1, [0, 0, 10, 10], source_content="Invalid"),
        ])

    monkeypatch.setattr(pipeline, "parse_document", parsed)
    ir = asyncio.run(pipeline.build_document_ir(source, tmp_path / "output", "sha", {}))

    assert [block.id for block in ir.blocks] == ["valid"]
    assert any("超出PDF页数" in warning for warning in ir.warnings)


def test_missing_image_with_other_usable_text_makes_page_partial(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = _pdf(tmp_path / "source.pdf", 1)

    async def parsed(_src, _parser_dir, source_hash, _cfg, **_kwargs):
        return _mineru_ir(source_hash, 1, [
            BlockIR("text", "paragraph", 0, 0, [0, 0, 10, 10], source_content="Valve"),
            BlockIR("image", "figure", 0, 1, [0, 10, 10, 20], asset_ref="assets/missing.png"),
        ])

    monkeypatch.setattr(pipeline, "parse_document", parsed)
    ir = asyncio.run(pipeline.build_document_ir(source, tmp_path / "output", "sha", {}))

    assert ir.pages[0].parse_status == "partial"
    assert ir.pages[0].warnings == ["MinerU图片资源缺失"]
    assert next(block for block in ir.blocks if block.id == "image").warnings == ["MinerU图片资源缺失"]


def test_valid_image_without_text_becomes_scope_skipped_original_page_preview(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = _pdf(tmp_path / "source.pdf", 1)
    output = tmp_path / "output"

    async def parsed(_src, parser_dir, source_hash, _cfg, **_kwargs):
        asset = parser_dir / "mineru" / "assets" / "figure.png"
        asset.parent.mkdir(parents=True)
        asset.write_bytes(b"figure")
        return _mineru_ir(source_hash, 1, [
            BlockIR("image", "figure", 0, 0, [0, 0, 10, 10], asset_ref="assets/figure.png"),
        ])

    monkeypatch.setattr(pipeline, "parse_document", parsed)
    ir = asyncio.run(pipeline.build_document_ir(source, output, "sha", {}))

    assert ir.pages[0].parse_status == "parsed"
    assert ir.pages[0].translation_disposition == "image_only_skipped"
    assert ir.pages[0].warnings == ["本页仅包含图片内容，按当前文本翻译模式未翻译"]
    assert len(ir.blocks) == 1
    preview = ir.blocks[0]
    assert preview.id == "p0-pdf-page-scope-skip"
    assert preview.source == "pdf_page_scope_skip"
    assert preview.structured_content == {"image_only_page": True, "caption": []}
    assert preview.bbox == [0.0, 0.0, 1000.0, 1000.0]
    assert preview.coordinate_space == "normalized"
    assert preview.warnings == ["本页仅包含图片内容，按当前文本翻译模式未翻译"]
    assert preview.asset_ref != "assets/figure.png"
    assert (output / preview.asset_ref).is_file()
    assert not (output / "assets/figure.png").exists()
    assert (output / "mineru-request/mineru/assets/figure.png").is_file()


def test_asset_backed_empty_table_becomes_scope_skipped_original_page_preview(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = _pdf(tmp_path / "source.pdf", 1)
    output = tmp_path / "output"

    async def parsed(_src, parser_dir, source_hash, _cfg, **_kwargs):
        asset = parser_dir / "mineru" / "assets" / "table.png"
        asset.parent.mkdir(parents=True)
        asset.write_bytes(b"table-image")
        return _mineru_ir(source_hash, 1, [
            BlockIR(
                "table", "table", 0, 0, [0, 0, 1000, 1000],
                structured_content={"rows": []}, asset_ref="assets/table.png",
            ),
        ])

    monkeypatch.setattr(pipeline, "parse_document", parsed)
    ir = asyncio.run(pipeline.build_document_ir(source, output, "sha", {}))

    assert ir.pages[0].parse_status == "parsed"
    assert ir.pages[0].translation_disposition == "image_only_skipped"
    assert [block.source for block in ir.blocks] == ["pdf_page_scope_skip"]
    assert ir.blocks[0].structured_content == {"image_only_page": True, "caption": []}
    assert (output / ir.blocks[0].asset_ref).is_file()
    assert not any(block.structured_content.get("unparsed_page") for block in ir.blocks)


def test_scanned_page_discards_mineru_ocr_and_uses_scope_preview(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = tmp_path / "scanned.pdf"
    image = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, 200, 200), False)
    image.clear_with(180)
    document = fitz.open()
    page = document.new_page(width=144, height=144)
    page.insert_image(fitz.Rect(8, 8, 136, 136), pixmap=image)
    document.save(source)
    document.close()
    output = tmp_path / "output"

    async def parsed(_src, _parser_dir, source_hash, _cfg, **_kwargs):
        return _mineru_ir(source_hash, 1, [
            BlockIR(
                "p0-ocr", "paragraph", 0, 0, [50, 50, 950, 200],
                source_content="SCANNED PUMP LABEL",
            ),
        ])

    monkeypatch.setattr(pipeline, "parse_document", parsed)
    ir = asyncio.run(pipeline.build_document_ir(source, output, "sha", {}))

    assert ir.pages[0].parse_status == "parsed"
    assert ir.pages[0].translation_disposition == "image_only_skipped"
    assert [block.source for block in ir.blocks] == ["pdf_page_scope_skip"]
    assert all("SCANNED PUMP LABEL" not in block.source_content for block in ir.blocks)
    assert (output / ir.blocks[0].asset_ref).is_file()


def test_visual_analysis_without_asset_becomes_failed_page_preview(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = _pdf(tmp_path / "source.pdf", 1)
    output = tmp_path / "output"

    async def parsed(_src, _parser_dir, source_hash, _cfg, **_kwargs):
        return _mineru_ir(source_hash, 1, [
            BlockIR(
                "visual-analysis", "figure", 0, 0, [0, 0, 1000, 1000],
                source_content="PUMP LABEL",
                structured_content={"analysis": "PUMP LABEL"},
            ),
        ])

    monkeypatch.setattr(pipeline, "parse_document", parsed)
    ir = asyncio.run(pipeline.build_document_ir(source, output, "sha", {}))

    assert ir.page_profiles[0].image_ratio < 0.40
    assert ir.pages[0].parse_status == "failed"
    assert ir.pages[0].translation_disposition == "parse_failed"
    assert len(ir.blocks) == 1
    assert ir.blocks[0].source == "pdf_page_fallback"
    assert ir.blocks[0].structured_content == {"unparsed_page": True, "caption": []}
    assert (output / ir.blocks[0].asset_ref).is_file()


def test_scope_skip_preserves_promoted_asset_shared_with_retained_page(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = _pdf(tmp_path / "source.pdf", 2)
    output = tmp_path / "output"

    async def parsed(_src, parser_dir, source_hash, _cfg, **_kwargs):
        asset = parser_dir / "mineru" / "assets" / "shared.png"
        asset.parent.mkdir(parents=True)
        asset.write_bytes(b"shared-image")
        return _mineru_ir(source_hash, 2, [
            BlockIR(
                "skipped-image", "figure", 0, 0, [0, 0, 1000, 1000],
                asset_ref="assets/shared.png",
            ),
            BlockIR(
                "retained-image", "figure", 1, 0, [0, 0, 1000, 1000],
                structured_content={"caption": ["Pump station diagram"]},
                asset_ref="assets/shared.png",
            ),
        ])

    monkeypatch.setattr(pipeline, "parse_document", parsed)
    ir = asyncio.run(pipeline.build_document_ir(source, output, "sha", {}))

    assert [page.translation_disposition for page in ir.pages] == [
        "image_only_skipped", "translated",
    ]
    assert [block.id for block in ir.blocks if block.page == 1] == ["retained-image"]
    assert (output / "assets/shared.png").read_bytes() == b"shared-image"


def test_cancelled_mineru_parse_propagates(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = _pdf(tmp_path / "source.pdf", 1)

    async def cancelled(*_args, **_kwargs):
        raise asyncio.CancelledError

    monkeypatch.setattr(pipeline, "parse_document", cancelled)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(pipeline.build_document_ir(source, tmp_path / "output", "sha", {}))


def test_cancellation_after_page_classification_prevents_locked_ir_publish(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = _pdf(tmp_path / "source.pdf", 1)
    output = tmp_path / "output"
    state = {"cancelled": False}
    classify = pipeline._classify_and_fill_pages

    async def parsed(_src, _parser_dir, source_hash, _cfg, **_kwargs):
        return _mineru_ir(source_hash, 1, [
            BlockIR("text", "paragraph", 0, 0, [0, 0, 1000, 100], source_content="Valve"),
        ])

    def classify_then_cancel(*args, **kwargs):
        classify(*args, **kwargs)
        state["cancelled"] = True

    monkeypatch.setattr(pipeline, "parse_document", parsed)
    monkeypatch.setattr(pipeline, "_classify_and_fill_pages", classify_then_cancel)

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(pipeline.build_document_ir(
            source, output, "sha", {}, cancelled=lambda: state["cancelled"],
        ))

    assert not (output / "locked_english_ir.json").exists()


def test_failed_page_render_error_propagates(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = _pdf(tmp_path / "source.pdf", 1)

    async def parsed(_src, _parser_dir, source_hash, _cfg, **_kwargs):
        return _mineru_ir(source_hash, 0, [])

    monkeypatch.setattr(pipeline, "parse_document", parsed)

    def failed_render(*_args, **_kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(pipeline, "_append_failed_page", failed_render)

    with pytest.raises(OSError, match="disk full"):
        asyncio.run(pipeline.build_document_ir(source, tmp_path / "output", "sha", {}))
