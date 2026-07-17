# JCEC ProTrans 全面正确性与安全加固 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 修复审计确认的安全泄露、PDF 漏文/错位、质量门禁、缓存一致性、任务幂等和权限问题，并用回归测试验证。

**Architecture:** 先在核心库建立受信资产和输入边界，再修复四模型 IR 的配置传递、来源融合和坐标空间；随后收紧翻译/验收发布门禁；最后统一任务权限、缓存、配置和生命周期。保留现有 `DocumentIR`、版本目录和数据库模型，避免无关重构。

**Tech Stack:** Python 3.12/3.14、FastAPI、SQLAlchemy、PyMuPDF、openpyxl、pytest、Redis/RQ（可选）。

---

### Task 1: 资产路径、ZIP 与 Excel 输入安全

**Files:**
- Modify: `core/document_images.py:80-83`
- Modify: `core/document_export.py:199-212`
- Modify: `core/mineru_client.py:135-146`
- Modify: `core/excel_translator.py:43,90-95`
- Modify: `app.py:259-265`
- Modify: `auth.py:114-121`
- Test: `tests/test_document_images.py`, `tests/test_mineru_client.py`, `tests/test_excel_translator.py`, `tests/test_auth.py`

- [ ] **Step 1: Write failing tests** for absolute asset read, `..` escape, symlink asset, ZIP size/member limits, formula-leading model text, and empty LDAP password.
- [ ] **Step 2: Run targeted tests** with `.venv/bin/python -m pytest tests/test_document_images.py tests/test_mineru_client.py tests/test_excel_translator.py tests/test_auth.py -q`; confirm the malicious cases currently fail.
- [ ] **Step 3: Implement trusted asset resolution**: require `base_dir.resolve()` containment, reject absolute paths/`..`/symlinks/non-files, copy into `assets/<sha256>.<suffix>`, and make both image/web exporters consume only the normalized relative reference.
- [ ] **Step 4: Implement bounded ZIP extraction** with explicit member count, per-member bytes, total uncompressed bytes, and compression-ratio checks before extraction.
- [ ] **Step 5: Preserve or reject XLSM explicitly**; reject cell values beginning with `=`, `+`, `-`, or `@` when they originate from translation output; reject empty LDAP passwords before any bind.
- [ ] **Step 6: Run targeted tests** and verify all security tests pass.

### Task 2: Four-model configuration, fusion, recovery, and coordinate correctness

**Files:**
- Modify: `core/document_sources.py:68-75,130,142-144`
- Modify: `core/document_fusion.py:32-75,217-251`
- Modify: `core/document_adjudication.py:232-263,294-311`
- Modify: `core/document_ir.py` (block coordinate metadata)
- Modify: `core/document_pipeline.py:29-89,143-166,234-260`
- Test: `tests/test_document_sources.py`, `tests/test_document_fusion.py`, `tests/test_document_adjudication.py`, `tests/test_document_pipeline.py`

- [ ] **Step 1: Add failing tests** for workflow effort/budget/page/DPI propagation, partial multi-page OCR retention, one-to-one matching, `restricted_recovery=False`, and native A4 coordinate cropping.
- [ ] **Step 2: Run targeted tests** and record failures.
- [ ] **Step 3: Pass workflow settings explicitly** into `parse_document`, `plan_unlimited_groups`, `unlimited_pages`, and PyMuPDF rendering.
- [ ] **Step 4: Replace group-level matching** with page/chunk candidates and a consumed-candidate set; append unmatched unique chunks without dropping text from partially matched groups.
- [ ] **Step 5: Make adjudication strict** when restricted recovery is disabled; leave unresolved conflicts unlocked and let `assert_lockable` block publication. Make all-disagree ties unresolved instead of selecting the first candidate.
- [ ] **Step 6: Add `coordinate_space` to `BlockIR`**, preserve it through fusion, and use it for clipping. Remove the `<=1000` heuristic.
- [ ] **Step 7: Invoke visual enhancement and scan-page fill from `build_document_ir`** after fusion and before adjudication, with correct coordinate handling and cancellation/progress propagation.
- [ ] **Step 8: Run targeted tests**, then render one native-coordinate and one scanned fixture for manual geometry verification.

### Task 3: Translation quality and production acceptance gates

**Files:**
- Modify: `core/document_quality.py:19-37,40-105`
- Modify: `core/translation_quality.py:20-35`
- Modify: `core/versioned_translation.py:239-265`
- Modify: `core/production_acceptance.py:296-340,451-456`
- Test: `tests/test_document_quality.py`, `tests/test_translation_quality.py`, `tests/test_production_acceptance.py`

- [ ] **Step 1: Add failing tests** for English residue in mixed strings, one-character Chinese output for long English, severe length ratio, reversed block order, blank rendered pages, and acceptance variants.
- [ ] **Step 2: Run targeted tests** and confirm current permissive behavior.
- [ ] **Step 3: Implement translation gates** for English residue, minimum coverage/length ratio, protected token retention, numeric/unit consistency, and low-confidence blocks; classify these as publication-blocking where configured.
- [ ] **Step 4: Compare acceptance truth by ordered sequence**, not set containment; inspect rendered artifacts for nonblank pages; execute all generated variants.
- [ ] **Step 5: Add semantic translation fixtures and threshold handling** without making mock mode pretend to be production quality.
- [ ] **Step 6: Run targeted tests and regenerate the acceptance fixture summary.**

### Task 4: Cache, model profiles, glossary, and runtime configuration consistency

**Files:**
- Modify: `worker.py:879-898`
- Modify: `config_store.py:45-53,63-80,405-428`
- Modify: `core/llm_client.py:38-52,225-267`
- Modify: `core/service_capability_tests.py:159-167`
- Modify: `document_api.py:194-203`
- Modify: `core/glossary.py` and glossary/term-memory accessors
- Test: `tests/test_worker.py`, `tests/test_config_store.py`, `tests/test_model_profiles.py`, `tests/test_service_capability_tests.py`, `tests/test_document_api.py`

- [ ] **Step 1: Add failing tests** for endpoint-change cache invalidation, independent general-vision endpoint/key, term-memory version changes, and concurrent config writes.
- [ ] **Step 2: Include endpoint and safe credential fingerprints** in parse/model signatures without exposing secrets; route vision calls through the canonical profile.
- [ ] **Step 3: Include the effective unified glossary fingerprint** in PDF and DOCX signatures.
- [ ] **Step 4: Add file revision/mtime conditional writes** so stale workers cannot overwrite newer administrator settings; log rejected stale writes.
- [ ] **Step 5: Add explicit client close/lifecycle handling** for cached and per-call OpenAI clients.
- [ ] **Step 6: Run targeted tests** and verify changing endpoint, glossary, or profile forces a new version.

### Task 5: Persistent task flow, authorization, idempotency, and cleanup

**Files:**
- Modify: `app.py:283-316`
- Modify: `document_api.py:206-240,365-379,382-412`
- Modify: `web/static/library.js:485-515`
- Modify: `document_store.py:208-230`
- Modify: `worker.py:581-600`
- Test: `tests/test_document_api.py`, `tests/test_document_store.py`, `tests/test_library_contract.py`, `tests/test_worker.py`

- [ ] **Step 1: Add failing tests** for non-owner translation denial, duplicate translation requests, task recovery after cleared local storage, cancel visibility, soft-deleted reader denial, owner-vs-actor cleanup, and failed PDF build cleanup.
- [ ] **Step 2: Require owner/admin write access** for translation creation; preserve read access for viewing/sharing.
- [ ] **Step 3: Make translation creation idempotent** for queued/running/done signatures and add server-side duplicate protection independent of the `force` UI label.
- [ ] **Step 4: Add a user-scoped task listing/recovery endpoint** and wire library/sidebar refresh plus cancel controls to persistent tasks rather than only localStorage.
- [ ] **Step 5: Unify or explicitly gate the legacy document endpoint** so it cannot bypass production workflow and authorization.
- [ ] **Step 6: Enforce `status=done` and `deleted_at IS NULL` on all reader/image/download paths; fix deletion/restore queries to use document owner semantics.
- [ ] **Step 7: Clean PDF build directories on all terminal failures and emit cleanup metrics/logs.**
- [ ] **Step 8: Run targeted API and worker tests.**

### Task 6: Resource lifecycle, scalability, and deployment hygiene

**Files:**
- Modify: `document_api.py:157-179,813-826`
- Modify: `task_queue.py:209-296`
- Modify: `core/ocr_adapters.py`
- Modify: `requirements.txt`, `.gitignore`, `dockpilot.yml`, `app.py:181`
- Test: `tests/test_task_queue.py`, `tests/test_document_api.py`, `tests/test_deployment_contract.py`

- [ ] **Step 1: Add tests** for paginated document lists, reconciliation error logging, readiness endpoint contract, and ignored offline bundles.
- [ ] **Step 2: Add pagination/eager loading** to user and admin document queries and bound reconciliation scans by status/time window.
- [ ] **Step 3: Log reconciliation failures with task IDs and exception types** instead of swallowing all exceptions.
- [ ] **Step 4: Align `/health` and `/ready`, migrate startup handlers to lifespan, and update the UI to advertise supported DOCX flows consistently.
- [ ] **Step 5: Pin runtime dependency ranges, move test-only packages out of production requirements, and ignore generated offline bundles.
- [ ] **Step 6: Run deployment-contract tests and static checks.**

### Task 7: Full regression and release report

**Files:**
- Modify: `tests/test_comprehensive_hardening.py` if cross-module regression coverage is needed
- Create: `docs/superpowers/reports/2026-07-17-comprehensive-correctness-hardening-report.md`

- [ ] **Step 1: Run `.venv/bin/python -m compileall -q .`.**
- [ ] **Step 2: Run `.venv/bin/python -m pytest -q`.**
- [ ] **Step 3: Run `.venv/bin/python -m pip check` and `git diff --check`.**
- [ ] **Step 4: Run focused security and PDF fixture smoke tests.**
- [ ] **Step 5: Record fixed findings, remaining warnings, test counts, and deployment caveats in the release report.**
