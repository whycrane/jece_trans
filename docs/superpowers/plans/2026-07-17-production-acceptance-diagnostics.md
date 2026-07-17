# Production Acceptance Diagnostics and Tiered Gate Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make production acceptance finish all fixed corpus cases with safe, actionable failure details, while allowing an administrator-only rollout after all required service capability tests pass and preserving full acceptance as the canary/all-traffic gate.

**Architecture:** Translation failures carry a sanitized unit-to-rule map into a case-isolated acceptance runner. The runner converts only allowlisted business/runtime failures into ordered public case results; uncontrolled programming errors still escape to the worker error path. Configuration owns a single service-readiness predicate used by workflow activation and invalidation, while the admin UI renders diagnostic strings through DOM `textContent`.

**Tech Stack:** Python 3.11, asyncio, dataclasses, FastAPI, pytest, vanilla JavaScript, Docker Buildx, Alibaba Cloud Container Registry.

---

## File map

- `core/versioned_translation.py`: define the safe `TranslationIncomplete.failure_rules` contract and populate it from translation QA.
- `core/production_acceptance.py`: isolate corpus cases, sanitize case failures, aggregate `case_execution`, and prevent failed runs from creating a baseline.
- `worker.py`: retain the existing distinction between a completed-but-failed acceptance result (`done`) and an uncontrolled runner exception (`error`).
- `config_store.py`: centralize required-service readiness and enforce the admin/canary/on tier rules during activation and invalidation.
- `app.py`: return HTTP 409 for either service-readiness or acceptance activation conflicts.
- `web/static/admin_models.js`: render per-case acceptance diagnostics without inserting server strings as HTML.
- `tests/test_enterprise_pipeline.py`: verify translation failure rule propagation.
- `tests/test_production_acceptance.py`: verify continuation, sanitization, uncontrolled-error propagation, aggregation, and baseline behavior.
- `tests/test_admin_model_config.py`: verify tiered activation, automatic shutdown, routing, and safe UI rendering.

### Task 1: Carry sanitized translation failure rules

**Files:**
- Modify: `core/versioned_translation.py:27-35,118-221`
- Test: `tests/test_enterprise_pipeline.py:139-220`
- Test: `tests/test_production_acceptance.py:96-106`

- [ ] **Step 1: Extend the failing translation tests**

Add assertions to the existing model-unavailable and placeholder-loss tests, and add a normalization test:

```python
assert error.value.failure_rules == {"p0-b0": ("translation_failed",)}


def test_translation_incomplete_sanitizes_rule_details():
    error = TranslationIncomplete(
        ["p0-b1", "p0-b1"],
        {"p0-b1": ["tags_changed", "term:Feed", "tags_changed"]},
    )

    assert error.failed_ids == ("p0-b1",)
    assert error.failure_rules == {
        "p0-b1": ("tags_changed", "quality_gate_failed"),
    }
    assert "Feed" not in str(error)
```

- [ ] **Step 2: Run the focused tests and confirm the new contract fails**

Run:

```bash
.venv/bin/python -m pytest -q \
  tests/test_enterprise_pipeline.py::test_translation_failure_is_counted_instead_of_succeeding_silently \
  tests/test_enterprise_pipeline.py::test_placeholder_loss_after_single_item_recovery_still_fails \
  tests/test_production_acceptance.py::test_translation_incomplete_sanitizes_rule_details
```

Expected: FAIL because `TranslationIncomplete` does not accept or expose `failure_rules`.

- [ ] **Step 3: Implement the sanitized exception contract**

Add a fixed public whitelist and normalize unknown/dynamic issues:

```python
_PUBLIC_FAILURE_RULES = frozenset({
    "empty", "same_as_source", "numbers_changed", "tags_changed",
    "length_ratio", "ocr_low_confidence", "ocr_source_conflict",
    "protected_tokens_missing", "translation_failed",
    "quality_gate_failed",
})


def _public_failure_rule(value: object) -> str:
    rule = str(value or "")
    return rule if rule in _PUBLIC_FAILURE_RULES else "quality_gate_failed"


class TranslationIncomplete(RuntimeError):
    def __init__(
        self,
        failed_ids: list[str],
        failure_rules: dict[str, list[str] | tuple[str, ...]] | None = None,
    ):
        self.failed_ids = tuple(dict.fromkeys(str(value) for value in failed_ids))
        supplied = failure_rules or {}
        self.failure_rules = {
            unit_id: tuple(dict.fromkeys(
                _public_failure_rule(rule)
                for rule in supplied.get(unit_id, ("translation_failed",))
            )) or ("translation_failed",)
            for unit_id in self.failed_ids
        }
        super().__init__(
            f"翻译模型调用失败，仍有{len(self.failed_ids)}个内容单元未得到真实中文译文"
        )
```

When `translate_ir` rejects an unlocked four-model unit, raise it with `translation_failed`. During the unit loop, retain a `failure_rules` dictionary. For an absent/invalid model translation, record only `translation_failed`; for a restored-token or deterministic QA failure, record `protected_tokens_missing`, `numbers_changed`, or `tags_changed`, falling back to `quality_gate_failed`. Raise with both IDs and the mapping:

```python
if output.parser_name == "four-model-fusion":
    unlocked = [key for key, slot in slots.items() if not slot[0].locked]
    if unlocked:
        raise TranslationIncomplete(
            unlocked, {key: ["translation_failed"] for key in unlocked}
        )

failure_rules: dict[str, list[str]] = {}

missing_model_translation = requires_chinese(source) and not translated

if key in untranslated:
    if missing_model_translation or "translation_failed" in issues:
        failure_rules[key] = ["translation_failed"]
    elif missing:
        failure_rules[key] = ["protected_tokens_missing"]
    else:
        failure_rules[key] = [
            issue for issue in issues if issue in {"numbers_changed", "tags_changed"}
        ] or ["quality_gate_failed"]

if untranslated:
    raise TranslationIncomplete(untranslated, failure_rules)
```

- [ ] **Step 4: Run the focused translation tests**

Run:

```bash
.venv/bin/python -m pytest -q \
  tests/test_enterprise_pipeline.py \
  tests/test_production_acceptance.py::test_translation_incomplete_sanitizes_rule_details
```

Expected: all selected tests PASS.

- [ ] **Step 5: Checkpoint the translation contract**

```bash
git diff --check -- core/versioned_translation.py tests/test_enterprise_pipeline.py tests/test_production_acceptance.py
```

Expected: no output and exit status 0.

### Task 2: Isolate acceptance cases and aggregate safe failures

**Files:**
- Modify: `core/production_acceptance.py:1-185,271-286`
- Test: `tests/test_production_acceptance.py`

- [ ] **Step 1: Write pipeline continuation and sanitization tests**

Create a three-case `AcceptanceCorpus`, monkeypatch the extracted case executor, fail the first and third cases at translation, and let the second succeed:

```python
def test_acceptance_pipeline_collects_case_failures_and_continues(monkeypatch, tmp_path):
    root = tmp_path / "corpus"
    root.mkdir()
    for name in ("first", "second", "third"):
        (root / f"{name}.pdf").write_bytes(b"pdf")
    corpus = AcceptanceCorpus(root, root / "manifest.json", {"cases": {
        "first": {"path": "first.pdf"},
        "second": {"path": "second.pdf"},
        "third": {"path": "third.pdf"},
    }})
    visited = []

    async def execute(source, case_dir, source_root, cfg, set_stage):
        visited.append(case_dir.name)
        set_stage("translation")
        if case_dir.name in {"first", "third"}:
            unit_id = "p0-b1" if case_dir.name == "first" else "p0-b2"
            raise TranslationIncomplete(
                [unit_id], {unit_id: ["tags_changed", "term:secret"]}
            )
        return []

    monkeypatch.setattr(
        "core.production_acceptance._execute_acceptance_case", execute
    )
    outputs = asyncio.run(run_acceptance_pipeline(corpus, tmp_path / "runs", {}))

    assert visited == ["first", "second", "third"]
    assert [path.name for path in outputs.documents] == ["second"]
    assert outputs.case_failures == [
        {
            "case": "first", "stage": "translation",
            "type": "TranslationIncomplete", "unit_ids": ["p0-b1"],
            "rules": ["tags_changed", "quality_gate_failed"],
        },
        {
            "case": "third", "stage": "translation",
            "type": "TranslationIncomplete", "unit_ids": ["p0-b2"],
            "rules": ["tags_changed", "quality_gate_failed"],
        },
    ]
    assert "secret" not in json.dumps(outputs.case_failures)
```

Add a second test whose fake executor raises `TypeError("programmer bug")` and assert `run_acceptance_pipeline` raises `TypeError`. This proves the allowlist does not swallow uncontrolled defects.

- [ ] **Step 2: Run the new pipeline tests and confirm they fail**

Run:

```bash
.venv/bin/python -m pytest -q \
  tests/test_production_acceptance.py::test_acceptance_pipeline_collects_case_failures_and_continues \
  tests/test_production_acceptance.py::test_acceptance_pipeline_propagates_uncontrolled_errors
```

Expected: FAIL because the pipeline has no case executor boundary or `case_failures` field.

- [ ] **Step 3: Extract one-case execution and add the allowlisted boundary**

Add `field` and `re` imports, then extend the run result:

```python
@dataclass
class AcceptanceRun:
    started_at: str
    finished_at: str
    documents: list[Path]
    metrics: dict
    public_fallbacks: list[dict]
    case_failures: list[dict] = field(default_factory=list)
```

Extract the existing per-case body into:

```python
async def _execute_acceptance_case(
    source: Path,
    case_dir: Path,
    source_root: Path,
    cfg: dict,
    set_stage: Callable[[str], None],
) -> list[dict]:
    from core.document_export import (
        export_bilingual_web, export_editable_docx, export_fixed_layout_pdf,
        export_reader_pdf,
    )
    from core.document_images import export_image_pairs
    from core.document_package import PackageInput, build_package
    from core.document_pipeline import build_document_ir
    from core.document_quality import evaluate_release
    from core.versioned_translation import translate_ir

    set_stage("parse")
    source_hash = hashlib.sha256(source.read_bytes()).hexdigest()
    ir = await build_document_ir(source, case_dir, source_hash, cfg)

    set_stage("translation")
    translated, _stats = await translate_ir(
        ir, raw_dir=case_dir / "raw_responses", cfg=cfg, glossary={},
    )
    translated.save(case_dir / "translated_ir.json")

    set_stage("export")
    layout = export_fixed_layout_pdf(translated, source, case_dir / "fixed.pdf")
    reader = export_reader_pdf(translated, case_dir / "reader.pdf", base_dir=case_dir)
    word = export_editable_docx(
        translated, case_dir / "translated.docx", base_dir=case_dir,
    )
    images = export_image_pairs(translated, case_dir / "images", base_dir=case_dir)
    web = export_bilingual_web(translated, case_dir / "web", base_dir=case_dir)
    artifacts = {
        "layout_pdf": layout.path,
        "reader_pdf": reader,
        "editable_docx": word,
        "images": images.image_map,
        "bilingual_web": web,
    }

    set_stage("quality")
    quality = evaluate_release(translated, required_artifacts=artifacts)

    set_stage("package")
    build_package(PackageInput(
        source_name=source.name,
        source_root=source_root,
        artifacts={"source": source, **artifacts},
        quality=quality,
        versions={"workflow": "production-acceptance"},
    ), case_dir / "package")
    return [{
        "service": event.service,
        "capability": event.capability,
        "fallback": event.fallback,
        "page": event.page,
    } for event in translated.fallback_events]
```

In `run_acceptance_pipeline`, catch exactly `(TranslationIncomplete, PublicationBlocked, RuntimeError, ValueError, OSError)` around this helper; cancellation, `TypeError`, `AttributeError`, and `AssertionError` remain uncaught.

Convert caught errors without reading `str(err)`:

```python
_PUBLIC_CASE_RULES = frozenset({
    "translation_failed", "numbers_changed", "tags_changed",
    "protected_tokens_missing", "quality_gate_failed",
    "pipeline_failed", "infrastructure_error",
})
_SAFE_CASE = re.compile(r"[^A-Za-z0-9_.:-]+")


def _safe_case_name(value: object) -> str:
    return _SAFE_CASE.sub("_", str(value or ""))[:64] or "unknown"


def _safe_unit_id(value: object) -> str:
    return _SAFE_CASE.sub("_", str(value or ""))[:128]


def _public_case_failure(case_name: str, stage: str, err: Exception) -> dict:
    unit_ids: list[str] = []
    rules: list[str]
    if isinstance(err, TranslationIncomplete):
        unit_ids = [_safe_unit_id(value) for value in err.failed_ids[:10]]
        rules = [
            rule
            for unit_id in err.failed_ids
            for rule in err.failure_rules.get(unit_id, ("translation_failed",))
        ]
    elif isinstance(err, PublicationBlocked):
        rules = ["quality_gate_failed"]
    elif isinstance(err, OSError):
        rules = ["infrastructure_error"]
    else:
        rules = ["pipeline_failed"]
    error_type = (
        "TranslationIncomplete" if isinstance(err, TranslationIncomplete)
        else "PublicationBlocked" if isinstance(err, PublicationBlocked)
        else "OSError" if isinstance(err, OSError)
        else "ValueError" if isinstance(err, ValueError)
        else "RuntimeError"
    )
    return {
        "case": _safe_case_name(case_name),
        "stage": stage if stage in {"parse", "translation", "export", "quality", "package"} else "parse",
        "type": error_type,
        "unit_ids": [value for value in unit_ids if value],
        "rules": list(dict.fromkeys(
            rule if rule in _PUBLIC_CASE_RULES else "quality_gate_failed"
            for rule in rules
        )),
    }
```

Constrain `case` and `unit_ids` to `[A-Za-z0-9_.:-]`, lengths 64 and 128 respectively. Append a document and duration only when the entire case succeeds. Preserve manifest order in `case_failures`.

- [ ] **Step 4: Add acceptance aggregation and baseline tests**

Add a `run_acceptance` test with all non-case checks mocked as passing and a pipeline result containing one case failure:

```python
assert result.status == "failed"
assert result.checks["case_execution"] == {
    "ok": False,
    "failed_count": 1,
    "items": outputs.case_failures,
}
assert result.baseline == {}
```

Also assert that a run with no case failures reports `case_execution.ok is True` and can establish the first baseline.

Add a worker-path test (with `import worker`, `from types import SimpleNamespace`, and `AcceptanceResult` added to the imports):

```python
def test_worker_marks_collected_acceptance_failure_done(monkeypatch, tmp_path):
    task = SimpleNamespace(
        kind="production_acceptance", status="queued", stage="",
        done=0, total=0,
    )

    class FakeDb:
        def get(self, model, task_id):
            return task

    class FakeBegin:
        def __enter__(self):
            return FakeDb()

        def __exit__(self, exc_type, exc, traceback):
            return False

    class FakeSessionLocal:
        @staticmethod
        def begin():
            return FakeBegin()

    result = AcceptanceResult(
        "failed", "fingerprint", "started", "finished",
        {"case_execution": {
            "ok": False, "failed_count": 1, "items": [{
                "case": "multi_column", "stage": "translation",
                "type": "TranslationIncomplete", "unit_ids": ["p0-b1"],
                "rules": ["tags_changed"],
            }],
        }},
        {}, [], {},
    )

    async def fake_acceptance(cfg, work_dir):
        return result

    updates = []
    recorded = []
    monkeypatch.setattr(worker, "SessionLocal", FakeSessionLocal)
    monkeypatch.setattr(worker, "ACCEPTANCE_DIR", tmp_path)
    monkeypatch.setattr(worker, "run_acceptance", fake_acceptance)
    monkeypatch.setattr(worker, "update_task", lambda task_id, **values: updates.append(values))
    monkeypatch.setattr(worker.config_store, "get", lambda: {})
    monkeypatch.setattr(worker.config_store, "record_acceptance", recorded.append)

    asyncio.run(worker.run_production_acceptance_async("task-1"))

    assert updates[-1]["status"] == "done"
    assert updates[-1]["stage"] == "自动验收未通过"
    assert recorded[-1]["status"] == "failed"
```

The separate `run_acceptance_pipeline` test above proves an uncontrolled `TypeError` escapes to the worker exception path, which already retains `status == "error"`.

- [ ] **Step 5: Aggregate failures before deciding status and baseline**

In `run_acceptance`, add:

```python
checks["case_execution"] = {
    "ok": not outputs.case_failures,
    "failed_count": len(outputs.case_failures),
    "items": list(outputs.case_failures),
}
```

Change baseline creation to accept an `establish` flag. Existing passed baselines are still compared; a first baseline is returned only when all checks collected so far pass:

```python
checks_without_performance_ok = all_required_checks_pass(checks)
baseline = make_or_compare_baseline(
    cfg, metrics, establish=checks_without_performance_ok,
)


def make_or_compare_baseline(cfg: dict, metrics: dict, *, establish: bool = True) -> dict:
    stored = cfg.get("production_acceptance") if isinstance(
        cfg.get("production_acceptance"), dict
    ) else {}
    previous = stored.get("baseline") if (
        stored.get("status") == "passed"
        and isinstance(stored.get("baseline"), dict)
    ) else {}
    observations = [
        float(value) for value in metrics.get("observations_ms", [])
        if isinstance(value, (int, float))
    ]
    if previous:
        upper = float(
            (previous.get("document_ms") or {}).get("upper_bound", float("inf"))
        )
        return {
            **previous,
            "regression_ok": float(metrics.get("p95_ms", 0)) <= upper,
        }
    if not establish or not observations:
        return {}
    median = statistics.median(observations)
    deviations = [abs(value - median) for value in observations]
    mad = statistics.median(deviations)
    upper = median + 3 * mad if mad else max(observations)
    return {
        "document_ms": {
            "median": median,
            "mad": mad,
            "upper_bound": upper,
        },
        "regression_ok": True,
    }
```

Set `performance_regression.ok` to `True` when no prior/new baseline exists; other failing checks still make the run fail.

- [ ] **Step 6: Run all acceptance tests**

```bash
.venv/bin/python -m pytest -q tests/test_production_acceptance.py
```

Expected: all tests PASS, including ordered multi-case failures and propagated `TypeError`.

- [ ] **Step 7: Checkpoint the acceptance runner**

```bash
git diff --check -- core/production_acceptance.py tests/test_production_acceptance.py
```

Expected: no output and exit status 0.

### Task 3: Enforce the tiered workflow gate

**Files:**
- Modify: `config_store.py:50-96,407-441,569-627`
- Modify: `app.py:673-686`
- Test: `tests/test_admin_model_config.py:267-329`

- [ ] **Step 1: Add a reusable required-service fixture helper**

In `tests/test_admin_model_config.py`, import `get_profile` and add:

```python
def _connect_required_services():
    cfg = config_store.get()
    profiles = cfg["model_profiles"]
    for index, role in enumerate(config_store._REQUIRED_CAPABILITIES):
        profiles[role]["enabled"] = True
        profiles[role]["base_url"] = f"http://service-{index}.internal/v1"
        if role in {"translation_model", "general_vision_model", "unlimited_ocr"}:
            profiles[role]["model"] = f"model-{index}"
    config_store.save({"model_profiles": profiles})
    cfg = config_store.get()
    for role, capabilities in config_store._REQUIRED_CAPABILITIES.items():
        profile = get_profile(role, cfg)
        for capability in capabilities:
            config_store.record_service_test(role, capability, profile, {
                "status": "connected", "latency_ms": 1,
                "tested_at": "2026-07-17T00:00:00+00:00", "error": "",
            })
    return config_store.get()
```

- [ ] **Step 2: Write tier behavior tests**

Add tests that prove:

```python
def test_connected_services_allow_admin_without_acceptance(tmp_path, monkeypatch):
    _use_store(tmp_path, monkeypatch)
    _connect_required_services()
    activated = config_store.set_workflow_mode("admin")
    assert activated["four_model_workflow"]["mode"] == "admin"


def test_connected_services_do_not_allow_canary_without_acceptance(tmp_path, monkeypatch):
    _use_store(tmp_path, monkeypatch)
    _connect_required_services()
    with pytest.raises(ValueError, match="自动验收"):
        config_store.set_workflow_mode("canary")


def test_failed_acceptance_keeps_ready_admin_but_disables_canary(tmp_path, monkeypatch):
    _use_store(tmp_path, monkeypatch)
    _connect_required_services()
    config_store.set_workflow_mode("admin")
    for status in ("running", "failed"):
        config_store.record_acceptance({
            "status": status, "fingerprint": "", "tested_at": "",
            "checks": {}, "metrics": {}, "baseline": {},
            "fallbacks": [], "error": "",
        })
        assert config_store.get()["four_model_workflow"]["mode"] == "admin"

    cfg = config_store.get()
    config_store.record_acceptance({
        "status": "passed",
        "fingerprint": config_store.workflow_fingerprint(cfg),
        "tested_at": "2026-07-17T00:00:00+00:00",
        "checks": {}, "metrics": {}, "baseline": {},
        "fallbacks": [], "error": "",
    })
    config_store.set_workflow_mode("canary")
    config_store.record_acceptance({
        "status": "running", "fingerprint": "", "tested_at": "",
        "checks": {}, "metrics": {}, "baseline": {},
        "fallbacks": [], "error": "",
    })
    assert config_store.get()["four_model_workflow"]["mode"] == "off"


def test_failed_required_service_test_disables_admin(tmp_path, monkeypatch):
    _use_store(tmp_path, monkeypatch)
    _connect_required_services()
    config_store.set_workflow_mode("admin")
    cfg = config_store.get()
    profile = get_profile("translation_model", cfg)
    config_store.record_service_test("translation_model", "translation", profile, {
        "status": "failed", "latency_ms": 2,
        "tested_at": "2026-07-17T00:01:00+00:00",
        "error": "connection failed",
    })

    assert config_store.get()["four_model_workflow"]["mode"] == "off"
```

Keep the existing request-routing assertions: admin requests use four-model, ordinary users remain unavailable.

- [ ] **Step 3: Run tier tests and confirm the old all-or-nothing gate fails**

```bash
.venv/bin/python -m pytest -q tests/test_admin_model_config.py -k 'workflow or connected_services or required_service'
```

Expected: the administrator-only activation and preservation tests FAIL.

- [ ] **Step 4: Centralize service readiness and activation validation**

Refactor `service_test_view` to accept an optional configuration snapshot rather than always reading global state, and add:

```python
def required_service_tests_ready(cfg: dict | None = None) -> bool:
    from core.model_profiles import get_profile

    current = deepcopy(cfg) if cfg is not None else get()
    for role in _REQUIRED_CAPABILITIES:
        profile = get_profile(role, current)
        if not profile.get("enabled"):
            return False
        if service_test_view(role, profile, current)["status"] != "connected":
            return False
    return True


def _validate_workflow_activation(cfg: dict, mode: str) -> None:
    if mode == "admin" and not required_service_tests_ready(cfg):
        raise ValueError("必需模型服务能力测试尚未全部通过，不能启用仅管理员模式")
    if mode in {"canary", "on"} and acceptance_view(cfg)["status"] != "passed":
        raise ValueError("四模型自动验收尚未通过，不能开放生产流量")
```

Use `_validate_workflow_activation` from both `save` and `set_workflow_mode`.

- [ ] **Step 5: Preserve or disable modes at the correct invalidation points**

In `record_acceptance`:

```python
passed_current = (
    safe.get("status") == "passed"
    and safe.get("fingerprint") == workflow_fingerprint(current)
)
mode = current["four_model_workflow"]["mode"]
if passed_current:
    _record_component_snapshot(current, safe)
elif mode in {"canary", "on"}:
    current["four_model_workflow"]["mode"] = "off"
elif mode == "admin" and not required_service_tests_ready(current):
    current["four_model_workflow"]["mode"] = "off"
```

In `record_service_test`, after writing the new capability result into `current`, turn any non-off workflow off when `required_service_tests_ready(current)` is false. Do not automatically turn a mode back on when tests recover. Keep the existing fingerprint-change shutdown in `save`.

- [ ] **Step 6: Return a state-conflict response from the activation API**

The route already validates unknown modes as HTTP 400. Change the `set_workflow_mode` exception handler to always use HTTP 409:

```python
try:
    cfg = config_store.set_workflow_mode(mode)
except ValueError as err:
    raise HTTPException(409, str(err)) from err
```

- [ ] **Step 7: Run configuration and API tests**

```bash
.venv/bin/python -m pytest -q tests/test_admin_model_config.py
```

Expected: all tests PASS; admin mode works with current connected service fingerprints, while canary/on still require current full acceptance.

- [ ] **Step 8: Checkpoint the gate changes**

```bash
git diff --check -- config_store.py app.py tests/test_admin_model_config.py
```

Expected: no output and exit status 0.

### Task 4: Render actionable acceptance diagnostics safely

**Files:**
- Modify: `web/static/admin_models.js:196-215`
- Test: `tests/test_admin_model_config.py:260-266`

- [ ] **Step 1: Add a static safety/rendering test**

Extend the admin JavaScript test:

```python
def test_acceptance_case_diagnostics_use_text_content():
    script = Path("web/static/admin_models.js").read_text(encoding="utf-8")
    render = script[script.index("function renderAcceptance"):script.index("function updatePaddleWarning")]

    assert "case_execution" in render
    assert "item.unit_ids" in render
    assert "item.rules" in render
    assert ".textContent" in render
    assert 'byId("acceptance-checks").innerHTML' not in render
```

- [ ] **Step 2: Run the static UI test and confirm it fails**

```bash
.venv/bin/python -m pytest -q \
  tests/test_admin_model_config.py::test_acceptance_case_diagnostics_use_text_content
```

Expected: FAIL because the current checks panel uses `innerHTML` and has no case details.

- [ ] **Step 3: Build the checks panel with DOM nodes**

Replace the `acceptance-checks.innerHTML` assignment with `replaceChildren()` and `textContent`. For each top-level check, append the existing pass/fail row. When `name === "case_execution"`, append one `<small>` per item:

```javascript
const checksNode=byId("acceptance-checks");
checksNode.replaceChildren();
for(const [name,item] of Object.entries(checks)){
  const ok=typeof item?.ok==="boolean"?item.ok:Object.values(item||{}).every(value=>value?.ok!==false);
  const row=document.createElement("div");row.className="admin-row";
  const label=document.createElement("b");label.textContent=name;
  const state=document.createElement("span");state.className=ok?"accept-ok":"accept-fail";state.textContent=ok?"通过":"未通过";
  row.append(label,state);checksNode.append(row);
  if(name==="case_execution"&&Array.isArray(item?.items)){
    for(const failure of item.items){
      const detail=document.createElement("small");
      const units=Array.isArray(failure?.unit_ids)?failure.unit_ids.join("、"):"无单元 ID";
      const rules=Array.isArray(failure?.rules)?failure.rules.join("、"):"quality_gate_failed";
      detail.textContent=`${failure?.case||"未知案例"} · ${failure?.stage||"未知阶段"} · ${units} · ${rules}`;
      checksNode.append(detail);
    }
  }
}
if(!Object.keys(checks).length)checksNode.textContent="尚无结果";
```

Do not place `case`, `stage`, `unit_ids`, or `rules` into an HTML template string assigned to `innerHTML`.

- [ ] **Step 4: Run the admin UI/config tests**

```bash
.venv/bin/python -m pytest -q tests/test_admin_model_config.py
```

Expected: all tests PASS.

- [ ] **Step 5: Checkpoint the UI change**

```bash
git diff --check -- web/static/admin_models.js tests/test_admin_model_config.py
```

Expected: no output and exit status 0.

### Task 5: Verify the full application and publish only the application image

**Files:**
- Verify only: all modified Python and JavaScript files
- Build from: `Dockerfile`, `.dockerignore`
- Publish: `crpi-u5oy3yw6eb0fsz6w.cn-beijing.personal.cr.aliyuncs.com/jcec/translate:1.1.2-amd64`

- [ ] **Step 1: Run the focused regression suite**

```bash
.venv/bin/python -m pytest -q \
  tests/test_enterprise_pipeline.py \
  tests/test_production_acceptance.py \
  tests/test_admin_model_config.py
```

Expected: all selected tests PASS.

- [ ] **Step 2: Run the entire test suite required by the project**

```bash
.venv/bin/python -m pytest -q
```

Expected: all tests PASS with no failures or errors.

- [ ] **Step 3: Check source hygiene and review only the intended diff**

```bash
git diff --check
git diff -- core/versioned_translation.py core/production_acceptance.py config_store.py app.py web/static/admin_models.js tests/test_enterprise_pipeline.py tests/test_production_acceptance.py tests/test_admin_model_config.py
```

Expected: no whitespace errors; the diff contains no key, token, URL credential, raw response, source sentence, or unrelated rollback.

- [ ] **Step 4: Build the application image for Linux AMD64**

```bash
docker buildx build \
  --platform linux/amd64 \
  --tag crpi-u5oy3yw6eb0fsz6w.cn-beijing.personal.cr.aliyuncs.com/jcec/translate:1.1.2-amd64 \
  --load \
  .
```

Expected: build succeeds and creates only the ProTrans application image; no database or Redis image is built.

- [ ] **Step 5: Verify image architecture and application import**

```bash
docker image inspect \
  crpi-u5oy3yw6eb0fsz6w.cn-beijing.personal.cr.aliyuncs.com/jcec/translate:1.1.2-amd64 \
  --format '{{.Os}}/{{.Architecture}} {{.Id}}'

docker run --rm --entrypoint python \
  crpi-u5oy3yw6eb0fsz6w.cn-beijing.personal.cr.aliyuncs.com/jcec/translate:1.1.2-amd64 \
  -c 'import app; print("app-import-ok")'
```

Expected: `linux/amd64` and `app-import-ok`.

- [ ] **Step 6: Push the application image and verify the remote manifest**

```bash
docker push crpi-u5oy3yw6eb0fsz6w.cn-beijing.personal.cr.aliyuncs.com/jcec/translate:1.1.2-amd64

docker buildx imagetools inspect \
  crpi-u5oy3yw6eb0fsz6w.cn-beijing.personal.cr.aliyuncs.com/jcec/translate:1.1.2-amd64
```

Expected: push succeeds and the remote manifest resolves to Linux AMD64. Do not export a tar archive and do not build or push database/Redis images.

## Self-review

- Spec coverage: Tasks 1-2 cover rule propagation, case continuation, safe fields, allowlisted exceptions, normal failed acceptance results, and baseline protection. Task 3 covers all four workflow modes and every invalidation rule. Task 4 covers actionable escaped rendering. Task 5 covers focused/full verification and the requested application-only registry workflow.
- Placeholder scan: the plan contains no `TBD`, `TODO`, deferred error handling, or unnamed test steps. The one-case executor explicitly retains the existing production operations; its stage boundary and return contract are fully defined.
- Type consistency: `TranslationIncomplete.failure_rules`, `AcceptanceRun.case_failures`, `checks["case_execution"]`, `required_service_tests_ready`, and the JavaScript `item.items/unit_ids/rules` names are identical in producers, consumers, and tests.
