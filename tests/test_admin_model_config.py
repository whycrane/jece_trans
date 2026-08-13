import json
import math
import shutil
import subprocess
from pathlib import Path

import config_store
import pytest
from fastapi.testclient import TestClient

import app as app_module
from app import app
from auth import current_user
from core.model_profiles import get_profile, public_profiles, resolve_profile
from core.service_capability_tests import CapabilityResult
from core.versioned_translation import model_fingerprint
from worker import _engineering_config_fingerprint, _public_model_versions
from config import LLM_DEFAULTS
from database import get_db
from models import User
from document_api import workflow_for_request


def _use_store(tmp_path, monkeypatch, payload=None):
    path = tmp_path / "config.json"
    if payload is not None:
        path.write_text(json.dumps(payload), encoding="utf-8")
    monkeypatch.setattr(config_store, "CONFIG_PATH", path)
    monkeypatch.setattr(config_store, "_cache", None)
    return path


def _connect_required_services():
    cfg = config_store.get()
    profiles = cfg["model_profiles"]
    for index, role in enumerate(config_store._REQUIRED_CAPABILITIES):
        profiles[role]["enabled"] = True
        profiles[role]["base_url"] = f"http://service-{index}.internal/v1"
        if role == "translation_model":
            profiles[role]["model"] = f"model-{index}"
    config_store.save({"model_profiles": profiles})
    cfg = config_store.get()
    for role, capabilities in config_store._REQUIRED_CAPABILITIES.items():
        profile = get_profile(role, cfg)
        for capability in capabilities:
            config_store.record_service_test(role, capability, profile, {
                "status": "connected",
                "latency_ms": 1,
                "tested_at": "2026-07-17T00:00:00+00:00",
                "error": "",
            })
    return config_store.get()


def test_legacy_top_level_model_fields_remain_inert(tmp_path, monkeypatch):
    _use_store(tmp_path, monkeypatch, {
        "base_url": "http://gateway/v1",
        "api_key": "translate-secret",
        "model": "translate",
        "vision_model": "qwen3.6-vl",
        "ocr_base_url": "http://unlimited:8000/v1",
        "ocr_api_key": "ocr-secret",
        "ocr_model": "Unlimited-OCR",
        "model_profiles": {
            "mineru_api": {"enabled": True, "base_url": "http://mineru:8000"},
            "paddle_ocr_vl": {
                "enabled": True,
                "base_url": "http://paddle:8118/v1",
                "model": "paddle",
            },
        },
    })

    cfg = config_store.get()

    assert cfg["model_profiles"]["translation_model"]["enabled"] is True
    assert cfg["model_profiles"]["translation_model"]["base_url"] == ""
    assert cfg["model_profiles"]["translation_model"]["api_key"] == ""
    assert cfg["model_profiles"]["translation_model"]["model"] != "translate"
    assert set(cfg["model_profiles"]) == {"mineru_api", "translation_model"}
    assert public_profiles(cfg)["translation_model"]["api_key"] == ""
    for key in (
        "vision_model", "ocr_backend", "ocr_base_url", "ocr_api_key", "ocr_model",
        "ocr_status", "ocr_error", "bbox_backend", "bbox_status", "bbox_error",
    ):
        assert key not in cfg
        assert key not in config_store._ALLOWED


def test_canonical_profiles_keep_translation_aliases_without_activating_legacy_roles(tmp_path, monkeypatch):
    _use_store(tmp_path, monkeypatch)
    cfg = config_store.get()
    profiles = cfg["model_profiles"]
    profiles["translation_model"].update(
        enabled=True, base_url="http://text/v1", api_key="text-key", model="text-model"
    )
    saved = config_store.save({"model_profiles": {
        **profiles,
        "general_vision_model": {
            "enabled": True, "base_url": "http://vision/v1", "api_key": "vision-key", "model": "qwen-vl",
        },
    }})

    assert saved["base_url"] == "http://text/v1"
    assert saved["api_key"] == "text-key"
    assert saved["model"] == "text-model"
    assert set(saved["model_profiles"]) == {"mineru_api", "translation_model"}
    assert set(public_profiles(saved)) == {"mineru_api", "translation_model"}


def test_public_admin_config_exposes_only_active_service_profiles_and_statuses(tmp_path, monkeypatch):
    _use_store(tmp_path, monkeypatch)

    public = app_module._masked(config_store.get())

    assert set(public["model_profiles"]) == {"mineru_api", "translation_model"}
    assert set(public["service_statuses"]) == {"mineru_api", "translation_model"}
    assert "four_model_workflow" not in public
    assert "production_acceptance" not in public
    assert "vision_model" not in public
    assert "ocr_api_key" not in public


def test_runtime_profile_settings_preserve_secrets_and_expose_remote_mineru_url(tmp_path, monkeypatch):
    _use_store(tmp_path, monkeypatch)
    cfg = config_store.get()
    cfg["model_profiles"]["mineru_api"].update(
        enabled=True,
        base_url="http://mineru.internal:7100",
        api_key="mineru-secret",
        backend="hybrid-http-client",
        server_url="http://gpu.internal:8000/",
    )
    cfg["model_profiles"]["translation_model"].update(enable_thinking=False)
    saved = config_store.save({"model_profiles": cfg["model_profiles"]})

    body = app_module._masked(saved)
    assert body["model_profiles"]["mineru_api"]["api_key"] == "********"
    assert body["model_profiles"]["mineru_api"]["server_url"] == "http://gpu.internal:8000"
    assert body["model_profiles"]["translation_model"]["enable_thinking"] is False

    preserved = config_store.save({"model_profiles": {
        "mineru_api": {"api_key": "********", "server_url": "http://gpu.internal:8000"},
    }})
    assert preserved["model_profiles"]["mineru_api"]["api_key"] == "mineru-secret"


@pytest.mark.parametrize(
    ("mineru_patch", "translation_patch"),
    [
        ({"backend": "unsupported"}, {}),
        ({"enabled": True, "backend": "hybrid-http-client", "server_url": ""}, {}),
        ({}, {"enable_thinking": "false"}),
    ],
)
def test_runtime_profile_settings_are_strictly_validated(
    tmp_path, monkeypatch, mineru_patch, translation_patch,
):
    _use_store(tmp_path, monkeypatch)
    cfg = config_store.get()
    cfg["model_profiles"]["mineru_api"].update(mineru_patch)
    cfg["model_profiles"]["translation_model"].update(translation_patch)

    with pytest.raises(ValueError):
        config_store.save({"model_profiles": cfg["model_profiles"]})


@pytest.mark.parametrize("field", ["base_url", "server_url"])
def test_runtime_profile_urls_reject_credentials_and_malformed_values(tmp_path, monkeypatch, field):
    _use_store(tmp_path, monkeypatch)
    cfg = config_store.get()
    cfg["model_profiles"]["mineru_api"].update(
        enabled=True,
        backend="hybrid-http-client",
        base_url="http://mineru.internal:7100",
        server_url="http://gpu.internal:8000",
    )
    cfg["model_profiles"]["mineru_api"][field] = "http://user:secret@bad.internal:0/?x=1"

    with pytest.raises(ValueError) as error:
        config_store.save({"model_profiles": cfg["model_profiles"]})

    assert "secret" not in str(error.value)
    assert "bad.internal" not in str(error.value)


@pytest.mark.parametrize("role", ["mineru_api", "translation_model"])
@pytest.mark.parametrize("value", [True, None, "bad", 0, -1, math.nan, math.inf, -math.inf])
def test_runtime_limits_reject_invalid_timeouts_in_normalize_and_save(
    tmp_path, monkeypatch, role, value,
):
    path = _use_store(tmp_path, monkeypatch)
    saved = config_store.get()
    saved["model_profiles"][role].update(
        api_key=f"{role}-secret", timeout=60, concurrency=1,
    )
    config_store.save({"model_profiles": saved["model_profiles"]})
    before_file = path.read_text(encoding="utf-8")
    before_cfg = config_store.get()
    invalid = json.loads(json.dumps(before_cfg))
    invalid["model_profiles"][role]["timeout"] = value

    with pytest.raises(ValueError, match=rf"{role}.*timeout"):
        config_store.normalize_runtime(invalid)
    with pytest.raises(ValueError, match=rf"{role}.*timeout"):
        config_store.save({"model_profiles": {role: {"timeout": value}}})

    assert path.read_text(encoding="utf-8") == before_file
    assert config_store.get() == before_cfg
    assert config_store.get()["model_profiles"][role]["api_key"] == f"{role}-secret"


@pytest.mark.parametrize("role", ["mineru_api", "translation_model"])
@pytest.mark.parametrize("value", [True, 1.0, "1", 0, -1])
def test_runtime_limits_reject_invalid_concurrency_in_normalize_and_save(
    tmp_path, monkeypatch, role, value,
):
    path = _use_store(tmp_path, monkeypatch)
    saved = config_store.get()
    saved["model_profiles"][role].update(
        api_key=f"{role}-secret", timeout=60, concurrency=1,
    )
    config_store.save({"model_profiles": saved["model_profiles"]})
    before_file = path.read_text(encoding="utf-8")
    before_cfg = config_store.get()
    invalid = json.loads(json.dumps(before_cfg))
    invalid["model_profiles"][role]["concurrency"] = value

    with pytest.raises(ValueError, match=rf"{role}.*concurrency"):
        config_store.normalize_runtime(invalid)
    with pytest.raises(ValueError, match=rf"{role}.*concurrency"):
        config_store.save({"model_profiles": {role: {"concurrency": value}}})

    assert path.read_text(encoding="utf-8") == before_file
    assert config_store.get() == before_cfg


@pytest.mark.parametrize("role", ["mineru_api", "translation_model"])
@pytest.mark.parametrize("value", [42, 1.5])
def test_runtime_limits_normalize_valid_finite_timeouts_to_float(
    tmp_path, monkeypatch, role, value,
):
    _use_store(tmp_path, monkeypatch)
    cfg = config_store.get()
    cfg["model_profiles"][role].update(timeout=value, concurrency=3)

    normalized = config_store.normalize_runtime(cfg)
    saved = config_store.save({"model_profiles": cfg["model_profiles"]})

    assert normalized["model_profiles"][role]["timeout"] == float(value)
    assert isinstance(normalized["model_profiles"][role]["timeout"], float)
    assert saved["model_profiles"][role]["timeout"] == float(value)
    assert saved["model_profiles"][role]["concurrency"] == 3


def test_resolve_ignores_legacy_mineru_vlm_profile(tmp_path, monkeypatch):
    _use_store(tmp_path, monkeypatch)

    resolved = app_module._resolve({"model_profiles": {
        "mineru_api": {"enabled": True, "base_url": "http://mineru:8000"},
        "mineru_vlm": {"base_url": "http://vlm:8000/v1"},
    }})

    assert set(resolved["model_profiles"]) == {"mineru_api", "translation_model"}
    assert resolved["model_profiles"]["mineru_api"]["base_url"] == "http://mineru:8000"


def test_visual_review_role_is_inactive_without_a_public_profile():
    cfg = {
        "model_profiles": {
            "vision_review_model": {"enabled": False, "base_url": "", "model": ""},
        }
    }

    role, profile = resolve_profile("vision_review_model", cfg)

    assert role == "vision_review_model"
    assert profile["enabled"] is False


def test_service_test_result_matches_only_identical_connection(tmp_path, monkeypatch):
    _use_store(tmp_path, monkeypatch)
    profile = {
        "enabled": True,
        "base_url": "http://mineru:8000",
        "api_key": "a",
        "model": "",
        "timeout": 60,
        "backend": "vlm-http-client",
    }
    config_store.record_service_test("mineru_api", "health", profile, {
        "status": "connected",
        "latency_ms": 18,
        "tested_at": "2026-07-15T00:00:00+00:00",
        "error": "",
    })

    view = config_store.service_test_view("mineru_api", profile)

    assert view["status"] == "partial"
    assert view["passed_capabilities"] == ["health"]
    changed = {**profile, "base_url": "http://other:8000"}
    assert config_store.service_test_view("mineru_api", changed)["status"] == "unverified"
    assert "fingerprint" not in view


def test_mineru_service_requires_health_and_real_parse(tmp_path, monkeypatch):
    _use_store(tmp_path, monkeypatch)
    profile = {
        "enabled": True,
        "base_url": "http://mineru-full:8000",
        "api_key": "",
        "model": "",
        "timeout": 7200,
        "backend": "service-default",
    }
    config_store.record_service_test("mineru_api", "health", profile, {
        "status": "connected",
        "latency_ms": 5,
        "tested_at": "2026-07-17T00:00:00+00:00",
        "error": "",
    })
    config_store.record_service_test("mineru_api", "parse", profile, {
        "status": "connected",
        "latency_ms": 32,
        "tested_at": "2026-07-17T00:00:00+00:00",
        "error": "",
    })

    view = config_store.service_test_view("mineru_api", profile)

    assert view["status"] == "connected"
    assert view["passed_capabilities"] == ["health", "parse"]


def test_mineru_health_result_without_parse_is_partial(tmp_path, monkeypatch):
    _use_store(tmp_path, monkeypatch)
    profile = {
        "enabled": True,
        "base_url": "http://mineru-full:8000",
        "api_key": "",
        "model": "",
        "timeout": 7200,
        "backend": "service-default",
    }
    config_store.record_service_test("mineru_api", "health", profile, {
        "status": "connected",
        "latency_ms": 5,
        "tested_at": "2026-07-17T00:00:00+00:00",
        "error": "",
    })

    view = config_store.service_test_view("mineru_api", profile)

    assert view["status"] == "partial"
    assert view["passed_capabilities"] == ["health"]


def test_mineru_http_client_still_requires_health_and_parse(tmp_path, monkeypatch):
    _use_store(tmp_path, monkeypatch)
    profile = {
        "enabled": True,
        "base_url": "http://mineru-api:8000",
        "api_key": "",
        "model": "",
        "timeout": 7200,
        "backend": "vlm-http-client",
    }
    config_store.record_service_test("mineru_api", "parse", profile, {
        "status": "connected",
        "latency_ms": 32,
        "tested_at": "2026-07-17T00:00:00+00:00",
        "error": "",
    })

    partial = config_store.service_test_view("mineru_api", profile)

    assert partial["status"] == "partial"
    assert partial["passed_capabilities"] == ["parse"]

    config_store.record_service_test("mineru_api", "health", profile, {
        "status": "connected",
        "latency_ms": 5,
        "tested_at": "2026-07-17T00:00:01+00:00",
        "error": "",
    })

    connected = config_store.service_test_view("mineru_api", profile)
    assert connected["status"] == "connected"
    assert connected["passed_capabilities"] == ["health", "parse"]


def test_translation_service_results_are_invalidated_by_all_capability_inputs(
    tmp_path, monkeypatch,
):
    path = _use_store(tmp_path, monkeypatch)
    cfg = {
        "temperature": 0.2,
        "json_mode": False,
        "use_mock": False,
        "model_profiles": {"translation_model": {
            "enabled": True,
            "base_url": "http://llm/v1",
            "api_key": "secret-a",
            "model": "translation",
            "timeout": 60,
            "concurrency": 2,
        }},
    }
    profile = app_module._capability_fingerprint_profile("translation_model", cfg)
    for capability in ("connectivity", "translation"):
        config_store.record_service_test("translation_model", capability, profile, {
            "status": "connected",
            "latency_ms": 20,
            "tested_at": "2026-07-15T00:00:00+00:00",
            "error": "",
        })

    assert config_store.service_test_view("translation_model", profile)["status"] == "connected"
    assert app_module._masked(cfg)["service_statuses"]["translation_model"]["status"] == "connected"
    changed_cfg = {**cfg, "temperature": 0.3}
    assert (
        app_module._masked(changed_cfg)["service_statuses"]["translation_model"]["status"]
        == "unverified"
    )
    mutations = [
        {**profile, "temperature": 0.3},
        {**profile, "json_mode": True},
        {**profile, "use_mock": True},
        {**profile, "concurrency": 3},
    ]
    assert all(
        config_store.service_test_view("translation_model", changed)["status"] == "unverified"
        for changed in mutations
    )
    stored = path.read_text(encoding="utf-8")
    assert "secret-a" not in stored.split('"service_test_results"', 1)[1]
    assert config_store.service_test_view(
        "translation_model", {**profile, "api_key": "secret-b"},
    )["status"] == "connected"


def test_required_services_use_same_enriched_fingerprint_as_admin_status(
    tmp_path, monkeypatch,
):
    _use_store(tmp_path, monkeypatch)
    cfg = config_store.get()
    cfg["temperature"] = 0.2
    cfg["json_mode"] = False
    cfg["use_mock"] = False
    cfg["model_profiles"]["translation_model"].update(
        enabled=True,
        base_url="http://llm/v1",
        api_key="secret",
        model="translation",
        timeout=60,
        concurrency=2,
    )
    cfg["model_profiles"]["mineru_api"].update(
        enabled=True,
        base_url="http://mineru:8000",
        timeout=7200,
        concurrency=1,
    )
    config_store.save(cfg)
    current = config_store.get()
    for role, capabilities in config_store._REQUIRED_CAPABILITIES.items():
        profile = app_module._capability_fingerprint_profile(role, current)
        for capability in capabilities:
            config_store.record_service_test(role, capability, profile, {
                "status": "connected",
                "latency_ms": 1,
                "tested_at": "2026-07-22T00:00:00+00:00",
                "error": "",
            })
    current = config_store.get()

    assert config_store.required_service_tests_ready(current) is True
    assert config_store.required_service_tests_ready({**current, "temperature": 0.3}) is False
    assert config_store.required_service_tests_ready({**current, "json_mode": True}) is False
    assert config_store.required_service_tests_ready({**current, "use_mock": True}) is False
    changed_profiles = json.loads(json.dumps(current["model_profiles"]))
    changed_profiles["translation_model"]["concurrency"] = 3
    assert config_store.required_service_tests_ready({
        **current, "model_profiles": changed_profiles,
    }) is False


def test_service_test_uses_unsaved_values_without_activating_them(
    tmp_path, monkeypatch, db_session
):
    _use_store(tmp_path, monkeypatch)
    original = config_store.get()
    admin = db_session.query(User).filter_by(username="service.admin").one_or_none()
    if admin is None:
        admin = User(username="service.admin", display_name="管理员", is_admin=True)
        db_session.add(admin)
        db_session.flush()
    app.dependency_overrides[get_db] = lambda: db_session
    app.dependency_overrides[current_user] = lambda: admin

    async def fake_run(service, capability, cfg, client=None):
        assert cfg["model_profiles"]["translation_model"]["base_url"] == "http://unsaved/v1"
        return CapabilityResult(
            True, "connected", service, capability, 12, "测试通过", "",
            "2026-07-15T00:00:00+00:00",
        )

    monkeypatch.setattr(app_module, "run_capability", fake_run)
    body = {
        "use_mock": False,
        "model_profiles": {"translation_model": {
            "enabled": True,
            "base_url": "http://unsaved/v1",
            "api_key": "unsaved-secret",
            "model": "translation",
        }},
    }
    try:
        response = TestClient(app).post(
            "/api/admin/service-test/openai/translation", json=body
        )
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 200
    payload = response.json()
    assert payload["ok"] is True
    assert payload["config"]["model_profiles"]["translation_model"]["api_key"] == "********"
    assert config_store.get()["base_url"] == original["base_url"]


def test_service_test_returns_safe_business_failure(tmp_path, monkeypatch, db_session):
    _use_store(tmp_path, monkeypatch)
    admin = db_session.query(User).filter_by(username="safe-failure.admin").one_or_none()
    if admin is None:
        admin = User(username="safe-failure.admin", display_name="管理员", is_admin=True)
        db_session.add(admin)
        db_session.flush()
    app.dependency_overrides[get_db] = lambda: db_session
    app.dependency_overrides[current_user] = lambda: admin

    async def fake_run(service, capability, cfg, client=None):
        return CapabilityResult(
            False,
            "failed",
            service,
            capability,
            9,
            "",
            "翻译模型请求失败（AuthenticationError）：HTTP 401",
            "2026-07-23T00:00:00+00:00",
        )

    monkeypatch.setattr(app_module, "run_capability", fake_run)
    try:
        response = TestClient(app).post(
            "/api/admin/service-test/openai/connectivity",
            json={"model_profiles": {"translation_model": {
                "enabled": True,
                "base_url": "http://unsaved/v1",
                "api_key": "secret-value",
                "model": "translation",
            }}},
        )
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 200
    payload = response.json()
    assert payload["ok"] is False
    assert payload["error"] == "翻译模型请求失败（AuthenticationError）：HTTP 401"
    assert "secret-value" not in response.text


def test_translation_capability_response_immediately_aggregates_current_results(
    tmp_path, monkeypatch, db_session,
):
    _use_store(tmp_path, monkeypatch)
    admin = db_session.query(User).filter_by(username="aggregate.admin").one_or_none()
    if admin is None:
        admin = User(username="aggregate.admin", display_name="管理员", is_admin=True)
        db_session.add(admin)
        db_session.flush()
    app.dependency_overrides[get_db] = lambda: db_session
    app.dependency_overrides[current_user] = lambda: admin
    failed_translation = {"value": False}

    async def fake_run(service, capability, cfg, client=None):
        ok = not (capability == "translation" and failed_translation["value"])
        return CapabilityResult(
            ok, "connected" if ok else "failed", service, capability, 7,
            "测试通过" if ok else "", "翻译结果不符合要求" if not ok else "",
            "2026-07-23T00:00:00+00:00",
        )

    monkeypatch.setattr(app_module, "run_capability", fake_run)
    body = {
        "temperature": 0.35,
        "model_profiles": {"translation_model": {
            "enabled": True, "base_url": "http://unsaved/v1",
            "api_key": "unsaved-secret", "model": "translation",
        }},
    }
    client = TestClient(app)
    try:
        connectivity = client.post(
            "/api/admin/service-test/openai/connectivity", json=body,
        ).json()
        translated = client.post(
            "/api/admin/service-test/openai/translation", json=body,
        ).json()
        failed_translation["value"] = True
        failed = client.post(
            "/api/admin/service-test/openai/translation", json=body,
        ).json()
    finally:
        app.dependency_overrides.clear()

    first_status = connectivity["config"]["service_statuses"]["translation_model"]
    assert first_status["status"] == "partial"
    assert first_status["passed_capabilities"] == ["connectivity"]
    connected = translated["config"]["service_statuses"]["translation_model"]
    assert connected["status"] == "connected"
    assert connected["passed_capabilities"] == ["connectivity", "translation"]
    current = failed["config"]["service_statuses"]["translation_model"]
    assert current["status"] == "partial"
    assert current["passed_capabilities"] == ["connectivity"]
    assert "翻译结果不符合要求" in current["error"]
    assert failed["config"]["model_profiles"]["translation_model"]["base_url"] == "http://unsaved/v1"
    assert failed["config"]["model_profiles"]["translation_model"]["api_key"] == "********"


def test_admin_page_exposes_generic_translation_model_and_ordered_capabilities(db_session):
    admin = db_session.query(User).filter_by(username="cards.admin").one_or_none()
    if admin is None:
        admin = User(username="cards.admin", display_name="管理员", is_admin=True)
        db_session.add(admin)
        db_session.flush()
    app.dependency_overrides[get_db] = lambda: db_session
    app.dependency_overrides[current_user] = lambda: admin
    try:
        response = TestClient(app).get("/admin")
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 200
    html = response.text
    assert 'data-service-card="openai"' in html
    assert 'data-service-card="mineru"' in html
    assert 'data-service-card="paddleocr-vl"' not in html
    assert 'data-service-card="unlimited-ocr"' not in html
    assert "翻译模型" in html
    assert "负责英译中，不处理图片或PDF解析" in html
    assert "多模态" not in html
    assert "读图" not in html
    assert "表格网格识别" not in html
    assert "测试模型连接" in html
    assert "测试英译中" in html
    assert "测试真实 PDF 解析" in html
    assert 'id="mineru-health-test"' in html
    assert 'id="mineru-health-result"' in html
    assert 'id="mineru-backend"' in html
    assert 'id="mineru-server-url"' in html
    assert 'id="enable-thinking"' in html
    assert 'id="general-vision-model"' not in html
    assert "四模型生产自动验收" not in html
    assert html.index('data-capability="connectivity"') < html.index('data-capability="translation"')
    assert html.index('data-capability="translation"') < html.index('data-capability="health"')
    assert html.index('data-capability="health"') < html.index('data-capability="parse"')


def test_admin_script_uses_generic_capability_labels_without_vision():
    script = Path("web/static/admin_models.js").read_text(encoding="utf-8")
    test_all = script[
        script.index('byId("btn-test-all")'):
        script.index('byId("btn-models")')
    ]

    assert '"openai/connectivity": "模型连接"' in script
    assert '"openai/translation": "英译中"' in script
    assert '"openai/vision"' not in script
    assert '"mineru/health"' in script
    assert '["translation_model", "翻译模型"]' in script
    assert "多模态" not in script
    assert "general-vision-model" not in script
    assert "paddleocr-vl" not in test_all
    assert "unlimited-ocr" not in test_all


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_admin_script_invalidates_changed_form_and_discards_stale_response():
    script_path = Path("web/static/admin_models.js").resolve()
    harness = r'''
const assert = require("node:assert/strict");

function node(id="") {
  return {
    id, value:"", checked:false, textContent:"", className:"", innerHTML:"",
    placeholder:"", disabled:false, dataset:{}, children:[], handlers:{},
    addEventListener(type, handler) { (this.handlers[type] ||= []).push(handler); },
    async dispatch(type) {
      const event = {target:this};
      await Promise.all((this.handlers[type] || []).map(handler => handler(event)));
    },
    replaceChildren() { this.children = []; },
    appendChild(child) { this.children.push(child); },
  };
}

const ids = [
  "model-service-console", "msg", "service-overview", "openai-url", "openai-key",
  "translation-model", "enable-thinking", "temperature", "json-mode", "use-mock", "mineru-enabled",
  "mineru-url", "mineru-key", "mineru-backend", "mineru-server-url", "mineru-timeout", "mineru-concurrency", "btn-test-all",
  "btn-models", "btn-save",
];
const elements = Object.fromEntries(ids.map(id => [id, node(id)]));
const capabilities = [
  ["openai", "connectivity"], ["openai", "translation"],
  ["mineru", "health"], ["mineru", "parse"],
];
const buttons = capabilities.map(([service, capability]) => {
  const item = node(); item.dataset = {service, capability}; item.textContent = "测试"; return item;
});
const results = Object.fromEntries(capabilities.map(([service, capability]) => {
  const key = `${service}/${capability}`;
  const item = node(); item.dataset = {state:"connected"}; item.textContent = `${key}：通过`;
  return [key, item];
}));
const roleNodes = {
  translation_model: node(), mineru_api: node(),
};
for (const [role, item] of Object.entries(roleNodes)) item.dataset = {statusRole:role};

global.document = {
  getElementById(id) { return elements[id] || null; },
  createElement() { return node(); },
  querySelectorAll(selector) {
    if (selector === ".capability-test") return buttons;
    if (selector === "[data-status-role]") return Object.values(roleNodes);
    return [];
  },
  querySelector(selector) {
    const match = selector.match(/^\[data-capability-result="(.+)"\]$/);
    return match ? results[match[1]] : null;
  },
};

const config = {
  temperature:0.2, json_mode:false, use_mock:false,
  model_profiles:{
    translation_model:{enabled:true,base_url:"http://llm/v1",api_key:"********",model:"translation",timeout:60,concurrency:2,enable_thinking:null},
    mineru_api:{enabled:true,base_url:"http://mineru:8000",api_key:"",model:"",backend:"hybrid-engine",server_url:"",timeout:1800,concurrency:1},
  },
  service_statuses:{translation_model:{status:"connected"},mineru_api:{status:"connected"}},
};
let resolveCapability, rejectCapability;
global.fetch = (url, options={}) => {
  if (!options.method) return Promise.resolve({ok:true,json:async()=>config});
  if (url.includes("/service-test/")) return new Promise((resolve, reject) => {
    resolveCapability = resolve; rejectCapability = reject;
  });
  throw new Error(`unexpected fetch ${url}`);
};

(async () => {
  require(process.argv[1]);
  await new Promise(resolve => setImmediate(resolve));
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(roleNodes.translation_model.dataset.state, "connected");
  assert.equal(roleNodes.mineru_api.dataset.state, "connected");

  const pending = buttons[0].dispatch("click");
  await new Promise(resolve => setImmediate(resolve));
  elements["openai-url"].value = "http://changed/v1";
  await elements["openai-url"].dispatch("input");
  assert.equal(results["openai/connectivity"].textContent, "模型连接：未验证");
  assert.equal(results["openai/translation"].textContent, "英译中：未验证");
  assert.equal(roleNodes.translation_model.dataset.state, "unverified");
  assert.equal(roleNodes.mineru_api.dataset.state, "connected");

  resolveCapability({ok:true,json:async()=>({
    ok:true,summary:"模型请求成功",config,
  })});
  await pending;
  assert.equal(results["openai/connectivity"].textContent, "模型连接：未验证");
  assert.equal(roleNodes.translation_model.dataset.state, "unverified");

  const rejected = buttons[1].dispatch("click");
  await new Promise(resolve => setImmediate(resolve));
  elements["temperature"].value = "0.3";
  await elements["temperature"].dispatch("input");
  rejectCapability(new Error("old request failed"));
  await rejected;
  assert.equal(results["openai/translation"].textContent, "英译中：未验证");
  assert.equal(roleNodes.translation_model.dataset.state, "unverified");

  elements["mineru-timeout"].value = "7000";
  await elements["mineru-timeout"].dispatch("input");
  assert.equal(results["mineru/health"].textContent, "健康检查：未验证");
  assert.equal(results["mineru/parse"].textContent, "PDF 解析：未验证");
  assert.equal(roleNodes.mineru_api.dataset.state, "unverified");
})().catch(error => { console.error(error); process.exitCode = 1; });
'''
    completed = subprocess.run(
        [shutil.which("node"), "-e", harness, str(script_path)],
        cwd=Path.cwd(), text=True, capture_output=True, check=False,
    )
    assert completed.returncode == 0, completed.stderr or completed.stdout


def test_legacy_admin_test_route_maps_to_translation_capability(
    tmp_path, monkeypatch, db_session,
):
    _use_store(tmp_path, monkeypatch)
    admin = db_session.query(User).filter_by(username="legacy-test.admin").one_or_none()
    if admin is None:
        admin = User(username="legacy-test.admin", display_name="管理员", is_admin=True)
        db_session.add(admin)
        db_session.flush()
    app.dependency_overrides[get_db] = lambda: db_session
    app.dependency_overrides[current_user] = lambda: admin
    observed = []

    async def fake_run(service, capability, cfg, client=None):
        observed.append((service, capability))
        return CapabilityResult(
            True, "connected", service, capability, 1, "英译中通过", "",
            "2026-07-22T00:00:00+00:00",
        )

    monkeypatch.setattr(app_module, "run_capability", fake_run)
    try:
        response = TestClient(app).post("/api/admin/test", json={
            "model_profiles": {"translation_model": {
                "enabled": True,
                "base_url": "http://unsaved/v1",
                "api_key": "secret",
                "model": "translation",
            }},
        })
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 200
    assert observed == [("openai", "translation")]


def test_legacy_workflow_activation_is_disabled(tmp_path, monkeypatch, db_session):
    _use_store(tmp_path, monkeypatch)
    admin = db_session.query(User).filter_by(username="accept.admin").one_or_none()
    if admin is None:
        admin = User(username="accept.admin", display_name="管理员", is_admin=True)
        db_session.add(admin); db_session.flush()
    app.dependency_overrides[get_db] = lambda: db_session
    app.dependency_overrides[current_user] = lambda: admin
    try:
        response = TestClient(app).post(
            "/api/admin/workflow-activation", json={"mode": "canary"},
        )
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 404


def test_legacy_production_acceptance_is_disabled(
    tmp_path, monkeypatch, db_session,
):
    _use_store(tmp_path, monkeypatch)
    admin = db_session.query(User).filter_by(username="service-gate.admin").one_or_none()
    if admin is None:
        admin = User(
            username="service-gate.admin", display_name="管理员", is_admin=True,
        )
        db_session.add(admin)
        db_session.flush()
    app.dependency_overrides[get_db] = lambda: db_session
    app.dependency_overrides[current_user] = lambda: admin
    try:
        client = TestClient(app)
        response = client.post("/api/admin/production-acceptance")
        rollback = client.post("/api/admin/component-rollback", json={})
        ocr = client.post("/api/admin/test-ocr", json={})
        bbox = client.post("/api/admin/test-bbox", json={"bbox_backend": "paddleocr"})
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 404
    assert rollback.status_code == 404
    assert ocr.status_code == 404
    assert bbox.status_code == 404


def test_retired_workflow_cannot_activate_and_does_not_affect_fingerprints(tmp_path, monkeypatch):
    _use_store(tmp_path, monkeypatch)
    cfg = config_store.get()
    historical = {
        **cfg,
        "four_model_workflow": {"mode": "on", "render_dpi": 600, "restricted_recovery": True},
        "production_acceptance": {"status": "passed", "fingerprint": "historical"},
    }

    with pytest.raises(ValueError, match="已停用"):
        config_store.set_workflow_mode("admin")
    assert config_store.workflow_fingerprint(historical) == config_store.workflow_fingerprint(cfg)
    assert model_fingerprint(historical) == model_fingerprint(cfg)
    assert "four_model_workflow" not in LLM_DEFAULTS
    assert "production_acceptance" not in LLM_DEFAULTS
    assert "four_model_workflow" not in config_store._ALLOWED


def test_legacy_four_model_workflow_never_routes_requests():
    cfg = {"four_model_workflow": {
        "mode": "canary", "canary_user_ids": ["u1"],
        "canary_document_kinds": [],
    }}

    assert workflow_for_request(cfg, "u1", "pdf") == "fast_path"
    assert workflow_for_request(cfg, "u9", "pdf", username="u1") == "fast_path"
    assert workflow_for_request(cfg, "u2", "pdf") == "fast_path"
    cfg["four_model_workflow"]["mode"] = "admin"
    assert workflow_for_request(cfg, "u2", "pdf", is_admin=True) == "fast_path"
    assert workflow_for_request(cfg, "u2", "pdf") == "fast_path"


def test_runtime_resolution_drops_persisted_retired_workflow_fields(tmp_path, monkeypatch):
    path = _use_store(tmp_path, monkeypatch, {
        "four_model_workflow": {"mode": "on", "canary_user_ids": ["zhangsan"]},
        "production_acceptance": {"status": "passed"},
    })

    resolved = app_module._resolve({"four_model_workflow": {"mode": "on"}})

    assert "four_model_workflow" not in resolved
    assert "production_acceptance" not in resolved
    assert "four_model_workflow" in json.loads(path.read_text(encoding="utf-8"))


def _sidebar_translation_cfg() -> dict:
    return {
        "use_mock": False,
        "temperature": 0.2,
        "json_mode": False,
        "base_url": "http://retired/v1",
        "model": "retired-model",
        "connection_status": "connected",
        "connection_error": "",
        "model_profiles": {
            "translation_model": {
                "enabled": True,
                "base_url": "http://translation/v1",
                "api_key": "secret",
                "model": "canonical-model",
                "timeout": 60,
                "concurrency": 2,
                "enable_thinking": False,
            },
        },
        "service_test_results": {},
    }


def _sidebar_cfg_with_results(capabilities: dict[str, str]) -> dict:
    cfg = _sidebar_translation_cfg()
    fingerprint_profile = app_module._capability_fingerprint_profile(
        "translation_model", cfg
    )
    cfg["service_test_results"] = {
        "translation_model": {
            "fingerprint": config_store.service_fingerprint(fingerprint_profile),
            "capabilities": {
                capability: {
                    "status": status,
                    "latency_ms": 1,
                    "tested_at": "2026-08-13T00:00:00+00:00",
                    "error": "private failure detail" if status == "failed" else "",
                }
                for capability, status in capabilities.items()
            },
        }
    }
    return cfg


@pytest.mark.parametrize(
    ("capabilities", "expected"),
    [
        (
            {"connectivity": "connected", "translation": "connected"},
            ("connected", "测试通过", "connected"),
        ),
        ({"connectivity": "connected"}, ("partial", "部分通过", "unverified")),
        (
            {"connectivity": "failed", "translation": "failed"},
            ("failed", "测试失败", "failed"),
        ),
        ({}, ("unverified", "未验证", "unverified")),
    ],
)
def test_sidebar_uses_canonical_translation_capability_status(capabilities, expected):
    cfg = _sidebar_cfg_with_results(capabilities)

    status = app_module._model_status(cfg)

    assert (status["key"], status["label"], status["class"]) == expected
    assert "retired" not in status["detail"]
    assert "private failure detail" not in status["detail"]


def test_sidebar_invalidates_results_for_a_changed_translation_profile():
    cfg = _sidebar_cfg_with_results({
        "connectivity": "connected",
        "translation": "connected",
    })
    cfg["model_profiles"]["translation_model"]["model"] = "changed-model"

    assert app_module._model_status(cfg)["key"] == "unverified"


def test_sidebar_page_context_uses_the_canonical_translation_model(monkeypatch):
    cfg = _sidebar_cfg_with_results({
        "connectivity": "failed",
        "translation": "failed",
    })
    monkeypatch.setattr(app_module.config_store, "get", lambda: cfg)

    context = app_module._page_ctx("admin")

    assert context["model"] == "canonical-model"
    assert context["model_status"]["label"] == "测试失败"


def test_sidebar_preserves_mock_and_missing_configuration_states():
    mock_cfg = _sidebar_translation_cfg()
    mock_cfg["use_mock"] = True
    disabled_cfg = _sidebar_translation_cfg()
    disabled_cfg["model_profiles"]["translation_model"]["enabled"] = False
    incomplete_cfg = _sidebar_translation_cfg()
    incomplete_cfg["model_profiles"]["translation_model"]["base_url"] = ""

    assert app_module._model_status(mock_cfg)["label"] == "MOCK"
    assert app_module._model_status(disabled_cfg)["label"] == "未配置"
    assert app_module._model_status(incomplete_cfg)["label"] == "未配置"


def test_legacy_ocr_values_do_not_affect_page_context_or_templates(monkeypatch):
    active = {
        "use_mock": False,
        "model": "multimodal",
        "base_url": "http://translation/v1",
        "connection_status": "connected",
        "connection_error": "",
    }
    legacy = {
        **active,
        "vision_model": "old-vision",
        "ocr_base_url": "http://old-ocr/v1",
        "ocr_model": "old-ocr",
        "ocr_status": "failed",
        "bbox_backend": "paddleocr",
        "bbox_status": "failed",
    }
    monkeypatch.setattr(app_module.config_store, "get", lambda: active)
    baseline = app_module._page_ctx("excel")
    monkeypatch.setattr(app_module.config_store, "get", lambda: legacy)
    assert app_module._page_ctx("excel") == baseline
    assert "ocr_status" not in baseline
    assert "ocr_status" not in Path("web/templates/base.html").read_text(encoding="utf-8")
    assert "ocr_status" not in Path("web/templates/document.html").read_text(encoding="utf-8")


def test_engineering_fingerprint_ignores_retired_ocr_and_bbox_settings():
    active = {
        "use_mock": False,
        "temperature": 0.2,
        "json_mode": True,
        "model_profiles": {"translation_model": {
            "enabled": True,
            "base_url": "http://translation/v1",
            "api_key": "secret",
            "model": "multimodal",
            "timeout": 60,
            "concurrency": 2,
        }},
    }
    legacy = {
        **active,
        "vision_model": "retired-vision",
        "ocr_base_url": "http://retired-ocr/v1",
        "bbox_backend": "paddleocr",
    }

    assert _engineering_config_fingerprint(legacy) == _engineering_config_fingerprint(active)


def test_public_model_versions_only_expose_two_active_services():
    cfg = {"model_profiles": {
        "mineru_api": {"engine": "mineru"},
        "translation_model": {"model": "translation-vl"},
        "unlimited_ocr": {"model": "unlimited"},
        "paddle_ocr_vl": {"model": "paddle"},
        "vision_review_model": {"model": "review"},
        "engineering_context_model": {"model": "context"},
        "text_review_model": {"model": "review-text"},
    }}

    assert _public_model_versions(cfg) == {
        "mineru_api": "mineru",
        "translation_model": "translation-vl",
    }
