"""Client for the official PaddleOCR-VL full pipeline service."""
from __future__ import annotations

import base64
from typing import Any
from urllib.parse import urlparse

import httpx


class PaddleOCRVLError(RuntimeError):
    pass


def validate_profile(profile: dict) -> None:
    if not profile.get("enabled") or not profile.get("base_url"):
        raise PaddleOCRVLError("PaddleOCR-VL完整产线服务未配置")
    value = str(profile["base_url"]).strip().rstrip("/")
    parsed = urlparse(value)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise PaddleOCRVLError("PaddleOCR-VL服务地址无效")
    if value.endswith("/v1") or profile.get("service_kind") == "needs_confirmation":
        raise PaddleOCRVLError(
            "该地址看起来是底层 /v1 推理服务，请填写PaddleOCR-VL完整产线服务地址"
        )


def _headers(profile: dict) -> dict[str, str]:
    headers = {"Content-Type": "application/json"}
    if profile.get("api_key"):
        headers["Authorization"] = f"Bearer {profile['api_key']}"
    return headers


def _content(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, (int, float, bool)):
        return str(value)
    if isinstance(value, dict):
        for key in ("block_content", "content", "text", "html", "pred"):
            if value.get(key) is not None:
                return _content(value[key])
    return ""


def _normalize_blocks(pruned: Any) -> list[dict]:
    candidates: list[Any] = []
    if isinstance(pruned, list):
        candidates = pruned
    elif isinstance(pruned, dict):
        for key in ("parsing_res_list", "layoutParsingResults", "blocks", "results"):
            if isinstance(pruned.get(key), list):
                candidates = pruned[key]
                break
    blocks = []
    for item in candidates:
        if not isinstance(item, dict):
            continue
        label = str(
            item.get("block_label") or item.get("label") or item.get("type") or "text"
        ).lower()
        block = {
            "label": label,
            "content": _content(item.get("block_content", item)),
        }
        bbox = item.get("block_bbox") or item.get("bbox") or item.get("coordinate")
        if isinstance(bbox, list) and len(bbox) >= 4:
            block["bbox"] = bbox[:4]
        if isinstance(item.get("rows"), list):
            block["rows"] = item["rows"]
        blocks.append(block)
    return blocks


async def parse_image(image: bytes, profile: dict, *, transport=None) -> dict:
    validate_profile(profile)
    url = str(profile["base_url"]).strip().rstrip("/") + "/layout-parsing"
    payload = {
        "file": base64.b64encode(image).decode("ascii"),
        "fileType": 1,
        "visualize": False,
    }
    timeout = httpx.Timeout(float(profile.get("timeout") or 600), connect=30)
    try:
        async with httpx.AsyncClient(
            timeout=timeout, transport=transport, trust_env=False,
        ) as client:
            response = await client.post(url, json=payload, headers=_headers(profile))
        if response.status_code >= 400:
            raise PaddleOCRVLError(
                f"PaddleOCR-VL版面解析失败：HTTP {response.status_code} {response.text[:300]}"
            )
        body = response.json()
    except PaddleOCRVLError:
        raise
    except Exception as err:
        raise PaddleOCRVLError(f"PaddleOCR-VL版面解析失败：{err}") from err
    if not isinstance(body, dict):
        raise PaddleOCRVLError("PaddleOCR-VL返回格式无效")
    if int(body.get("errorCode") or 0) != 0:
        raise PaddleOCRVLError(str(body.get("errorMsg") or "PaddleOCR-VL服务返回错误"))
    result = body.get("result") if isinstance(body.get("result"), dict) else {}
    pages = result.get("layoutParsingResults")
    if not isinstance(pages, list) or not pages:
        raise PaddleOCRVLError("PaddleOCR-VL版面解析结果为空")
    markdown_parts: list[str] = []
    blocks: list[dict] = []
    for page in pages:
        if not isinstance(page, dict):
            continue
        markdown = page.get("markdown") if isinstance(page.get("markdown"), dict) else {}
        text = markdown.get("text")
        if isinstance(text, str) and text.strip():
            markdown_parts.append(text.strip())
        blocks.extend(_normalize_blocks(page.get("prunedResult")))
    if not markdown_parts and not blocks:
        raise PaddleOCRVLError("PaddleOCR-VL返回了空的Markdown和结构化块")
    return {
        "markdown": "\n\n".join(markdown_parts),
        "blocks": blocks,
        "pages": len(pages),
        "raw_summary": {"page_count": len(pages), "block_count": len(blocks)},
    }
