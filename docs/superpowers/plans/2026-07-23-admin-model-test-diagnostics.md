# 管理员模型测试诊断 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 让管理员安全地看见翻译模型测试失败的可操作摘要，同时在服务端保留带异常栈的脱敏诊断日志。

**Architecture:** 在 core/service_capability_tests 中把模型调用异常归类为受控公开摘要，并记录异常因果链；已有 run_capability 继续返回 CapabilityResult(ok=False)，使 HTTP 200 的业务失败契约不变。日志只含服务、能力、模型、清理后的网关地址和耗时，页面沿用现有结果区域显示 error。

**Tech Stack:** Python 3、FastAPI、OpenAI Python SDK、pytest / caplog、原生 JavaScript 管理页。

---

## 文件结构

- 修改 core/service_capability_tests.py：生成安全的公开异常摘要，记录脱敏异常日志。
- 修改 tests/test_service_capability_tests.py：覆盖异常摘要、日志字段与敏感信息排除。
- 修改 tests/test_admin_model_config.py：确认管理员 HTTP 接口仍以 200 + ok=false 返回安全错误。

### Task 1: 为模型调用失败建立安全诊断边界

**Files:**
- Modify: core/service_capability_tests.py:1-78
- Test: tests/test_service_capability_tests.py:1-94

- [ ] **Step 1: 写出失败测试，定义错误摘要和日志约束**

~~~python
class _FailingTextClient:
    async def translate_text(self, source, cfg=None):
        raise RuntimeError(
            "401 Unauthorized; bearer sk-secret; body=The design pressure of pump P-101 is 1.6 MPa."
        )


def test_model_request_failure_returns_safe_summary_and_logs_context(caplog):
    caplog.set_level("ERROR", logger="core.service_capability_tests")
    result = asyncio.run(
        run_capability("openai", "connectivity", _cfg(), client=_FailingTextClient())
    )
    assert result.ok is False
    assert "RuntimeError" in result.error
    assert "401" in result.error
    assert "sk-secret" not in result.error
    assert TRANSLATION_SAMPLE not in result.error
    assert "service=openai" in caplog.text
    assert "capability=connectivity" in caplog.text
    assert "model=configured-model" in caplog.text
    assert "http://llm/v1" in caplog.text
    assert "sk-secret" not in caplog.text
    assert TRANSLATION_SAMPLE not in caplog.text
~~~

- [ ] **Step 2: 运行定向测试并确认失败**

Run: .venv/bin/python -m pytest -q tests/test_service_capability_tests.py::test_model_request_failure_returns_safe_summary_and_logs_context

Expected: FAIL，因为当前代码只返回“翻译模型请求失败”，且没有记录日志。

- [ ] **Step 3: 添加受控异常与脱敏 URL/摘要帮助函数**

~~~python
logger = logging.getLogger(__name__)


class ModelRequestFailure(RuntimeError):
    """A model-call error with an administrator-safe summary."""


def _safe_gateway_url(base_url: object) -> str:
    parsed = urlsplit(str(base_url or ""))
    if parsed.scheme and parsed.netloc:
        return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, "", ""))
    return ""


def _safe_model_error(err: Exception) -> str:
    name = type(err).__name__
    text = str(err).replace("\n", " ").strip()
    if re.search(r"(?i)(api[_ -]?key|authorization|bearer|sk-[a-z0-9_-]+)", text):
        return f"翻译模型请求失败（{name}）"
    status = re.search(r"\b([45]\d\d)\b", text)
    if status:
        return f"翻译模型请求失败（{name}）：HTTP {status.group(1)}"
    return f"翻译模型请求失败（{name}）"
~~~

Import logging、urlsplit、urlunsplit。只允许 HTTP 4xx/5xx 状态进入公开摘要；任何疑似认证或密钥内容优先隐藏。

- [ ] **Step 4: 在 _translate_text 保留异常因果链并返回安全异常**

~~~python
async def _translate_text(source: str, cfg: dict, client) -> str:
    try:
        response = await client.translate_text(source, cfg=cfg)
    except Exception as err:
        raise ModelRequestFailure(_safe_model_error(err)) from err
    return str(response or "").strip()
~~~

### Task 2: 在能力测试失败分支记录脱敏诊断日志

**Files:**
- Modify: core/service_capability_tests.py:144-171
- Test: tests/test_service_capability_tests.py:1-94

- [ ] **Step 1: 调整 run_capability 的失败分支**

~~~python
    except Exception as err:
        latency_ms = max(0, int((time.perf_counter() - started) * 1000))
        role = profile_role(service, capability)
        profile = get_profile(role, normalized)
        logger.exception(
            "管理员服务能力测试失败 service=%s capability=%s model=%s base_url=%s latency_ms=%s",
            service, capability, profile.get("model") or "",
            _safe_gateway_url(profile.get("base_url")), latency_ms,
        )
        return CapabilityResult(
            False, "failed", service, capability, latency_ms, "",
            str(err)[:500], tested_at,
        )
~~~

logger.exception 必须在异常处理器内调用，确保部署日志保留因果链；禁止把 cfg、全量 profile、headers 或测试文本作为日志参数。

- [ ] **Step 2: 为 URL 凭据脱敏写回归测试**

~~~python
def test_safe_gateway_url_removes_userinfo_query_and_fragment():
    assert _safe_gateway_url(
        "http://name:secret@example.test/v1?api_key=hidden#fragment"
    ) == "http://example.test/v1"
~~~

- [ ] **Step 3: 运行服务能力测试**

Run: .venv/bin/python -m pytest -q tests/test_service_capability_tests.py

Expected: PASS；已有固定样例、语义锚点、错误长度限制和 MinerU 测试均不回归。

### Task 3: 固化管理员 API 的 200 业务失败契约

**Files:**
- Modify: tests/test_admin_model_config.py:330-470

- [ ] **Step 1: 新增管理员接口回归测试**

~~~python
def test_service_test_returns_safe_business_failure(tmp_path, monkeypatch, db_session):
    _use_store(tmp_path, monkeypatch)
    async def fake_run(service, capability, cfg, client=None):
        return CapabilityResult(
            False, "failed", service, capability, 9, "",
            "翻译模型请求失败（AuthenticationError）", "2026-07-23T00:00:00+00:00",
        )
    monkeypatch.setattr(app_module, "run_capability", fake_run)
    response = TestClient(app).post(
        "/api/admin/service-test/openai/connectivity", json={
            "model_profiles": {"translation_model": {
                "enabled": True, "base_url": "http://unsaved/v1",
                "api_key": "secret", "model": "translation",
            }},
        },
    )
    assert response.status_code == 200
    assert response.json()["ok"] is False
    assert response.json()["error"] == "翻译模型请求失败（AuthenticationError）"
    assert "secret" not in response.text
~~~

Use the same administrator dependency override and cleanup structure as the existing service_test_uses_unsaved_values test.

- [ ] **Step 2: 运行相关管理配置测试**

Run: .venv/bin/python -m pytest -q tests/test_admin_model_config.py tests/test_service_capability_tests.py

Expected: PASS；路由不应为能力失败抛出 502。

### Task 4: 项目级验证与提交

**Files:**
- Modify: core/service_capability_tests.py
- Modify: tests/test_service_capability_tests.py
- Modify: tests/test_admin_model_config.py

- [ ] **Step 1: 检查补丁范围与格式**

Run: git diff --check && git diff -- core/service_capability_tests.py tests/test_service_capability_tests.py tests/test_admin_model_config.py

Expected: 无空白错误，补丁不包含 API Key、提示词、测试文本或原始服务端响应的日志输出。

- [ ] **Step 2: 编译全部 Python 源码**

Run: .venv/bin/python -m compileall -q .

Expected: exit code 0。

- [ ] **Step 3: 运行完整测试集**

Run: .venv/bin/python -m pytest -q

Expected: exit code 0。

- [ ] **Step 4: 提交本次实现文件**

~~~bash
git add core/service_capability_tests.py tests/test_service_capability_tests.py tests/test_admin_model_config.py
git commit -m "fix: add model test failure diagnostics"
~~~

Expected: 提交只包含本计划列出的三个实现与测试文件；不得包含工作区中原有的未提交改动。
