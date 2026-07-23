from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

import app as app_module
import config
from auth import current_user


def test_app_version_reader_uses_dockpilot_manifest(tmp_path):
    manifest = tmp_path / "dockpilot.yml"
    manifest.write_text("version: 9.8.7\n", encoding="utf-8")

    assert config._read_app_version(manifest) == "9.8.7"


def test_app_version_reader_falls_back_for_missing_manifest(tmp_path):
    assert config._read_app_version(tmp_path / "missing.yml") == "未知"


def test_authenticated_page_displays_release_version(monkeypatch):
    monkeypatch.setattr(
        app_module.config_store,
        "get",
        lambda: {"use_mock": True, "model": "test-model"},
    )
    user = SimpleNamespace(display_name="测试用户", is_admin=False)
    app_module.app.dependency_overrides[current_user] = lambda: user
    try:
        response = TestClient(app_module.app).get("/excel")
    finally:
        app_module.app.dependency_overrides.clear()

    assert response.status_code == 200
    assert "版本 <b>1.2.3</b>" in response.text
    assert app_module._shared_template_context(None)["app_version"] == config.APP_VERSION


@pytest.mark.parametrize("path", ["/documents", "/engineering-excel"])
def test_primary_pages_display_release_version(path):
    user = SimpleNamespace(display_name="测试用户", is_admin=False)
    app_module.app.dependency_overrides[current_user] = lambda: user
    try:
        response = TestClient(app_module.app).get(path)
    finally:
        app_module.app.dependency_overrides.clear()

    assert response.status_code == 200
    assert "版本 <b>1.2.3</b>" in response.text
