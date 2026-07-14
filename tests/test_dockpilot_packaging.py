from pathlib import Path

import yaml


ROOT = Path(__file__).resolve().parents[1]


def load_yaml(name):
    return yaml.safe_load((ROOT / name).read_text(encoding="utf-8"))


def test_dockpilot_compose_manifest_matches_entry_service():
    manifest = load_yaml("dockpilot.yml")
    compose = load_yaml("docker-compose.yml")
    assert manifest["type"] == "compose"
    assert manifest["entry_service"] == "pid-translate"
    assert manifest["entry_container_port"] == 8000
    assert manifest["healthcheck"] == "/health"
    assert manifest["entry_service"] in compose["services"]


def test_every_service_has_explicit_image_and_no_host_port():
    compose = load_yaml("docker-compose.yml")
    for name, service in compose["services"].items():
        assert service.get("image"), name
        assert "ports" not in service, name


def test_compose_uses_only_named_volumes():
    compose = load_yaml("docker-compose.yml")
    declared = set(compose["volumes"])
    assert declared == {"app-data", "postgres-data", "redis-data"}
    for service in compose["services"].values():
        for mount in service.get("volumes", []):
            source = mount.split(":", 1)[0] if isinstance(mount, str) else mount["source"]
            assert source in declared
            assert not source.startswith((".", "/"))


def test_manifest_contains_no_secret_values():
    text = (ROOT / "dockpilot.yml").read_text(encoding="utf-8")
    assert "LDAP_BIND_PASSWORD" not in text
    assert "SESSION_SECRET=" not in text
    assert "password_source" in text


def test_deployment_env_is_ignored():
    ignored = (ROOT / ".gitignore").read_text(encoding="utf-8")
    docker_ignored = (ROOT / ".dockerignore").read_text(encoding="utf-8")
    assert ".env.dockpilot" in ignored
    assert ".env.dockpilot" in docker_ignored
