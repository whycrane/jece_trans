# MinerU Mode-Aware Capability Tests Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make full standalone MinerU services require only real PDF parsing, while HTTP-client modes continue requiring both health and parsing tests.

**Architecture:** Keep the static capability allowlist for API compatibility, and add one profile-aware function that returns the capabilities required for service readiness. Drive backend gates, profile tests, and browser visibility from the same `mineru_api.backend` value without fabricating a health result.

**Tech Stack:** Python, FastAPI, JSON runtime configuration, Jinja2, browser JavaScript, pytest.

---

## File map

- Modify: `config_store.py` — calculate required capabilities from the active MinerU profile.
- Modify: `app.py` — choose profile-test calls from the submitted access mode.
- Modify: `web/templates/admin.html` — give the MinerU health controls stable IDs.
- Modify: `web/static/admin_models.js` — hide unsupported health controls and skip them in “test all”.
- Modify: `tests/test_admin_model_config.py` — readiness and page-contract tests.
- Modify: `tests/test_model_profiles.py` — profile-test routing tests.

### Task 1: Add mode-aware readiness tests

**Files:**
- Modify: `tests/test_admin_model_config.py`

- [ ] **Step 1: Add full-service readiness tests**

Create a `service-default` MinerU profile, record only `parse=connected`, and assert `service_test_view(...)["status"] == "connected"`. In a second test record only `health=connected` and assert the status is not connected.

- [ ] **Step 2: Add HTTP-client readiness tests**

Create a `vlm-http-client` profile and prove that `parse` alone is partial, then record `health` and assert the status becomes connected.

- [ ] **Step 3: Run the tests and verify the current fixed requirement fails**

Run: `.venv/bin/pytest tests/test_admin_model_config.py -q`

Expected: the full-service parse-only test fails because `health` is still globally required.

### Task 2: Implement profile-aware required capabilities

**Files:**
- Modify: `config_store.py`

- [ ] **Step 1: Add the required-capability selector**

Add:

```python
def required_capabilities(role: str, profile: dict) -> tuple[str, ...]:
    supported = _REQUIRED_CAPABILITIES.get(role, ())
    if role == "mineru_api" and profile.get("backend", "service-default") == "service-default":
        return ("parse",)
    return supported
```

Keep `record_service_test()` validating against `_REQUIRED_CAPABILITIES` so manual and legacy health calls remain accepted.

- [ ] **Step 2: Use the selector for readiness**

Replace the fixed tuple in `service_test_view()` with `required_capabilities(role, profile)`. `required_service_tests_ready()` continues to call `service_test_view()`, so workflow gates inherit the same behavior.

- [ ] **Step 3: Run readiness regression tests**

Run: `.venv/bin/pytest tests/test_admin_model_config.py tests/test_production.py tests/test_production_acceptance.py -q`

Expected: PASS.

### Task 3: Make profile tests and UI follow the selected mode

**Files:**
- Modify: `app.py`
- Modify: `web/templates/admin.html`
- Modify: `web/static/admin_models.js`
- Modify: `tests/test_admin_model_config.py`
- Modify: `tests/test_model_profiles.py`

- [ ] **Step 1: Add profile-test routing tests**

Extract a pure `_profile_test_pairs(role, cfg)` helper and assert:

```python
assert _profile_test_pairs("mineru_api", full_cfg) == [("mineru", "parse")]
assert _profile_test_pairs("mineru_api", http_cfg) == [
    ("mineru", "health"), ("mineru", "parse"),
]
```

- [ ] **Step 2: Implement dynamic profile-test pairs**

Use `get_profile("mineru_api", cfg)["backend"]` for both `mineru_api` and `mineru_vlm`. Resolve the submitted body before selecting the pair list, then run the existing `_service_test_response()` calls.

- [ ] **Step 3: Add stable MinerU health-control IDs**

Set `id="mineru-health-test"` on the health button and `id="mineru-health-result"` on its result span. Keep the existing capability data attributes and API endpoint unchanged.

- [ ] **Step 4: Hide unsupported health controls**

In `updateMineruBackendFields()`, set both health elements’ `hidden` property when `backend === "service-default"`. Update the full-service note to state that real PDF parsing is the availability check.

- [ ] **Step 5: Skip hidden tests in the all-services loop**

At the start of the existing capability-button filter, return false when `button.hidden` is true. HTTP-client modes continue showing and executing both MinerU tests.

- [ ] **Step 6: Run UI and routing tests**

Run: `.venv/bin/pytest tests/test_admin_model_config.py tests/test_model_profiles.py tests/test_service_capability_tests.py -q`

Run: `node --check web/static/admin_models.js`

Expected: PASS and no JavaScript syntax output.

### Task 4: Complete regression verification

**Files:**
- Verify only.

- [ ] **Step 1: Run production workflow tests**

Run: `.venv/bin/pytest tests/test_production.py tests/test_production_acceptance.py tests/test_admin_model_config.py tests/test_model_profiles.py tests/test_service_capability_tests.py -q`

Expected: PASS.

- [ ] **Step 2: Run repository checks**

Run: `git diff --check`

Run: `.venv/bin/pytest -q`

Expected: no whitespace errors and the complete suite passes.
