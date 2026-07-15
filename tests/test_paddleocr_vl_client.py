import asyncio
import base64
import json

import httpx
import pytest

from core.paddleocr_vl_client import PaddleOCRVLError, parse_image


def _profile(base_url="http://paddle:8080"):
    return {
        "enabled": True,
        "service_kind": "full_pipeline",
        "base_url": base_url,
        "api_key": "secret",
        "timeout": 60,
        "concurrency": 1,
    }


def test_layout_parsing_posts_base64_image_to_pipeline():
    captured = {}

    async def handler(request):
        captured["path"] = request.url.path
        captured["json"] = json.loads(await request.aread())
        captured["auth"] = request.headers.get("authorization")
        return httpx.Response(200, json={
            "errorCode": 0,
            "result": {"layoutParsingResults": [{
                "prunedResult": {"parsing_res_list": [
                    {"block_label": "text", "block_content": "Pump"},
                    {"block_label": "table", "block_content": "<table><tr><td>Tag</td></tr></table>"},
                ]},
                "markdown": {"text": "Pump", "images": None},
            }]},
        })

    result = asyncio.run(parse_image(
        b"png", _profile(), transport=httpx.MockTransport(handler)
    ))

    assert captured["path"] == "/layout-parsing"
    assert captured["json"]["fileType"] == 1
    assert captured["json"]["visualize"] is False
    assert base64.b64decode(captured["json"]["file"]) == b"png"
    assert captured["auth"] == "Bearer secret"
    assert result["markdown"] == "Pump"
    assert [block["label"] for block in result["blocks"]] == ["text", "table"]


def test_pipeline_client_rejects_bottom_level_v1_url():
    with pytest.raises(PaddleOCRVLError, match="完整产线"):
        asyncio.run(parse_image(b"png", _profile("http://paddle:8118/v1")))


def test_pipeline_client_rejects_service_error():
    async def handler(request):
        return httpx.Response(200, json={"errorCode": 500, "errorMsg": "bad", "result": {}})

    with pytest.raises(PaddleOCRVLError, match="bad"):
        asyncio.run(parse_image(
            b"png", _profile(), transport=httpx.MockTransport(handler)
        ))


def test_pipeline_client_rejects_empty_layout_results():
    async def handler(request):
        return httpx.Response(200, json={
            "errorCode": 0,
            "errorMsg": "Success",
            "result": {"layoutParsingResults": []},
        })

    with pytest.raises(PaddleOCRVLError, match="版面解析结果为空"):
        asyncio.run(parse_image(
            b"png", _profile(), transport=httpx.MockTransport(handler)
        ))
