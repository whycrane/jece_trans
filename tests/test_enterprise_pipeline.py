from pathlib import Path

from core.document_export import render_html
from core.document_ir import BlockIR, DocumentIR, PageIR
from core.mineru_client import table_html_rows
from core.text_protection import ProtectedText
from core.versioned_translation import _make_batches
from worker import _parse_fingerprint


def test_mineru_table_html_is_normalized_to_grid():
    rows = table_html_rows("<table><tr><th>Tag</th><th>Service</th></tr><tr><td>FV-101</td><td>Flow valve</td></tr></table>")
    assert rows == [["Tag", "Service"], ["FV-101", "Flow valve"]]


def test_translation_batches_respect_configured_budget():
    items = {f"b{i}": ProtectedText("x" * 100, {}) for i in range(8)}
    batches = _make_batches(items, 300)
    assert len(batches) >= 3
    assert sorted(key for batch in batches for key in batch) == sorted(items)


def test_export_never_emits_untrusted_mineru_html(tmp_path: Path):
    ir = DocumentIR("mineru", "1", "hash", 1, [PageIR(0, 100, 100)], [
        BlockIR("t", "table", 0, 0, [0, 0, 1, 1], structured_content={
            "html": '<img src="http://outside.invalid/secret">', "rows": [["Safe"]]
        })
    ])
    output = render_html(ir, base_dir=tmp_path)
    assert "outside.invalid" not in output
    assert "Safe" in output


def test_parse_fingerprint_ignores_secrets_but_tracks_models():
    first = {"model_profiles": {"paddle_ocr_vl": {"model": "paddle", "api_key": "a"}}}
    second = {"model_profiles": {"paddle_ocr_vl": {"model": "paddle", "api_key": "b"}}}
    changed = {"model_profiles": {"paddle_ocr_vl": {"model": "paddle-v2", "api_key": "b"}}}
    assert _parse_fingerprint(first) == _parse_fingerprint(second)
    assert _parse_fingerprint(first) != _parse_fingerprint(changed)
