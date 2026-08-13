# Sidebar Translation Status Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make the global lower-left badge report the canonical `translation_model` capability-test result instead of the retired top-level connection fields.

**Architecture:** Keep the existing server-rendered sidebar and reuse the same canonical profile fingerprint and aggregate capability view already used by the administrator page. `_page_ctx()` will expose the canonical translation model name, while `_model_status()` will map `service_test_view()` to fixed, non-sensitive Chinese labels and tooltip text.

**Tech Stack:** Python 3, FastAPI/Jinja2, pytest

---

## File structure

- Modify `app.py`: resolve the sidebar model name from `model_profiles.translation_model` and derive its badge solely from canonical capability-test state.
- Modify `tests/test_admin_model_config.py`: add focused regression coverage for legacy-state disagreement, complete/partial/failed/unverified capability results, fingerprint invalidation, canonical model naming, MOCK, and missing configuration.
- No template, JavaScript, CSS, persistence, API, MinerU, or translation-runtime changes are required.

### Task 1: Capture the canonical sidebar status contract

**Files:**
- Test: `tests/test_admin_model_config.py:940`

- [x] **Step 1: Add test configuration helpers and failing status tests**

Add these helpers and tests immediately before the existing `test_legacy_ocr_values_do_not_affect_page_context_or_templates` test:

```python
def _sidebar_translation_cfg() -> dict:
    return {
        "use_mock": False,
        "temperature": 0.2,
        "json_mode": False,
        "base_url": "http://retired/v1",
        "model": "retired-model",
        "connection_status": "connected",
        "connection_error": "",
        "model_profiles": {
            "translation_model": {
                "enabled": True,
                "base_url": "http://translation/v1",
                "api_key": "secret",
                "model": "canonical-model",
                "timeout": 60,
                "concurrency": 2,
                "enable_thinking": False,
            },
        },
        "service_test_results": {},
    }


def _sidebar_cfg_with_results(capabilities: dict[str, str]) -> dict:
    cfg = _sidebar_translation_cfg()
    fingerprint_profile = app_module._capability_fingerprint_profile(
        "translation_model", cfg
    )
    cfg["service_test_results"] = {
        "translation_model": {
            "fingerprint": config_store.service_fingerprint(fingerprint_profile),
            "capabilities": {
                capability: {
                    "status": status,
                    "latency_ms": 1,
                    "tested_at": "2026-08-13T00:00:00+00:00",
                    "error": "private failure detail" if status == "failed" else "",
                }
                for capability, status in capabilities.items()
            },
        }
    }
    return cfg


@pytest.mark.parametrize(
    ("capabilities", "expected"),
    [
        (
            {"connectivity": "connected", "translation": "connected"},
            ("connected", "测试通过", "connected"),
        ),
        ({"connectivity": "connected"}, ("partial", "部分通过", "unverified")),
        (
            {"connectivity": "failed", "translation": "failed"},
            ("failed", "测试失败", "failed"),
        ),
        ({}, ("unverified", "未验证", "unverified")),
    ],
)
def test_sidebar_uses_canonical_translation_capability_status(capabilities, expected):
    cfg = _sidebar_cfg_with_results(capabilities)

    status = app_module._model_status(cfg)

    assert (status["key"], status["label"], status["class"]) == expected
    assert "retired" not in status["detail"]
    assert "private failure detail" not in status["detail"]


def test_sidebar_invalidates_results_for_a_changed_translation_profile():
    cfg = _sidebar_cfg_with_results({
        "connectivity": "connected",
        "translation": "connected",
    })
    cfg["model_profiles"]["translation_model"]["model"] = "changed-model"

    assert app_module._model_status(cfg)["key"] == "unverified"


def test_sidebar_page_context_uses_the_canonical_translation_model(monkeypatch):
    cfg = _sidebar_cfg_with_results({
        "connectivity": "failed",
        "translation": "failed",
    })
    monkeypatch.setattr(app_module.config_store, "get", lambda: cfg)

    context = app_module._page_ctx("admin")

    assert context["model"] == "canonical-model"
    assert context["model_status"]["label"] == "测试失败"


def test_sidebar_preserves_mock_and_missing_configuration_states():
    mock_cfg = _sidebar_translation_cfg()
    mock_cfg["use_mock"] = True
    disabled_cfg = _sidebar_translation_cfg()
    disabled_cfg["model_profiles"]["translation_model"]["enabled"] = False
    incomplete_cfg = _sidebar_translation_cfg()
    incomplete_cfg["model_profiles"]["translation_model"]["base_url"] = ""

    assert app_module._model_status(mock_cfg)["label"] == "MOCK"
    assert app_module._model_status(disabled_cfg)["label"] == "未配置"
    assert app_module._model_status(incomplete_cfg)["label"] == "未配置"
```

- [x] **Step 2: Run the focused tests and verify the regression is exposed**

Run:

```bash
.venv/bin/python -m pytest -q \
  tests/test_admin_model_config.py::test_sidebar_uses_canonical_translation_capability_status \
  tests/test_admin_model_config.py::test_sidebar_invalidates_results_for_a_changed_translation_profile \
  tests/test_admin_model_config.py::test_sidebar_page_context_uses_the_canonical_translation_model \
  tests/test_admin_model_config.py::test_sidebar_preserves_mock_and_missing_configuration_states
```

Expected: FAIL because `_model_status()` still reads `connection_status`, and `_page_ctx()` still exposes the retired top-level `model`.

### Task 2: Replace the legacy sidebar state source

**Files:**
- Modify: `app.py:211-238`
- Test: `tests/test_admin_model_config.py`

- [x] **Step 1: Resolve the canonical translation profile in `_page_ctx()`**

Replace `_page_ctx()` with:

```python
def _page_ctx(active: str) -> dict:
    cfg = config_store.get()
    profile = get_profile("translation_model", cfg)
    status = _model_status(cfg)
    return {
        "mock": cfg["use_mock"],
        "model": profile.get("model", ""),
        "model_status": status,
        "active": active,
    }
```

- [x] **Step 2: Map the canonical capability view to safe sidebar labels**

Replace `_model_status()` with:

```python
def _model_status(cfg: dict) -> dict:
    """Summarize verified translation capabilities for the global sidebar."""
    if cfg.get("use_mock"):
        return {
            "key": "mock",
            "label": "MOCK",
            "class": "mock",
            "detail": "当前使用占位译文",
        }
    profile = get_profile("translation_model", cfg)
    if (
        not profile.get("enabled")
        or not (profile.get("base_url") or "").strip()
        or not (profile.get("model") or "").strip()
    ):
        return {
            "key": "missing",
            "label": "未配置",
            "class": "missing",
            "detail": "翻译模型未启用或缺少网关地址、模型名称",
        }
    view = config_store.service_test_view(
        "translation_model",
        _capability_fingerprint_profile("translation_model", cfg),
        cfg,
    )
    status = view["status"]
    if status == "connected":
        return {
            "key": "connected",
            "label": "测试通过",
            "class": "connected",
            "detail": "最近一次模型连接与英译中测试均通过",
        }
    if status == "partial":
        return {
            "key": "partial",
            "label": "部分通过",
            "class": "unverified",
            "detail": "最近一次测试仅部分通过，请在管理员配置中完成全部测试",
        }
    if status == "failed":
        return {
            "key": "failed",
            "label": "测试失败",
            "class": "failed",
            "detail": "最近一次翻译模型能力测试未通过",
        }
    return {
        "key": "unverified",
        "label": "未验证",
        "class": "unverified",
        "detail": "当前配置尚未完成模型连接与英译中测试",
    }
```

- [x] **Step 3: Run focused sidebar and compatibility tests**

Run:

```bash
.venv/bin/python -m pytest -q \
  tests/test_admin_model_config.py::test_sidebar_uses_canonical_translation_capability_status \
  tests/test_admin_model_config.py::test_sidebar_invalidates_results_for_a_changed_translation_profile \
  tests/test_admin_model_config.py::test_sidebar_page_context_uses_the_canonical_translation_model \
  tests/test_admin_model_config.py::test_sidebar_preserves_mock_and_missing_configuration_states \
  tests/test_admin_model_config.py::test_legacy_ocr_values_do_not_affect_page_context_or_templates
```

Expected: `8 passed` (four parameter cases plus four standalone tests).

- [x] **Step 4: Commit the focused implementation**

```bash
git add app.py tests/test_admin_model_config.py \
  docs/superpowers/plans/2026-08-13-sidebar-translation-status.md
git commit -m "fix: align sidebar model status"
```

### Task 3: Run project-level verification

**Files:**
- Verify only; no expected file changes.

- [x] **Step 1: Compile all Python sources**

Run:

```bash
.venv/bin/python -m compileall -q .
```

Expected: exit status 0 with no output.

- [x] **Step 2: Run the complete test suite**

Run:

```bash
.venv/bin/python -m pytest -q
```

Expected: all tests pass. If an unrelated pre-existing worktree change fails a test, record the exact failing test and verify that the focused sidebar tests still pass; do not modify unrelated files.

- [x] **Step 3: Inspect the final scoped diff**

Run:

```bash
git show --stat --oneline HEAD
git status --short
```

Expected: the implementation commit contains only `app.py`, `tests/test_admin_model_config.py`, and this plan. Existing unrelated worktree modifications remain untouched.
