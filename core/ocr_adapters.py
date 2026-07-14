"""Targeted PaddleOCR-VL and Unlimited-OCR OpenAI-compatible adapters."""
from __future__ import annotations

import base64
import json
import re

from openai import AsyncOpenAI

from core.model_profiles import get_profile, role_limit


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
    prompts = {
        "table": "Recognize this table exactly. Return JSON only: {\"rows\":[[\"cell\"]]}. Preserve empty and merged cells.",
        "chart": "Extract every English title, axis label, legend and data label. Return JSON only: {\"labels\":[{\"text\":\"...\",\"bbox\":[x0,y0,x1,y1]}],\"summary\":\"\"}.",
        "spotting": "Spot all English text. Return JSON only: {\"labels\":[{\"text\":\"...\",\"bbox\":[x0,y0,x1,y1]}]}.",
        "ocr": "Extract all English text in reading order. Return JSON only: {\"text\":\"...\"}.",
    }
    raw = await _chat(profile, prompts.get(task, prompts["ocr"]), [image], role="paddle_ocr_vl")
    parsed = _json_value(raw)
    return {"task": task, "data": parsed if isinstance(parsed, (dict, list)) else {}, "raw": raw}


async def unlimited_pages(images: list[bytes], cfg: dict | None = None) -> dict:
    profile = get_profile("unlimited_ocr", cfg)
    multi = len(images) > 1
    raw = await _chat(
        profile, "Multi page parsing." if multi else "document parsing.", images,
        role="unlimited_ocr", extra_body={
            "skip_special_tokens": False,
            "images_config": {"image_mode": "base" if multi else "gundam"},
            "custom_params": {"ngram_size": 35, "window_size": 1024 if multi else 128},
        },
    )
    return {"text": raw, "pages": len(images), "mode": "base" if multi else "gundam"}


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
