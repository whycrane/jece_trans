import json

import config_store
import pytest
from fastapi.testclient import TestClient

import app as app_module
from app import app
from auth import current_user
from core.model_profiles import public_profiles, resolve_profile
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
    assert 'id="mineru-server-url"' in html
    assert "模型服务地址（server_url）" in html
    assert "测试多页解析" in html
    assert 'id="btn-production-acceptance"' in html
    assert 'data-workflow-mode="canary"' in html
    assert 'id="ocr_backend"' not in html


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
