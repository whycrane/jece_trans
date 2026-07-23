# DockPilot Local Environment Packaging Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make JCEC’s DockPilot Compose bundle read a manually maintained, Git-ignored `.env.dockpilot`, publish Web on host port `10001`, and stop requiring the interactive environment-generation command.

**Architecture:** The repository Compose keeps `env_file: [.env.dockpilot]` as the single runtime configuration input and maps `10001:8000`. The release script performs only static configuration validation, expands the local environment into the staging Compose, removes `build`, and leaves image construction/bundling unchanged. A one-time local extraction copies the environment mapping from the user-provided known-good Compose into an ignored `0600` file without printing values.

**Tech Stack:** Docker Compose, DockPilot CLI, POSIX shell, Python 3.12, PyYAML, python-dotenv, pytest

---

## File map and change boundaries

- `docker-compose.yml`: source four-service Compose; add the fixed Web host-port mapping.
- `scripts/build_dockpilot_bundle.sh`: consume a manually maintained `.env.dockpilot`, perform static validation, and generate the staging Compose without asking for the preparation command.
- `README.md`: describe manual local environment maintenance and port `10001`.
- `docs/DOCKPILOT_DEPLOYMENT.md`: describe the same production workflow and clarify that the build machine does not connect to LDAP.
- `tests/test_dockpilot_packaging.py`: pin port, script, version, environment-file, and documentation contracts.
- `.env.dockpilot`: create locally from the supplied working Compose; never stage or commit.

The listed tracked files already contain unrelated user-owned changes. Every commit below must stage only the task’s exact hunks. Before each commit, inspect both `git diff` and `git diff --cached`; use `git add -p` or an index-only patch instead of `git add <whole-file>`.

### Task 1: Pin the Compose and release-script contract

**Files:**
- Modify: `tests/test_dockpilot_packaging.py`
- Test: `tests/test_dockpilot_packaging.py`

- [ ] **Step 1: Add a fixed-port regression test**

Replace the no-port assertion with a test that allows exactly one published port:

```python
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
```

- [ ] **Step 2: Add a release-script regression test**

Add:

```python
def test_bundle_script_uses_manual_local_environment_without_generator():
    script = (ROOT / "scripts" / "build_dockpilot_bundle.sh").read_text(
        encoding="utf-8"
    )
    assert "test -f .env.dockpilot" in script
    assert "docker compose --env-file .env.dockpilot config" in script
    assert "validate_production_environment" in script
    assert "prepare_dockpilot_env.py" not in script
    assert "readiness" not in script
```

This pins the distinction between static configuration validation and live service readiness.

- [ ] **Step 3: Run the two tests and confirm the intended failures**

Run:

```bash
.venv/bin/python -m pytest -q \
  tests/test_dockpilot_packaging.py::test_every_service_has_explicit_image_and_only_web_publishes_fixed_port \
  tests/test_dockpilot_packaging.py::test_bundle_script_uses_manual_local_environment_without_generator
```

Expected: the port test fails because `pid-translate` still uses `expose`; the script test fails because the missing-file message still instructs the old preparation flow.

### Task 2: Add port 10001 and remove the generator requirement

**Files:**
- Modify: `docker-compose.yml`
- Modify: `scripts/build_dockpilot_bundle.sh`
- Test: `tests/test_dockpilot_packaging.py`

- [ ] **Step 1: Publish the known-good Web port**

In `pid-translate`, replace:

```yaml
    expose: ["8000"]
```

with:

```yaml
    ports: ["10001:8000"]
```

Do not publish PostgreSQL or Redis ports. Do not change the container health check or DockPilot entry container port `8000`.

- [ ] **Step 2: Make the missing-file message generator-neutral**

In `scripts/build_dockpilot_bundle.sh`, replace the current `.env.dockpilot` check with:

```sh
test -f .env.dockpilot || {
  echo "缺少 .env.dockpilot；请根据已验证的部署配置手工创建该本地文件" >&2
  exit 1
}
```

Change the validation success message inside the existing Python block to:

```python
print("生产配置静态检查通过")
```

Keep `validate_production_environment(dict(dotenv_values('.env.dockpilot')))` unchanged. It validates formats and required values only; do not call `readiness()` or start a service.

- [ ] **Step 3: Run the focused packaging tests**

Run:

```bash
.venv/bin/python -m pytest -q tests/test_dockpilot_packaging.py
```

Expected: all packaging tests pass. The existing documentation test still describes the old workflow and is replaced under Task 4.

- [ ] **Step 4: Stage only the port/script/test hunks**

Use interactive or index-only staging because all three files may contain pre-existing user changes:

```bash
git add -p docker-compose.yml scripts/build_dockpilot_bundle.sh \
  tests/test_dockpilot_packaging.py
git diff --cached --check
git diff --cached
```

The staged diff must contain only:

- `expose: ["8000"]` → `ports: ["10001:8000"]`;
- the generator-neutral missing-file message;
- “静态检查” wording;
- the two new/updated test contracts.

- [ ] **Step 5: Commit the release behavior**

```bash
git commit -m "fix: use local DockPilot environment at bundle time"
```

### Task 3: Create the ignored local environment from the known-good Compose

**Files:**
- Create locally, never commit: `.env.dockpilot`
- Read: `/Users/whycrane/.codex/attachments/958b479e-4635-44b3-b158-ecdf9e67b8a5/pasted-text.txt`

- [ ] **Step 1: Extract and validate the common environment without printing values**

Run from the project root:

```bash
.venv/bin/python - <<'PY'
from pathlib import Path

import yaml
from dotenv import set_key

from production import validate_production_environment

source = Path(
    "/Users/whycrane/.codex/attachments/"
    "958b479e-4635-44b3-b158-ecdf9e67b8a5/pasted-text.txt"
)
data = yaml.safe_load(source.read_text(encoding="utf-8")) or {}
services = data.get("services") or {}
names = ("pid-translate", "worker", "postgres")
environments = {}
for name in names:
    environment = (services.get(name) or {}).get("environment")
    if not isinstance(environment, dict) or not environment:
        raise RuntimeError(f"{name} 缺少 environment 映射")
    environments[name] = environment

canonical_keys = set(environments["pid-translate"])
for name in names[1:]:
    if set(environments[name]) != canonical_keys:
        raise RuntimeError(f"{name} 与 pid-translate 的环境变量集合不一致")

def normalize(value):
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)

values = {
    str(key): normalize(value)
    for key, value in environments["pid-translate"].items()
}
validate_production_environment(values)

destination = Path(".env.dockpilot")
destination.write_text("", encoding="utf-8")
for key in sorted(values):
    set_key(destination, key, values[key], quote_mode="always")
destination.chmod(0o600)
print(f"已创建 {destination}，包含 {len(values)} 个配置项，未显示配置值")
PY
```

Expected: one summary line, no environment values.

- [ ] **Step 2: Verify ignore rules, permissions, and static validity**

Run:

```bash
git check-ignore -q .env.dockpilot
.venv/bin/python - <<'PY'
from pathlib import Path
from dotenv import dotenv_values
from production import validate_production_environment

path = Path(".env.dockpilot")
assert path.stat().st_mode & 0o777 == 0o600
values = {key: value or "" for key, value in dotenv_values(path).items()}
validate_production_environment(values)
print(f".env.dockpilot 静态检查通过：{len(values)} 个配置项，权限 0600")
PY
```

Expected: ignore check exits zero; the Python check prints only the count and permission.

- [ ] **Step 3: Confirm the local file is not staged**

Run:

```bash
git status --short --ignored .env.dockpilot
git diff --cached --name-only
```

Expected: `.env.dockpilot` appears as ignored and never appears in the cached file list. Do not commit this task.

### Task 4: Document manual environment maintenance

**Files:**
- Modify: `README.md`
- Modify: `docs/DOCKPILOT_DEPLOYMENT.md`
- Modify: `tests/test_dockpilot_packaging.py`
- Test: `tests/test_dockpilot_packaging.py`

- [ ] **Step 1: Replace the old README test with the manual-file contract**

Replace `test_readme_compose_workflow_uses_deployment_environment()` with:

```python
def test_readme_compose_workflow_uses_manual_local_environment():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert "scripts/prepare_dockpilot_env.py" not in readme
    assert ".env.dockpilot" in readme
    assert "chmod 600 .env.dockpilot" in readme
    assert "10001" in readme
    assert "构建机无需连接 LDAP" in readme
    assert "DOCKPILOT_BIN=/path/to/dockpilot scripts/build_dockpilot_bundle.sh" in readme
```

Add a parallel deployment-document assertion:

```python
def test_deployment_guide_uses_manual_local_environment():
    guide = (ROOT / "docs" / "DOCKPILOT_DEPLOYMENT.md").read_text(
        encoding="utf-8"
    )
    assert "scripts/prepare_dockpilot_env.py" not in guide
    assert "手工维护" in guide
    assert "chmod 600 .env.dockpilot" in guide
    assert "10001:8000" in guide
    assert "不连接 LDAP" in guide
```

- [ ] **Step 2: Run the documentation tests and verify they fail**

Run:

```bash
.venv/bin/python -m pytest -q \
  tests/test_dockpilot_packaging.py::test_readme_compose_workflow_uses_manual_local_environment \
  tests/test_dockpilot_packaging.py::test_deployment_guide_uses_manual_local_environment
```

Expected: both fail because the active docs still require `prepare_dockpilot_env.py`.

- [ ] **Step 3: Update the README deployment section**

Replace the environment-generation command and explanatory paragraphs with:

````markdown
在构建机项目根目录手工维护 `.env.dockpilot`。该文件使用已经验证过的部署配置，
权限固定为 `0600`，并由 Git 和 Docker 构建上下文忽略：

```bash
chmod 600 .env.dockpilot
```

构建机无需连接 LDAP；打包只执行配置格式检查、镜像构建和架构检查，不启动项目
服务。生成的 Compose 将配置展开到各服务，并固定映射宿主机
`10001` 到 Web 容器的 `8000`。
````

Keep the existing DockPilot bundle command and version statement.

- [ ] **Step 4: Update the deployment guide**

Rename section 1 to:

```markdown
## 1. 维护本地生产环境文件
```

Replace the interactive-generator instructions with:

````markdown
在受控构建机的项目根目录手工维护 `.env.dockpilot`，内容以已经验证可运行的
Compose 配置为准。后续配置变化时直接编辑该文件：

```bash
chmod 600 .env.dockpilot
```

构建机不连接 LDAP、PostgreSQL、Redis 或模型服务；发布脚本只校验配置格式和
必填项。`.env.dockpilot` 由 Git 和 Docker 构建上下文忽略。
````

In the bundle description, state that the staging Compose contains the expanded environment and fixed `10001:8000` mapping. Remove every instruction that requires `scripts/prepare_dockpilot_env.py`.

- [ ] **Step 5: Run documentation and packaging tests**

Run:

```bash
.venv/bin/python -m pytest -q tests/test_dockpilot_packaging.py
```

Expected: all tests pass.

- [ ] **Step 6: Stage only the documentation-contract hunks**

```bash
git add -p README.md docs/DOCKPILOT_DEPLOYMENT.md \
  tests/test_dockpilot_packaging.py
git diff --cached --check
git diff --cached
```

The staged diff must not include the user’s unrelated README rewrite, version bump, deployment wording, or packaging-test edits.

- [ ] **Step 7: Commit the documentation**

```bash
git commit -m "docs: describe manual DockPilot environment configuration"
```

### Task 5: Validate the resolved Compose without building a package

**Files:**
- Read: `.env.dockpilot`
- Read: `docker-compose.yml`
- Test: `tests/test_dockpilot_packaging.py`

- [ ] **Step 1: Resolve Compose in memory and validate its structure**

Run:

```bash
.venv/bin/python - <<'PY'
import subprocess
import yaml

result = subprocess.run(
    [
        "docker", "compose", "--env-file", ".env.dockpilot",
        "config", "--no-path-resolution",
    ],
    check=True,
    capture_output=True,
    text=True,
)
data = yaml.safe_load(result.stdout) or {}
services = data["services"]
assert set(services) == {"pid-translate", "worker", "postgres", "redis"}
assert services["pid-translate"]["ports"][0]["published"] == "10001"
assert services["pid-translate"]["ports"][0]["target"] == 8000
assert "build" in services["pid-translate"]
for name in ("pid-translate", "worker", "postgres"):
    assert services[name].get("environment")
print(
    "Compose 解析通过：4 个服务，Web 端口 10001:8000，"
    "环境配置已加载，未显示配置值"
)
PY
```

Expected: the single sanitized summary line.

- [ ] **Step 2: Run required compilation and tests**

Run:

```bash
.venv/bin/python -m compileall -q .
.venv/bin/python -m pytest -q tests/test_dockpilot_packaging.py
.venv/bin/python -m pytest -q
```

Expected: compilation exits zero; packaging and full suites pass.

- [ ] **Step 3: Inspect final scope**

Run:

```bash
git status --short
git diff --check
git diff --cached --check
```

Expected:

- `.env.dockpilot` is absent from ordinary status because it is ignored;
- no staged files remain after the two commits;
- unrelated pre-existing user modifications remain unstaged;
- no `.dpcompose.tar.gz` is created in this implementation.

- [ ] **Step 4: Record implementation evidence**

Report:

- the two commit SHAs;
- `.env.dockpilot` key count and `0600` permission, without values;
- resolved Compose service count and `10001:8000` mapping;
- packaging/full test counts;
- confirmation that no Docker image build or DockPilot bundle command ran.
