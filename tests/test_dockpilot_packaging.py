from pathlib import Path

import yaml


ROOT = Path(__file__).resolve().parents[1]
BRAND = "JCEC 翻译中心"
FORBIDDEN_USER_FACING_BRANDS = ("JCEC 工译", "ProTrans")
RELEASE_VERSION = yaml.safe_load(
    (ROOT / "dockpilot.yml").read_text(encoding="utf-8")
)["version"]
APP_IMAGE = f"local/jcec-protrans:{RELEASE_VERSION}-amd64"


def load_yaml(name):
    return yaml.safe_load((ROOT / name).read_text(encoding="utf-8"))


def test_dockpilot_compose_manifest_matches_entry_service():
    manifest = load_yaml("dockpilot.yml")
    compose = load_yaml("docker-compose.yml")
    assert manifest["type"] == "compose"
    assert manifest["entry_service"] == "pid-translate"
    assert manifest["entry_container_port"] == 8000
    assert manifest["healthcheck"] == "/ready"
    assert manifest["entry_service"] in compose["services"]


def test_user_facing_brand_is_consistent():
    deployment_docs = sorted(
        path
        for path in (ROOT / "docs").rglob("*.md")
        if "dockpilot" in path.name.lower()
    )
    visible_files = [
        *sorted((ROOT / "web" / "templates").glob("*.html")),
        ROOT / "README.md",
        ROOT / "dockpilot.yml",
        *deployment_docs,
    ]
    for path in visible_files:
        text = path.read_text(encoding="utf-8")
        for forbidden_brand in FORBIDDEN_USER_FACING_BRANDS:
            assert forbidden_brand not in text, path.relative_to(ROOT)

    for relative_path in [
        "web/templates/base.html",
        "web/templates/admin.html",
        "web/templates/document.html",
        "web/templates/excel.html",
        "web/templates/engineering_excel.html",
        "web/templates/library.html",
        "web/templates/library_reader.html",
        "web/templates/login.html",
        "web/templates/reader.html",
        "web/templates/viewer.html",
        "README.md",
        "dockpilot.yml",
        "docs/DOCKPILOT_DEPLOYMENT.md",
    ]:
        assert BRAND in (ROOT / relative_path).read_text(encoding="utf-8"), relative_path


def test_release_version_and_amd64_image_are_consistent():
    manifest = load_yaml("dockpilot.yml")
    compose = load_yaml("docker-compose.yml")
    build_script = (ROOT / "scripts" / "build_dockpilot_bundle.sh").read_text(encoding="utf-8")
    assert manifest["name"] == "jcec-protrans"
    assert RELEASE_VERSION == "1.2.3"
    assert manifest["version"] == RELEASE_VERSION
    assert manifest["platform"] == "linux/amd64"
    assert compose["services"]["pid-translate"]["image"] == APP_IMAGE
    assert compose["services"]["worker"]["image"] == APP_IMAGE
    assert f"APP_IMAGE={APP_IMAGE}" in build_script
    for service in compose["services"].values():
        assert service["image"].endswith("-amd64")


def test_every_service_has_explicit_image_and_only_web_publishes_fixed_port():
    compose = load_yaml("docker-compose.yml")
    for name, service in compose["services"].items():
        assert service.get("image"), name
        assert "privileged" not in service, name
        assert "/var/run/docker.sock" not in str(service), name
        if name == "pid-translate":
            assert service.get("ports") == ["10001:8000"]
            assert not service.get("expose")
        else:
            assert "ports" not in service, name


def test_bundle_script_uses_generated_production_environment():
    script = (ROOT / "scripts" / "build_dockpilot_bundle.sh").read_text(
        encoding="utf-8"
    )
    assert "test -f .env.dockpilot" in script
    assert "docker compose --env-file .env.dockpilot config" in script
    assert "validate_production_environment" in script
    generator = (ROOT / "scripts" / "prepare_dockpilot_env.py").read_text(encoding="utf-8")
    assert "prepare_dockpilot_env.py" not in script
    assert "path.chmod(0o600)" in generator
    assert "readiness" not in script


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
    manifest = load_yaml("dockpilot.yml")
    assert manifest["group"] == BRAND
    for endpoint in manifest["access"]["endpoints"]:
        assert endpoint["name"].startswith(BRAND)
        assert "password" not in endpoint


def test_dockerfile_installs_office_runtime_for_non_root_user():
    text = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    for package in [
        "libreoffice-calc",
        "libreoffice-writer",
        "libreoffice-core",
        "fonts-noto-cjk",
    ]:
        assert package in text
    assert "https://deb.debian.org" in text
    assert "Acquire::Retries=5" in text
    assert "rm -rf /var/lib/apt/lists/*" in text
    assert "USER appuser" in text
    assert "ENV HOME=/home/appuser" in text
    assert "TMPDIR=/tmp/libreoffice" in text
    assert "mkdir -p /app/data /tmp/libreoffice" in text
    assert "chown -R appuser:appuser /app /tmp/libreoffice" in text
    assert "./data" not in text
    entrypoint = (ROOT / "docker-entrypoint.sh").read_text(encoding="utf-8")
    assert "apt-get" not in entrypoint
    assert "pip install" not in entrypoint


def test_active_pdf_trans_deployment_contract():
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    environment = (ROOT / ".env.example").read_text(encoding="utf-8")
    active_documents = {
        relative: (ROOT / relative).read_text(encoding="utf-8")
        for relative in (
            "README.md",
            "docs/DOCKPILOT_DEPLOYMENT.md",
            "AGENTS.md",
            "CLAUDE.md",
        )
    }

    assert "nodejs" in dockerfile
    assert "MINERU_API_URL=http://mineru.internal:7100" in environment
    assert "MINERU_BACKEND=hybrid-engine" in environment
    assert "MINERU_SERVER_URL=" in environment
    assert "hybrid-http-client" in environment
    for text in active_documents.values():
        assert "pdf_trans" in text
        assert "/tasks" in text
        assert "status_url" in text and "result_url" in text
        assert "translated_content_list.json" in text
        assert "DocumentIR" in text
        assert "本地 PyMuPDF 只读取页数、尺寸并生成失败页预览与对比导航" in text
        assert "/file_parse" not in text


def test_deployment_env_is_ignored():
    ignored = set((ROOT / ".gitignore").read_text(encoding="utf-8").splitlines())
    docker_ignored = set((ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines())
    sensitive_paths = {
        ".env",
        ".env.dockpilot",
        "data/",
        "uploads/",
        "outputs/",
        "backups/",
    }
    for path in sensitive_paths:
        assert path in ignored, (".gitignore", path)
        assert path in docker_ignored, (".dockerignore", path)


def test_readme_compose_workflow_uses_generated_production_environment():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert "scripts/prepare_dockpilot_env.py" in readme
    assert ".env.dockpilot" in readme
    assert "0600" in readme
    assert "10001" in readme
    assert "构建机无需连接 LDAP" in readme
    assert "DOCKPILOT_BIN=/path/to/dockpilot scripts/build_dockpilot_bundle.sh" in readme


def test_deployment_guide_uses_generated_production_environment():
    guide = (ROOT / "docs" / "DOCKPILOT_DEPLOYMENT.md").read_text(
        encoding="utf-8"
    )
    assert "scripts/prepare_dockpilot_env.py" in guide
    assert "手工维护 `.env.dockpilot`" not in guide
    assert "0600" in guide
    assert "10001:8000" in guide
    assert "不连接 LDAP" in guide
