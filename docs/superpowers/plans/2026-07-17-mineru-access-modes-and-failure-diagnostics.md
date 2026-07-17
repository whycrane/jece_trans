# MinerU Dual Access Modes and Failure Diagnostics Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Support a full self-contained MinerU service and the existing external VLM HTTP Client from one dropdown, while preserving actionable failure causes throughout acceptance diagnostics.

**Architecture:** Reuse `mineru_api.backend` as the compatibility boundary: `service-default` omits all forwarding fields, while HTTP-client values send the configured `mineru_vlm.base_url`. Centralize safe exception conversion in `core/mineru_client.py` so direct capability tests and production fallback events receive the same non-empty diagnostic.

**Tech Stack:** FastAPI, Jinja2, browser JavaScript, JSON runtime configuration, httpx, pytest.

---

## File map

- Modify: `core/mineru_client.py` — request mode labels and stage-aware httpx exception conversion.
- Modify: `core/document_sources.py` — consume the safe non-empty MinerU exception detail in fallback events.
- Modify: `core/document_adjudication.py` — preserve the same detail for high-effort retries.
- Modify: `web/templates/admin.html` — explicit MinerU access-mode dropdown and contextual field labels.
- Modify: `web/static/admin_models.js` — mode-dependent field visibility, validation state, and legacy value handling.
- Modify: `tests/test_mineru_client.py` — direct/full service request and transport-error contracts.
- Modify: `tests/test_admin_model_config.py` — UI/config compatibility contracts.
- Modify: `tests/test_document_sources.py` — production fallback detail contract.

### Task 1: Lock down failure diagnostics with tests

**Files:**
- Modify: `tests/test_mineru_client.py`
- Modify: `tests/test_document_sources.py`

- [ ] **Step 1: Add a failing `ReadTimeout` client test**

Add a mock transport handler that raises `httpx.ReadTimeout("", request=request)`, call `parse_document()`, and assert the raised `MinerUError` contains `ReadTimeout`, `等待`, `7200`, and `完整 MinerU 服务`.

- [ ] **Step 2: Add a failing connection-error client test**

Raise `httpx.ConnectError("connection refused", request=request)` and assert the result names `ConnectError`, the connection stage, and the selected `VLM HTTP Client` mode without including an API key.

- [ ] **Step 3: Add a production fallback test for an empty exception string**

Make the MinerU source task raise `httpx.ReadTimeout("")`, let Unlimited-OCR succeed, and assert `failures[0].message` is non-empty and contains `ReadTimeout` rather than ending with a bare colon.

- [ ] **Step 4: Run the focused tests and verify they fail**

Run: `.venv/bin/pytest tests/test_mineru_client.py tests/test_document_sources.py -q`

Expected: new diagnostic assertions fail because raw transport exceptions are not yet wrapped.

### Task 2: Implement one safe MinerU diagnostic path

**Files:**
- Modify: `core/mineru_client.py`
- Modify: `core/document_sources.py`
- Modify: `core/document_adjudication.py`

- [ ] **Step 1: Add access-mode labeling**

Define a helper that maps `service-default`, `vlm-http-client`, and `hybrid-http-client` to stable Chinese labels used only in diagnostics.

- [ ] **Step 2: Convert httpx failures at the request boundary**

Wrap the `/file_parse` request and convert `ConnectTimeout`, `ReadTimeout`, `WriteTimeout`, `PoolTimeout`, `ConnectError`, and generic `RequestError` into `MinerUError`. Include exception class, stage, configured timeout, and access-mode label; synthesize a Chinese message when `str(error)` is empty.

- [ ] **Step 3: Export a safe fallback-detail helper**

Add a helper that returns a bounded, non-empty detail for any exception. Use it in medium-source fallback and high-effort retry messages so an unexpected non-MinerU exception also has its class name recorded.

- [ ] **Step 4: Run the focused tests**

Run: `.venv/bin/pytest tests/test_mineru_client.py tests/test_document_sources.py tests/test_document_adjudication.py -q`

Expected: PASS.

### Task 3: Make both access modes explicit in the admin UI

**Files:**
- Modify: `web/templates/admin.html`
- Modify: `web/static/admin_models.js`
- Modify: `tests/test_admin_model_config.py`

- [ ] **Step 1: Add failing admin-page assertions**

Assert that the page contains the label `MinerU 接入方式`, the values `service-default` and `vlm-http-client`, user-facing descriptions for full service and external VLM HTTP Client, and the conditional `server_url` field.

- [ ] **Step 2: Update the dropdown and contextual copy**

Render `service-default` as `完整 MinerU 服务（内置/自管 VLM）`, `vlm-http-client` as `VLM HTTP Client（外部模型服务）`, and retain `hybrid-http-client` as a compatibility option. Explain that full-service mode never sends `server_url`.

- [ ] **Step 3: Update frontend mode behavior**

Show and require the external VLM address only for the two HTTP-client values. Keep an existing legacy value selectable, preserve the stored VLM address while it is inactive, and ensure saving full-service mode still writes `backend=service-default`.

- [ ] **Step 4: Verify configuration validation**

Keep `_validate_mineru_runtime_config()` requiring `mineru_vlm.base_url` only for HTTP-client modes. Add/adjust tests proving full-service mode accepts an empty VLM URL and HTTP-client mode rejects it.

- [ ] **Step 5: Run admin tests and JavaScript syntax validation**

Run: `.venv/bin/pytest tests/test_admin_model_config.py tests/test_service_capability_tests.py -q`

Run: `node --check web/static/admin_models.js`

Expected: PASS and no syntax output.

### Task 4: Regression verification

**Files:**
- Verify only.

- [ ] **Step 1: Run MinerU and production-pipeline regression tests**

Run: `.venv/bin/pytest tests/test_mineru_client.py tests/test_document_sources.py tests/test_document_adjudication.py tests/test_enterprise_pipeline.py tests/test_admin_model_config.py tests/test_service_capability_tests.py tests/test_production_acceptance.py -q`

Expected: PASS.

- [ ] **Step 2: Run repository checks**

Run: `git diff --check`

Run: `.venv/bin/pytest -q`

Expected: no whitespace errors and the complete suite passes.

- [ ] **Step 3: Review security and compatibility**

Search the diff for API-key output and verify diagnostics contain no headers, credentials, or document text. Confirm old `service-default`, `vlm-http-client`, and `hybrid-http-client` values remain normalized without migration.
