# Protected Token Retry Fix Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Preserve engineering placeholders through document translation, retry invalid batch units safely, and expose actionable automatic-acceptance failures.

**Architecture:** Centralize placeholder sequence extraction in `core/text_protection.py`. The document translator accepts a batch value only when its placeholder sequence exactly matches the protected input; invalid values flow through the existing per-item fallback, whose prompt and response-format behavior are corrected. Capability tests exercise the same placeholder contract, while worker/UI changes expose only safe unit IDs and counts.

**Tech Stack:** Python 3.12, asyncio, FastAPI/RQ worker, vanilla JavaScript, pytest.

---

### Task 1: Define and enforce the model placeholder contract

**Files:**
- Modify: `core/text_protection.py`
- Modify: `core/llm_client.py`
- Test: `tests/test_text_protection.py`
- Test: `tests/test_engineering_context.py`

- [x] **Step 1: Add failing tests**

Add assertions that `placeholder_sequence("中 ⟦KEEP_0001⟧ 后 ⟦KEEP_0000⟧")` returns the ordered tuple and that `translate_text()` passes no JSON response format while its prompt explicitly requires `⟦KEEP_0000⟧` preservation.

- [x] **Step 2: Run the focused tests**

Run: `.venv/bin/python -m pytest tests/test_text_protection.py tests/test_engineering_context.py -q`

Expected: fail because `placeholder_sequence` does not exist and single-text translation still delegates to `_chat()` with JSON mode.

- [x] **Step 3: Implement the helper and prompts**

Add this helper beside `protect()`:

```python
PLACEHOLDER = re.compile(r"⟦KEEP_\d{4}⟧")

def placeholder_sequence(text: str) -> tuple[str, ...]:
    return tuple(PLACEHOLDER.findall(str(text or "")))
```

Update batch and single prompts to require every placeholder to remain byte-for-byte unchanged. Make `translate_text()` call `_call()` with `response_format=None`, even when global JSON mode is enabled.

- [x] **Step 4: Re-run focused tests**

Run: `.venv/bin/python -m pytest tests/test_text_protection.py tests/test_engineering_context.py -q`

Expected: pass.

### Task 2: Retry invalid batch units and protect context

**Files:**
- Modify: `core/versioned_translation.py`
- Test: `tests/test_enterprise_pipeline.py`

- [x] **Step 1: Add failing async translation tests**

Cover three cases: a batch value with missing placeholders invokes `translate_text()` and succeeds; the single fallback still missing placeholders raises `TranslationIncomplete`; `_unit_contexts()` output is protected before being sent to the model.

- [x] **Step 2: Run the focused test module**

Run: `.venv/bin/python -m pytest tests/test_enterprise_pipeline.py -q`

Expected: new retry and context assertions fail.

- [x] **Step 3: Implement acceptance filtering and context protection**

Compare `placeholder_sequence(batch_value)` to `tuple(protected[key].tokens)` before inserting into `got`. Discard mismatches so the existing single-item fallback runs. Validate the single response with the same comparison before `restore()`. Transform each context value through `protect(value).text` before `_context_prompt()` receives it.

- [x] **Step 4: Re-run the focused test module**

Run: `.venv/bin/python -m pytest tests/test_enterprise_pipeline.py -q`

Expected: pass.

### Task 3: Align the administrator capability test

**Files:**
- Modify: `core/service_capability_tests.py`
- Modify: `tests/test_service_capability_tests.py`

- [x] **Step 1: Add a failing missing-placeholder test**

Make the fake translation client optionally drop `⟦KEEP_0000⟧`; assert the capability result fails with `工程占位符被修改或遗漏`.

- [x] **Step 2: Run the capability tests**

Run: `.venv/bin/python -m pytest tests/test_service_capability_tests.py -q`

Expected: the new test fails because capability testing currently checks only non-empty values and ID sets.

- [x] **Step 3: Add placeholder-bearing capability samples and validation**

Use `control valve ⟦KEEP_0000⟧` and `design pressure ⟦KEEP_0000⟧` as inputs. Require each translated value to contain the same ordered placeholder sequence and real Chinese before returning success.

- [x] **Step 4: Re-run capability and administrator tests**

Run: `.venv/bin/python -m pytest tests/test_service_capability_tests.py tests/test_admin_model_config.py -q`

Expected: pass.

### Task 4: Expose safe automatic-acceptance failures

**Files:**
- Modify: `worker.py`
- Modify: `web/static/admin_models.js`
- Modify: `tests/test_production_acceptance.py`
- Modify: `tests/test_admin_model_config.py`

- [x] **Step 1: Add failing safe-message tests**

Assert a `TranslationIncomplete(["p0-b0", "p0-b1"])` maps to `自动验收翻译不完整：2个单元未通过（p0-b0、p0-b1）`, while an arbitrary exception maps to the existing generic message. Assert the administrator script renders `task.error` for terminal failures.

- [x] **Step 2: Run focused worker/UI tests**

Run: `.venv/bin/python -m pytest tests/test_production_acceptance.py tests/test_admin_model_config.py -q`

Expected: fail until the helper and UI expression exist.

- [x] **Step 3: Implement safe error mapping and display**

Add `_acceptance_failure_message(err)` in `worker.py`, use it for persisted acceptance/task errors, and log exception type plus safe message. In the polling loop, append `task.error` when status is `error`.

- [x] **Step 4: Run focused tests**

Run: `.venv/bin/python -m pytest tests/test_production_acceptance.py tests/test_admin_model_config.py -q`

Expected: pass.

### Task 5: Complete verification

**Files:**
- Verify all modified files.

- [x] **Step 1: Compile modified Python**

Run: `.venv/bin/python -m compileall -q core worker.py tests`

Expected: exit status 0.

- [x] **Step 2: Run the full suite**

Run: `.venv/bin/python -m pytest -q`

Expected: all tests pass.

- [x] **Step 3: Review the scoped diff**

Run: `git diff -- core/text_protection.py core/llm_client.py core/versioned_translation.py core/service_capability_tests.py worker.py web/static/admin_models.js tests/test_text_protection.py tests/test_engineering_context.py tests/test_enterprise_pipeline.py tests/test_service_capability_tests.py tests/test_production_acceptance.py tests/test_admin_model_config.py`

Expected: only placeholder enforcement, retry, capability coverage, and safe acceptance diagnostics are changed.

### Task 6: Correct Chinese-adjacent engineering token validation

**Files:**
- Modify: `core/translation_quality.py`
- Modify: `core/text_protection.py`
- Modify: `core/document_fusion.py`
- Test: `tests/test_text_protection.py`
- Test: `tests/test_document_fusion.py`
- Test: `tests/test_document_quality.py`

- [x] **Step 1: Reproduce the production false positive**

Verify that restored translations such as `进料进入泵P-101A。` are incorrectly marked `tags_changed` because Unicode `\b` does not split Chinese and ASCII letters.

- [x] **Step 2: Replace Unicode word boundaries with ASCII token boundaries**

Apply explicit ASCII alphanumeric lookarounds to translation QA, text protection, and final release token extraction. Restrict standard-number suffix matching to ASCII so trailing Chinese text is not swallowed.

- [x] **Step 3: Keep the hard gate strict**

Cover preserved `P-101A`, changed `P-101B`, adjacent values/units, and adjacent standards in focused tests.

- [x] **Step 4: Run complete verification and package the application image**

Run compile checks, the full pytest suite, amd64 container self-checks, and export only `local/jcec-protrans:1.1.0-amd64`.
