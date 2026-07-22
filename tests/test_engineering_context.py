import asyncio
from dataclasses import FrozenInstanceError, fields

import pytest

from core.engineering_context import (
    CHEMICAL_GENERAL_PROFILE,
    MAX_CONTEXT_PROMPT_BYTES,
    MAX_CONTEXT_PROMPT_CHARS,
    MAX_DOMAIN_SAMPLES,
    MAX_PLAN_TEXTS,
    DomainProfile,
    TaskTerm,
    TaskTermPlan,
    detect_domain,
    plan_terms,
)
from core.llm_client import LLMClient
from core.model_profiles import get_profile


class FakeLLM:
    def __init__(self, response):
        self.response = response
        self.calls = []

    async def structured_json(self, system, user, cfg=None, role="engineering_context_model"):
        self.calls.append({"system": system, "user": user, "cfg": cfg, "role": role})
        if isinstance(self.response, Exception):
            raise self.response
        return self.response


def test_domain_profile_validates_fields_and_is_frozen():
    profile = DomainProfile.from_dict({
        "industry": "petrochemical",
        "disciplines": ["process", "instrumentation"],
        "document_type": "P&ID",
        "subdomains": ["distillation"],
        "confidence": 0.92,
        "evidence": ["control valve", "column overhead"],
        "prompt_profile": "化工工艺与仪表",
    })

    assert profile.disciplines == ("process", "instrumentation")
    assert [item.name for item in fields(profile)] == [
        "industry", "disciplines", "document_type", "subdomains",
        "confidence", "evidence", "prompt_profile",
    ]
    with pytest.raises(FrozenInstanceError):
        profile.industry = "other"


def test_direct_dataclass_construction_is_strict_and_plan_is_deeply_immutable():
    with pytest.raises(ValueError):
        DomainProfile("chemical", ["process"], "drawing", (), .8, (), "化工")
    with pytest.raises(ValueError):
        DomainProfile("chemical", ("process",), "drawing", (), 2, (), "化工")
    with pytest.raises(ValueError):
        TaskTerm("", "阀门", "equipment", .9)
    with pytest.raises(ValueError):
        TaskTerm("valve", "阀门", "equipment", False)
    with pytest.raises(ValueError):
        TaskTermPlan([], {})

    source_conflicts = {"seal": ("密封", "封条")}
    plan = TaskTermPlan((TaskTerm("seal", "密封", "component", .9),), source_conflicts)
    source_conflicts["seal"] = ("changed",)
    assert plan.conflicts["seal"] == ("密封", "封条")
    with pytest.raises(TypeError):
        plan.conflicts["seal"] = ("changed",)


@pytest.mark.parametrize("change", [
    {"industry": ""},
    {"disciplines": "process"},
    {"document_type": None},
    {"subdomains": [1]},
    {"confidence": 1.01},
    {"confidence": True},
    {"evidence": "pump"},
    {"prompt_profile": ""},
])
def test_domain_profile_rejects_malformed_fields(change):
    raw = {
        "industry": "chemical", "disciplines": ["process"],
        "document_type": "specification", "subdomains": [],
        "confidence": 0.8, "evidence": [], "prompt_profile": "化工工艺",
    }
    raw.update(change)
    with pytest.raises(ValueError):
        DomainProfile.from_dict(raw)


def test_detect_domain_uses_stable_sample_fields_and_falls_back_safely():
    valid = FakeLLM({
        "industry": "petrochemical", "disciplines": ["process"],
        "document_type": "datasheet", "subdomains": ["pumps"],
        "confidence": 0.88, "evidence": ["pump curve"],
        "prompt_profile": "化工泵设备",
    })
    result = asyncio.run(detect_domain([
        {"filename": "P-101.xlsx", "sheet_name": "Data", "title": "Pump",
         "representative_phrases": ["Rated flow", "NPSH"], "full_text": "SECRET"},
    ], valid, {"use_mock": False}))
    assert result.industry == "petrochemical"
    assert '"id": "sample-0001"' in valid.calls[0]["user"]
    assert '"file": "P-101.xlsx"' in valid.calls[0]["user"]
    assert "SECRET" not in valid.calls[0]["user"]

    low = FakeLLM({**result.to_dict(), "confidence": 0.2})
    malformed = FakeLLM({"industry": "power"})
    broken = FakeLLM(ValueError("not JSON"))
    assert asyncio.run(detect_domain([], low, {})) == CHEMICAL_GENERAL_PROFILE
    assert asyncio.run(detect_domain([], malformed, {})) == CHEMICAL_GENERAL_PROFILE
    assert asyncio.run(detect_domain([], broken, {})) == CHEMICAL_GENERAL_PROFILE


def test_term_plan_selects_primary_and_records_conflicting_targets():
    plan = TaskTermPlan.from_dict({"terms": [
        {"source": "seal", "target": "密封", "category": "component", "confidence": 0.95,
         "protected": False, "ambiguous": False},
        {"source": "seal", "target": "封条", "category": "component", "confidence": 0.99,
         "protected": False, "ambiguous": True},
        {"source": "seal", "target": "机械密封", "category": "locked", "confidence": 0.70,
         "protected": True, "ambiguous": False},
        {"source": "Valve", "target": "阀门", "category": "equipment", "confidence": 0.9},
    ]})

    assert plan.lookup("seal").target == "机械密封"
    assert plan.lookup(" valve ").target == "阀门"
    assert plan.lookup("missing") is None
    assert plan.conflicts["seal"] == ("机械密封", "密封", "封条")


def test_task_term_validation_and_plan_terms_do_not_accept_malformed_response():
    with pytest.raises(ValueError):
        TaskTerm.from_dict({"source": "", "target": "阀", "category": "equipment", "confidence": .8})
    with pytest.raises(ValueError):
        TaskTermPlan.from_dict({})
    with pytest.raises(ValueError):
        asyncio.run(plan_terms(["valve"], CHEMICAL_GENERAL_PROFILE, {}, {}, FakeLLM({}), {}))


def test_plan_terms_merges_locked_memory_and_uses_stable_text_ids():
    fake = FakeLLM({"terms": [
        {"source": "valve", "target": "活门", "category": "candidate", "confidence": .9},
    ]})
    plan = asyncio.run(plan_terms(
        ["valve", "valve", "pump"], CHEMICAL_GENERAL_PROFILE,
        {"valve": "阀门"}, {"pump": "泵"}, fake, {},
    ))
    assert plan.lookup("valve").target == "阀门"
    assert plan.lookup("valve").protected is True
    assert plan.lookup("pump").target == "泵"
    assert plan.conflicts["valve"] == ("阀门", "活门")
    assert fake.calls[0]["role"] == "engineering_context_model"
    assert '"id": "text-0001"' in fake.calls[0]["user"]
    assert '"id": "text-0002"' in fake.calls[0]["user"]


def test_plan_terms_preserves_conflicts_reported_by_model():
    fake = FakeLLM({"terms": [
        {"source": "seal", "target": "密封", "category": "component", "confidence": .9},
        {"source": "seal", "target": "封条", "category": "component", "confidence": .8},
    ]})
    plan = asyncio.run(plan_terms(["seal arrangement"], CHEMICAL_GENERAL_PROFILE, {}, {}, fake, {}))
    assert plan.lookup("seal").target == "密封"
    assert plan.conflicts["seal"] == ("密封", "封条")


def test_context_prompts_use_bounded_deterministic_stratified_samples():
    domain_response = {
        "industry": "chemical", "disciplines": ["process"], "document_type": "drawing",
        "subdomains": [], "confidence": .9, "evidence": ["sample"], "prompt_profile": "化工工艺",
    }
    domain_llm = FakeLLM(domain_response)
    samples = [
        {"filename": f"file-{index}.xlsx", "sheet": f"sheet-{index}",
         "title": f"title-{index}", "phrases": [f"engineering phrase {index}"] * 30}
        for index in range(10_000)
    ]
    asyncio.run(detect_domain(samples, domain_llm, {}))
    domain_user = domain_llm.calls[0]["user"]
    assert domain_user.count('"id": "sample-') == MAX_DOMAIN_SAMPLES
    assert "file-0.xlsx" in domain_user
    assert "file-9999.xlsx" in domain_user
    assert len(domain_user) <= MAX_CONTEXT_PROMPT_CHARS
    assert len(domain_user.encode("utf-8")) <= MAX_CONTEXT_PROMPT_BYTES

    terms_llm = FakeLLM({"terms": []})
    texts = [f"engineering token group {index}" for index in range(10_000)]
    asyncio.run(plan_terms(texts, CHEMICAL_GENERAL_PROFILE, {}, {}, terms_llm, {}))
    terms_user = terms_llm.calls[0]["user"]
    assert terms_user.count('"id": "text-') == MAX_PLAN_TEXTS
    assert "engineering token group 0" in terms_user
    assert "engineering token group 9999" in terms_user
    assert len(terms_user) <= MAX_CONTEXT_PROMPT_CHARS
    assert len(terms_user.encode("utf-8")) <= MAX_CONTEXT_PROMPT_BYTES


def test_context_text_bounds_never_cut_an_engineering_token_mid_string():
    fake = FakeLLM({"terms": []})
    long_token = "PUMP_" + "A" * 1_000
    asyncio.run(plan_terms([long_token, "safe token"], CHEMICAL_GENERAL_PROFILE, {}, {}, fake, {}))
    user = fake.calls[0]["user"]
    assert long_token not in user
    assert "PUMP_" not in user
    assert "safe token" in user


def test_structured_json_requires_json_object_and_uses_canonical_translation_role(monkeypatch):
    client = LLMClient()
    seen = {}

    async def fake_call(messages, model, cfg, response_format=None):
        seen.update(messages=messages, model=model, cfg=cfg, response_format=response_format)
        return "prefix ```json\n{\"ok\": true}\n``` suffix"

    monkeypatch.setattr(client, "_call", fake_call)
    cfg = {"json_mode": True, "use_mock": False, "temperature": .2,
           "model_profiles": {
               "translation_model": {"enabled": True, "base_url": "http://translation/v1", "api_key": "t", "model": "trans"},
               "engineering_context_model": {"enabled": True, "base_url": "http://context/v1", "api_key": "c", "model": "context", "timeout": 9, "concurrency": 2},
           }}
    assert asyncio.run(client.structured_json("system", "user", cfg)) == {"ok": True}
    assert seen["model"] == "trans"
    assert seen["cfg"]["base_url"] == "http://translation/v1"
    assert seen["response_format"] == {"type": "json_object"}

    async def non_object(*args, **kwargs):
        return "[1, 2]"

    monkeypatch.setattr(client, "_call", non_object)
    with pytest.raises(ValueError, match="JSON 对象"):
        asyncio.run(client.structured_json("system", "user", cfg))


def test_single_translation_keeps_placeholders_without_json_response_mode(monkeypatch):
    client = LLMClient()
    seen = {}

    async def fake_call(messages, model, cfg, response_format=None, **kwargs):
        seen.update(messages=messages, response_format=response_format)
        return "控制阀 ⟦KEEP_0000⟧"

    monkeypatch.setattr(client, "_call", fake_call)
    cfg = {
        "json_mode": True,
        "use_mock": False,
        "temperature": 0.2,
        "model_profiles": {
            "translation_model": {
                "enabled": True,
                "base_url": "http://translation/v1",
                "api_key": "key",
                "model": "translation",
            },
        },
    }

    translated = asyncio.run(client.translate_text(
        "control valve ⟦KEEP_0000⟧", cfg=cfg
    ))

    assert translated == "控制阀 ⟦KEEP_0000⟧"
    assert seen["response_format"] is None
    assert "原样保留" in seen["messages"][1]["content"]
    assert "⟦KEEP_0000⟧" in seen["messages"][1]["content"]


def test_retired_context_role_always_resolves_to_translation_profile():
    translation = {"enabled": True, "base_url": "http://translation/v1", "api_key": "key", "model": "trans"}
    for context in (None, {"enabled": False}, {"enabled": True, "base_url": "", "model": "context"}):
        profiles = {"translation_model": translation}
        if context is not None:
            profiles["engineering_context_model"] = context
        assert get_profile("engineering_context_model", {"model_profiles": profiles})["model"] == "trans"

    explicit = {"enabled": True, "base_url": "http://context/v1", "api_key": "ctx", "model": "context"}
    assert get_profile("engineering_context_model", {"model_profiles": {
        "translation_model": translation, "engineering_context_model": explicit,
    }})["model"] == "trans"
