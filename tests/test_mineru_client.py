import asyncio
import io
import json
import re
import zipfile

import httpx
import pytest

from core.mineru_client import (
    MinerUError,
    _await_or_cancel,
    _safe_extract,
    health_check,
    normalize_output,
    parse_document,
)


def _profile():
    return {
        "enabled": True,
        "base_url": "http://mineru:8000",
        "api_key": "secret",
        "model": "",
        "timeout": 60,
        "concurrency": 1,
    }


def _zip_result() -> bytes:
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as archive:
        archive.writestr("sample_content_list.json", json.dumps([
            {"type": "text", "text": "Pump station", "page_idx": 0, "bbox": [10, 10, 100, 30]},
            {"type": "table", "table_body": "<table><tr><td>Tag</td></tr></table>", "page_idx": 0, "bbox": [10, 40, 100, 80]},
        ]))
        archive.writestr("sample_middle.json", json.dumps({
            "_version_name": "test",
            "pdf_info": [{"page_idx": 0, "page_size": [200, 300]}],
        }))
    return stream.getvalue()


def test_health_uses_official_endpoint_and_validates_shape():
    seen = []

    async def handler(request):
        seen.append(request)
        return httpx.Response(200, json={
            "protocol_version": "1",
            "processing_window_size": 1,
            "max_concurrent_requests": 1,
            "tasks": {},
        })

    result = asyncio.run(health_check(_profile(), transport=httpx.MockTransport(handler)))

    assert seen[0].url.path == "/health"
    assert seen[0].headers["Authorization"] == "Bearer secret"
    assert result["protocol_version"] == "1"


def test_health_rejects_non_mineru_payload():
    async def handler(request):
        return httpx.Response(200, json={"status": "ok"})

    with pytest.raises(MinerUError, match="协议能力字段"):
        asyncio.run(health_check(_profile(), transport=httpx.MockTransport(handler)))


def test_health_404_is_optional_when_standalone_service_has_no_endpoint():
    async def handler(request):
        return httpx.Response(404, json={"detail": "Not Found"})

    result = asyncio.run(health_check(_profile(), transport=httpx.MockTransport(handler)))

    assert result["health_endpoint"] is False
    assert result["protocol_version"] == "未提供健康接口"


def test_pending_mineru_request_is_cancelled_without_waiting_for_timeout():
    calls = 0

    async def slow_request():
        await asyncio.sleep(10)
        return httpx.Response(200)

    def cancelled():
        nonlocal calls
        calls += 1
        return calls >= 2

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(_await_or_cancel(slow_request(), cancelled, poll_seconds=0.001))


def test_parse_document_posts_official_multipart_and_normalizes_zip(tmp_path):
    source = tmp_path / "sample.pdf"
    source.write_bytes(b"%PDF-test")
    captured = {}

    async def handler(request):
        captured["path"] = request.url.path
        captured["body"] = await request.aread()
        captured["content_type"] = request.headers["content-type"]
        return httpx.Response(200, content=_zip_result())

    cfg = {"model_profiles": {"mineru_api": _profile(), "translation_model": {"enabled": False}}}
    result = asyncio.run(parse_document(
        source,
        tmp_path / "out",
        "hash",
        cfg,
        transport=httpx.MockTransport(handler),
    ))

    assert captured["path"] == "/file_parse"
    assert "multipart/form-data" in captured["content_type"]
    for field in (b"return_md", b"return_middle_json", b"return_content_list", b"response_format_zip"):
        assert field in captured["body"]
    assert result.parser_name == "mineru"
    assert [block.type for block in result.blocks] == ["paragraph", "table"]


def test_parse_document_omits_backend_and_server_url_for_default_backend(tmp_path):
    source = tmp_path / "sample.pdf"
    source.write_bytes(b"%PDF-test")
    captured = {}

    async def handler(request):
        captured["body"] = await request.aread()
        return httpx.Response(200, content=_zip_result())

    cfg = {"model_profiles": {
        "mineru_api": {**_profile(), "backend": "service-default"},
        "translation_model": {"enabled": True, "base_url": "http://vlm:8000/v1"},
    }}
    asyncio.run(parse_document(
        source, tmp_path / "out", "hash", cfg,
        transport=httpx.MockTransport(handler),
    ))

    assert b'name="backend"' not in captured["body"]
    assert b'name="server_url"' not in captured["body"]


@pytest.mark.parametrize("backend", ["hybrid-http-client", "vlm-http-client"])
def test_parse_document_sends_selected_http_backend_and_server_url(tmp_path, backend):
    source = tmp_path / "sample.pdf"
    source.write_bytes(b"%PDF-test")
    captured = {}

    async def handler(request):
        captured["body"] = await request.aread()
        return httpx.Response(200, content=_zip_result())

    cfg = {"model_profiles": {
        "mineru_api": {**_profile(), "backend": backend},
        "translation_model": {"enabled": True, "base_url": "http://vlm:8000/v1"},
    }}
    asyncio.run(parse_document(
        source, tmp_path / "out", "hash", cfg,
        transport=httpx.MockTransport(handler),
    ))

    assert backend.encode() in captured["body"]
    assert b"http://vlm:8000/v1" in captured["body"]


def _multipart_text_field(body: bytes, name: str) -> bytes:
    match = re.search(
        rb'Content-Disposition: form-data; name="' + re.escape(name.encode())
        + rb'"\r\n\r\n([^\r\n]*)\r\n',
        body,
    )
    assert match, f"missing multipart field: {name}"
    return match.group(1)


def test_parse_document_uses_text_only_medium_contract_by_default(tmp_path):
    source = tmp_path / "sample.pdf"
    source.write_bytes(b"%PDF-test")
    captured = {}

    async def handler(request):
        captured["body"] = await request.aread()
        return httpx.Response(200, content=_zip_result())

    cfg = {"model_profiles": {"mineru_api": _profile(), "translation_model": {"enabled": False}}}
    asyncio.run(parse_document(
        source,
        tmp_path / "out",
        "hash",
        cfg,
        transport=httpx.MockTransport(handler),
    ))

    assert _multipart_text_field(captured["body"], "effort") == b"medium"
    assert _multipart_text_field(captured["body"], "image_analysis") == b"false"
    assert _multipart_text_field(captured["body"], "formula_enable") == b"true"
    assert _multipart_text_field(captured["body"], "table_enable") == b"true"
    assert _multipart_text_field(captured["body"], "return_md") == b"false"


def test_parse_document_wraps_empty_read_timeout_with_actionable_detail(tmp_path):
    source = tmp_path / "sample.pdf"
    source.write_bytes(b"%PDF-test")

    async def handler(request):
        raise httpx.ReadTimeout("", request=request)

    cfg = {"model_profiles": {
        "mineru_api": {**_profile(), "backend": "service-default"},
        "translation_model": {"enabled": False, "base_url": ""},
    }}

    with pytest.raises(MinerUError) as caught:
        asyncio.run(parse_document(
            source,
            tmp_path / "out",
            "hash",
            cfg,
            transport=httpx.MockTransport(handler),
        ))

    detail = str(caught.value)
    assert "ReadTimeout" in detail
    assert "等待" in detail
    assert "60" in detail
    assert "完整 MinerU 服务" in detail
    assert not detail.endswith("：")


def test_parse_document_reports_http_client_connect_error_without_secret(tmp_path):
    source = tmp_path / "sample.pdf"
    source.write_bytes(b"%PDF-test")

    async def handler(request):
        raise httpx.ConnectError("connection refused", request=request)

    cfg = {"model_profiles": {
        "mineru_api": {**_profile(), "backend": "vlm-http-client"},
        "translation_model": {"enabled": True, "base_url": "http://gpustack:8000/v1"},
    }}

    with pytest.raises(MinerUError) as caught:
        asyncio.run(parse_document(
            source,
            tmp_path / "out",
            "hash",
            cfg,
            transport=httpx.MockTransport(handler),
        ))

    detail = str(caught.value)
    assert "ConnectError" in detail
    assert "连接" in detail
    assert "VLM HTTP Client" in detail
    assert "secret" not in detail


def test_parse_document_rejects_unknown_effort_before_request(tmp_path):
    source = tmp_path / "sample.pdf"
    source.write_bytes(b"%PDF-test")

    with pytest.raises(MinerUError, match="medium.*high"):
        asyncio.run(parse_document(source, tmp_path / "out", "hash", {}, effort="maximum"))


def test_parse_document_rejects_invalid_zip(tmp_path):
    source = tmp_path / "sample.pdf"
    source.write_bytes(b"%PDF-test")

    async def handler(request):
        return httpx.Response(200, content=b"not-a-zip")

    cfg = {"model_profiles": {"mineru_api": _profile(), "translation_model": {"enabled": False}}}
    with pytest.raises(MinerUError, match="有效ZIP"):
        asyncio.run(parse_document(
            source,
            tmp_path / "out",
            "hash",
            cfg,
            transport=httpx.MockTransport(handler),
        ))


def test_safe_extract_rejects_path_traversal_without_writing_outside_target(tmp_path):
    archive = tmp_path / "traversal.zip"
    with zipfile.ZipFile(archive, "w") as result:
        result.writestr("../escape.txt", "escape")
    target = tmp_path / "target"
    escaped = tmp_path / "escape.txt"

    with pytest.raises(MinerUError, match="非法ZIP路径"):
        _safe_extract(archive, target)

    assert not escaped.exists()


def test_safe_extract_rejects_more_than_twenty_thousand_members(tmp_path):
    archive = tmp_path / "too-many-members.zip"
    with zipfile.ZipFile(archive, "w") as result:
        for index in range(20_001):
            result.writestr(f"empty/{index}.txt", b"")

    with pytest.raises(MinerUError, match="成员数超限"):
        _safe_extract(archive, tmp_path / "target")


def test_safe_extract_rejects_abnormal_compression_ratio(tmp_path):
    archive = tmp_path / "compression-bomb.zip"
    with zipfile.ZipFile(
        archive, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9,
    ) as result:
        result.writestr("payload.bin", b"0" * 1024 * 1024)

    with pytest.raises(MinerUError, match="压缩比异常"):
        _safe_extract(archive, tmp_path / "target")


def test_content_list_preserves_text_image_text_order_and_normalizes_asset(tmp_path):
    image = tmp_path / "images" / "diagram.png"
    image.parent.mkdir(parents=True)
    image.write_bytes(b"diagram")
    (tmp_path / "sample_content_list.json").write_text(json.dumps([
        {"type": "text", "text": "Before", "page_idx": 2, "bbox": [1, 2, 3, 4]},
        {"type": "image", "img_path": "images/diagram.png", "page_idx": 2,
         "bbox": [10, 20, 30, 40]},
        {"type": "text", "text": "After", "page_idx": 2, "bbox": [5, 6, 7, 8]},
    ]), encoding="utf-8")
    (tmp_path / "sample_middle.json").write_text(json.dumps({
        "_version_name": "test",
        "pdf_info": [{"page_idx": 2, "page_size": [200, 300]}],
    }), encoding="utf-8")

    ir = normalize_output(tmp_path, "hash")

    assert [(block.type, block.source_content, block.page, block.order) for block in ir.blocks] == [
        ("paragraph", "Before", 2, 0),
        ("figure", "", 2, 1),
        ("paragraph", "After", 2, 2),
    ]
    assert ir.blocks[1].asset_ref.startswith("assets/")
    assert (tmp_path / ir.blocks[1].asset_ref).read_bytes() == b"diagram"
