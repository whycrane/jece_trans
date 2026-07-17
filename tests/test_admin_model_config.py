import json
from pathlib import Path

import config_store
import pytest
from fastapi.testclient import TestClient

import app as app_module
from app import app
from auth import current_user
from core.model_profiles import get_profile, public_profiles, resolve_profile
from core.service_capability_tests import CapabilityResult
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


def test_multimodal_service_test_result_is_invalidated_by_key_change(tmp_path, monkeypatch):
    path = _use_store(tmp_path, monkeypatch)
    profile = {
        "enabled": True,
        "base_url": "http://llm/v1",
        "api_key": "secret-a",
        "model": "multimodal",
        "timeout": 60,
    }
    for capability in ("translation", "vision"):
        config_store.record_service_test("translation_model", capability, profile, {
            "status": "connected",
            "latency_ms": 20,
            "tested_at": "2026-07-15T00:00:00+00:00",
            "error": "",
        })

    assert config_store.service_test_view("translation_model", profile)["status"] == "connected"
    assert config_store.service_test_view(
        "translation_model", {**profile, "api_key": "secret-b"}
    )["status"] == "unverified"
    stored = path.read_text(encoding="utf-8")
    assert "secret-a" not in stored.split('"service_test_results"', 1)[1]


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


def test_admin_page_exposes_only_mineru_and_multimodal_service_cards(db_session):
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
    assert "多模态翻译模型（文本+视觉）" in html
    assert "测试真实 PDF 解析" in html
    assert 'id="mineru-health-test"' in html
    assert 'id="mineru-health-result"' in html
    assert 'id="general-vision-model"' not in html
    assert "四模型生产自动验收" not in html


def test_admin_script_tests_two_mineru_capabilities_and_two_multimodal_capabilities():
    script = Path("web/static/admin_models.js").read_text(encoding="utf-8")
    test_all = script[
        script.index('byId("btn-test-all")'):
        script.index('byId("btn-models")')
    ]

    assert '"openai/vision"' in script
    assert '"mineru/health"' in script
    assert "general-vision-model" not in script
    assert "paddleocr-vl" not in test_all
    assert "unlimited-ocr" not in test_all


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

    assert response.status_code == 409
    assert response.json()["detail"] == "四模型工作流已停用"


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
        response = TestClient(app).post("/api/admin/production-acceptance")
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 410
    assert response.json()["detail"] == "四模型生产自动验收已停用"


def test_connected_services_allow_admin_without_acceptance(tmp_path, monkeypatch):
    _use_store(tmp_path, monkeypatch)
    _connect_required_services()

    activated = config_store.set_workflow_mode("admin")

    assert activated["four_model_workflow"]["mode"] == "admin"
    assert activated["production_acceptance"]["status"] == "unverified"


def test_connected_services_do_not_allow_canary_without_acceptance(
    tmp_path, monkeypatch,
):
    _use_store(tmp_path, monkeypatch)
    _connect_required_services()

    with pytest.raises(ValueError, match="自动验收"):
        config_store.set_workflow_mode("canary")


def test_failed_acceptance_keeps_ready_admin_but_disables_canary(
    tmp_path, monkeypatch,
):
    _use_store(tmp_path, monkeypatch)
    _connect_required_services()
    config_store.set_workflow_mode("admin")
    for status in ("running", "failed"):
        config_store.record_acceptance({
            "status": status,
            "fingerprint": "",
            "tested_at": "",
            "checks": {},
            "metrics": {},
            "baseline": {},
            "fallbacks": [],
            "error": "",
        })
        assert config_store.get()["four_model_workflow"]["mode"] == "admin"

    cfg = config_store.get()
    config_store.record_acceptance({
        "status": "passed",
        "fingerprint": config_store.workflow_fingerprint(cfg),
        "tested_at": "2026-07-17T00:00:00+00:00",
        "checks": {},
        "metrics": {},
        "baseline": {},
        "fallbacks": [],
        "error": "",
    })
    config_store.set_workflow_mode("canary")
    config_store.record_acceptance({
        "status": "running",
        "fingerprint": "",
        "tested_at": "",
        "checks": {},
        "metrics": {},
        "baseline": {},
        "fallbacks": [],
        "error": "",
    })

    assert config_store.get()["four_model_workflow"]["mode"] == "off"


def test_failed_required_service_test_disables_admin(tmp_path, monkeypatch):
    _use_store(tmp_path, monkeypatch)
    _connect_required_services()
    config_store.set_workflow_mode("admin")
    cfg = config_store.get()
    profile = get_profile("translation_model", cfg)

    config_store.record_service_test(
        "translation_model", "translation", profile, {
            "status": "failed",
            "latency_ms": 2,
            "tested_at": "2026-07-17T00:01:00+00:00",
            "error": "connection failed",
        },
    )

    assert config_store.get()["four_model_workflow"]["mode"] == "off"


def test_profile_change_disables_admin_and_invalidates_service_result(
    tmp_path, monkeypatch,
):
    _use_store(tmp_path, monkeypatch)
    _connect_required_services()
    config_store.set_workflow_mode("admin")
    cfg = config_store.get()
    profiles = cfg["model_profiles"]
    profiles["translation_model"]["model"] = "changed-translation-model"

    saved = config_store.save({"model_profiles": profiles})

    assert saved["four_model_workflow"]["mode"] == "off"
    assert config_store.service_test_view(
        "translation_model", get_profile("translation_model", saved),
    )["status"] == "unverified"


def test_changed_profile_invalidates_previous_acceptance(tmp_path, monkeypatch):
    path = _use_store(tmp_path, monkeypatch)
    cfg = config_store.get()
    fingerprint = config_store.workflow_fingerprint(cfg)
    cfg["production_acceptance"] = {
        "status": "passed", "fingerprint": fingerprint,
        "tested_at": "2026-07-15T00:00:00+00:00",
        "checks": {}, "metrics": {}, "baseline": {}, "error": "",
    }
    path.write_text(json.dumps(cfg), encoding="utf-8")
    monkeypatch.setattr(config_store, "_cache", None)
    changed = config_store.get()
    changed["model_profiles"]["translation_model"]["model"] = "multimodal-v2"

    assert config_store.acceptance_view(changed)["status"] == "stale"


def test_passing_current_fingerprint_allows_canary_mode(tmp_path, monkeypatch):
    _use_store(tmp_path, monkeypatch)
    cfg = config_store.get()
    cfg["production_acceptance"] = {
        "status": "passed", "fingerprint": config_store.workflow_fingerprint(cfg),
        "tested_at": "2026-07-15T00:00:00+00:00", "checks": {},
        "metrics": {}, "baseline": {}, "fallbacks": [], "error": "",
    }
    config_store.record_acceptance(cfg["production_acceptance"])

    activated = config_store.set_workflow_mode("canary")

    assert activated["four_model_workflow"]["mode"] == "canary"


def test_legacy_four_model_workflow_never_routes_requests():
    cfg = {"four_model_workflow": {
        "mode": "canary", "canary_user_ids": ["u1"],
        "canary_document_kinds": [],
    }}

    assert workflow_for_request(cfg, "u1", "pdf") == "unavailable"
    assert workflow_for_request(cfg, "u9", "pdf", username="u1") == "unavailable"
    assert workflow_for_request(cfg, "u2", "pdf") == "unavailable"
    cfg["four_model_workflow"]["mode"] = "admin"
    assert workflow_for_request(cfg, "u2", "pdf", is_admin=True) == "unavailable"
    assert workflow_for_request(cfg, "u2", "pdf") == "unavailable"


def test_admin_resolve_ignores_hidden_legacy_workflow_fields(tmp_path, monkeypatch):
    _use_store(tmp_path, monkeypatch)

    resolved = app_module._resolve({"four_model_workflow": {
        "mode": "on", "canary_user_ids": ["zhangsan"],
        "mineru_effort": "high", "restricted_recovery": True,
        "component_history": [{"version_id": "forged", "acceptance_status": "passed"}],
    }})

    workflow = resolved["four_model_workflow"]
    assert workflow["mode"] == "off"
    assert workflow["canary_user_ids"] == []
    assert workflow["mineru_effort"] == "medium"
    assert workflow["restricted_recovery"] is False
    assert workflow["component_history"] == []


def test_last_passing_component_version_prefers_newest_pass():
    history = [
        {"version_id": "v1", "acceptance_status": "passed"},
        {"version_id": "v2", "acceptance_status": "failed"},
        {"version_id": "v3", "acceptance_status": "passed"},
    ]

    assert config_store.last_passing_version(history)["version_id"] == "v3"


def test_component_rollback_disables_traffic_and_requires_acceptance(tmp_path, monkeypatch):
    _use_store(tmp_path, monkeypatch)
    cfg = config_store.get()
    fingerprint = config_store.workflow_fingerprint(cfg)
    config_store.record_acceptance({
        "status": "passed", "fingerprint": fingerprint,
        "tested_at": "2026-07-15T00:00:00+00:00", "checks": {},
        "metrics": {}, "baseline": {}, "fallbacks": [], "error": "",
    })
    version_id = config_store.get()["four_model_workflow"]["active_component_version"]
    config_store.set_workflow_mode("on")

    rolled_back = config_store.rollback_component(version_id)

    assert rolled_back["four_model_workflow"]["mode"] == "off"
    assert rolled_back["production_acceptance"]["status"] == "stale"
    assert rolled_back["four_model_workflow"]["cache_invalidation"] == [
        "parse", "locked_english", "translation", "export",
    ]
