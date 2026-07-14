# Enterprise Document Translation Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Replace the temporary PDF workflow with an LDAP-authenticated, persistent document library using MinerU Hybrid High, targeted PaddleOCR-VL enhancement, Unlimited-OCR fallback, versioned translation, and a durable bilingual reader.

**Architecture:** PostgreSQL owns identities, ACLs, document/version metadata and audit history; Redis/RQ owns background execution and progress. Content-addressed filesystem storage owns immutable source and artifact blobs. A parser adapter normalizes MinerU output into a stable DocumentIR; OCR adapters enhance only selected regions; every reader/export consumes the same stored IR and translation version.

**Tech Stack:** FastAPI, SQLAlchemy/PostgreSQL, Redis/RQ, ldap3, httpx/OpenAI-compatible APIs, PyMuPDF, Jinja2, WeasyPrint, pytest.

---

### Task 1: Persistence, identity, and content-addressed storage

**Files:** create `database.py`, `models.py`, `auth.py`, `document_store.py`; modify `config.py`, `requirements.txt`, `docker-compose.yml`, `.env.example`; test `tests/test_document_store.py`, `tests/test_permissions.py`.

- [ ] Add PostgreSQL/Redis/LDAP settings with SQLite and local-auth fallbacks for tests and first-run development.
- [ ] Define users, assets, user documents, grants, translation versions, tasks, reading state, and audit events with uniqueness on `(asset_id, user_id)`.
- [ ] Stream uploads into SHA-256 content-addressed storage and reuse immutable blobs by digest.
- [ ] Authenticate against LDAP without storing passwords; keep an explicitly gated local development login.
- [ ] Enforce owner/share/admin read and mutation rules in repository-level functions.
- [ ] Add PostgreSQL and Redis services with health checks and persistent volumes.
- [ ] Run focused tests, then the full suite.

### Task 2: Durable task execution

**Files:** create `task_queue.py`, `worker.py`; modify `jobs.py`, `app.py`; test `tests/test_task_queue.py`.

- [ ] Persist task state, stage, progress, error, result metadata, and cancellation requests.
- [ ] Dispatch through RQ when Redis is available and execute in-process only in explicit development/test mode.
- [ ] Make workers update PostgreSQL progress and check cancellation between parsing, OCR, translation, rendering, and export stages.
- [ ] Expose persistent task status/cancel endpoints and preserve the legacy job endpoint as a compatibility view.
- [ ] Verify task state survives application repository re-instantiation and failed jobs retain actionable errors.

### Task 3: MinerU and OCR adapters with DocumentIR

**Files:** create `core/document_ir.py`, `core/mineru_client.py`, `core/ocr_adapters.py`, `core/document_pipeline.py`; test `tests/test_document_ir.py`, `tests/test_mineru_client.py`, `tests/test_ocr_routing.py`.

- [ ] Define stable page/block dataclasses and JSON serialization for title, paragraph, list, table, figure, chart, equation, and drawing.
- [ ] Submit MinerU with `hybrid-http-client`, `auto`, `high`, table/formula/image analysis enabled; accept ZIP responses and normalize `content_list.json` plus `middle.json` metadata.
- [ ] Archive raw MinerU output and reject unsafe ZIP paths.
- [ ] Enhance malformed/empty tables and visual blocks through the PaddleOCR-VL OpenAI adapter while retaining MinerU order and bbox.
- [ ] Detect blank/garbled scan pages and send contiguous groups of at most eight 300-DPI pages to Unlimited-OCR with official single/multipage parameters.
- [ ] Record source, confidence, warnings, raw-response reference, and per-block retryability without failing the whole document.
- [ ] Keep the existing PyMuPDF structured parser as a configured fallback when MinerU is unavailable.

### Task 4: Versioned translation and deterministic QA

**Files:** create `core/text_protection.py`, `core/translation_quality.py`, `core/versioned_translation.py`; modify `core/llm_client.py`, `core/glossary.py`; test `tests/test_text_protection.py`, `tests/test_translation_quality.py`, `tests/test_translation_versions.py`.

- [ ] Protect URLs, formulas, numbers with units, standards, equipment tags, and line identifiers before translation and restore them afterward.
- [ ] Flatten DocumentIR into stable IDs: semantic text blocks, table cells with headers, and visual labels.
- [ ] Translate in bounded batches with glossary and section context, then write results back without changing structure.
- [ ] Validate ID sets, protected tokens, terminology, emptiness, same-as-source, length ratio, and table dimensions.
- [ ] Mark failures and retry only failed units; invoke optional review roles only for flagged content.
- [ ] Compute a reusable version signature from source, parser, OCR/model fingerprints, glossary and prompt versions.

### Task 5: Document library, sharing, deletion, and audit APIs

**Files:** create `document_api.py`, `web/templates/login.html`, `web/templates/library.html`; modify `app.py`, `web/templates/base.html`, `web/static/app.css`; test `tests/test_document_api.py`.

- [ ] Require login for document and Excel pages, with document library first in navigation.
- [ ] Implement streaming upload, proof-of-possession deduplication, independent user entries, and existing-version reuse.
- [ ] Implement document list/detail, translation creation/list, direct LDAP-user sharing/revocation, soft deletion, restore, and admin purge.
- [ ] Log upload hits, reads, shares, downloads, translations, deletions and administrative actions.
- [ ] Provide admin metadata/audit views and allow administrator content access as specified.

### Task 6: Persistent reader and reflowed PDF export

**Files:** create `web/templates/library_reader.html`, `web/static/library_reader.js`, `core/document_export.py`; modify `document_api.py`; test `tests/test_document_export.py`, `tests/test_reading_state.py`.

- [ ] Render outline, search, source/translation/bilingual modes, HTML tables, formulas, visual label pairs, confidence warnings, and block retry controls from DocumentIR.
- [ ] Persist progress, bookmarks, and last version per user/document.
- [ ] Generate Chinese reflow HTML from the same IR and render PDF with WeasyPrint and an installed CJK font.
- [ ] Retain original figures and append translated captions, labels and chart explanations; never rewrite image pixels in v1.
- [ ] Authorize every data/image/export route through the document ACL rather than opaque IDs alone.

### Task 7: Administration, rollout, and verification

**Files:** modify `web/templates/admin.html`, `README.md`, `Dockerfile`; create `tests/test_model_profiles.py`, `tests/test_end_to_end_document.py`.

- [ ] Replace the single model form with role-based profiles and masked secrets; implement role-specific capability probes.
- [ ] Document LDAP TLS, secret rotation, PostgreSQL/Redis backup, MinerU/GPUStack configuration, worker startup and recovery.
- [ ] Keep `/api/document` as a one-release authenticated wrapper and preserve the Excel row-alignment implementation.
- [ ] Run unit/integration tests, compile checks, a mock end-to-end upload/read/export, and document manual golden-corpus commands for real model validation.
- [ ] Confirm no credentials, document content, raw prompts or model responses are written to application logs.
