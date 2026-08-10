import hashlib
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml
from scripts import prepare_dockpilot_env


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
    assert "0o600" in generator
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
        "libseccomp2",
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


def test_doc_conversion_isolation_needs_no_container_privileges():
    compose = load_yaml("docker-compose.yml")
    assert "USER appuser" in (ROOT / "Dockerfile").read_text(encoding="utf-8")
    for name in ("pid-translate", "worker"):
        service = compose["services"][name]
        assert "cap_add" not in service
        assert service.get("privileged") is not True
        assert "seccomp=unconfined" not in str(service.get("security_opt", ()))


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


ENV_GENERATOR = ROOT / "scripts" / "prepare_dockpilot_env.py"


def _generator_args(output: Path, **overrides: str) -> list[str]:
    values = {
        "ldap_url": "ldaps://ldap.test.example:636",
        "ldap_bind_dn": "CN=service,OU=services,DC=test,DC=example",
        "ldap_search_base": "OU=users,DC=test,DC=example",
        "ldap_admin_users": "test-admin",
        "llm_base_url": "https://translation.test.example/v1",
        "llm_model": "test-translation-model",
        "mineru_api_url": "https://mineru.test.example",
        "mineru_backend": "hybrid-engine",
    }
    values.update(overrides)
    args = [sys.executable, str(ENV_GENERATOR), "--output", str(output)]
    for key, value in values.items():
        if key == "start_tls":
            if value == "true":
                args.append("--start-tls")
            continue
        args.extend(["--" + key.replace("_", "-"), value])
    secrets_file = output.parent / f".{output.name}-secrets"
    secrets_file.write_text(
        "LDAP_BIND_PASSWORD=safe-test-ldap-password\n"
        "LLM_API_KEY=safe-test-translation-key\n"
        "MINERU_API_KEY=safe-test-mineru-key\n",
        encoding="utf-8",
    )
    secrets_file.chmod(0o600)
    args.extend(["--secrets-file", str(secrets_file)])
    return args


def _run_generator(output: Path, **overrides: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        _generator_args(output, **overrides),
        cwd=ROOT,
        text=True,
        capture_output=True,
        check=False,
    )


def test_dockpilot_env_generator_requires_explicit_environment_values(tmp_path):
    result = subprocess.run(
        [sys.executable, str(ENV_GENERATOR), "--output", str(tmp_path / ".env")],
        cwd=ROOT,
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode != 0
    source = ENV_GENERATOR.read_text(encoding="utf-8")
    for prohibited_default in ("10.180.41.1", "admbak", "wangheyao", "mineru.internal"):
        assert prohibited_default not in source
    for unsafe_option in (
        'add_argument("--ldap-bind-password",',
        'add_argument("--llm-api-key",',
        'add_argument("--mineru-api-key",',
    ):
        assert unsafe_option not in source
    assert '"--secrets-file"' in source
    assert "--session-https-only" not in source


def test_dockpilot_env_generator_enforces_secure_ldap_transport(tmp_path):
    output = tmp_path / ".env"
    assert _run_generator(output, ldap_url="ldap://ldap.test.example:389").returncode != 0
    assert _run_generator(
        output, ldap_url="ldap://ldap.test.example:389", start_tls="true"
    ).returncode == 0
    assert _run_generator(output, ldap_url="ldaps://ldap.test.example:636", start_tls="true").returncode != 0
    for invalid_url in (
        "ldap://user:pass@ldap.test.example:389",
        "ldap://ldap.test.example:0",
        "ldap://ldap.test.example:389/?query=yes",
        "http://ldap.test.example:389",
        "ldap://exa mple.test:389",
        "ldap://ldap.test.example\\evil:389",
        "ldap://ldap.test.example:99999",
        "ldap://[::1",
        "ldap://-bad-host.test:389",
        "ldap://bad..host.test:389",
        " ldap://ldap.test.example:389",
        "ldap://ldap.test.example:389 ",
        "ldap://ldap.test.example:\u0085",
        "ldap://ldap.test.example/\u00a0",
    ):
        result = _run_generator(output, ldap_url=invalid_url)
        assert result.returncode != 0
        assert invalid_url not in result.stdout
        assert invalid_url not in result.stderr


@pytest.mark.parametrize(
    "invalid_url",
    (
        "https://",
        "https:///v1",
        "https://user@example.test/v1",
        "https://example.test/v1?token=x",
        "https://example.test/v1#fragment",
        "https://example.test/v1?",
        "https://example.test/v1#",
        "https://example.test/v1?#",
        "https://example.test:0/v1",
        "https://example.test:65536/v1",
        "https://exa mple.test/v1",
        "https://example.test\\evil/v1",
        "https://example.test/\u2003v1",
        "https://example.test/\u0085v1",
        "https://bad..host.test/v1",
        "https://_bad.test/v1",
        "ftp://example.test/v1",
    ),
)
def test_dockpilot_env_generator_rejects_malformed_model_urls(invalid_url):
    with pytest.raises(ValueError) as error:
        prepare_dockpilot_env._validate_service_url(
            invalid_url, "MODEL_URL", {"http", "https"}
        )
    assert invalid_url not in str(error.value)


def test_dockpilot_env_generator_is_atomic_private_and_redacts_output(tmp_path):
    output = tmp_path / ".env"
    result = _run_generator(output)
    assert result.returncode == 0, result.stderr
    assert output.stat().st_mode & 0o777 == 0o600
    content = output.read_text(encoding="utf-8")
    assert 'LDAP_VALIDATE_CERT="true"' in content
    assert 'SESSION_HTTPS_ONLY="true"' in content
    for secret in ("safe-test-ldap-password", "safe-test-translation-key", "safe-test-mineru-key"):
        assert secret in content
        assert secret not in result.stdout
        assert secret not in result.stderr
    assert content not in result.stdout
    assert not list(tmp_path.glob(".env.*"))


def test_dockpilot_env_generator_uses_single_secret_file_and_compose_literal_values(tmp_path):
    output = tmp_path / ".env"
    args = _generator_args(output)
    special_secret = " 空格#=unicode-密钥 'single' \"double\" $HOME ${UNSET} slash\\ quote\\' trailing\\"
    secrets_file = Path(args[args.index("--secrets-file") + 1])
    secrets_file.write_text(
        "LDAP_BIND_PASSWORD=ldap-secret\n"
        f"LLM_API_KEY={special_secret}\n"
        "MINERU_API_KEY=mineru-secret\n",
        encoding="utf-8",
    )
    secrets_file.chmod(0o600)
    for secret in ("ldap-secret", special_secret, "mineru-secret"):
        assert secret not in args
    result = subprocess.run(args, cwd=ROOT, text=True, capture_output=True, check=False)
    assert result.returncode == 0, result.stderr

    expected_digest = hashlib.sha256(special_secret.encode()).hexdigest()
    parsed = prepare_dockpilot_env._parse_serialized_environment(output.read_bytes())
    assert hashlib.sha256(parsed["LLM_API_KEY"].encode()).hexdigest() == expected_digest

    compose_file = tmp_path / "compose.yaml"
    compose_file.write_text(
        "services:\n"
        "  probe:\n"
        f"    image: {APP_IMAGE}\n"
        "    network_mode: none\n"
        "    entrypoint: [\"python\", \"-c\", \"import hashlib,os; print(hashlib.sha256(os.environ['TOKEN'].encode()).hexdigest())\"]\n"
        "    environment:\n"
        "      TOKEN: ${LLM_API_KEY}\n",
        encoding="utf-8",
    )
    if not shutil.which("docker"):
        pytest.skip("docker compose is unavailable")
    project_name = "jcec-env-" + hashlib.sha256(str(tmp_path).encode()).hexdigest()[:12]
    compose_command = [
        "docker", "compose", "--project-name", project_name,
        "--env-file", str(output), "-f", str(compose_file),
    ]
    try:
        compose = subprocess.run(
            [*compose_command, "config"], text=True, capture_output=True, check=False
        )
        assert compose.returncode == 0, compose.stderr
        compose_value = yaml.safe_load(compose.stdout)["services"]["probe"]["environment"]["TOKEN"]
        decoded_value = prepare_dockpilot_env._decode_compose_dollars(compose_value)
        assert hashlib.sha256(decoded_value.encode()).hexdigest() == expected_digest

        image = subprocess.run(
            ["docker", "image", "inspect", APP_IMAGE], text=True, capture_output=True, check=False
        )
        if image.returncode != 0:
            pytest.skip("local test image is unavailable")
        probe = subprocess.run(
            [*compose_command, "run", "--rm", "--no-deps", "probe"],
            text=True, capture_output=True, check=False,
        )
        assert probe.returncode == 0, probe.stderr
        assert probe.stdout.strip() == expected_digest
    finally:
        subprocess.run(
            [*compose_command, "down", "--remove-orphans"],
            text=True, capture_output=True, check=False,
        )
    network = subprocess.run(
        ["docker", "network", "inspect", f"{project_name}_default"],
        text=True, capture_output=True, check=False,
    )
    assert network.returncode != 0


def test_dockpilot_env_generator_validates_serialization_before_atomic_publish(tmp_path, monkeypatch):
    output = tmp_path / ".env"
    output.write_text("old-content\n", encoding="utf-8")

    def reject_roundtrip(*_args):
        raise ValueError("simulated serialization mismatch")

    monkeypatch.setattr(
        prepare_dockpilot_env, "_validate_serialized_environment", reject_roundtrip
    )
    with pytest.raises(ValueError, match="serialization mismatch"):
        prepare_dockpilot_env._publish_environment(
            output, {"TOKEN": "trailing\\"}, force=True
        )
    assert output.read_text(encoding="utf-8") == "old-content\n"
    assert not list(tmp_path.glob(".env.*.tmp"))


def test_dockpilot_env_generator_reads_only_mode_600_regular_secrets_files(tmp_path):
    secrets_file = tmp_path / "secrets.env"
    secrets_file.write_text(
        "LDAP_BIND_PASSWORD=ldap-secret\nLLM_API_KEY=llm-secret\nMINERU_API_KEY=mineru-secret\n",
        encoding="utf-8",
    )
    secrets_file.chmod(0o600)
    assert prepare_dockpilot_env._read_secrets_file(secrets_file) == {
        "LDAP_BIND_PASSWORD": "ldap-secret",
        "LLM_API_KEY": "llm-secret",
        "MINERU_API_KEY": "mineru-secret",
    }
    secrets_file.chmod(0o640)
    with pytest.raises(ValueError, match="0600"):
        prepare_dockpilot_env._read_secrets_file(secrets_file)
    secrets_file.chmod(0o600)
    linked_secrets = tmp_path / "linked-secrets.env"
    linked_secrets.symlink_to(secrets_file)
    with pytest.raises(ValueError, match="无法安全读取"):
        prepare_dockpilot_env._read_secrets_file(linked_secrets)


def test_dockpilot_env_generator_canonicalizes_only_macos_system_aliases():
    if sys.platform != "darwin":
        pytest.skip("macOS-only system alias behavior")
    canonical = prepare_dockpilot_env._canonicalize_trusted_system_alias(Path("/var/tmp"))
    assert str(canonical).startswith("/private/var/")


def test_dockpilot_env_generator_refuses_overwrite_and_preserves_old_content(tmp_path):
    output = tmp_path / ".env"
    old_content = "old-content\n"
    output.write_text(old_content, encoding="utf-8")
    refused = _run_generator(output)
    assert refused.returncode != 0
    assert output.read_text(encoding="utf-8") == old_content
    forced = subprocess.run(
        [*_generator_args(output), "--force"], cwd=ROOT, text=True,
        capture_output=True, check=False,
    )
    assert forced.returncode == 0, forced.stderr
    assert output.read_text(encoding="utf-8") != old_content


def test_dockpilot_env_generator_rejects_symlink_destination_or_parent(tmp_path):
    destination = tmp_path / ".env"
    target = tmp_path / "target"
    target.write_text("keep\n", encoding="utf-8")
    destination.symlink_to(target)
    result = _run_generator(destination)
    assert result.returncode != 0
    assert target.read_text(encoding="utf-8") == "keep\n"

    real_parent = tmp_path / "real"
    real_parent.mkdir()
    linked_parent = tmp_path / "linked"
    linked_parent.symlink_to(real_parent, target_is_directory=True)
    assert _run_generator(linked_parent / ".env").returncode != 0


def test_dockpilot_env_generator_rejects_parent_replaced_by_symlink_during_open(
    tmp_path, monkeypatch
):
    safe_parent = tmp_path / "safe"
    safe_parent.mkdir()
    moved_parent = tmp_path / "moved"
    unsafe_parent = tmp_path / "unsafe"
    unsafe_parent.mkdir()
    output = safe_parent / ".env"
    original_open = prepare_dockpilot_env.os.open
    replaced = False

    def race_open(path, flags, *args, **kwargs):
        nonlocal replaced
        if not replaced and Path(path).name == "safe":
            replaced = True
            safe_parent.rename(moved_parent)
            safe_parent.symlink_to(unsafe_parent, target_is_directory=True)
        return original_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(prepare_dockpilot_env.os, "open", race_open)
    try:
        prepare_dockpilot_env._write_atomically(output, b"new-content\n", force=False)
    except OSError:
        pass
    else:
        raise AssertionError("symlink parent replacement must be rejected")
    assert not (unsafe_parent / ".env").exists()


def test_dockpilot_env_generator_cleans_temporary_file_and_preserves_destination_on_write_error(
    tmp_path, monkeypatch
):
    output = tmp_path / ".env"
    output.write_text("old-content\n", encoding="utf-8")

    def fail_write(*_args):
        raise OSError("simulated write failure")

    monkeypatch.setattr(prepare_dockpilot_env.os, "write", fail_write)
    try:
        prepare_dockpilot_env._write_atomically(output, b"new-content\n", force=True)
    except OSError:
        pass
    else:
        raise AssertionError("write failure must be surfaced")
    assert output.read_text(encoding="utf-8") == "old-content\n"
    assert not list(tmp_path.glob(".env.*.tmp"))


def test_active_docs_forbid_manual_dockpilot_env_editing_and_state_pdf_contract():
    for relative_path in ("AGENTS.md", "CLAUDE.md", "README.md", "docs/DOCKPILOT_DEPLOYMENT.md"):
        text = (ROOT / relative_path).read_text(encoding="utf-8")
        assert "pdf_trans" in text
        assert "/tasks -> status_url -> result_url" in text
        assert "translated_content_list.json" in text
        assert "DocumentIR" in text
        assert "DOCX/TXT/MD" in text and "本地 DocumentIR 路径" in text
    for relative_path in ("README.md", "docs/DOCKPILOT_DEPLOYMENT.md"):
        text = (ROOT / relative_path).read_text(encoding="utf-8")
        assert "prepare_dockpilot_env.py" in text
        assert "不要手工编辑 `.env.dockpilot`" in text
        assert "--secrets-file" in text
        assert "输出路径的父目录不得使用符号链接" in text
        assert "SESSION_HTTPS_ONLY=true" in text
