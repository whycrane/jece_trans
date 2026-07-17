import asyncio

import core.service_capability_tests as capability_module
from core.service_capability_tests import CapabilityResult, profile_role, run_capability


def _cfg():
    base = {"enabled": True, "base_url": "http://service", "api_key": "key", "model": "m"}
    return {
        "use_mock": False,
        "model_profiles": {
            "translation_model": {**base, "base_url": "http://llm/v1"},
            "general_vision_model": {**base, "base_url": "http://llm/v1"},
            "mineru_api": {**base, "model": ""},
            "mineru_vlm": {"enabled": False, "base_url": "", "model": ""},
            "paddle_ocr_vl": {**base, "model": "", "service_kind": "full_pipeline"},
            "unlimited_ocr": {**base, "engine": "vllm"},
        },
    }


class _TranslationCapabilityClient:
    def __init__(self, domain, *, drop_placeholders=False):
        self.domain = domain
        self.drop_placeholders = drop_placeholders
        self.structured_prompts = []

    async def structured_json(self, system, user, cfg=None, role=None):
        self.structured_prompts.append((system, user, role))
        if len(self.structured_prompts) == 1:
            return self.domain
        return {
            "terms": [{
                "source": "control valve",
                "target": "控制阀",
                "category": "instrumentation",
                "confidence": 0.98,
                "protected": False,
                "ambiguous": False,
            }],
        }

    async def translate_engineering_batch(self, items, cfg=None):
        translations = {
            "cap-001": "控制阀 ⟦KEEP_0000⟧",
            "cap-009": "设计压力 ⟦KEEP_0000⟧",
        }
        if self.drop_placeholders:
            translations = {
                key: value.replace(" ⟦KEEP_0000⟧", "")
                for key, value in translations.items()
            }
        return [(key, translations[key]) for key in items]


def _valid_domain():
    return {
        "industry": "chemical_engineering",
        "disciplines": ["instrumentation"],
        "document_type": "datasheet",
        "subdomains": ["control_valves"],
        "confidence": 0.95,
        "evidence": ["control valve datasheet"],
        "prompt_profile": "化工工程：仪表与自控",
    }


def test_capability_result_public_shape():
    result = CapabilityResult(
        True, "connected", "mineru", "health", 25, "协议 1", "",
        "2026-07-15T00:00:00+00:00",
    )
    assert result.to_public() == {
        "ok": True,
        "status": "connected",
        "service": "mineru",
        "capability": "health",
        "latency_ms": 25,
        "summary": "协议 1",
        "error": "",
        "tested_at": "2026-07-15T00:00:00+00:00",
    }


def test_profile_role_allowlist():
    assert profile_role("openai", "translation") == "translation_model"
    assert profile_role("openai", "vision") == "general_vision_model"
    assert profile_role("mineru", "health") == "mineru_api"
    assert profile_role("paddleocr-vl", "layout") == "paddle_ocr_vl"
    assert profile_role("unlimited-ocr", "multi") == "unlimited_ocr"


def test_translation_capability_prompt_requires_exact_domain_schema():
    client = _TranslationCapabilityClient(_valid_domain())

    result = asyncio.run(
        run_capability("openai", "translation", _cfg(), client=client)
    )

    assert result.ok is True
    assert "稳定ID翻译均通过" in result.summary
    _system, domain_prompt, role = client.structured_prompts[0]
    assert role == "translation_model"
    for field in (
        "industry",
        "disciplines",
        "document_type",
        "subdomains",
        "confidence",
        "evidence",
        "prompt_profile",
    ):
        assert field in domain_prompt


def test_translation_capability_explains_incomplete_domain_json():
    domain = _valid_domain()
    domain.pop("industry")
    client = _TranslationCapabilityClient(domain)

    result = asyncio.run(
        run_capability("openai", "translation", _cfg(), client=client)
    )

    assert result.ok is False
    assert result.status == "failed"
    assert "领域识别JSON不完整" in result.error
    assert "industry 必须是非空字符串" in result.error


def test_translation_capability_rejects_modified_engineering_placeholders():
    client = _TranslationCapabilityClient(_valid_domain(), drop_placeholders=True)

    result = asyncio.run(
        run_capability("openai", "translation", _cfg(), client=client)
    )

    assert result.ok is False
    assert result.status == "failed"
    assert "工程占位符被修改或遗漏" in result.error


def test_mineru_health_dispatches_official_client(monkeypatch):
    observed = {}

    async def fake_health(profile):
        observed.update(profile)
        return {"protocol_version": "1", "max_concurrent_requests": 2}

    monkeypatch.setattr(capability_module, "mineru_health", fake_health)
    result = asyncio.run(run_capability("mineru", "health", _cfg()))

    assert result.ok is True
    assert result.status == "connected"
    assert "协议" in result.summary
    assert observed["base_url"] == "http://service"


def test_paddle_and_unlimited_dispatchers(monkeypatch):
    async def fake_paddle(image, profile):
        return {"markdown": "Pump", "blocks": [{"label": "text", "content": "Pump"}], "pages": 1}

    async def fake_unlimited(images, profile):
        return {"text": "Pump", "pages": len(images), "mode": "base" if len(images) > 1 else "gundam"}

    monkeypatch.setattr(capability_module, "parse_paddle_image", fake_paddle)
    monkeypatch.setattr(capability_module, "parse_unlimited_pages", fake_unlimited)

    paddle = asyncio.run(run_capability("paddleocr-vl", "layout", _cfg()))
    single = asyncio.run(run_capability("unlimited-ocr", "single", _cfg()))
    multi = asyncio.run(run_capability("unlimited-ocr", "multi", _cfg()))

    assert paddle.ok is True
    assert single.ok is True and "gundam" in single.summary
    assert multi.ok is True and "base" in multi.summary


def test_capability_failure_is_safe_and_bounded(monkeypatch):
    async def fail(profile):
        raise RuntimeError("secret detail " + "x" * 1000)

    monkeypatch.setattr(capability_module, "mineru_health", fail)
    result = asyncio.run(run_capability("mineru", "health", _cfg()))

    assert result.ok is False
    assert result.status == "failed"
    assert len(result.error) <= 500
