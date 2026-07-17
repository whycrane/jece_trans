import asyncio
from pathlib import Path

import fitz
import pytest

import core.document_pipeline as pipeline
from core.document_ir import BlockIR, DocumentIR, PageIR


def _pdf(path: Path, pages: int) -> Path:
    document = fitz.open()
    for _ in range(pages):
        document.new_page(width=72, height=72)
    document.save(path)
    document.close()
    return path


def test_mineru_result_is_locked_without_secondary_services(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = _pdf(tmp_path / "source.pdf", 1)
    output = tmp_path / "output"

    async def parsed(_src, parser_dir, source_hash, _cfg, **_kwargs):
        asset = Path(parser_dir) / "mineru" / "assets" / "figure.png"
        asset.parent.mkdir(parents=True, exist_ok=True)
        asset.write_bytes(b"mineru-image")
        return DocumentIR(
            "mineru",
            "test",
            source_hash,
            1,
            [PageIR(0, 72, 72)],
            [
                BlockIR(
                    "p0-b0",
                    "paragraph",
                    0,
                    0,
                    [0, 0, 1000, 200],
                    source_content="Pump",
                ),
                BlockIR(
                    "p0-b1",
                    "figure",
                    0,
                    1,
                    [0, 200, 1000, 1000],
                    asset_ref="assets/figure.png",
                ),
            ],
        )

    async def forbidden(*_args, **_kwargs):
        raise AssertionError("normal MinerU pages must not call visual fallback")

    monkeypatch.setattr(pipeline, "parse_document", parsed)
    monkeypatch.setattr(pipeline.llm, "vision_extract", forbidden)

    ir = asyncio.run(pipeline.build_document_ir(source, output, "sha", {}))

    assert ir.parser_name == "mineru-vlm-fast"
    assert ir.stage_versions["parser"] == pipeline.MINERU_VLM_PIPELINE_VERSION
    assert all(block.locked for block in ir.blocks)
    assert ir.fallback_events == []
    assert (output / "assets" / "figure.png").read_bytes() == b"mineru-image"
    assert (output / "locked_english_ir.json").is_file()
    assert (output / "document_ir.json").is_file()


def test_mineru_failure_reads_every_page_at_300_dpi_with_translation_model(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = _pdf(tmp_path / "source.pdf", 2)
    seen_sizes: list[tuple[int, int]] = []

    async def failed(*_args, **_kwargs):
        raise RuntimeError("offline")

    async def read(image, cfg):
        pixmap = fitz.Pixmap(image)
        seen_sizes.append((pixmap.width, pixmap.height))
        assert cfg == {"request": "cfg"}
        return "Pump P-101"

    monkeypatch.setattr(pipeline, "parse_document", failed)
    monkeypatch.setattr(pipeline.llm, "vision_extract", read)

    ir = asyncio.run(pipeline.build_document_ir(
        source,
        tmp_path / "output",
        "sha",
        {"request": "cfg"},
    ))

    assert seen_sizes == [(300, 300), (300, 300)]
    assert {block.page for block in ir.blocks} == {0, 1}
    assert all(block.source == "translation_model" for block in ir.blocks)
    assert {event.service for event in ir.fallback_events} == {"MinerU"}
    assert any(event.capability == "PDF 结构解析" for event in ir.fallback_events)
    assert all(block.coordinate_space == "normalized" for block in ir.blocks)
    assert all(block.bbox == [0.0, 0.0, 1000.0, 1000.0] for block in ir.blocks)


def test_only_missing_mineru_pages_are_rendered(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = _pdf(tmp_path / "source.pdf", 2)
    seen = 0

    async def parsed(*_args, **_kwargs):
        return DocumentIR(
            "mineru",
            "test",
            "",
            2,
            [PageIR(0, 72, 72), PageIR(1, 72, 72)],
            [BlockIR(
                "p0-b0",
                "paragraph",
                0,
                0,
                [0, 0, 1000, 200],
                source_content="Valve",
            )],
        )

    async def read(_image, _cfg):
        nonlocal seen
        seen += 1
        return "Pump P-101"

    monkeypatch.setattr(pipeline, "parse_document", parsed)
    monkeypatch.setattr(pipeline.llm, "vision_extract", read)

    ir = asyncio.run(pipeline.build_document_ir(
        source,
        tmp_path / "output",
        "sha",
        {},
    ))

    assert seen == 1
    fallback = next(block for block in ir.blocks if block.page == 1)
    assert fallback.source == "translation_model"
    assert fallback.locked is True
    assert [event.page for event in ir.fallback_events] == [1]


def test_mineru_and_translation_model_failure_rejects_incomplete_document(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = _pdf(tmp_path / "source.pdf", 1)
    output = tmp_path / "output"

    async def failed_mineru(*_args, **_kwargs):
        raise RuntimeError("mineru offline")

    async def failed_vision(*_args, **_kwargs):
        raise RuntimeError("vision offline")

    monkeypatch.setattr(pipeline, "parse_document", failed_mineru)
    monkeypatch.setattr(pipeline.llm, "vision_extract", failed_vision)

    with pytest.raises(RuntimeError, match="均未取得完整页面内容"):
        asyncio.run(pipeline.build_document_ir(source, output, "sha", {}))

    assert not (output / "locked_english_ir.json").exists()


def test_pipeline_has_no_legacy_four_model_runtime_dependencies() -> None:
    for name in (
        "collect_primary_sources",
        "fuse_primary_sources",
        "adjudicate_document",
        "paddle_region",
        "unlimited_pages",
        "vision_review",
    ):
        assert not hasattr(pipeline, name)
