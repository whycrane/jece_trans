# MinerU + 多模态模型快速上线 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Replace the four-model document workflow with a MinerU-first, single multimodal-model translation pipeline while retaining Excel and all required deliverables.

**Architecture:** PDFs are parsed once by MinerU into `DocumentIR`; missing or unavailable pages are rendered and read by the same `translation_model`, then every block is translated through the existing protected-token translation boundary. DOCX, TXT, and Markdown build a local `DocumentIR` and share the translation/export/package path; Excel retains stable cell IDs and workbook checks but no longer performs domain planning or memory writes.

**Tech Stack:** FastAPI, SQLAlchemy, PyMuPDF, python-docx/openpyxl, OpenAI-compatible `httpx` client, Jinja2, pytest.

---

## File structure

- `config.py`, `config_store.py`, `core/model_profiles.py`: reduce active runtime roles to `mineru_api` and a vision-capable `translation_model`; preserve legacy config keys as inert data.
- `core/llm_client.py`, `core/service_capability_tests.py`, `app.py`, `web/templates/admin.html`, `web/static/admin_models.js`: use the same model profile for text and image requests, test both capabilities, and show only two services in the administrator UI.
- `core/document_pipeline.py`: remove source fusion, OCR adapters, enhancement and adjudication; implement MinerU parsing and page-scoped visual fallback.
- `core/local_document_ir.py` (new): convert DOCX/TXT/Markdown into the common `DocumentIR` contract without an OCR service.
- `document_store.py`, `document_api.py`, `worker.py`: accept all requested document suffixes and run all types through one translation/export/package flow.
- `core/engineering_excel_translator.py`, `engineering_excel_api.py`, `worker.py`, `web/templates/engineering_excel.html`: retain structural Excel translation while removing domain selection, term-memory persistence and render smoke checks.
- `tests/`: replace four-model assertions with two-service configuration, PDF fallback, local-document, Excel alignment and end-to-end artifact tests.

### Task 1: Make the administrator configuration a two-service contract

**Files:**

- Modify: `config.py:79-136`
- Modify: `config_store.py:18-45`, `config_store.py:592-684`
- Modify: `core/model_profiles.py:14-65`
- Modify: `core/llm_client.py:235-288`
- Modify: `core/service_capability_tests.py`
- Modify: `app.py:452-515`, `app.py:808-850`
- Modify: `web/templates/admin.html`
- Modify: `web/static/admin_models.js`
- Test: `tests/test_admin_model_config.py`

- [ ] **Step 1: Write the failing configuration and capability tests.**

  Add tests proving that only MinerU and `translation_model` have required capabilities, and that the latter requires both translation and vision checks:

  ```python
  def test_fast_path_requires_only_mineru_and_multimodal_translation(tmp_path, monkeypatch):
      _use_store(tmp_path, monkeypatch)
      assert config_store._REQUIRED_CAPABILITIES == {
          "mineru_api": ("health", "parse"),
          "translation_model": ("translation", "vision"),
      }

  def test_translation_profile_runs_text_and_vision_tests():
      assert app_module._profile_test_pairs("translation_model", {}) == [
          ("openai", "translation"), ("openai", "vision"),
      ]
  ```

  Add a client test that sets different `general_vision_model` and `translation_model` values, calls `vision_extract`, and asserts the request uses `translation_model`.

- [ ] **Step 2: Run the focused test file and verify the old contract fails.**

  Run: `python -m pytest tests/test_admin_model_config.py -q`

  Expected: at least the two new tests fail because the current required role map still includes Unlimited-OCR, PaddleOCR-VL and a separate visual profile.

- [ ] **Step 3: Implement the two-service contract.**

  Seed only active profiles and make `translation_model` the visual lookup target:

  ```python
  # config.py
  "model_profiles": {
      "mineru_api": {
          "enabled": _bool("MINERU_ENABLED", False),
          "base_url": os.getenv("MINERU_API_URL", ""),
          "api_key": os.getenv("MINERU_API_KEY", ""),
          "model": "",
          "backend": os.getenv("MINERU_BACKEND", "service-default"),
      },
      "translation_model": {
          "enabled": True,
          "base_url": os.getenv("LLM_BASE_URL", ""),
          "api_key": os.getenv("LLM_API_KEY", ""),
          "model": os.getenv("LLM_MODEL", ""),
      },
  }

  # config_store.py
  _REQUIRED_CAPABILITIES = {
      "mineru_api": ("health", "parse"),
      "translation_model": ("translation", "vision"),
  }

  # core/llm_client.py
  _, profile = resolve_profile("translation_model", cfg)
  call_cfg = {**cfg, **profile, "temperature": 0.0, "json_mode": False}
  ```

  Keep `_migrate_legacy` and key masking, but stop deriving active roles from `general_vision_model`, `unlimited_ocr`, `paddle_ocr_vl`, review profiles, or `four_model_workflow`. Restrict `_masked`, `_resolve`, `service_statuses`, `_PROFILE_TEST_MAPPING`, and the admin JavaScript role list to `mineru_api` and `translation_model`. Label the second card “多模态翻译模型（文本+视觉）”.

- [ ] **Step 4: Run configuration and capability tests.**

  Run: `python -m pytest tests/test_admin_model_config.py tests/test_model_profiles.py tests/test_service_capability_tests.py -q`

  Expected: PASS. Verify every public configuration response masks `api_key` with `********`.

- [ ] **Step 5: Commit the isolated configuration change.**

  ```bash
  git add config.py config_store.py core/model_profiles.py core/llm_client.py core/service_capability_tests.py app.py web/templates/admin.html web/static/admin_models.js tests/test_admin_model_config.py tests/test_model_profiles.py tests/test_service_capability_tests.py
  git commit -m "feat: reduce model configuration to MinerU and multimodal translation"
  ```

### Task 2: Replace four-model PDF parsing with MinerU plus page-scoped multimodal fallback

**Files:**

- Modify: `core/document_pipeline.py:1-340`
- Test: `tests/test_document_pipeline.py` (new)
- Modify: `tests/test_document_sources.py`
- Modify: `tests/test_document_fusion.py`
- Modify: `tests/test_document_adjudication.py`

- [ ] **Step 1: Write failing parser tests around the new public contract.**

  Create `tests/test_document_pipeline.py` with a one-page PDF fixture and these three cases:

  ```python
  async def test_mineru_result_is_locked_without_secondary_services(monkeypatch, tmp_path, pdf_path):
      async def parsed(*_args, **_kwargs):
          return DocumentIR("mineru", "test", "", 1, [PageIR(0, 200, 200)], [
              BlockIR("p0-b0", "paragraph", 0, 0, [0, 0, 1000, 200], source_content="Pump"),
          ])
      monkeypatch.setattr(pipeline, "parse_document", parsed)
      monkeypatch.setattr(pipeline.llm, "vision_extract", pytest.fail)
      ir = await pipeline.build_document_ir(pdf_path, tmp_path, "sha", {"use_mock": False})
      assert ir.parser_name == "mineru-vlm-fast"
      assert ir.blocks[0].locked is True
      assert not ir.fallback_events

  async def test_mineru_failure_reads_every_page_with_the_translation_model(monkeypatch, tmp_path, two_page_pdf):
      async def failed(*_args, **_kwargs): raise RuntimeError("offline")
      seen = []
      async def read(image, _cfg): seen.append(image); return "Pump P-101"
      monkeypatch.setattr(pipeline, "parse_document", failed)
      monkeypatch.setattr(pipeline.llm, "vision_extract", read)
      ir = await pipeline.build_document_ir(two_page_pdf, tmp_path, "sha", {})
      assert len(seen) == 2
      assert {event.service for event in ir.fallback_events} == {"MinerU"}

  async def test_only_missing_mineru_pages_are_rendered(monkeypatch, tmp_path, two_page_pdf):
      async def parsed(*_args, **_kwargs):
          return DocumentIR("mineru", "test", "", 2, [PageIR(0, 200, 200), PageIR(1, 200, 200)], [
              BlockIR("p0-b0", "paragraph", 0, 0, [0, 0, 1000, 200], source_content="Valve"),
          ])
      seen = []
      async def read(image, _cfg):
          seen.append(image)
          return "Pump P-101"
      monkeypatch.setattr(pipeline, "parse_document", parsed)
      monkeypatch.setattr(pipeline.llm, "vision_extract", read)
      ir = await pipeline.build_document_ir(two_page_pdf, tmp_path, "sha", {})
      assert len(seen) == 1
      assert any(block.page == 1 and block.source == "translation_model" for block in ir.blocks)
  ```

- [ ] **Step 2: Run the new parser test and verify it fails.**

  Run: `python -m pytest tests/test_document_pipeline.py -q`

  Expected: FAIL because `build_document_ir` currently starts `collect_primary_sources`, source fusion, enhancement and adjudication.

- [ ] **Step 3: Implement the single-source parser.**

  Replace the current imports and body of `build_document_ir` with this control flow:

  ```python
  MINERU_VLM_PIPELINE_VERSION = "mineru-vlm-fast:1"

  async def build_document_ir(src, out_dir, source_hash, cfg, progress=None, cancelled=lambda: False):
      await _report(progress, "解析文档…", 0, 1)
      page_info = await asyncio.to_thread(_page_info, src)
      try:
          ir = await parse_document(src, Path(out_dir) / "mineru", source_hash, cfg)
      except Exception as error:
          ir = _empty_ir(page_info, source_hash)
          _add_fallback(ir, "MinerU", "PDF 结构解析", "多模态模型整页读图", safe_exception_detail(error))
      missing = _missing_pages(ir, page_info.page_count)
      if missing:
          await _fill_pages_with_multimodal(ir, src, missing, cfg, progress, cancelled)
      if _missing_pages(ir, page_info.page_count):
          raise RuntimeError("MinerU 与多模态模型均未取得完整页面内容")
      for order, block in enumerate(sorted(ir.blocks, key=lambda value: (value.page, value.order))):
          block.order, block.locked = order, True
      ir.parser_name = "mineru-vlm-fast"
      ir.source_hash = source_hash
      ir.stage_versions = {"parser": MINERU_VLM_PIPELINE_VERSION}
      ir.save(Path(out_dir) / "locked_english_ir.json")
      return ir
  ```

  `_fill_pages_with_multimodal` must render only its `pages` argument at 300 DPI, create one normalized full-page paragraph block per nonempty response, and append `FallbackEvent("MinerU", "页面缺字", "多模态模型读图", "MinerU 页面缺少可用文字，已使用多模态模型读图", page=page)`. If the visual call returns an empty string, leave the page missing so the final completeness check fails. Remove runtime imports and calls to `document_sources`, `document_fusion`, `document_adjudication`, `ocr_adapters`, `paddle_region`, `unlimited_pages` and `vision_review`; do not remove historical modules or artifacts.

- [ ] **Step 4: Run the parser tests and affected legacy tests.**

  Run: `python -m pytest tests/test_document_pipeline.py tests/test_mineru_client.py tests/test_document_ir.py -q`

  Expected: PASS. Convert former source/fusion/adjudication tests into regression tests asserting they are no longer imported by `core.document_pipeline`.

- [ ] **Step 5: Commit the parser simplification.**

  ```bash
  git add core/document_pipeline.py tests/test_document_pipeline.py tests/test_document_sources.py tests/test_document_fusion.py tests/test_document_adjudication.py
  git commit -m "feat: use MinerU with multimodal page fallback for PDFs"
  ```

### Task 3: Give DOCX, TXT and Markdown the shared document IR and delivery path

**Files:**

- Create: `core/local_document_ir.py`
- Modify: `document_store.py:73-136`
- Modify: `document_api.py:194-269`, `document_api.py:389-420`, `document_api.py:545-720`
- Modify: `worker.py:346-605`
- Test: `tests/test_document_local_ir.py` (new)
- Test: `tests/test_document_package.py`
- Test: `tests/test_docx_library.py`

- [ ] **Step 1: Write failing local-document and upload tests.**

  Add tests that make a TXT and Markdown upload pass `store_document_upload`, and assert their result has paragraph blocks with stable IDs. For DOCX, use `scan_docx` fixture data and assert all visible text becomes ordered blocks. Add a package test that checks all four roles are present for a TXT source:

  ```python
  assert {item["role"] for item in manifest["artifacts"]} >= {
      "editable_docx", "reader_pdf", "bilingual_web", "package",
  }
  ```

- [ ] **Step 2: Run the local-document tests and verify the current implementation fails.**

  Run: `python -m pytest tests/test_document_local_ir.py tests/test_docx_library.py -q`

  Expected: FAIL because the library upload store currently rejects non-PDF/non-DOCX files and the worker has a DOCX-only special case.

- [ ] **Step 3: Implement `core/local_document_ir.py`.**

  Define a focused builder that uses no model service:

  ```python
  LOCAL_DOCUMENT_PIPELINE_VERSION = "local-document-ir:1"

  async def build_local_document_ir(src: Path, source_hash: str) -> DocumentIR:
      if src.suffix.lower() == ".docx":
          items = await asyncio.to_thread(scan_docx, src)
          texts = [item.text for item in items.items if item.text.strip()]
      else:
          texts = [part.strip() for part in src.read_text(encoding="utf-8").split("\n\n") if part.strip()]
      page = PageIR(0, 1000, max(1400, 60 * max(1, len(texts))))
      blocks = [BlockIR(f"local-b{index}", "paragraph", 0, index,
                        [40, 40 + index * 50, 960, 80 + index * 50],
                        source="local", source_content=text, locked=True,
                        coordinate_space="normalized")
                for index, text in enumerate(texts)]
      return DocumentIR("local-document", LOCAL_DOCUMENT_PIPELINE_VERSION, source_hash, 1, [page], blocks)
  ```

  Validate TXT/Markdown as UTF-8 and require the suffix to be `.txt` or `.md`; otherwise retain the current PDF and OOXML validation. Do not rely on the client MIME type. Use the local builder in `worker.run_document_task_async` for all non-PDF suffixes, then run the existing `translate_ir`, `export_editable_docx`, `export_reader_pdf`, `export_bilingual_web`, `build_package` and manifest verification steps. For non-PDF sources, publish the reader PDF as the Chinese PDF artifact instead of attempting a fixed-layout overlay.

- [ ] **Step 4: Update API versioning and download behavior.**

  Make `_provisional_signature` and `create_translation` choose `LOCAL_DOCUMENT_PIPELINE_VERSION` for `.docx`, `.txt`, and `.md`; remove the DOCX-only direct-file branch from reader and download routes so all suffixes use the verified package manifest. Ensure the legacy `/api/document` route either calls the same task path or is hidden from navigation; it must not create a different model workflow for the supported suffixes.

- [ ] **Step 5: Run shared export and document-library tests.**

  Run: `python -m pytest tests/test_document_local_ir.py tests/test_document_package.py tests/test_docx_library.py tests/test_storage_references.py tests/test_document_progress.py -q`

  Expected: PASS with PDF, DOCX, TXT and Markdown all producing a Chinese Word, Chinese PDF, bilingual web and ZIP package.

- [ ] **Step 6: Commit the common document delivery path.**

  ```bash
  git add core/local_document_ir.py document_store.py document_api.py worker.py tests/test_document_local_ir.py tests/test_document_package.py tests/test_docx_library.py
  git commit -m "feat: route every document type through the common delivery pipeline"
  ```

### Task 4: Simplify the persistent PDF task, package identity and user-facing progress

**Files:**

- Modify: `worker.py:35-605`, `worker.py:890-930`
- Modify: `document_api.py:194-269`
- Modify: `core/document_quality.py`
- Modify: `core/document_export.py`
- Test: `tests/test_enterprise_pipeline.py`
- Test: `tests/test_document_quality.py`
- Test: `tests/test_document_progress.py`

- [ ] **Step 1: Write failing worker regression tests.**

  Add tests that assert the document task fingerprint includes exactly `mineru_api` and `translation_model`, and that a fallback event produces this public stage text without leaking a URL or document text:

  ```python
  assert task.stage == "完成（1次 MinerU 兜底）"
  assert "http://" not in task.result["fallback_events"][0]["message"]
  assert "Pump P-101" not in task.result["fallback_events"][0]["message"]
  ```

- [ ] **Step 2: Run the worker regression tests and verify they fail.**

  Run: `python -m pytest tests/test_enterprise_pipeline.py tests/test_document_progress.py -q`

  Expected: FAIL because current fingerprints include Unlimited-OCR, PaddleOCR-VL and review roles and export progress includes image-specific four-model stages.

- [ ] **Step 3: Implement simplified task state and artifacts.**

  Replace `FOUR_MODEL_PIPELINE_VERSION` imports with `MINERU_VLM_PIPELINE_VERSION`; make `_parse_fingerprint` hash only MinerU profile inputs plus the pipeline version; make `_public_model_versions` return only nonempty MinerU and `translation_model` values. Preserve package manifest verification, protected-token quality checks, cancellation cleanup and atomic directory publication. Use these stages only:

  ```python
  "解析文档…"
  "多模态模型翻译…"
  "生成中文 Word/PDF/双语网页…"
  "核验并打包结果…"
  ```

  Keep `fallback_events` in `quality-report.json`, but set the public completion notice from the number of MinerU fallbacks rather than exposing exception detail. Retain failure semantics: an incomplete translation, failed placeholder validation, missing artifact, failed manifest, or two-service page failure is terminal and leaves no published result directory.

- [ ] **Step 4: Run worker, quality and package tests.**

  Run: `python -m pytest tests/test_enterprise_pipeline.py tests/test_document_quality.py tests/test_document_progress.py tests/test_document_package.py -q`

  Expected: PASS.

- [ ] **Step 5: Commit the worker and progress simplification.**

  ```bash
  git add worker.py document_api.py core/document_quality.py core/document_export.py tests/test_enterprise_pipeline.py tests/test_document_quality.py tests/test_document_progress.py
  git commit -m "feat: publish two-service document translation results"
  ```

### Task 5: Retain structural Excel translation without domain or term-memory services

**Files:**

- Modify: `core/engineering_excel_translator.py:1-800`
- Modify: `worker.py:681-889`
- Modify: `engineering_excel_api.py`
- Modify: `web/templates/engineering_excel.html`
- Modify: `web/static/engineering_excel.js`
- Test: `tests/test_engineering_excel.py`
- Test: `tests/test_engineering_context.py`

- [ ] **Step 1: Write failing simplified-Excel tests.**

  Add a fake service exposing only `translate_batch(items, glossary_prompt, cfg)` and tests asserting the stages are exactly parsing, translating, validating and generating. Preserve the existing assertions for formula count, merges, hidden sheets, styles, stable item IDs and retry-on-invalid-response behavior:

  ```python
  assert result.report["stages"] == ["解析工作簿", "翻译", "一致性校验", "生成文件"]
  assert result.report["domain"] == {}
  assert result.report["render_check"] == {"status": "skipped"}
  ```

- [ ] **Step 2: Run the focused Excel tests and verify they fail.**

  Run: `python -m pytest tests/test_engineering_excel.py tests/test_engineering_context.py -q`

  Expected: FAIL because the present translator calls domain detection, task term planning, term memory observation and render smoke checks.

- [ ] **Step 3: Replace the Excel orchestration with direct protected batch translation.**

  Keep `scan_workbook`, `workbook_snapshot`, `patch_workbook`, `protect_engineering_text`, `restore_engineering_text`, and response-ID validation. Replace `DefaultEngineeringServices` orchestration with a direct call that builds a glossary prompt and uses the configured `translation_model`:

  ```python
  async def _request_batch(items, protected, cfg):
      payload = {item.id: protected[item.id].text for item in items}
      prompt = build_glossary_prompt(list(payload.values()), load_glossary())
      values = await llm.translate_engineering_batch(payload, prompt, cfg=cfg)
      if set(values) != set(payload) or any(not value.strip() for value in values.values()):
          return {}, "模型返回的 ID 或空值校验失败"
      if any(not validate_placeholders(protected[item.id], values[item.id]) for item in items):
          return {}, "工程占位符校验失败"
      return values, None
  ```

  Retry a failed batch item-by-item, never write a failed source cell, and leave the report's `failed_cells` populated. Remove `DomainProfile`, `TaskTermPlan`, `term_memory`, `async_render_smoke_check`, domain override and term observation imports/calls. In the worker, remove domain-override validation, render directory creation and domain result fields; retain task cancellation, report publishing and source/output controlled paths. Remove the domain selector from the engineering Excel page and request body.

- [ ] **Step 4: Run Excel translation and API tests.**

  Run: `python -m pytest tests/test_engineering_excel.py tests/test_engineering_excel_api.py tests/test_ooxml_excel.py -q`

  Expected: PASS, including unchanged workbook snapshots and aligned cell IDs.

- [ ] **Step 5: Commit the Excel fast path.**

  ```bash
  git add core/engineering_excel_translator.py worker.py engineering_excel_api.py web/templates/engineering_excel.html web/static/engineering_excel.js tests/test_engineering_excel.py tests/test_engineering_excel_api.py tests/test_engineering_context.py
  git commit -m "feat: simplify engineering Excel translation"
  ```

### Task 6: Disconnect the retired workflow controls and update project documentation

**Files:**

- Modify: `app.py:36`, `app.py:646-760`
- Modify: `config_store.py:357-591`, `config_store.py:662-684`
- Modify: `web/templates/admin.html`
- Modify: `web/static/admin_models.js`
- Modify: `README.md`
- Modify: `AGENTS.md`
- Test: `tests/test_admin_model_config.py`
- Test: `tests/test_production.py`
- Test: `tests/test_production_acceptance.py`

- [ ] **Step 1: Write failing absence/compatibility tests.**

  Add tests that assert the admin configuration response has no `production_acceptance` or `four_model_workflow` controls, and that POST requests to the retired production-acceptance, workflow-activation and component-rollback endpoints return 404. Add a migration test asserting old `config.json` fields still load without throwing and are omitted from the public response.

- [ ] **Step 2: Run the tests and verify current behavior fails.**

  Run: `python -m pytest tests/test_admin_model_config.py tests/test_production.py tests/test_production_acceptance.py -q`

  Expected: FAIL because the routes and workflow activation gates are currently registered.

- [ ] **Step 3: Remove only active references to retired services.**

  Remove production-acceptance imports, endpoints and workflow activation/rollback calls from `app.py`; remove required-service and activation checks from `config_store.py`; remove the corresponding UI controls. Preserve generic configuration migration and stored historical keys, but make `workflow_fingerprint` reflect the two active service profiles and `MINERU_VLM_PIPELINE_VERSION` only. Do not delete historical data directories or existing translation versions.

  Update README and AGENTS.md to document the final flow:

  ```text
  PDF: MinerU -> multimodal translation; missing/failed pages -> multimodal page read.
  DOCX/TXT/MD: local structure -> multimodal translation.
  Excel: protected stable-ID batches -> multimodal translation.
  ```

- [ ] **Step 4: Run retired-workflow and documentation regression tests.**

  Run: `python -m pytest tests/test_admin_model_config.py tests/test_production.py tests/test_production_acceptance.py tests/test_dockpilot_packaging.py -q`

  Expected: PASS after replacing production tests with compatibility tests for the simplified configuration.

- [ ] **Step 5: Commit the removal and documentation update.**

  ```bash
  git add app.py config_store.py web/templates/admin.html web/static/admin_models.js README.md AGENTS.md tests/test_admin_model_config.py tests/test_production.py tests/test_production_acceptance.py tests/test_dockpilot_packaging.py
  git commit -m "chore: retire four-model workflow controls"
  ```

### Task 7: Execute the release verification matrix

**Files:**

- Modify only if failures expose a defect in the preceding tasks.
- Test: complete Python and JavaScript suite

- [ ] **Step 1: Run static checks.**

  Run: `python -m compileall -q .`

  Expected: exit code 0.

- [ ] **Step 2: Run the complete test suite.**

  Run: `python -m pytest -q`

  Expected: PASS with no access to a real model endpoint.

- [ ] **Step 3: Run the JavaScript tests when Node is available.**

  Run: `npm test -- --runInBand`

  Expected: PASS. If the repository has no npm test script, record the exact absence and run `node --test tests/js/*.js` instead.

- [ ] **Step 4: Inspect the deliverables created by the integration fixture.**

  Run: `find data/outputs -path '*package*' -o -path '*bilingual-web*' | sed -n '1,80p'`

  Expected: each successful fixture version has a ZIP manifest, bilingual web directory, translated DOCX and Chinese PDF. Do not commit files under `data/`.

- [ ] **Step 5: Commit only corrective changes found during final verification.**

  ```bash
  git status --short
  git add -u
  git commit -m "fix: complete MinerU multimodal fast-path verification"
  ```
