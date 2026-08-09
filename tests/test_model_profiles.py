import asyncio

import pytest
from fastapi.testclient import TestClient

import app as app_module
from app import app
from auth import current_user
from core.model_profiles import get_profile, public_profiles, resolve_profile, role_limit
from core.llm_client import LLMClient, _translation_cfg
from core.service_capability_tests import run_capability
from database import get_db
from models import User


def test_profile_secret_is_masked():
    cfg = {"model_profiles": {"translation_model": {
        "enabled": True, "base_url": "http://local/v1", "api_key": "secret", "model": "local-model"
    }}}
    assert get_profile("translation_model", cfg)["model"] == "local-model"
    assert public_profiles(cfg)["translation_model"]["api_key"] == "********"


def test_model_fingerprint_includes_runtime_settings_but_not_api_keys():
    cfg = {"model_profiles": {
        "mineru_api": {
            "enabled": True, "base_url": "http://mineru", "api_key": "mineru-a",
            "backend": "hybrid-http-client", "server_url": "http://gpu-a",
        },
        "translation_model": {
            "enabled": True, "base_url": "http://llm/v1", "api_key": "llm-a",
            "model": "qwen", "enable_thinking": False,
        },
    }}

    from core.versioned_translation import model_fingerprint

    assert model_fingerprint({**cfg, "model_profiles": {
        **cfg["model_profiles"],
        "mineru_api": {**cfg["model_profiles"]["mineru_api"], "api_key": "mineru-b"},
    }}) == model_fingerprint(cfg)
    assert model_fingerprint({**cfg, "model_profiles": {
        **cfg["model_profiles"],
        "mineru_api": {**cfg["model_profiles"]["mineru_api"], "server_url": "http://gpu-b"},
    }}) != model_fingerprint(cfg)
    assert model_fingerprint({**cfg, "model_profiles": {
        **cfg["model_profiles"],
        "translation_model": {**cfg["model_profiles"]["translation_model"], "enable_thinking": True},
    }}) != model_fingerprint(cfg)


def test_disabled_translation_profile_does_not_fall_back_to_legacy_connection_fields():
    cfg = {
        "use_mock": False,
        "base_url": "http://legacy/v1",
        "api_key": "legacy-key",
        "model": "legacy-model",
        "model_profiles": {"translation_model": {
            "enabled": False, "base_url": "", "api_key": "", "model": "",
        }},
    }

    role, profile = resolve_profile("translation_model", cfg)
    call_cfg = _translation_cfg(cfg)

    assert role == "translation_model"
    assert profile["enabled"] is False
    assert profile["base_url"] == ""
    assert profile["model"] == ""
    assert call_cfg["base_url"] == ""
    assert call_cfg["api_key"] == "EMPTY"
    assert call_cfg["model"] == ""


def test_incomplete_translation_profile_does_not_fall_back_to_legacy_connection_fields():
    cfg = {
        "use_mock": False,
        "base_url": "http://legacy/v1",
        "api_key": "legacy-key",
        "model": "legacy-model",
        "model_profiles": {"translation_model": {
            "enabled": True, "base_url": "", "api_key": "", "model": "",
        }},
    }

    _, profile = resolve_profile("translation_model", cfg)
    call_cfg = _translation_cfg(cfg)

    assert profile["enabled"] is True
    assert profile["base_url"] == ""
    assert profile["model"] == ""
    assert call_cfg["base_url"] == ""
    assert call_cfg["api_key"] == "EMPTY"
    assert call_cfg["model"] == ""


def test_disabled_translation_profile_prevents_visual_requests_even_with_retained_values(monkeypatch):
    client = LLMClient()
    calls = 0

    async def unexpected_call(*args, **kwargs):
        nonlocal calls
        calls += 1
        raise AssertionError("disabled profile must not call the model")

    monkeypatch.setattr(client, "_call", unexpected_call)
    cfg = {
        "use_mock": False,
        "base_url": "http://legacy/v1",
        "api_key": "legacy-key",
        "model": "legacy-model",
        "model_profiles": {"translation_model": {
            "enabled": False,
            "base_url": "http://retained/v1",
            "api_key": "retained-key",
            "model": "retained-model",
        }},
    }

    assert asyncio.run(client.vision_extract(b"image", cfg)) == ""
    assert asyncio.run(client.vision_table(b"image", cfg)) == []
    assert calls == 0


def test_visual_calls_use_only_the_canonical_translation_profile(monkeypatch):
    client = LLMClient()
    calls = []

    async def fake_call(messages, model, call_cfg, **_kwargs):
        calls.append((messages, model, call_cfg))
        return "Pump station" if len(calls) == 1 else '[["FT-101", "Flow transmitter"]]'

    monkeypatch.setattr(client, "_call", fake_call)
    cfg = {
        "use_mock": False,
        "base_url": "http://legacy/v1",
        "model": "legacy-model",
        "model_profiles": {
            "translation_model": {
                "enabled": True,
                "base_url": "http://translation/v1",
                "api_key": "translation-key",
                "model": "translation-vl",
            },
            "general_vision_model": {
                "enabled": True,
                "base_url": "http://retired-vision/v1",
                "api_key": "retired-key",
                "model": "retired-vl",
            },
        },
    }

    assert asyncio.run(client.vision_extract(b"image", cfg)) == "Pump station"
    assert asyncio.run(client.vision_table(b"image", cfg)) == [["FT-101", "Flow transmitter"]]
    assert len(calls) == 2
    for _messages, model, call_cfg in calls:
        assert model == "translation-vl"
        assert call_cfg["base_url"] == "http://translation/v1"
        assert call_cfg["model"] == "translation-vl"


def test_text_context_roles_reuse_translation_profile_without_public_metadata():
    translation = {
        "enabled": True, "base_url": "http://local/v1", "api_key": "secret",
        "model": "local-model", "concurrency": 1,
    }
    for context in (None, {"enabled": False}, {"enabled": True, "base_url": "", "model": "context"}):
        profiles = {"translation_model": translation}
        if context is not None:
            profiles["engineering_context_model"] = context
        cfg = {"model_profiles": profiles}

        resolved_role, profile = resolve_profile("engineering_context_model", cfg)
        assert resolved_role == "translation_model"
        assert profile["model"] == "local-model"
        assert all(not key.startswith("_") for key in profile)
        assert all(not key.startswith("_") for item in public_profiles(cfg).values() for key in item)


def test_text_context_role_shares_translation_semaphore():
    async def peak_concurrency(cfg):
        active = 0
        peak = 0

        async def enter(role):
            nonlocal active, peak
            async with role_limit(role, cfg):
                active += 1
                peak = max(peak, active)
                await asyncio.sleep(0.01)
                active -= 1

        await asyncio.gather(enter("translation_model"), enter("engineering_context_model"))
        return peak

    translation = {
        "enabled": True, "base_url": "http://translation/v1", "api_key": "key",
        "model": "translation", "concurrency": 1,
    }
    fallback_cfg = {"model_profiles": {
        "translation_model": translation,
        "engineering_context_model": {"enabled": True, "base_url": "", "model": "context"},
    }}
    assert asyncio.run(peak_concurrency(fallback_cfg)) == 1

def test_active_mineru_and_multimodal_services_do_not_share_one_global_semaphore():
    async def peak_independent_roles(cfg, roles):
        active = 0
        peak = 0
        entered = 0
        all_entered = asyncio.Event()

        async def enter(role):
            nonlocal active, peak, entered
            async with role_limit(role, cfg):
                active += 1
                peak = max(peak, active)
                entered += 1
                if entered == len(roles):
                    all_entered.set()
                await asyncio.wait_for(all_entered.wait(), 0.2)
                active -= 1

        await asyncio.gather(*(enter(role) for role in roles))
        return peak

    cfg = {"model_profiles": {
        "mineru_api": {"enabled": True, "concurrency": 1},
        "translation_model": {"enabled": True, "concurrency": 1},
    }}

    assert asyncio.run(peak_independent_roles(cfg, [
        "mineru_api", "translation_model",
    ])) == 2


class _CapabilityLLM:
    def __init__(self, replies=None):
        self.replies = list(replies or [
            "连接成功",
            "泵 P-101 的设计压力为 1.6 MPa。",
        ])
        self.calls = []

    async def translate_text(self, source, cfg=None):
        self.calls.append(source)
        return self.replies.pop(0)


def _profile_client(db_session, fake):
    admin = db_session.query(User).filter_by(username="profile.admin").one_or_none()
    if admin is None:
        admin = User(username="profile.admin", display_name="管理员", is_admin=True)
        db_session.add(admin)
        db_session.flush()
    app.dependency_overrides[get_db] = lambda: db_session
    app.dependency_overrides[current_user] = lambda: admin
    original = (app_module.llm, app_module.run_capability)
    app_module.llm = fake
    async def injected_run(service, capability, cfg):
        return await run_capability(service, capability, cfg, client=fake)
    app_module.run_capability = injected_run
    return TestClient(app), original


def _profile_body():
    return {"use_mock": False, "model_profiles": {"translation_model": {
        "enabled": True, "base_url": "http://intranet/v1", "api_key": "secret", "model": "translation"
    }}}


def test_translation_profile_test_checks_connectivity_then_translation():
    cfg = {"model_profiles": {"translation_model": {
        "enabled": True, "base_url": "http://intranet/v1", "api_key": "secret", "model": "translation",
    }}}

    assert app_module._profile_test_pairs("translation_model", cfg) == [
        ("openai", "connectivity"), ("openai", "translation"),
    ]


def test_mineru_profile_test_uses_health_and_parse():
    cfg = {"model_profiles": {"mineru_api": {
        "enabled": True,
        "base_url": "http://mineru-full:8000",
        "backend": "service-default",
    }}}

    assert app_module._profile_test_pairs("mineru_api", cfg) == [
        ("mineru", "health"),
        ("mineru", "parse"),
    ]


def test_http_client_mineru_profile_test_keeps_health_and_parse():
    cfg = {"model_profiles": {"mineru_api": {
        "enabled": True,
        "base_url": "http://mineru-api:8000",
        "backend": "vlm-http-client",
    }}}

    assert app_module._profile_test_pairs("mineru_api", cfg) == [
        ("mineru", "health"),
        ("mineru", "parse"),
    ]


def test_translation_profile_test_checks_connection_and_fixed_translation(db_session):
    fake = _CapabilityLLM()
    client, original = _profile_client(db_session, fake)
    try:
        response = client.post("/api/admin/profile-test/translation_model", json=_profile_body())
    finally:
        app_module.llm, app_module.run_capability = original
        app.dependency_overrides.clear()

    assert response.status_code == 200
    assert response.json()["ok"] is True
    assert "模型请求成功" in response.json()["sample"]
    assert "英译中通过" in response.json()["sample"]
    assert fake.calls == ["test", "The design pressure of pump P-101 is 1.6 MPa."]


def test_translation_profile_test_rejects_invalid_fixed_translation(db_session):
    fake = _CapabilityLLM(["连接成功", "Pump pressure is 1.6 MPa."])
    client, original = _profile_client(db_session, fake)
    try:
        response = client.post("/api/admin/profile-test/translation_model", json=_profile_body())
    finally:
        app_module.llm, app_module.run_capability = original
        app.dependency_overrides.clear()

    assert response.status_code == 200
    assert response.json()["ok"] is False
    assert response.json()["error"] == "译文未包含中文内容"
