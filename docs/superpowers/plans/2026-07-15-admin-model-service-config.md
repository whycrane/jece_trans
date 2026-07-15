# Protocol-Aware Model Service Configuration Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Replace the ambiguous administrator model form with protocol-aware service cards, real per-service capability tests, safe legacy migration, and visible fallback reporting.

**Architecture:** Keep connection data in `config_store.py` and role resolution in `core/model_profiles.py`, but move each non-OpenAI protocol into a focused client module. A service capability runner gives the FastAPI routes one uniform testing interface, while test results are stored separately from active configuration and matched by a secret-safe fingerprint. The document pipeline records structured fallback events in `DocumentIR`, reports them through the existing progress callback, and exposes them in version stats, the reader, and `quality-report.json`.

**Tech Stack:** Python 3.11+, FastAPI, httpx, OpenAI Python client, PyMuPDF, Jinja2, vanilla JavaScript, pytest.

---

## File structure

- Create `core/paddleocr_vl_client.py`: official PaddleOCR-VL full-pipeline HTTP client and response normalizer.
- Create `core/unlimited_ocr_client.py`: official vLLM/SGLang request builders, SSE parser, and grounding cleanup.
- Create `core/service_capability_tests.py`: protocol-neutral capability test dispatcher and result type.
- Create `web/static/admin_models.js`: model/service form rendering, masking-safe serialization, and per-card test UI.
- Create `tests/test_paddleocr_vl_client.py`: PaddleOCR-VL request/response contract tests.
- Create `tests/test_unlimited_ocr_client.py`: vLLM/SGLang protocol and output cleanup tests.
- Create `tests/test_service_capability_tests.py`: capability runner and partial-result tests.
- Create `tests/test_admin_model_config.py`: config migration, masking, service-test API, and rendered-form tests.
- Modify `config.py`: add canonical profile defaults and the service-test metadata store.
- Modify `config_store.py`: normalize/migrate service profiles and persist fingerprint-bound test results.
- Modify `core/model_profiles.py`: resolve the canonical general-vision and service profiles while retaining legacy fallbacks.
- Modify `core/llm_client.py`: consume canonical general-vision and Unlimited-OCR profiles from legacy document paths.
- Modify `core/mineru_client.py`: add `/health`, use official `/file_parse`, and isolate MinerU protocol validation.
- Modify `core/ocr_adapters.py`: delegate PaddleOCR-VL and Unlimited-OCR calls to the new clients; keep visual review only.
- Modify `app.py`: replace generic profile tests with capability routes, preserve compatibility routes, and return safe status views.
- Modify `web/templates/admin.html`: replace duplicated generic fields with the four approved service cards and load the new script.
- Modify `web/static/app.css`: service-card, status, advanced-field, and warning styles.
- Modify `core/document_ir.py`: add serializable structured fallback events.
- Modify `core/document_pipeline.py`: emit explicit progress warnings and execute the approved fallback chain.
- Modify `core/document_export.py`: render document-level fallback warnings.
- Modify `worker.py`: write PDF quality reports and publish fallback summaries in task/version stats.
- Modify `document_api.py`: expose a safe fallback summary to the document library UI.
- Modify `web/static/library.js`: show completed-task fallback warnings.
- Modify `web/static/library_reader.js`: show document-level fallback warnings in the bilingual reader.
- Modify `tests/test_enterprise_pipeline.py`: fallback-event persistence and rendering tests.
- Modify `tests/test_docx_library.py`: worker/report/API regression coverage for PDF fallback warnings.
- Modify `.gitignore`: ignore `.superpowers/` visual-companion session artifacts.
- Modify `AGENTS.md`: document any new runtime metadata key; no new runtime directory is introduced.

### Task 1: Canonical service profiles and safe legacy migration

**Files:**
- Modify: `config.py:76-107`
- Modify: `config_store.py:1-170`
- Modify: `core/model_profiles.py:1-73`
- Create: `tests/test_admin_model_config.py`
- Modify: `tests/test_model_profiles.py`

- [ ] **Step 1: Write failing migration and masking tests**

Add tests that reset `config_store._cache`, point `config_store.CONFIG_PATH` at a temporary file, and verify this shape:

```python
def test_legacy_profiles_migrate_without_exposing_secrets(tmp_path, monkeypatch):
    path = tmp_path / "config.json"
    path.write_text(json.dumps({
        "base_url": "http://gateway/v1", "api_key": "translate-secret",
        "model": "translate", "vision_model": "qwen3.6-vl",
        "ocr_base_url": "http://unlimited:8000/v1", "ocr_api_key": "ocr-secret",
        "ocr_model": "Unlimited-OCR",
        "model_profiles": {
            "mineru_api": {"enabled": True, "base_url": "http://mineru:8000"},
            "paddle_ocr_vl": {"enabled": True, "base_url": "http://paddle:8118/v1", "model": "paddle"},
        },
    }), encoding="utf-8")
    monkeypatch.setattr(config_store, "CONFIG_PATH", path)
    monkeypatch.setattr(config_store, "_cache", None)

    cfg = config_store.get()
    assert cfg["model_profiles"]["translation_model"]["model"] == "translate"
    assert cfg["model_profiles"]["general_vision_model"]["model"] == "qwen3.6-vl"
    assert cfg["model_profiles"]["unlimited_ocr"]["engine"] == "vllm"
    assert cfg["model_profiles"]["paddle_ocr_vl"]["service_kind"] == "needs_confirmation"
    assert public_profiles(cfg)["translation_model"]["api_key"] == "********"
```

Add a second test proving that `********` and `""` do not overwrite an existing profile key, and that saving one changed profile leaves every other profile unchanged.

- [ ] **Step 2: Run the focused tests and verify failure**

Run: `pytest tests/test_admin_model_config.py tests/test_model_profiles.py -q`

Expected: FAIL because `general_vision_model`, `engine`, and `service_kind` are not normalized yet.

- [ ] **Step 3: Define canonical defaults**

Extend `LLM_DEFAULTS["model_profiles"]` with explicit service fields:

```python
"general_vision_model": {
    "enabled": bool(os.getenv("LLM_VISION_MODEL", "")),
    "base_url": os.getenv("LLM_BASE_URL", ""),
    "api_key": os.getenv("LLM_API_KEY", ""),
    "model": os.getenv("LLM_VISION_MODEL", ""),
    "timeout": 120, "concurrency": 1,
},
"paddle_ocr_vl": {
    "enabled": _bool("PADDLE_OCR_VL_ENABLED", False),
    "service_kind": "full_pipeline",
    "base_url": os.getenv("PADDLE_OCR_VL_URL", ""),
    "api_key": os.getenv("PADDLE_OCR_VL_API_KEY", ""),
    "model": "", "timeout": 600, "concurrency": 1,
},
"unlimited_ocr": {
    "enabled": _bool("UNLIMITED_OCR_ENABLED", False),
    "engine": os.getenv("UNLIMITED_OCR_ENGINE", "vllm"),
    "base_url": os.getenv("OCR_BASE_URL", ""),
    "api_key": os.getenv("OCR_API_KEY", ""),
    "model": os.getenv("OCR_MODEL", "Unlimited-OCR"),
    "timeout": 1200, "concurrency": 1,
},
```

Add top-level `service_test_results: {}` to `LLM_DEFAULTS`.

- [ ] **Step 4: Implement idempotent migration and role resolution**

Add `_migrate_legacy(cfg)` before profile normalization. It must copy, never delete, legacy values; classify an old Paddle address ending in `/v1` as `needs_confirmation`; and set Unlimited's missing engine to `vllm`. Normalize service roots without appending `/v1`, while OpenAI profiles continue using an OpenAI URL normalizer.

Update `resolve_profile()` so `general_vision_model` falls back to legacy `base_url/api_key/vision_model`; `engineering_context_model` plus `text_review_model` fall back to `translation_model`; and `vision_review_model` falls back to `general_vision_model` when incomplete.

Add `_sync_legacy_aliases(cfg)` after profile normalization so the legacy `/api/document` path remains functional during the transition:

```python
translation = cfg["model_profiles"]["translation_model"]
vision = cfg["model_profiles"]["general_vision_model"]
unlimited = cfg["model_profiles"]["unlimited_ocr"]
cfg.update(base_url=translation.get("base_url", ""), api_key=translation.get("api_key", ""),
           model=translation.get("model", ""), vision_model=vision.get("model", ""),
           ocr_backend="unlimited" if unlimited.get("enabled") else "vision",
           ocr_base_url=unlimited.get("base_url", ""),
           ocr_api_key=unlimited.get("api_key", ""), ocr_model=unlimited.get("model", ""))
```

Add a test that saves only canonical profiles, then asserts these aliases match them without duplicating secrets in any public response.

- [ ] **Step 5: Run the focused tests**

Run: `pytest tests/test_admin_model_config.py tests/test_model_profiles.py -q`

Expected: PASS.

- [ ] **Step 6: Commit the schema and migration**

```bash
git add config.py config_store.py core/model_profiles.py tests/test_admin_model_config.py tests/test_model_profiles.py
git commit -m "feat: normalize protocol-aware service profiles"
```

### Task 2: Fingerprint-bound capability-test metadata

**Files:**
- Modify: `config_store.py`
- Modify: `tests/test_admin_model_config.py`

- [ ] **Step 1: Write failing fingerprint tests**

Add tests for the public contract:

```python
def test_service_test_result_matches_only_identical_connection(tmp_path, monkeypatch):
    configure_store(tmp_path, monkeypatch)
    profile = {"enabled": True, "base_url": "http://mineru:8000", "api_key": "a", "model": ""}
    config_store.record_service_test("mineru_api", "health", profile, {
        "status": "connected", "latency_ms": 18,
        "tested_at": "2026-07-15T00:00:00+00:00", "error": "",
    })
    view = config_store.service_test_view("mineru_api", profile)
    assert view["status"] == "partial"
    assert view["passed_capabilities"] == ["health"]
    assert config_store.service_test_view("mineru_api", {**profile, "base_url": "http://other:8000"})["status"] == "unverified"
    assert "fingerprint" not in config_store.service_test_view("mineru_api", profile)
```

Add coverage proving that changing a key invalidates the result without exposing the key or its digest in `_masked()` output.

- [ ] **Step 2: Run the test and verify failure**

Run: `pytest tests/test_admin_model_config.py -q`

Expected: FAIL because the service-test result API does not exist.

- [ ] **Step 3: Implement the metadata store**

Implement:

```python
_TEST_FIELDS = ("enabled", "service_kind", "engine", "base_url", "api_key", "model", "timeout")
_REQUIRED_CAPABILITIES = {
    "translation_model": ("translation",), "general_vision_model": ("vision",),
    "mineru_api": ("health", "parse"), "paddle_ocr_vl": ("layout",),
    "unlimited_ocr": ("single", "multi"),
}

def service_fingerprint(profile: dict) -> str:
    payload = {key: profile.get(key) for key in _TEST_FIELDS}
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()

def record_service_test(role: str, capability: str, profile: dict, result: dict) -> None:
    global _cache
    allowed = {key: result.get(key) for key in ("status", "latency_ms", "tested_at", "error")}
    allowed["error"] = str(allowed.get("error") or "")[:500]
    with _lock:
        current = dict(_cache) if _cache is not None else {**LLM_DEFAULTS, **_read_file()}
        results = dict(current.get("service_test_results") or {})
        fingerprint = service_fingerprint(profile)
        previous = results.get(role) or {}
        capabilities = dict(previous.get("capabilities") or {}) if previous.get("fingerprint") == fingerprint else {}
        capabilities[capability] = allowed
        results[role] = {"fingerprint": fingerprint, "capabilities": capabilities}
        current["service_test_results"] = results
        _write(current)
        _cache = current

def service_test_view(role: str, profile: dict) -> dict:
    stored = (get().get("service_test_results") or {}).get(role) or {}
    if stored.get("fingerprint") != service_fingerprint(profile):
        return {"status": "unverified", "passed_capabilities": [], "latency_ms": 0,
                "tested_at": "", "error": ""}
    items = stored.get("capabilities") or {}
    required = _REQUIRED_CAPABILITIES[role]
    passed = [name for name in required if (items.get(name) or {}).get("status") == "connected"]
    attempted = [name for name in required if name in items]
    status = "connected" if len(passed) == len(required) else "partial" if passed else "failed" if attempted else "unverified"
    return {"status": status, "passed_capabilities": passed,
            "latency_ms": sum(int((items.get(name) or {}).get("latency_ms") or 0) for name in attempted),
            "tested_at": max([str((items.get(name) or {}).get("tested_at") or "") for name in attempted], default=""),
            "error": "；".join(str((items.get(name) or {}).get("error") or "") for name in attempted if (items.get(name) or {}).get("error"))[:500]}
```

Canonicalize only connection-relevant fields (`enabled`, `service_kind`, `engine`, `base_url`, `api_key`, `model`, `timeout`) and hash their JSON with SHA-256. Store the fingerprint and per-capability results only inside `data/config.json`; return only aggregate `status`, `passed_capabilities`, `latency_ms`, `tested_at`, and `error` to callers. Truncate errors to 500 characters. A card is `connected` only when every required capability passes, `partial` when some pass, `failed` when attempts exist and none pass, and `unverified` before any matching attempt.

- [ ] **Step 4: Run the focused test**

Run: `pytest tests/test_admin_model_config.py -q`

Expected: PASS.

- [ ] **Step 5: Commit the test-result store**

```bash
git add config_store.py tests/test_admin_model_config.py
git commit -m "feat: persist capability results by service fingerprint"
```

### Task 3: MinerU official health and parse protocol

**Files:**
- Modify: `core/mineru_client.py`
- Create: `tests/test_mineru_client.py`

- [ ] **Step 1: Write failing HTTP contract tests**

Use `httpx.MockTransport` via an injectable `transport` keyword. Verify:

```python
async def test_health_uses_official_endpoint_and_validates_shape():
    seen = []
    async def handler(request):
        seen.append(request)
        return httpx.Response(200, json={
            "protocol_version": "1", "processing_window_size": 1,
            "max_concurrent_requests": 1, "tasks": {},
        })
    result = await health_check(profile(), transport=httpx.MockTransport(handler))
    assert seen[0].url.path == "/health"
    assert result["protocol_version"] == "1"
```

Add a `/file_parse` test that asserts multipart upload, `return_md`, `return_middle_json`, `return_content_list`, and `response_format_zip`, then returns a minimal ZIP containing `_content_list.json` and `_middle.json`. Add 401, invalid ZIP, and empty-structure cases.

- [ ] **Step 2: Run and verify failure**

Run: `pytest tests/test_mineru_client.py -q`

Expected: FAIL because `health_check()` and transport injection are missing.

- [ ] **Step 3: Implement the official client boundary**

Add:

```python
async def health_check(profile: dict, *, transport=None) -> dict:
    url = profile["base_url"].rstrip("/") + "/health"
    headers = {"Authorization": f"Bearer {profile['api_key']}"} if profile.get("api_key") else {}
    async with httpx.AsyncClient(
        timeout=float(profile.get("timeout") or 60), transport=transport, trust_env=False,
    ) as client:
        response = await client.get(url, headers=headers)
    response.raise_for_status()
    payload = response.json()
    required = {"protocol_version", "processing_window_size", "max_concurrent_requests"}
    if not isinstance(payload, dict) or not required.issubset(payload):
        raise MinerUError("MinerU /health 返回缺少协议能力字段")
    return payload
```

Change `parse_document()` to accept the same keyword-only `transport` argument, pass it to `httpx.AsyncClient`, and keep its existing `DocumentIR` return type.

Use the service root verbatim, Bearer auth only when a key is configured, `trust_env=False`, and safe truncated errors. Keep `_safe_extract()` path traversal protection. Remove the unconditional `hybrid-http-client` request fields unless the profile explicitly selects that backend; then pass only the configured `server_url` as the advanced MinerU option.

- [ ] **Step 4: Run MinerU tests**

Run: `pytest tests/test_mineru_client.py tests/test_enterprise_pipeline.py::test_mineru_table_html_is_normalized_to_grid -q`

Expected: PASS.

- [ ] **Step 5: Commit the MinerU client**

```bash
git add core/mineru_client.py tests/test_mineru_client.py
git commit -m "feat: test MinerU through official service endpoints"
```

### Task 4: PaddleOCR-VL full-pipeline client

**Files:**
- Create: `core/paddleocr_vl_client.py`
- Modify: `core/ocr_adapters.py`
- Create: `tests/test_paddleocr_vl_client.py`

- [ ] **Step 1: Write failing client tests**

Cover request and result normalization:

```python
async def test_layout_parsing_posts_base64_image_to_pipeline():
    captured = {}
    async def handler(request):
        captured["path"] = request.url.path
        captured["json"] = json.loads(request.content)
        return httpx.Response(200, json={"errorCode": 0, "result": {
            "layoutParsingResults": [{
                "prunedResult": {"parsing_res_list": [{"block_label": "text", "block_content": "Pump"}]},
                "markdown": {"text": "Pump", "images": None},
            }]
        }})
    result = await parse_image(b"png", profile(), transport=httpx.MockTransport(handler))
    assert captured["path"] == "/layout-parsing"
    assert captured["json"]["fileType"] == 1
    assert base64.b64decode(captured["json"]["file"]) == b"png"
    assert result["markdown"] == "Pump"
```

Also assert that a `/v1` base URL raises a Chinese protocol-mismatch error before any request, nonzero `errorCode` fails, and an empty `layoutParsingResults` fails.

- [ ] **Step 2: Run and verify failure**

Run: `pytest tests/test_paddleocr_vl_client.py -q`

Expected: FAIL because the module does not exist.

- [ ] **Step 3: Implement the full-pipeline client**

Define `PaddleOCRVLError`, `validate_profile(profile)`, and `parse_image(image, profile, transport=None)`. Post JSON to `/layout-parsing` with `file`, `fileType: 1`, `visualize: false`, and official camelCase options only when configured. Normalize output to:

```python
{
    "markdown": str,
    "blocks": list,
    "pages": list,
    "raw_summary": {"page_count": int, "block_count": int},
}
```

Do not store returned visualization images during a connection test.

- [ ] **Step 4: Delegate the existing adapter**

Replace `paddle_region()`'s generic OpenAI prompts with a call to `parse_image()`. Convert normalized text/table/chart blocks into the existing `{"task", "data", "raw"}` shape so `document_pipeline.py` can remain compatible until Task 8.

- [ ] **Step 5: Run focused tests**

Run: `pytest tests/test_paddleocr_vl_client.py tests/test_enterprise_pipeline.py -q`

Expected: PASS.

- [ ] **Step 6: Commit the PaddleOCR-VL client**

```bash
git add core/paddleocr_vl_client.py core/ocr_adapters.py tests/test_paddleocr_vl_client.py tests/test_enterprise_pipeline.py
git commit -m "feat: use PaddleOCR-VL full pipeline protocol"
```

### Task 5: Unlimited-OCR vLLM and SGLang clients

**Files:**
- Create: `core/unlimited_ocr_client.py`
- Modify: `core/ocr_adapters.py`
- Modify: `core/llm_client.py`
- Create: `tests/test_unlimited_ocr_client.py`

- [ ] **Step 1: Write failing vLLM recipe tests**

Assert exact official request semantics:

```python
def test_vllm_single_page_uses_required_decode_recipe():
    payload = build_vllm_payload([b"png"], model="baidu/Unlimited-OCR")
    text = payload["messages"][0]["content"][0]["text"]
    assert text.startswith("<image>")
    assert payload["skip_special_tokens"] is False
    assert payload["vllm_xargs"] == {"ngram_size": 35, "window_size": 128}

def test_vllm_multi_page_uses_long_window():
    payload = build_vllm_payload([b"a", b"b"], model="Unlimited-OCR")
    assert payload["vllm_xargs"]["window_size"] == 1024
```

Add response cleanup coverage for `<|ref|>text<|/ref|><|det|>[[1,2,3,4]]<|/det|>`.

- [ ] **Step 2: Write failing SGLang and SSE tests**

Call `build_sglang_payload([b"png"], "Unlimited-OCR", processor_string="serialized-processor")`. Assert `images_config.image_mode` is `gundam` for one image and `base` for multiple images, `custom_params` uses the correct window, `custom_logit_processor` equals the supplied string, and SSE `data:` deltas concatenate until `[DONE]`.

- [ ] **Step 3: Run and verify failure**

Run: `pytest tests/test_unlimited_ocr_client.py -q`

Expected: FAIL because the module does not exist.

- [ ] **Step 4: Implement pure request builders and cleanup**

Add:

```python
def _image_parts(images: list[bytes]) -> list[dict]:
    return [{"type": "image_url", "image_url": {
        "url": "data:image/png;base64," + base64.b64encode(image).decode("ascii")
    }} for image in images]

def build_vllm_payload(images: list[bytes], model: str) -> dict:
    return {
        "model": model,
        "messages": [{"role": "user", "content": [
            {"type": "text", "text": "<image>" +
             ("document parsing." if len(images) == 1 else "Multi page parsing.")},
            *_image_parts(images),
        ]}],
        "temperature": 0, "skip_special_tokens": False,
        "vllm_xargs": {"ngram_size": 35, "window_size": 128 if len(images) == 1 else 1024},
    }

def _official_sglang_processor() -> str:
    try:
        from sglang.srt.sampling.custom_logit_processor import DeepseekOCRNoRepeatNGramLogitProcessor
    except ImportError as err:
        raise UnlimitedOCRError(
            "SGLang 模式需要安装 Unlimited-OCR 官方仓库匹配的 SGLang 客户端 wheel；"
            "也可以把部署引擎切换为 vLLM"
        ) from err
    return DeepseekOCRNoRepeatNGramLogitProcessor.to_str()

def build_sglang_payload(images: list[bytes], model: str,
                         processor_string: str | None = None) -> dict:
    return {
        "model": model,
        "messages": [{"role": "user", "content": [
            {"type": "text", "text": "document parsing." if len(images) == 1 else "Multi page parsing."},
            *_image_parts(images),
        ]}],
        "temperature": 0, "skip_special_tokens": False,
        "images_config": {"image_mode": "gundam" if len(images) == 1 else "base"},
        "custom_logit_processor": processor_string or _official_sglang_processor(),
        "custom_params": {"ngram_size": 35, "window_size": 128 if len(images) == 1 else 1024},
        "stream": True,
    }

def parse_sse_lines(lines: Iterable[str]) -> str:
    chunks = []
    for line in lines:
        if not line.startswith("data: "):
            continue
        data = line[6:]
        if data == "[DONE]":
            break
        chunks.append(json.loads(data)["choices"][0].get("delta", {}).get("content", ""))
    return "".join(chunks)

def clean_grounding(text: str) -> str:
    text = re.sub(r"<\|det\|>.*?<\|/det\|>", "", text, flags=re.S)
    return re.sub(r"<\|/?ref\|>", "", text).strip()
```

Keep the vLLM path dependency-free. For SGLang, import the processor lazily so vLLM deployments do not require SGLang. If the official SGLang client wheel is absent, raise a Chinese configuration error that tells the administrator to install the Unlimited-OCR repository's matching wheel or select vLLM; do not silently omit the processor.

- [ ] **Step 5: Implement async HTTP execution**

Add `parse_pages(images, profile, transport=None)`. For vLLM, post to `/chat/completions` under a normalized `/v1` base and accept a standard completion response. For SGLang, request streaming, collect `lines = [line async for line in response.aiter_lines()]`, then pass those lines to `parse_sse_lines(lines)`. Return:

```python
{"text": clean_grounding(raw), "raw": raw, "pages": len(images),
 "mode": "gundam" if len(images) == 1 else "base", "engine": profile["engine"]}
```

- [ ] **Step 6: Replace the old adapter implementation**

Make `ocr_adapters.unlimited_pages()` delegate to `parse_pages()`. Remove its generic `_chat()` path for Unlimited-OCR. Update `LLMClient.ocr_extract()` to call `unlimited_pages([image_bytes], cfg)` when the canonical Unlimited profile is enabled; retain `vision_extract()` only for the general-vision path. Import the adapter inside the method to avoid a module import cycle.

- [ ] **Step 7: Run focused tests**

Run: `pytest tests/test_unlimited_ocr_client.py tests/test_enterprise_pipeline.py -q`

Expected: PASS.

- [ ] **Step 8: Commit the Unlimited-OCR client**

```bash
git add core/unlimited_ocr_client.py core/ocr_adapters.py core/llm_client.py tests/test_unlimited_ocr_client.py tests/test_enterprise_pipeline.py
git commit -m "feat: call Unlimited OCR with official recipes"
```

### Task 6: Unified capability runner and administrator API

**Files:**
- Create: `core/service_capability_tests.py`
- Modify: `app.py:430-790`
- Create: `tests/test_service_capability_tests.py`
- Modify: `tests/test_admin_model_config.py`
- Modify: `tests/test_model_profiles.py`

- [ ] **Step 1: Write failing capability-result tests**

Define the required result shape in tests:

```python
def test_capability_result_public_shape():
    result = CapabilityResult(True, "connected", "mineru", "health", 25, "协议 1", "")
    assert result.to_public() == {
        "ok": True, "status": "connected", "service": "mineru",
        "capability": "health", "latency_ms": 25,
        "summary": "协议 1", "error": "",
    }
```

Mock each client and verify the dispatcher calls: OpenAI translation/vision, MinerU health/parse, Paddle layout, Unlimited single/multi. The fingerprint-store tests from Task 2 remain responsible for aggregating multiple capability results into `connected`, `partial`, or `failed` card status.

- [ ] **Step 2: Write failing API tests**

Test `POST /api/admin/service-test/{service}/{capability}` for administrator authorization, unknown combinations, unsaved form values, masked response, and metadata recording. Verify the saved active base URL is unchanged after testing a different unsaved URL.

- [ ] **Step 3: Run and verify failure**

Run: `pytest tests/test_service_capability_tests.py tests/test_admin_model_config.py tests/test_model_profiles.py -q`

Expected: FAIL because the runner and route do not exist.

- [ ] **Step 4: Implement the capability runner**

Create a frozen dataclass:

```python
@dataclass(frozen=True)
class CapabilityResult:
    ok: bool
    status: str
    service: str
    capability: str
    latency_ms: int
    summary: str = ""
    error: str = ""
```

Implement `run_capability(service, capability, cfg)` with an allowlist and `time.monotonic()`. Reuse the current translation schema checks from `admin_test_profile()` rather than weakening them. Add a general-vision test using the built-in image and a small drawn table; require the known English phrase and a nonempty grid.

- [ ] **Step 5: Add the new API and safe status views**

Resolve form values without saving them, invoke the runner, map the service/capability pair to its canonical profile role, call `config_store.record_service_test(role, capability, profile, result)`, and return the public result plus masked form config. Add `service_statuses` to `/api/admin/config` by matching saved profiles against recorded fingerprints and aggregating required capabilities.

Update `/api/admin/models` to read the submitted `translation_model` gateway profile, fetch its OpenAI model list without saving, and return the same list for translation and general-vision selectors. Make `_resolve()` choose URL normalization by role: OpenAI roles gain `/v1` when the URL has no path; MinerU and Paddle service roots never gain `/v1`; Unlimited gains `/v1` only for its vLLM/SGLang completion endpoint.

Update `_page_ctx()`, `_model_status()`, and `_ocr_status()` so the sidebar derives its translation and OCR summaries from canonical profiles plus `service_test_view()` rather than stale legacy connection flags.

Keep `/api/admin/test`, `/api/admin/test-ocr`, and `/api/admin/profile-test/{role}` as compatibility wrappers that call the new runner. Mark them deprecated in comments; do not delete them in this change.

- [ ] **Step 6: Run focused tests**

Run: `pytest tests/test_service_capability_tests.py tests/test_admin_model_config.py tests/test_model_profiles.py -q`

Expected: PASS.

- [ ] **Step 7: Commit the capability API**

```bash
git add core/service_capability_tests.py app.py tests/test_service_capability_tests.py tests/test_admin_model_config.py tests/test_model_profiles.py
git commit -m "feat: add per-service capability tests"
```

### Task 7: Administrator service-card interface

**Files:**
- Modify: `web/templates/admin.html:1-280`
- Create: `web/static/admin_models.js`
- Modify: `web/static/app.css`
- Modify: `tests/test_admin_model_config.py`

- [ ] **Step 1: Write failing rendered-page assertions**

Request `/admin` as an administrator and assert the page contains these stable hooks and does not contain the old single-backend selector:

```python
assert 'data-service="openai"' in html
assert 'data-service="mineru"' in html
assert 'data-service="paddleocr-vl"' in html
assert 'data-service="unlimited-ocr"' in html
assert 'id="test-all-services"' in html
assert 'id="ocr_backend"' not in html
```

Assert the explanatory copy includes “完整产线服务，不是底层 /v1 推理地址” and “失败时使用通用视觉模型兜底”.

- [ ] **Step 2: Run and verify failure**

Run: `pytest tests/test_admin_model_config.py -q`

Expected: FAIL against the current generic profile grid.

- [ ] **Step 3: Replace the model section with four cards**

Keep unrelated terminology, LDAP, document, and audit sections unchanged. Add semantic card markup with:

- status badge and detail area;
- enable checkbox;
- only the fields defined in the spec;
- `<details>` for timeout, concurrency, role overrides, and MinerU remote VLM;
- one button per real capability;
- a top “测试全部已启用服务” action.

Do not duplicate API keys for inherited OpenAI roles.

- [ ] **Step 4: Move model JavaScript into a focused file**

Load `/static/admin_models.js` from the template. The module must expose no globals except its initializer, serialize masked/blank keys safely, disable only the button currently testing, render `connected/partial/failed/unverified`, and show test time plus latency.

Use a declarative map:

```javascript
const TESTS = {
  translation: ["openai", "translation"],
  vision: ["openai", "vision"],
  mineruHealth: ["mineru", "health"],
  mineruParse: ["mineru", "parse"],
  paddleLayout: ["paddleocr-vl", "layout"],
  unlimitedSingle: ["unlimited-ocr", "single"],
  unlimitedMulti: ["unlimited-ocr", "multi"],
};
```

The “test all” action runs sequentially to avoid overloading internal GPUs and updates each card as results arrive.

- [ ] **Step 5: Add responsive status and warning styles**

Add `.service-overview`, `.service-card`, `.service-status`, `.service-status.partial`, `.service-warning`, and responsive two-column rules. Reuse theme variables; do not add inline colors that break dark mode.

- [ ] **Step 6: Run page/API tests and inspect manually**

Run: `pytest tests/test_admin_model_config.py tests/test_model_profiles.py -q`

Expected: PASS.

Start the app in mock mode and inspect `/admin` in light and dark themes. Expected: all four cards are readable at desktop and narrow widths; unrelated admin tools still work.

- [ ] **Step 7: Commit the interface**

```bash
git add web/templates/admin.html web/static/admin_models.js web/static/app.css tests/test_admin_model_config.py
git commit -m "feat: clarify administrator model service configuration"
```

### Task 8: Structured fallback events and explicit progress warnings

**Files:**
- Modify: `core/document_ir.py`
- Modify: `core/document_pipeline.py`
- Modify: `core/document_export.py`
- Modify: `tests/test_enterprise_pipeline.py`

- [ ] **Step 1: Write failing serialization tests**

Add a dataclass contract:

```python
event = FallbackEvent(
    service="mineru", fallback="pymupdf", pages=[1], blocks=[],
    occurred_at="2026-07-15T00:00:00+00:00",
    message="MinerU 调用失败，已改用 PyMuPDF 基础解析",
    error="连接超时", review_required=True,
)
ir = DocumentIR("pymupdf-fallback", "1", "hash", 1, fallback_events=[event])
restored = DocumentIR.from_dict(ir.to_dict())
assert restored.fallback_events[0].service == "mineru"
```

Add pipeline tests with mocked failures asserting the exact progress stage and fallback event for MinerU → PyMuPDF, PaddleOCR-VL → existing structure, Unlimited-OCR → general vision, and vision review → preserved translation warning.

- [ ] **Step 2: Run and verify failure**

Run: `pytest tests/test_enterprise_pipeline.py -q`

Expected: FAIL because structured events and Qwen OCR fallback are missing.

- [ ] **Step 3: Add the fallback event model**

Define `FallbackEvent` in `core/document_ir.py` and add `fallback_events: list[FallbackEvent]` to `DocumentIR`. Make `from_dict()` backward compatible when the field is absent.

- [ ] **Step 4: Emit visible events without changing ProgressCb**

Add a helper in `document_pipeline.py`:

```python
async def _record_fallback(ir, progress, *, service, fallback, pages, blocks,
                           message, error, review_required=True):
    detail = safe_error(error)
    ir.fallback_events.append(FallbackEvent(
        service=service,
        fallback=fallback,
        pages=sorted(set(int(page) for page in pages)),
        blocks=sorted(set(str(block) for block in blocks)),
        occurred_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
        message=message,
        error=detail,
        review_required=review_required,
    ))
    ir.warnings.append(f"{message}：{detail}" if detail else message)
    await _report(progress, message, 0, 0)
```

Truncate and sanitize errors. Keep the `(stage, done, total)` callback contract unchanged.

- [ ] **Step 5: Implement the approved fallback chain**

- MinerU exception: call `_legacy_ir()`, record `mineru → pymupdf`.
- Paddle exception per block: keep current structure, record affected page/block once per failing call.
- Unlimited exception per page group: call `llm.vision_extract()` for each image, add recovered blocks, and record `unlimited_ocr → general_vision_model`.
- General-vision fallback failure: keep an empty/untranslated scan warning and record that no further fallback succeeded.
- Visual review exception: preserve recognized labels/translation and record a review warning.

- [ ] **Step 6: Render document-level warnings**

At the top of `render_html()`, render one `.warning` block per fallback event using only its safe message, affected pages, and review flag.

- [ ] **Step 7: Run focused pipeline tests**

Run: `pytest tests/test_enterprise_pipeline.py -q`

Expected: PASS.

- [ ] **Step 8: Commit fallback events**

```bash
git add core/document_ir.py core/document_pipeline.py core/document_export.py tests/test_enterprise_pipeline.py
git commit -m "feat: report document service fallbacks"
```

### Task 9: Quality report, task API, and user-visible completion warnings

**Files:**
- Modify: `worker.py:300-425`
- Modify: `document_api.py:545-575`
- Modify: `web/static/library.js`
- Modify: `web/static/library_reader.js`
- Modify: `tests/test_docx_library.py`

- [ ] **Step 1: Write failing worker and API tests**

Run a PDF translation with a prepared `DocumentIR` containing fallback events. Assert:

```python
report = json.loads((version_dir / "quality-report.json").read_text())
assert report["fallback_events"][0]["service"] == "mineru"
assert version.stats["fallback_count"] == 1
assert version.stats["fallback_services"] == ["mineru"]
assert api_version["stats"]["fallback_count"] == 1
assert api_version["stats"]["fallback_messages"][0].startswith("MinerU 调用失败")
```

Also verify the public API omits raw error strings longer than the safe summary and never returns source content or API keys.

- [ ] **Step 2: Run and verify failure**

Run: `pytest tests/test_docx_library.py -q`

Expected: FAIL because the PDF worker does not write a quality report or publish fallback stats.

- [ ] **Step 3: Write the PDF quality report atomically**

After translating and before publishing the version, write:

```python
quality_report = {
    "status": "warning" if translated.fallback_events else "pass",
    "fallback_events": [asdict(event) for event in translated.fallback_events],
    "warning_count": len(translated.warnings) + sum(len(b.warnings) for b in translated.blocks),
}
_atomic_json(out_dir / "quality-report.json", quality_report)
```

Merge safe fallback counts, services, and messages into `stats`; include `"quality_report_path": str(report_path)` in the worker's internal task result while keeping filesystem paths out of the public version API.

- [ ] **Step 4: Expose safe fallback summaries**

Allow only `fallback_count`, unique `fallback_services`, and at most 20 `fallback_messages` of 240 characters each through `_version()`. Do not expose technical stack traces.

- [ ] **Step 5: Show warnings in the library and reader**

In `library.js`, when a completed task/version has fallbacks, show a warning message instead of a plain success message. In `library_reader.js`, render a document-level warning banner before blocks. Escape every value with the existing `esc()` helper.

- [ ] **Step 6: Run focused tests**

Run: `pytest tests/test_docx_library.py tests/test_enterprise_pipeline.py -q`

Expected: PASS.

- [ ] **Step 7: Commit report and UI warnings**

```bash
git add worker.py document_api.py web/static/library.js web/static/library_reader.js tests/test_docx_library.py
git commit -m "feat: publish fallback warnings in document results"
```

### Task 10: Cleanup, documentation, and full regression verification

**Files:**
- Modify: `.gitignore`
- Modify: `AGENTS.md`
- Modify: `.env.example`
- Modify: `tests/test_production.py` only if new environment names require allowlist/packaging coverage

- [ ] **Step 1: Ignore visual-companion artifacts**

Add exactly:

```gitignore
.superpowers/
```

Verify the existing mockup files disappear from `git status` without deleting them.

- [ ] **Step 2: Document runtime configuration fields**

Update `AGENTS.md` and `.env.example` with:

- `UNLIMITED_OCR_ENGINE=vllm|sglang`;
- PaddleOCR-VL URL is the full service root and must not end in `/v1`;
- MinerU URL is the `mineru-api` root;
- `service_test_results` is non-business runtime metadata inside existing `data/config.json`, so no new runtime directory is added;
- fallback messages use the existing progress callback signature.

- [ ] **Step 3: Run static and focused checks**

Run:

```bash
python -m compileall -q app.py config.py config_store.py core worker.py
pytest tests/test_admin_model_config.py tests/test_model_profiles.py \
  tests/test_mineru_client.py tests/test_paddleocr_vl_client.py \
  tests/test_unlimited_ocr_client.py tests/test_service_capability_tests.py \
  tests/test_enterprise_pipeline.py tests/test_docx_library.py -q
```

Expected: compilation exits 0 and all focused tests pass.

- [ ] **Step 4: Run the complete test suite**

Run: `pytest -q`

Expected: all tests pass. If failures predate this branch, record the exact test names and verify none touch files changed by this plan before proceeding.

- [ ] **Step 5: Run the project core assertions**

In mock mode:

1. Start `uvicorn app:app --port 8000`.
2. Upload `samples/sample_input.xlsx`; verify B-column row alignment, blank rows, and repeated terms.
3. Verify `/admin` rejects a non-admin, loads for an administrator, masks every API key, and preserves stored keys when the mask/blank is saved.
4. Exercise each service card against a local mock endpoint and verify the outgoing protocol captured by the mock.
5. Run a sample PDF with forced MinerU and Unlimited failures; verify the live stage says which fallback is being used and `quality-report.json` contains both events.

Expected: every assertion passes and no sample content reaches a public endpoint.

- [ ] **Step 6: Perform Docker verification only where supported**

On a Linux server with Docker available, run: `docker compose up -d --build`

Expected: health and readiness succeed, the administrator page loads, and runtime configuration persists in the existing `data/` volume. Skip locally when Docker/Linux is unavailable and state that explicitly in the handoff.

- [ ] **Step 7: Commit documentation and cleanup**

```bash
git add .gitignore AGENTS.md .env.example tests/test_production.py
git commit -m "docs: document model service protocols and fallbacks"
```

- [ ] **Step 8: Review the final diff**

Run:

```bash
git status --short
git diff --check HEAD~10..HEAD
git log --oneline -10
```

Expected: no unintended files are staged; pre-existing unrelated edits remain untouched; no `.superpowers/`, `data/`, `.env`, API key, or document output is committed.
