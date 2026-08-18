# 版本显示与升级包版本递增 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 在登录用户侧栏显示当前发布版本，并将本次发布版本从 `1.2.2` 递增到 `1.2.3`，确保 DockPilot 清单、镜像标签、Compose 包名和页面显示一致。

**Architecture:** 以后端配置模块读取仓库根目录 `dockpilot.yml` 的版本作为唯一页面版本来源，在基础模板上下文中注入 `app_version`。发布版本仍由 `dockpilot.yml` 权威维护，构建脚本中的镜像标签同步到 `1.2.3`。

**Tech Stack:** FastAPI、Jinja2、PyYAML、Docker Compose、DockPilot CLI、pytest。

---

### Task 1: 增加版本读取与模板上下文

**Files:**
- Modify: `config.py`
- Modify: `app.py`
- Modify: `web/templates/base.html`
- Test: `tests/test_app.py`

- [ ] **Step 1: Write the failing test**

为基础页面增加断言：响应包含 `版本 1.2.3`，且版本值来自 DockPilot 清单读取函数。

- [ ] **Step 2: Implement the minimal code**

在 `config.py` 中增加安全的 `APP_VERSION` 读取；在 `app.py` 的页面上下文中注入 `app_version`；在基础模板的模型行下增加版本行。

- [ ] **Step 3: Run focused tests**

```bash
.venv/bin/python -m pytest -q tests/test_app.py
```

预期：通过，页面包含版本文本。

### Task 2: 递增发布版本并同步构建引用

**Files:**
- Modify: `dockpilot.yml`
- Modify: `scripts/build_dockpilot_bundle.sh`
- Modify: `README.md`
- Modify: `docs/DOCKPILOT_DEPLOYMENT.md`
- Test: `tests/test_dockpilot_packaging.py`

- [ ] **Step 1: Update the authoritative version**

将 `dockpilot.yml` 的版本改为 `1.2.3`，并把脚本中的应用镜像标签同步为 `local/jcec-protrans:1.2.3-amd64`。

- [ ] **Step 2: Update documentation and packaging assertions**

将当前版本说明和打包产物断言同步为 `1.2.3`，不修改 `.env.dockpilot` 或任何业务数据。

- [ ] **Step 3: Run packaging checks**

```bash
.venv/bin/python -m pytest -q tests/test_dockpilot_packaging.py
.venv/bin/python -m compileall -q .
```

### Task 3: Build and validate the upgrade package

**Files:**
- Create: `dist/dockpilot/jcec-protrans-1.2.3.dpcompose.tar.gz` (ignored build artifact)

- [ ] **Step 1: Build the amd64 Compose bundle**

```bash
DOCKPILOT_BIN="$(command -v dockpilot)" scripts/build_dockpilot_bundle.sh
```

- [ ] **Step 2: Validate package structure without exposing secrets**

确认包内只有 `dockpilot.yml`、`docker-compose.yml`、`images.tar`，清单项目名为 `jcec-protrans`、版本为 `1.2.3`，并执行 SHA-256 计算。

- [ ] **Step 3: Run the full regression suite**

```bash
.venv/bin/python -m pytest -q
```

