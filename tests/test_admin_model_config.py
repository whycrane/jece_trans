import json

import config_store
from core.model_profiles import public_profiles, resolve_profile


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
