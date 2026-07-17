# Translation Capability Test Fix Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make the administrator translation capability test reliably request the exact domain JSON contract and report schema failures clearly without weakening production validation.

**Architecture:** Keep `DomainProfile.from_dict()` as the single strict validator. Change only the capability-test prompt and wrap its validation failure with capability-specific context; exercise the private test helper through a deterministic fake client so no internal model service is called.

**Tech Stack:** Python 3.12, asyncio, pytest, existing service capability test module.

---

### Task 1: Add capability-test regression coverage

**Files:**
- Modify: `tests/test_service_capability_tests.py`
- Test: `tests/test_service_capability_tests.py`

- [x] **Step 1: Write a fake client and failing tests**

Add a fake client that records both structured prompts, returns either a complete domain object or an object without `industry`, returns a valid term plan, and returns two stable-ID translations. Assert that the complete response passes, the domain prompt names every required English key, and the incomplete response produces an error containing both `领域识别JSON不完整` and `industry 必须是非空字符串`.

- [x] **Step 2: Run the focused tests and verify the prompt/error assertions fail**

Run: `.venv/bin/python -m pytest tests/test_service_capability_tests.py -q`

Expected: the new tests fail because the old prompt does not enumerate the exact English schema and the raw validation error has no capability context.

### Task 2: Strengthen the test prompt and error reporting

**Files:**
- Modify: `core/service_capability_tests.py`
- Test: `tests/test_service_capability_tests.py`

- [x] **Step 1: Define the exact domain JSON contract in the prompt**

Use a system prompt that requires exactly one JSON object and a user prompt containing this complete example:

```json
{
  "industry": "chemical_engineering",
  "disciplines": ["instrumentation"],
  "document_type": "datasheet",
  "subdomains": ["control_valves"],
  "confidence": 0.95,
  "evidence": ["control valve datasheet"],
  "prompt_profile": "化工工程：仪表与自控"
}
```

State that all seven keys are required, keys must remain in English, arrays must be arrays, and `confidence` must be from 0 to 1.

- [x] **Step 2: Wrap only domain schema validation errors**

Call `DomainProfile.from_dict(domain_raw)` inside `try/except ValueError` and raise:

```python
raise RuntimeError(f"领域识别JSON不完整：{err}") from err
```

Do not catch network failures and do not change `DomainProfile`.

- [x] **Step 3: Run focused capability tests**

Run: `.venv/bin/python -m pytest tests/test_service_capability_tests.py -q`

Expected: all tests pass.

- [x] **Step 4: Run administrator integration tests**

Run: `.venv/bin/python -m pytest tests/test_admin_model_config.py -q`

Expected: all tests pass and service-test HTTP responses continue using HTTP 200 with the business-level `ok` field.

- [x] **Step 5: Compile modified Python modules**

Run: `.venv/bin/python -m compileall -q core/service_capability_tests.py tests/test_service_capability_tests.py`

Expected: exit status 0 with no output.
