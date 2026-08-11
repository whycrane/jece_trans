from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from sqlalchemy import select

import document_api
from models import Asset, TranslationVersion, UserDocument

pytest_plugins = ["test_docx_library"]

from test_docx_library import _client, _pdf_bytes, _upload  # noqa: E402


def _manifest(*, asset_ref: str = "", translated: str = "流量计") -> dict:
    return {
        "schema_version": 1, "engine": "pdf_trans", "source_kind": "pdf", "page_count": 1,
        "units": [{
            "id": "unit-1", "type": "paragraph", "order": 0, "source_pages": [1],
            "bbox": [0, 0, 10, 10], "source_content": "Flow meter", "translated_content": translated,
            "translation_status": "success", "warnings": [], "asset_ref": asset_ref,
            "structured_content": {"source_page_indices": [0]},
        }],
    }


def _completed_pdf(db_session, library_env, *, manifest: dict | None = None):
    client = _client(db_session, library_env.alice)
    document_id = _upload(client, name="source.pdf", payload=_pdf_bytes()).json()["document_id"]
    doc = db_session.get(UserDocument, document_id)
    root = library_env.outputs / "documents" / doc.asset_id / "comparison"
    root.mkdir(parents=True)
    translated_ir = root / "translated_ir.json"
    translated_ir.write_text('{"pages": [], "blocks": [], "page_count": 0}', encoding="utf-8")
    stats = {}
    if manifest is not None:
        (root / "comparison_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        stats["comparison_manifest"] = "comparison_manifest.json"
    version = TranslationVersion(
        asset_id=doc.asset_id, created_by_id=library_env.alice.id, signature="a" * 64,
        status="done", translated_ir_path=str(translated_ir), stats=stats,
    )
    db_session.add(version); db_session.commit()
    return client, doc, version, root


def test_pdf_manifest_is_first_class_reader_payload_and_is_whitelisted(db_session, library_env):
    client, doc, version, _ = _completed_pdf(db_session, library_env, manifest=_manifest())

    response = client.get(f"/api/documents/{doc.id}/read/{version.id}")

    assert response.status_code == 200
    payload = response.json()
    assert payload["schema_version"] == 1
    assert payload["source_kind"] == "pdf"
    assert payload["units"][0]["source_pages"] == [1]
    assert "source_content" in payload["units"][0]
    assert "translated_content" in payload["units"][0]
    assert "api_key" not in response.text


def test_reader_falls_back_to_legacy_ir_without_manifest(db_session, library_env):
    client, doc, version, root = _completed_pdf(db_session, library_env)
    from core.document_ir import BlockIR, DocumentIR, PageIR
    DocumentIR("local", "1", "f" * 64, 1, [PageIR(0, 1, 1)], [
        BlockIR("b", "paragraph", 0, 0, [0, 0, 1, 1], source_content="Flow", translation="流量"),
    ]).save(root / "translated_ir.json")

    payload = client.get(f"/api/documents/{doc.id}/read/{version.id}").json()

    assert "blocks" in payload and payload["blocks"][0]["translation"] == "流量"


@pytest.mark.parametrize("name", ["/etc/passwd", "../comparison_manifest.json", "a\\b.json", "bad\x00.json"])
def test_manifest_artifact_name_rejects_unsafe_relative_paths(tmp_path, name):
    root = tmp_path / "version"; root.mkdir()
    with pytest.raises(document_api.HTTPException) as exc:
        document_api.trusted_version_artifact(root, name)
    assert exc.value.status_code == 404


def test_manifest_name_must_be_a_single_relative_file_name():
    assert document_api._manifest_artifact_name("comparison_manifest.json") == "comparison_manifest.json"
    assert document_api._manifest_artifact_name("nested/comparison_manifest.json") == ""
    assert document_api._manifest_artifact_name("./comparison_manifest.json") == ""
    assert document_api._manifest_artifact_name("comparison\x85manifest.json") == ""


def test_present_but_invalid_manifest_pointer_does_not_fall_back_to_ir(db_session, library_env):
    client, doc, version, _ = _completed_pdf(db_session, library_env)
    version.stats = {"comparison_manifest": "../private.json"}; db_session.commit()
    assert client.get(f"/api/documents/{doc.id}/read/{version.id}").status_code == 404
    version.stats = {"comparison_manifest": ""}; db_session.commit()
    assert client.get(f"/api/documents/{doc.id}/read/{version.id}").status_code == 404


def test_manifest_schema_bool_and_failed_structured_translations_are_rejected_or_cleared(tmp_path):
    root = tmp_path / "version"; root.mkdir(); path = root / "comparison_manifest.json"
    bad = _manifest(); bad["schema_version"] = True
    path.write_text(json.dumps(bad), encoding="utf-8")
    with pytest.raises(document_api.HTTPException):
        document_api.public_comparison_manifest(path, "doc", "version")
    failed = _manifest(); unit = failed["units"][0]; unit["translation_status"] = "failed"
    unit["structured_content"].update({"translated_rows": [["秘密译文"]], "translated_caption": ["秘密"], "translated_footnote": ["秘密"]})
    path.write_text(json.dumps(failed), encoding="utf-8")
    projected = document_api.public_comparison_manifest(path, "doc", "version")["units"][0]
    assert projected["translated_content"] == ""
    assert not any(key.startswith("translated_") for key in projected["structured_content"])


def test_pdf_manifest_rejects_docx_only_partial_table_metadata(tmp_path):
    path = tmp_path / "comparison_manifest.json"
    manifest = _manifest()
    manifest["units"][0]["structured_content"].update({
        "translation_partial": True,
        "success_cell_count": 1,
        "fallback_cell_count": 1,
    })
    path.write_text(json.dumps(manifest), encoding="utf-8")

    with pytest.raises(document_api.HTTPException) as caught:
        document_api.public_comparison_manifest(path, "doc", "version")

    assert caught.value.status_code == 404


def test_manifest_rejects_empty_duplicate_ids_and_broken_semantic_associations(tmp_path):
    root = tmp_path / "version"; root.mkdir(); path = root / "comparison_manifest.json"
    for invalid in ("", "bad/id"):
        manifest = _manifest(); manifest["units"][0]["id"] = invalid
        path.write_text(json.dumps(manifest), encoding="utf-8")
        with pytest.raises(document_api.HTTPException):
            document_api.public_comparison_manifest(path, "doc", "version")

    duplicate = _manifest(); duplicate["units"].append(dict(duplicate["units"][0]))
    path.write_text(json.dumps(duplicate), encoding="utf-8")
    with pytest.raises(document_api.HTTPException):
        document_api.public_comparison_manifest(path, "doc", "version")


def test_local_manifest_kind_binding_and_per_type_schema_are_fail_closed(tmp_path):
    path = tmp_path / "comparison_manifest.json"
    relabeled = _manifest()
    path.write_text(json.dumps(relabeled), encoding="utf-8")
    with pytest.raises(document_api.HTTPException):
        document_api.public_comparison_manifest(
            path, "doc", "version", expected_source_kind="docx",
        )

    equation = _manifest(); equation["source_kind"] = "docx"
    unit = equation["units"][0]; unit["type"] = "equation"
    unit["source_content"] = "x^(2)"; unit["translated_content"] = "x^(2)"
    unit["structured_content"] = {
        "source_anchor": {
            "story_part": "word/document.xml", "paragraph_index": 0, "equation_index": 0,
        },
        "story_index": 0, "formula": {"equation_index": 0, "display_text": "x^(2)"},
    }
    path.write_text(json.dumps(equation), encoding="utf-8")
    with pytest.raises(document_api.HTTPException):
        document_api.public_comparison_manifest(
            path, "doc", "version", expected_source_kind="docx",
        )

    for asset_ref, digest, media_type in (
        ("assets/" + "b" * 64 + ".png", "a" * 64, "image/png"),
        ("assets/" + "a" * 64 + ".jpg", "a" * 64, "image/png"),
    ):
        image = _manifest(); image["source_kind"] = "docx"
        unit = image["units"][0]
        unit.update(
            type="image", source_content="", translated_content="",
            translation_status="skipped", asset_ref=asset_ref,
        )
        unit["structured_content"] = {
            "source_anchor": {
                "story_part": "word/document.xml", "paragraph_index": 0,
                "relationship_id": "rId1", "occurrence_index": 0,
            },
            "story_index": 0, "image": {"sha256": digest, "media_type": media_type},
        }
        path.write_text(json.dumps(image), encoding="utf-8")
        with pytest.raises(document_api.HTTPException):
            document_api.public_comparison_manifest(
                path, "doc", "version", expected_source_kind="docx",
            )

    local = _manifest(); local["source_kind"] = "docx"
    unit = local["units"][0]
    unit["structured_content"] = {
        "source_anchor": {"story_part": "word/document.xml", "paragraph_index": 0},
        "story_index": 0, "story_kind": "document",
        "formula": {"display_text": "injected"},
    }
    path.write_text(json.dumps(local), encoding="utf-8")
    with pytest.raises(document_api.HTTPException):
        document_api.public_comparison_manifest(
            path, "doc", "version", expected_source_kind="docx",
        )

    unit["type"] = "figure"
    unit["structured_content"].pop("formula")
    path.write_text(json.dumps(local), encoding="utf-8")
    with pytest.raises(document_api.HTTPException):
        document_api.public_comparison_manifest(
            path, "doc", "version", expected_source_kind="docx",
        )

    equation = _manifest(); unit = equation["units"][0]
    equation["source_kind"] = "docx"; unit["type"] = "equation"
    unit["source_content"] = "x + 1"; unit["structured_content"] = {}
    path.write_text(json.dumps(equation), encoding="utf-8")
    with pytest.raises(document_api.HTTPException):
        document_api.public_comparison_manifest(path, "doc", "version")

    caption = _manifest(); unit = caption["units"][0]
    unit["type"] = "caption"
    unit["structured_content"] = {
        "source_anchor": {"story_part": "word/document.xml", "paragraph_index": 1},
        "story_index": 1, "story_kind": "body",
        "associated_source_id": "missing", "association_kind": "content_unit",
    }
    path.write_text(json.dumps(caption), encoding="utf-8")
    with pytest.raises(document_api.HTTPException):
        document_api.public_comparison_manifest(path, "doc", "version")


def test_manifest_rejects_oversize_malformed_nonfinite_and_secret_payloads(tmp_path):
    root = tmp_path / "version"; root.mkdir()
    path = root / "comparison_manifest.json"
    path.write_text('{"schema_version": 1, "engine": NaN}', encoding="utf-8")
    with pytest.raises(document_api.HTTPException):
        document_api.public_comparison_manifest(path, "doc", "version")
    safe = _manifest(); safe["api_key"] = "secret"; safe["model_response"] = {"private": "payload"}
    safe["units"][0]["raw_model_response"] = "secret"
    path.write_text(json.dumps(safe), encoding="utf-8")
    payload = document_api.public_comparison_manifest(path, "doc", "version")
    assert "secret" not in json.dumps(payload) and "model_response" not in payload
    bad = _manifest(); bad["api_key"] = "secret"; bad["units"][0]["bbox"] = [0, 0, float("inf"), 1]
    path.write_text(json.dumps(bad), encoding="utf-8")
    with pytest.raises(document_api.HTTPException):
        document_api.public_comparison_manifest(path, "doc", "version")
    huge = _manifest(); huge["units"][0]["bbox"] = [0, 0, 10 ** 400, 1]
    path.write_text(json.dumps(huge), encoding="utf-8")
    with pytest.raises(document_api.HTTPException):
        document_api.public_comparison_manifest(path, "doc", "version")
    path.write_bytes(b"{" + b" " * (document_api.MAX_COMPARISON_MANIFEST_BYTES + 1))
    with pytest.raises(document_api.HTTPException):
        document_api.public_comparison_manifest(path, "doc", "version")


def test_manifest_resolver_rejects_symlinked_artifact(tmp_path):
    root = tmp_path / "version"; root.mkdir()
    outside = tmp_path / "outside.json"; outside.write_text("{}", encoding="utf-8")
    (root / "comparison_manifest.json").symlink_to(outside)
    with pytest.raises(document_api.HTTPException) as exc:
        document_api.trusted_version_artifact(root, "comparison_manifest.json")
    assert exc.value.status_code == 404


def test_descriptor_resolver_denies_replaced_intermediate_asset_directory(tmp_path, monkeypatch):
    data = tmp_path / "data"; root = data / "outputs" / "version"; root.mkdir(parents=True)
    outside = tmp_path / "outside"; outside.mkdir(); (outside / "page.png").write_bytes(b"outside")
    monkeypatch.setattr(document_api.config, "DATA_DIR", data)
    monkeypatch.setattr(document_api, "OUTPUT_DIR", data / "outputs")
    assets = root / "assets"; assets.mkdir(); assets.rmdir(); assets.symlink_to(outside, target_is_directory=True)
    with pytest.raises(document_api.HTTPException):
        document_api.open_trusted_version_file(root, "assets/page.png")


def test_fixed_version_descriptor_reads_original_after_normal_directory_replacement(tmp_path, monkeypatch):
    data = tmp_path / "data"; root = data / "outputs" / "version"; asset = root / "assets" / "page.png"; asset.parent.mkdir(parents=True); asset.write_bytes(b"original")
    monkeypatch.setattr(document_api.config, "DATA_DIR", data); monkeypatch.setattr(document_api, "OUTPUT_DIR", data / "outputs")
    version_fd = document_api.open_trusted_version_dir(root)
    moved = data / "outputs" / "version-old"; root.rename(moved); (root / "assets").mkdir(parents=True); (root / "assets" / "page.png").write_bytes(b"replacement")
    descriptor, _ = document_api.open_trusted_version_file_at(version_fd, "assets/page.png")
    try:
        assert os.read(descriptor, 32) == b"original"
    finally:
        os.close(descriptor); os.close(version_fd)


def test_manifest_fd_is_closed_on_invalid_utf8(tmp_path):
    path = tmp_path / "bad.json"; path.write_bytes(b"\xff")
    fd = os.open(path, os.O_RDONLY)
    with pytest.raises(document_api.HTTPException):
        document_api.public_comparison_manifest(fd, "doc", "version")
    with pytest.raises(OSError):
        os.fstat(fd)


def test_manifest_asset_is_version_scoped_and_requires_owner(db_session, library_env):
    client, doc, version, root = _completed_pdf(db_session, library_env, manifest=_manifest(asset_ref="assets/page.png"))
    asset = root / "assets" / "page.png"; asset.parent.mkdir(); asset.write_bytes(b"png")
    payload = client.get(f"/api/documents/{doc.id}/read/{version.id}").json()
    url = payload["units"][0]["asset_ref"]
    assert url.endswith("/assets/page.png")
    assert client.get(url).status_code == 200
    assert _client(db_session, library_env.bob).get(url).status_code == 404


def test_legacy_reader_asset_is_allowlisted_and_permission_scoped(db_session, library_env):
    client, doc, version, root = _completed_pdf(db_session, library_env)
    from core.document_ir import BlockIR, DocumentIR, PageIR
    image = root / "assets" / "old.png"; image.parent.mkdir(); image.write_bytes(b"png")
    DocumentIR("local", "1", "f" * 64, 1, [PageIR(0, 1, 1)], [BlockIR("i", "figure", 0, 0, [0,0,1,1], asset_ref="assets/old.png")]).save(root / "translated_ir.json")
    url = f"/api/documents/{doc.id}/assets/{version.id}/assets/old.png"
    assert client.get(url).status_code == 200
    assert client.get(f"/api/documents/{doc.id}/assets/{version.id}/assets/../old.png").status_code == 404
    assert _client(db_session, library_env.bob).get(url).status_code == 404
