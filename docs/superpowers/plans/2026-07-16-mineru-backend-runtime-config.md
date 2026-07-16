# MinerU 后端统一运行时配置 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 让管理员可以统一保存 MinerU 解析后端和 VLM `server_url`，并确保请求只在所选 HTTP 后端下携带这些参数。

**Architecture:** 将 `backend` 放进 `model_profiles.mineru_api`，将 VLM 地址放进已有的 `model_profiles.mineru_vlm.base_url`。配置归一化负责兼容旧值，管理员解析请求负责拒绝缺少 `server_url` 的 HTTP 后端，前端在 MinerU 高级设置中根据后端显示地址输入。

**Tech Stack:** FastAPI、运行时 JSON 配置、Jinja2、原生 JavaScript、httpx、pytest。

---

## 文件结构

- Modify: `config.py` — 为 MinerU API profile 增加启动期默认后端。
- Modify: `config_store.py` — 归一化旧配置和非法后端值。
- Modify: `app.py` — 验证管理员提交的 MinerU 后端与 `server_url` 组合。
- Modify: `core/mineru_client.py` — 仅发送受支持的 MinerU HTTP 客户端后端参数。
- Modify: `web/templates/admin.html` — MinerU 高级设置中的后端和地址控件。
- Modify: `web/static/admin_models.js` — 配置收集、回填和条件显示。
- Modify: `tests/test_mineru_client.py` — 请求体参数行为。
- Modify: `tests/test_admin_model_config.py` — 后端配置保存、验证和页面契约。

### Task 1: 先锁定 MinerU 请求和配置行为

**Files:**
- Modify: `tests/test_mineru_client.py`
- Modify: `tests/test_admin_model_config.py`

- [ ] **Step 1: 添加默认后端不发送专用字段的测试**

```python
def test_parse_document_omits_backend_and_server_url_for_default_backend(tmp_path):
    source = tmp_path / "sample.pdf"
    source.write_bytes(b"%PDF-test")
    captured = {}

    async def handler(request):
        captured["body"] = await request.aread()
        return httpx.Response(200, content=_zip_result())

    cfg = {"model_profiles": {
        "mineru_api": {**_profile(), "backend": "service-default"},
        "mineru_vlm": {"enabled": True, "base_url": "http://vlm:8000/v1"},
    }}
    asyncio.run(parse_document(source, tmp_path / "out", "hash", cfg,
                               transport=httpx.MockTransport(handler)))

    assert b'name="backend"' not in captured["body"]
    assert b'name="server_url"' not in captured["body"]
```

- [ ] **Step 2: 添加两种 HTTP 客户端后端的参数化测试**

```python
@pytest.mark.parametrize("backend", ["hybrid-http-client", "vlm-http-client"])
def test_parse_document_sends_selected_http_backend_and_server_url(tmp_path, backend):
    source = tmp_path / "sample.pdf"
    source.write_bytes(b"%PDF-test")
    captured = {}

    async def handler(request):
        captured["body"] = await request.aread()
        return httpx.Response(200, content=_zip_result())

    cfg = {"model_profiles": {
        "mineru_api": {**_profile(), "backend": backend},
        "mineru_vlm": {"enabled": True, "base_url": "http://vlm:8000/v1"},
    }}
    asyncio.run(parse_document(source, tmp_path / "out", "hash", cfg,
                               transport=httpx.MockTransport(handler)))

    assert backend.encode() in captured["body"]
    assert b"http://vlm:8000/v1" in captured["body"]
```

- [ ] **Step 3: 添加管理员配置和页面契约测试**

```python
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
```

在现有 `test_admin_page_uses_protocol_aware_service_cards` 中断言：

```python
assert 'id="mineru-backend"' in html
assert 'id="mineru-server-url"' in html
assert "模型服务地址（server_url）" in html
```

- [ ] **Step 4: 运行测试并确认红灯**

Run: `.venv/bin/pytest tests/test_mineru_client.py tests/test_admin_model_config.py -q`

Expected: FAIL，指出缺少配置验证、页面字段，或现有请求行为未满足新增断言。

### Task 2: 实现配置归一化、验证和请求保护

**Files:**
- Modify: `config.py:126-130`
- Modify: `config_store.py:160-185`
- Modify: `app.py:452-494`
- Modify: `core/mineru_client.py:15-110`

- [ ] **Step 1: 为新的 MinerU profile 写入兼容默认值**

在 `config.py` 的 `mineru_api` 默认 profile 中增加：

```python
"backend": os.getenv("MINERU_BACKEND", "service-default"),
```

在 `config_store.py` 定义：

```python
_MINERU_BACKENDS = {"service-default", "hybrid-http-client", "vlm-http-client"}
```

并在 `_normalize()` 的 profile 循环后保证：

```python
mineru = merged_profiles.get("mineru_api", {})
if mineru.get("backend") not in _MINERU_BACKENDS:
    mineru["backend"] = "service-default"
```

- [ ] **Step 2: 在管理员解析时验证组合**

在 `app.py` 添加：

```python
_MINERU_HTTP_BACKENDS = {"hybrid-http-client", "vlm-http-client"}


def _validate_mineru_runtime_config(cfg: dict) -> None:
    profiles = cfg.get("model_profiles") or {}
    mineru = profiles.get("mineru_api") or {}
    vlm = profiles.get("mineru_vlm") or {}
    backend = mineru.get("backend", "service-default")
    if backend in _MINERU_HTTP_BACKENDS and not str(vlm.get("base_url") or "").strip():
        raise ValueError("MinerU 选择 HTTP 客户端后端时必须填写模型服务地址（server_url）")
```

在 `_resolve()` 末尾把：

```python
return config_store.normalize_runtime(cfg)
```

替换为：

```python
resolved = config_store.normalize_runtime(cfg)
_validate_mineru_runtime_config(resolved)
return resolved
```

- [ ] **Step 3: 收紧 MinerU 请求参数**

在 `core/mineru_client.py` 添加受支持后端常量并替换当前 `backend` 分支：

```python
_HTTP_CLIENT_BACKENDS = {"hybrid-http-client", "vlm-http-client"}

backend = str(api.get("backend") or "service-default").strip()
if backend in _HTTP_CLIENT_BACKENDS:
    server_url = str(vlm.get("base_url") or "").strip()
    if not server_url:
        raise MinerUError("MinerU HTTP 客户端后端缺少模型服务地址（server_url）")
    data["backend"] = backend
    data["server_url"] = server_url
```

这使默认和非法后端都不会向 MinerU 发送额外字段，且调用入口绕过管理员 API 时仍有缺失地址保护。

- [ ] **Step 4: 运行后端测试并确认绿灯**

Run: `.venv/bin/pytest tests/test_mineru_client.py tests/test_admin_model_config.py -q`

Expected: PASS。

- [ ] **Step 5: 提交后端配置链路**

```bash
git add config.py config_store.py app.py core/mineru_client.py tests/test_mineru_client.py tests/test_admin_model_config.py
git commit -m "feat: configure MinerU HTTP backend"
```

### Task 3: 提供管理员页面配置入口

**Files:**
- Modify: `web/templates/admin.html:25-31`
- Modify: `web/static/admin_models.js:55-65,142-166,285-286`
- Modify: `tests/test_admin_model_config.py`

- [ ] **Step 1: 添加 MinerU 高级设置控件**

将 MinerU 的高级设置替换为下列结构，保留现有超时和并发输入：

```html
<details class="service-advanced"><summary>高级设置</summary>
  <div class="service-fields two-col">
    <label>解析后端<select id="mineru-backend">
      <option value="service-default">服务默认</option>
      <option value="hybrid-http-client">hybrid-http-client</option>
      <option value="vlm-http-client">vlm-http-client</option>
    </select></label>
    <label id="mineru-server-url-field" hidden>模型服务地址（server_url）
      <input id="mineru-server-url" placeholder="http://gpustack/v1">
    </label>
  </div>
  <div class="service-fields two-col">
    <label>超时（秒）<input type="number" min="1" id="mineru-timeout"></label>
    <label>并发数<input type="number" min="1" id="mineru-concurrency"></label>
  </div>
</details>
```

- [ ] **Step 2: 收集、回填并联动显示字段**

在 `admin_models.js` 添加：

```javascript
function updateMineruBackendFields() {
  const isHttpClient = ["hybrid-http-client", "vlm-http-client"].includes(value("mineru-backend"));
  const field = byId("mineru-server-url-field");
  field.hidden = !isHttpClient;
  byId("mineru-server-url").required = isHttpClient;
}
```

在 `collectConfig()` 的 MinerU profile 后追加：

```javascript
profiles.mineru_api.backend = value("mineru-backend") || "service-default";
profiles.mineru_vlm = {
  ...profile("mineru_vlm"),
  enabled: !!value("mineru-server-url"),
  base_url: value("mineru-server-url"),
};
```

在 `applyConfig()` 中从 `profile("mineru_vlm")` 回填地址和后端，随后调用 `updateMineruBackendFields()`；在初始化区域添加：

```javascript
byId("mineru-backend").addEventListener("change", updateMineruBackendFields);
```

- [ ] **Step 3: 扩展页面契约测试**

将 `tests/test_admin_model_config.py` 的 HTML 断言扩展为：

```python
assert 'value="service-default"' in html
assert 'value="hybrid-http-client"' in html
assert 'value="vlm-http-client"' in html
assert 'id="mineru-server-url-field" hidden' in html
```

- [ ] **Step 4: 运行页面及配置回归**

Run: `.venv/bin/pytest tests/test_admin_model_config.py tests/test_service_capability_tests.py -q`

Expected: PASS。

- [ ] **Step 5: 提交管理员界面**

```bash
git add web/templates/admin.html web/static/admin_models.js tests/test_admin_model_config.py
git commit -m "feat: expose MinerU backend settings"
```

### Task 4: 全量验证和本地验收

**Files:**
- Verify only.

- [ ] **Step 1: 检查静态语法和差异**

Run:

```bash
node --check web/static/admin_models.js
git diff --check
```

Expected: 两条命令均无输出并返回 0。

- [ ] **Step 2: 运行相关回归套件**

Run:

```bash
.venv/bin/pytest tests/test_mineru_client.py tests/test_admin_model_config.py tests/test_service_capability_tests.py tests/test_document_mode_ui.py -q
```

Expected: PASS。

- [ ] **Step 3: 运行完整测试套件**

Run: `.venv/bin/pytest -q`

Expected: 除工作区既有 `docker-compose.yml` 发布端口断言外通过；若仍失败，记录该既有失败，不修改用户的部署配置。

- [ ] **Step 4: 启动并检查管理员页面**

Run:

```bash
.venv/bin/uvicorn app:app --port 8000
curl -sS -o /dev/null -w '%{http_code}\\n' http://127.0.0.1:8000/login
```

Expected: 服务启动成功，登录页返回 `200`。使用本地管理员登录后，MinerU 的高级设置应显示下拉框；选择任一 HTTP 客户端后端时，`server_url` 输入框出现。

- [ ] **Step 5: 检查工作区**

Run: `git status --short`

Expected: 只保留用户已有的 `.dockerignore`、认证/部署文件和离线包变更，不包含本功能的未提交代码。

