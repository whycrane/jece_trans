"""Targeted PaddleOCR-VL and Unlimited-OCR OpenAI-compatible adapters."""
from __future__ import annotations

import base64
import json
import re

from openai import AsyncOpenAI

from core.mineru_client import table_html_rows
from core.model_profiles import get_profile, role_limit
from core.paddleocr_vl_client import parse_image as parse_paddle_image
from core.unlimited_ocr_client import parse_pages as parse_unlimited_pages


def _image_content(images: list[bytes]) -> list[dict]:
    return [
        {"type": "image_url", "image_url": {"url": "data:image/png;base64," + base64.b64encode(img).decode()}}
        for img in images
    ]


async def _chat(profile: dict, prompt: str, images: list[bytes], *, extra_body=None, role: str) -> str:
    if not profile.get("enabled") or not profile.get("base_url") or not profile.get("model"):
        return ""
    client = AsyncOpenAI(
        base_url=profile["base_url"], api_key=profile.get("api_key") or "EMPTY",
        timeout=float(profile.get("timeout") or 600), max_retries=0,
    )
    async with role_limit(role):
        resp = await client.chat.completions.create(
            model=profile["model"], temperature=0,
            messages=[{"role": "user", "content": [{"type": "text", "text": prompt}, *_image_content(images)]}],
            extra_body=extra_body or {},
        )
    return (resp.choices[0].message.content or "").strip()


def _json_value(text: str):
    clean = re.sub(r"^```(?:json)?\s*|\s*```$", "", (text or "").strip())
    for left, right in (("{", "}"), ("[", "]")):
        start, end = clean.find(left), clean.rfind(right)
        if 0 <= start < end:
            try:
                return json.loads(clean[start:end + 1])
            except json.JSONDecodeError:
                pass
    return None


async def paddle_region(image: bytes, task: str, cfg: dict | None = None) -> dict:
    profile = get_profile("paddle_ocr_vl", cfg)
    async with role_limit("paddle_ocr_vl", cfg):
        parsed = await parse_paddle_image(image, profile)
    blocks = parsed.get("blocks") or []
    raw = json.dumps(
        {"markdown": parsed.get("markdown", ""), "blocks": blocks},
        ensure_ascii=False,
    )
    if task == "table":
        rows = []
        for block in blocks:
            if "table" not in str(block.get("label") or ""):
                continue
            if isinstance(block.get("rows"), list):
                rows = block["rows"]
            else:
                rows = table_html_rows(str(block.get("content") or ""))
            if rows:
                break
        return {"task": task, "data": {"rows": rows}, "raw": raw}
    labels = [
        {
            "text": str(block.get("content") or "").strip(),
            "bbox": block.get("bbox") or [],
        }
        for block in blocks
        if str(block.get("content") or "").strip()
    ]
    if task == "ocr":
        text = str(parsed.get("markdown") or "").strip() or "\n".join(x["text"] for x in labels)
        return {"task": task, "data": {"text": text}, "raw": raw}
    return {
        "task": task,
        "data": {"labels": labels, "summary": str(parsed.get("markdown") or "").strip()},
        "raw": raw,
    }


async def unlimited_pages(images: list[bytes], cfg: dict | None = None) -> dict:
    profile = get_profile("unlimited_ocr", cfg)
    async with role_limit("unlimited_ocr", cfg):
        return await parse_unlimited_pages(images, profile)


async def vision_review(image: bytes, recognized: dict, cfg: dict | None = None) -> dict:
    profile = get_profile("vision_review_model", cfg)
    if not profile.get("enabled"):
        return {}
    prompt = (
        "Explain this engineering chart or drawing in concise Simplified Chinese using the recognized labels below. "
        "Do not invent numbers or labels. Return JSON only: {\"summary\":\"...\",\"warnings\":[]}.\n"
        + json.dumps(recognized, ensure_ascii=False)
    )
    raw = await _chat(profile, prompt, [image], role="vision_review_model")
    parsed = _json_value(raw)
    if isinstance(parsed, dict):
        return {**parsed, "_raw": raw}
    return {"summary": "", "warnings": ["视觉复核结果无法解析"], "_raw": raw}


async def vision_adjudicate(
    image: bytes,
    candidates: list[dict],
    constraints: list[str],
    cfg: dict | None = None,
) -> dict:
    """Ask Qwen vision to select supplied English evidence without translating it."""
    profile = get_profile("vision_review_model", cfg)
    if not profile.get("enabled") or not profile.get("base_url") or not profile.get("model"):
        raise RuntimeError("Qwen视觉裁决模型未配置")
    prompt = (
        "Select one supplied English OCR candidate using only characters visible in the crop. "
        "Do not translate and do not rewrite. corrected_text may only repair visible characters. "
        "Return JSON only with candidate, corrected_text, reason, evidence, confidence.\n"
        + json.dumps(
            {"candidates": candidates, "protected_tokens": constraints},
            ensure_ascii=False,
        )
    )
    raw = await _chat(profile, prompt, [image], role="vision_review_model")
    parsed = _json_value(raw)
    if not isinstance(parsed, dict):
        raise RuntimeError("Qwen视觉裁决未返回JSON对象")
    allowed = {str(item.get("id")) for item in candidates}
    if str(parsed.get("candidate")) not in allowed:
        raise RuntimeError("Qwen视觉裁决选择了不存在的候选")
    return parsed
