import asyncio
import json

import httpx

from core.unlimited_ocr_client import (
    build_sglang_payload,
    build_vllm_payload,
    clean_grounding,
    parse_pages,
    parse_sse_lines,
)


def _profile(engine="vllm"):
    return {
        "enabled": True,
        "engine": engine,
        "base_url": "http://ocr:10000/v1",
        "api_key": "secret",
        "model": "Unlimited-OCR",
        "timeout": 60,
        "concurrency": 1,
        "custom_logit_processor": "serialized-processor",
    }


def test_vllm_single_page_uses_required_decode_recipe():
    payload = build_vllm_payload([b"png"], model="baidu/Unlimited-OCR")
    text = payload["messages"][0]["content"][0]["text"]
    assert text.startswith("<image>")
    assert payload["skip_special_tokens"] is False
    assert payload["vllm_xargs"] == {"ngram_size": 35, "window_size": 128}


def test_vllm_multi_page_uses_long_window():
    payload = build_vllm_payload([b"a", b"b"], model="Unlimited-OCR")
    assert payload["vllm_xargs"]["window_size"] == 1024


def test_sglang_payload_uses_official_image_modes_and_processor():
    single = build_sglang_payload(
        [b"png"], "Unlimited-OCR", processor_string="serialized-processor"
    )
    multi = build_sglang_payload(
        [b"a", b"b"], "Unlimited-OCR", processor_string="serialized-processor"
    )
    assert single["images_config"]["image_mode"] == "gundam"
    assert single["custom_params"]["window_size"] == 128
    assert single["custom_logit_processor"] == "serialized-processor"
    assert multi["images_config"]["image_mode"] == "base"
    assert multi["custom_params"]["window_size"] == 1024


def test_sse_parser_and_grounding_cleanup():
    lines = [
        'data: {"choices":[{"delta":{"content":"<|ref|>Pump"}}]}',
        'data: {"choices":[{"delta":{"content":"<|/ref|><|det|>[[1,2,3,4]]<|/det|>"}}]}',
        "data: [DONE]",
    ]
    raw = parse_sse_lines(lines)
    assert clean_grounding(raw) == "Pump"


def test_vllm_parse_pages_posts_official_payload_and_cleans_output():
    captured = {}

    async def handler(request):
        captured["path"] = request.url.path
        captured["json"] = json.loads(await request.aread())
        captured["auth"] = request.headers.get("authorization")
        return httpx.Response(200, json={
            "choices": [{"message": {"content": "<|ref|>Pump<|/ref|>"}}]
        })

    result = asyncio.run(parse_pages(
        [b"png"], _profile(), transport=httpx.MockTransport(handler)
    ))

    assert captured["path"] == "/v1/chat/completions"
    assert captured["json"]["vllm_xargs"]["window_size"] == 128
    assert captured["auth"] == "Bearer secret"
    assert result["text"] == "Pump"
    assert result["engine"] == "vllm"


def test_sglang_parse_pages_collects_sse_response():
    async def handler(request):
        return httpx.Response(200, text=(
            'data: {"choices":[{"delta":{"content":"Pump"}}]}\n\n'
            "data: [DONE]\n\n"
        ), headers={"content-type": "text/event-stream"})

    result = asyncio.run(parse_pages(
        [b"png"], _profile("sglang"), transport=httpx.MockTransport(handler)
    ))

    assert result["text"] == "Pump"
    assert result["mode"] == "gundam"
    assert result["engine"] == "sglang"
