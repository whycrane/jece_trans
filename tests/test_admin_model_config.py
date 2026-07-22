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
        {**profile, "api_key": "secret-b"},
        {**profile, "temperature": 0.3},
        {**profile, "json_mode": True},
        {**profile, "concurrency": 3},
    ]
    assert all(
        config_store.service_test_view("translation_model", changed)["status"] == "unverified"
        for changed in mutations
    )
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
