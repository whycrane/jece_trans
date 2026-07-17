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
        if role in {
            "translation_model", "general_vision_model", "unlimited_ocr",
        }:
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


def test_legacy_profiles_migrate_without_exposing_secrets(tmp_path, monkeypatch):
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

    assert cfg["model_profiles"]["translation_model"]["model"] == "translate"
    assert cfg["model_profiles"]["general_vision_model"]["model"] == "qwen3.6-vl"
    assert cfg["model_profiles"]["unlimited_ocr"]["engine"] == "vllm"
    assert cfg["model_profiles"]["mineru_api"]["backend"] == "service-default"
    assert cfg["model_profiles"]["paddle_ocr_vl"]["service_kind"] == "needs_confirmation"
    assert public_profiles(cfg)["translation_model"]["api_key"] == "********"


def test_canonical_profiles_keep_legacy_document_aliases(tmp_path, monkeypatch):
    _use_store(tmp_path, monkeypatch)
    cfg = config_store.get()
    profiles = cfg["model_profiles"]
    profiles["translation_model"].update(
        enabled=True, base_url="http://text/v1", api_key="text-key", model="text-model"
    )
    profiles["general_vision_model"].update(
        enabled=True, base_url="http://vision/v1", api_key="vision-key", model="qwen-vl"
    )
    profiles["unlimited_ocr"].update(
        enabled=True, base_url="http://ocr/v1", api_key="ocr-key", model="Unlimited-OCR"
    )

    saved = config_store.save({"model_profiles": profiles})

    assert saved["base_url"] == "http://text/v1"
    assert saved["api_key"] == "text-key"
    assert saved["model"] == "text-model"
    assert saved["vision_model"] == "qwen-vl"
    assert saved["ocr_backend"] == "unlimited"
    assert saved["ocr_base_url"] == "http://ocr/v1"
    assert saved["ocr_api_key"] == "ocr-key"
    assert saved["ocr_model"] == "Unlimited-OCR"


def test_resolve_keeps_mineru_backend_and_vlm_server_url(tmp_path, monkeypatch):
    _use_store(tmp_path, monkeypatch)

    resolved = app_module._resolve({"model_profiles": {
        "mineru_api": {"enabled": True, "backend": "hybrid-http-client"},
        "mineru_vlm": {"base_url": "http://vlm:8000/v1"},
    }})

    assert resolved["model_profiles"]["mineru_api"]["backend"] == "hybrid-http-client"
    assert resolved["model_profiles"]["mineru_vlm"]["base_url"] == "http://vlm:8000/v1"


def test_resolve_rejects_http_mineru_backend_without_server_url(tmp_path, monkeypatch):
    _use_store(tmp_path, monkeypatch)

    with pytest.raises(ValueError, match="模型服务地址"):
        app_module._resolve({"model_profiles": {
            "mineru_api": {"enabled": True, "backend": "vlm-http-client"},
            "mineru_vlm": {"base_url": ""},
        }})


def test_resolve_accepts_full_mineru_service_without_vlm_server_url(
    tmp_path, monkeypatch,
):
    _use_store(tmp_path, monkeypatch)

    resolved = app_module._resolve({"model_profiles": {
        "mineru_api": {
            "enabled": True,
            "base_url": "http://mineru-full:8000",
            "backend": "service-default",
        },
        "mineru_vlm": {"enabled": False, "base_url": ""},
    }})

    assert resolved["model_profiles"]["mineru_api"]["backend"] == "service-default"
    assert resolved["model_profiles"]["mineru_vlm"]["base_url"] == ""


def test_mineru_backend_and_vlm_url_change_workflow_fingerprint(tmp_path, monkeypatch):
    _use_store(tmp_path, monkeypatch)
    cfg = config_store.get()
    original = config_store.workflow_fingerprint(cfg)

    cfg["model_profiles"]["mineru_api"]["backend"] = "hybrid-http-client"
    assert config_store.workflow_fingerprint(cfg) != original

    cfg["model_profiles"]["mineru_vlm"]["base_url"] = "http://vlm:8000/v1"
    assert config_store.workflow_fingerprint(cfg) != original


def test_visual_review_falls_back_to_general_vision_profile():
    cfg = {
        "model_profiles": {
            "general_vision_model": {
                "enabled": True,
                "base_url": "http://vision/v1",
                "api_key": "key",
                "model": "qwen-vl",
            },
            "vision_review_model": {"enabled": False, "base_url": "", "model": ""},
        }
    }

    role, profile = resolve_profile("vision_review_model", cfg)

    assert role == "general_vision_model"
    assert profile["model"] == "qwen-vl"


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


def test_full_mineru_service_requires_only_real_parse(tmp_path, monkeypatch):
    _use_store(tmp_path, monkeypatch)
    profile = {
        "enabled": True,
        "base_url": "http://mineru-full:8000",
        "api_key": "",
        "model": "",
        "timeout": 7200,
        "backend": "service-default",
    }
    config_store.record_service_test("mineru_api", "parse", profile, {
        "status": "connected",
        "latency_ms": 32,
        "tested_at": "2026-07-17T00:00:00+00:00",
        "error": "",
    })

    view = config_store.service_test_view("mineru_api", profile)

    assert view["status"] == "connected"
    assert view["passed_capabilities"] == ["parse"]


def test_full_mineru_service_health_result_cannot_replace_parse(tmp_path, monkeypatch):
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

    assert view["status"] != "connected"
    assert view["passed_capabilities"] == []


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


def test_service_test_result_is_invalidated_by_key_change(tmp_path, monkeypatch):
    path = _use_store(tmp_path, monkeypatch)
    profile = {
        "enabled": True,
        "base_url": "http://ocr/v1",
        "api_key": "secret-a",
        "model": "Unlimited-OCR",
        "engine": "vllm",
        "timeout": 1200,
    }
    for capability in ("single", "multi"):
        config_store.record_service_test("unlimited_ocr", capability, profile, {
            "status": "connected",
            "latency_ms": 20,
            "tested_at": "2026-07-15T00:00:00+00:00",
            "error": "",
        })

    assert config_store.service_test_view("unlimited_ocr", profile)["status"] == "connected"
    assert config_store.service_test_view(
        "unlimited_ocr", {**profile, "api_key": "secret-b"}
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


def test_admin_page_uses_protocol_aware_service_cards(db_session):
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
    assert 'data-service-card="paddleocr-vl"' in html
    assert 'data-service-card="unlimited-ocr"' in html
    assert "完整产线服务根地址" in html
    assert "测试真实 PDF 解析" in html
    assert 'id="mineru-backend"' in html
    assert "MinerU 接入方式" in html
    assert "完整 MinerU 服务（内置/自管 VLM）" in html
    assert "VLM HTTP Client（外部模型服务）" in html
    assert "Hybrid HTTP Client（旧配置兼容）" in html
    assert 'value="service-default"' in html
    assert 'value="vlm-http-client"' in html
    assert 'id="mineru-health-test"' in html
    assert 'id="mineru-health-result"' in html
    assert 'id="mineru-server-url"' in html
    assert "外部 VLM 服务地址（server_url）" in html
    assert "完整服务模式没有 /health" in html
    assert "测试多页解析" in html
    assert 'id="btn-production-acceptance"' in html
    assert 'data-workflow-mode="canary"' in html
    assert "服务能力测试全部通过后可先仅管理员试用" in html
    assert "灰度和全部启用仍须自动验收通过" in html
    assert 'id="ocr_backend"' not in html


def test_mineru_health_controls_follow_selected_access_mode():
    script = Path("web/static/admin_models.js").read_text(encoding="utf-8")
    update = script[
        script.index("function updateMineruBackendFields"):
        script.index("async function testCapability")
    ]
    test_all = script[
        script.index('byId("btn-test-all")'):
        script.index('byId("btn-models")')
    ]

    assert 'byId("mineru-health-test").hidden' in update
    assert 'byId("mineru-health-result").hidden' in update
    assert "真实 PDF 解析验证服务可用性" in update
    assert "button.hidden" in test_all


def test_acceptance_polling_displays_terminal_task_error():
    script = Path("web/static/admin_models.js").read_text(encoding="utf-8")

    assert "task.error" in script
    assert "const detail=" in script


def test_acceptance_case_diagnostics_use_text_content():
    script = Path("web/static/admin_models.js").read_text(encoding="utf-8")
    render = script[
        script.index("function renderAcceptance"):
        script.index("function updatePaddleWarning")
    ]

    assert "case_execution" in render
    assert "blocking_items" in render
    assert "advisory_items" in render
    assert "已通过 · 有告警" in render
    assert "failure?.reason" in render
    assert "unit_ids" in render
    assert "rules" in render
    assert ".textContent" in render
    assert 'byId("acceptance-checks").innerHTML' not in render


def test_workflow_cannot_activate_before_acceptance(tmp_path, monkeypatch, db_session):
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
    assert response.json()["detail"] == "四模型自动验收尚未通过，不能开放生产流量"


def test_admin_mode_requires_current_service_results(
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
        response = TestClient(app).post(
            "/api/admin/workflow-activation", json={"mode": "admin"},
        )
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 409
    assert response.json()["detail"] == (
        "必需模型服务能力测试尚未全部通过，不能启用仅管理员模式"
    )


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
    changed["model_profiles"]["unlimited_ocr"]["model"] = "Unlimited-OCR-v2"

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


def test_workflow_for_request_routes_only_allowed_traffic():
    cfg = {"four_model_workflow": {
        "mode": "canary", "canary_user_ids": ["u1"],
        "canary_document_kinds": [],
    }}

    assert workflow_for_request(cfg, "u1", "pdf") == "four_model"
    assert workflow_for_request(cfg, "u9", "pdf", username="u1") == "four_model"
    assert workflow_for_request(cfg, "u2", "pdf") == "unavailable"
    cfg["four_model_workflow"]["mode"] = "admin"
    assert workflow_for_request(cfg, "u2", "pdf", is_admin=True) == "four_model"
    assert workflow_for_request(cfg, "u2", "pdf") == "unavailable"


def test_admin_resolve_accepts_safe_workflow_fields_but_not_mode_or_history(tmp_path, monkeypatch):
    _use_store(tmp_path, monkeypatch)

    resolved = app_module._resolve({"four_model_workflow": {
        "mode": "on", "canary_user_ids": ["zhangsan"],
        "mineru_effort": "high", "restricted_recovery": True,
        "component_history": [{"version_id": "forged", "acceptance_status": "passed"}],
    }})

    workflow = resolved["four_model_workflow"]
    assert workflow["mode"] == "off"
    assert workflow["canary_user_ids"] == ["zhangsan"]
    assert workflow["mineru_effort"] == "high"
    assert workflow["restricted_recovery"] is True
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
