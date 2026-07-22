import json
from pathlib import Path

from core.document_images import export_original_images
from core.document_ir import BlockIR, DocumentIR, PageIR


def _ir(*blocks: BlockIR) -> DocumentIR:
    return DocumentIR("mineru", "1", "hash", 1, [PageIR(0, 100, 100)], list(blocks))


def test_original_image_export_copies_identical_bytes_without_translated_directory(tmp_path: Path):
    asset = tmp_path / "assets" / "diagram.png"
    asset.parent.mkdir()
    asset.write_bytes(b"exact-source-image")

    result = export_original_images(
        _ir(BlockIR("fig", "figure", 0, 0, [0, 0, 1, 1], asset_ref="assets/diagram.png")),
        tmp_path / "images",
        base_dir=tmp_path,
    )

    assert result.exported == ["fig"]
    assert result.failed == []
    assert (tmp_path / "images/original/diagram.png").read_bytes() == asset.read_bytes()
    assert not (tmp_path / "images/translated").exists()
    mapping = json.loads(result.image_map.read_text(encoding="utf-8"))
    assert mapping == {"schema_version": 2, "images": [{
        "block_id": "fig", "original": "original/diagram.png", "translated": "", "status": "ok",
    }]}


def test_original_image_export_records_traversal_failure_safely(tmp_path: Path):
    outside = tmp_path.parent / "outside-task3.png"
    outside.write_bytes(b"secret")
    block = BlockIR("bad", "figure", 0, 0, [0, 0, 1, 1], asset_ref="../outside-task3.png")

    result = export_original_images(_ir(block), tmp_path / "images", base_dir=tmp_path)

    assert result.exported == []
    assert result.failed == ["bad"]
    assert not any((tmp_path / "images/original").iterdir())
    record = json.loads(result.image_map.read_text(encoding="utf-8"))["images"][0]
    assert record["original"] == ""
    assert record["translated"] == ""
    assert record["status"] == "failed"
    assert "outside-task3" not in record["error"]


def test_original_image_export_gives_duplicate_names_unique_destinations(tmp_path: Path):
    for directory, payload in (("a", b"first"), ("b", b"second")):
        path = tmp_path / directory / "same.png"
        path.parent.mkdir()
        path.write_bytes(payload)
    ir = _ir(
        BlockIR("first", "figure", 0, 0, [0, 0, 1, 1], asset_ref="a/same.png"),
        BlockIR("second", "chart", 0, 1, [0, 0, 1, 1], asset_ref="b/same.png"),
    )

    result = export_original_images(ir, tmp_path / "images", base_dir=tmp_path)

    records = json.loads(result.image_map.read_text(encoding="utf-8"))["images"]
    assert len({record["original"] for record in records}) == 2
    assert sorted(path.read_bytes() for path in (tmp_path / "images/original").iterdir()) == [b"first", b"second"]


def test_asset_backed_table_exports_its_original_image(tmp_path: Path):
    asset = tmp_path / "assets" / "table.png"
    asset.parent.mkdir()
    asset.write_bytes(b"original-table-image")
    ir = _ir(BlockIR(
        "table-image", "table", 0, 0, [0, 0, 1, 1],
        asset_ref="assets/table.png", structured_content={"rows": []},
    ))

    result = export_original_images(ir, tmp_path / "images", base_dir=tmp_path)

    assert result.exported == ["table-image"]
    assert result.failed == []
    assert (tmp_path / "images/original/table.png").read_bytes() == b"original-table-image"
    record = json.loads(result.image_map.read_text(encoding="utf-8"))["images"][0]
    assert record == {
        "block_id": "table-image", "original": "original/table.png",
        "translated": "", "status": "ok",
    }
