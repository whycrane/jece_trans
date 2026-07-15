"""Official request recipes for Unlimited-OCR vLLM and SGLang services."""
from __future__ import annotations

import base64
import json
import re
from collections.abc import Iterable
from urllib.parse import urlparse

import httpx


class UnlimitedOCRError(RuntimeError):
    pass


def _image_parts(images: list[bytes]) -> list[dict]:
    return [
        {
            "type": "image_url",
            "image_url": {
                "url": "data:image/png;base64," + base64.b64encode(image).decode("ascii")
            },
        }
        for image in images
    ]


def build_vllm_payload(images: list[bytes], model: str) -> dict:
    if not images:
        raise UnlimitedOCRError("Unlimited-OCR请求缺少图片")
    multi = len(images) > 1
    return {
        "model": model,
        "messages": [{
            "role": "user",
            "content": [
                {
                    "type": "text",
                    "text": "<image>" + ("Multi page parsing." if multi else "document parsing."),
                },
                *_image_parts(images),
            ],
        }],
        "temperature": 0,
        "skip_special_tokens": False,
        "vllm_xargs": {"ngram_size": 35, "window_size": 1024 if multi else 128},
    }


def _official_sglang_processor() -> str:
    try:
        from sglang.srt.sampling.custom_logit_processor import (  # type: ignore[import-not-found]
            DeepseekOCRNoRepeatNGramLogitProcessor,
        )
    except ImportError as err:
        raise UnlimitedOCRError(
            "SGLang模式需要安装Unlimited-OCR官方仓库匹配的SGLang客户端wheel；"
            "也可以把部署引擎切换为vLLM"
        ) from err
    return DeepseekOCRNoRepeatNGramLogitProcessor.to_str()


def build_sglang_payload(
    images: list[bytes],
    model: str,
    *,
    processor_string: str | None = None,
) -> dict:
    if not images:
        raise UnlimitedOCRError("Unlimited-OCR请求缺少图片")
    multi = len(images) > 1
    return {
        "model": model,
        "messages": [{
            "role": "user",
            "content": [
                {"type": "text", "text": "Multi page parsing." if multi else "document parsing."},
                *_image_parts(images),
            ],
        }],
        "temperature": 0,
        "skip_special_tokens": False,
        "images_config": {"image_mode": "base" if multi else "gundam"},
        "custom_logit_processor": processor_string or _official_sglang_processor(),
        "custom_params": {"ngram_size": 35, "window_size": 1024 if multi else 128},
        "stream": True,
    }


def parse_sse_lines(lines: Iterable[str]) -> str:
    chunks: list[str] = []
    for line in lines:
        if not line.startswith("data: "):
            continue
        data = line[6:]
        if data == "[DONE]":
            break
        try:
            event = json.loads(data)
            delta = event["choices"][0].get("delta", {}).get("content", "")
        except (json.JSONDecodeError, KeyError, IndexError, TypeError) as err:
            raise UnlimitedOCRError("Unlimited-OCR流式响应格式无效") from err
        if delta:
            chunks.append(str(delta))
    return "".join(chunks)


def clean_grounding(text: str) -> str:
    value = re.sub(r"<\|det\|>.*?<\|/det\|>", "", text or "", flags=re.S)
    value = re.sub(r"<\|/?ref\|>", "", value)
    return value.strip()


def _completion_url(base_url: str) -> str:
    value = str(base_url or "").strip().rstrip("/")
    parsed = urlparse(value)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise UnlimitedOCRError("Unlimited-OCR服务地址无效")
    if not value.endswith("/v1"):
        value += "/v1"
    return value + "/chat/completions"


def _headers(profile: dict) -> dict[str, str]:
    headers = {"Content-Type": "application/json"}
    if profile.get("api_key"):
        headers["Authorization"] = f"Bearer {profile['api_key']}"
    return headers


async def parse_pages(images: list[bytes], profile: dict, *, transport=None) -> dict:
    if not profile.get("enabled") or not profile.get("base_url") or not profile.get("model"):
        raise UnlimitedOCRError("Unlimited-OCR服务未配置")
    engine = str(profile.get("engine") or "vllm").lower()
    if engine not in {"vllm", "sglang"}:
        raise UnlimitedOCRError("Unlimited-OCR部署引擎必须是vLLM或SGLang")
    if engine == "vllm":
        payload = build_vllm_payload(images, str(profile["model"]))
    else:
        payload = build_sglang_payload(
            images,
            str(profile["model"]),
            processor_string=profile.get("custom_logit_processor") or None,
        )
    timeout = httpx.Timeout(float(profile.get("timeout") or 1200), connect=30)
    url = _completion_url(str(profile["base_url"]))
    try:
        async with httpx.AsyncClient(
            timeout=timeout, transport=transport, trust_env=False,
        ) as client:
            if engine == "sglang":
                async with client.stream("POST", url, json=payload, headers=_headers(profile)) as response:
                    if response.status_code >= 400:
                        body = (await response.aread()).decode("utf-8", errors="replace")
                        raise UnlimitedOCRError(
                            f"Unlimited-OCR调用失败：HTTP {response.status_code} {body[:300]}"
                        )
                    lines = [line async for line in response.aiter_lines()]
                raw = parse_sse_lines(lines)
            else:
                response = await client.post(url, json=payload, headers=_headers(profile))
                if response.status_code >= 400:
                    raise UnlimitedOCRError(
                        f"Unlimited-OCR调用失败：HTTP {response.status_code} {response.text[:300]}"
                    )
                body = response.json()
                raw = str(body["choices"][0]["message"].get("content") or "")
    except UnlimitedOCRError:
        raise
    except Exception as err:
        raise UnlimitedOCRError(f"Unlimited-OCR调用失败：{err}") from err
    text = clean_grounding(raw)
    if not text:
        raise UnlimitedOCRError("Unlimited-OCR返回为空；请检查官方提示词和重复抑制启动参数")
    return {
        "text": text,
        "raw": raw,
        "pages": len(images),
        "mode": "base" if len(images) > 1 else "gundam",
        "engine": engine,
    }
