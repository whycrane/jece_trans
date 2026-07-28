# Text-Only PDF Export Contract Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Ensure active PDF export, Markdown, package, and offline-reader paths preserve original images and surrounding translatable text without exposing image labels or visual analysis.

**Architecture:** Treat visual-derived labels and analysis as inactive compatibility data that must be filtered at every active presentation boundary. Treat `image_only_page` as an intentional translation-scope disposition with a dedicated warning and original-page preview, separate from parser failures.

**Tech Stack:** Python, PyMuPDF, python-docx, Jinja-style HTML generation, vanilla JavaScript, pytest.

---

### Task 1: Lock active export behavior

**Files:**
- Modify: `tests/test_enterprise_pipeline.py`
- Modify: `core/document_export.py`

- [ ] **Step 1: Extend export fixtures with visual labels, analysis, captions, footnotes, and an image-only page**

Add assertions covering HTML, editable DOCX, Fitz PDF, and fixed-layout PDF. The safe surrounding fields must remain while visual-derived text must be absent.

- [ ] **Step 2: Run targeted export tests and confirm the new assertions fail**

Run: `.venv/bin/python -m pytest -q tests/test_enterprise_pipeline.py -k 'render_html or editable_docx or fitz or fixed'`

Expected: failures showing labels or analysis are rendered, or `image_only_page` lacks scope handling.

- [ ] **Step 3: Remove derived visual rendering and add image-only page semantics**

Update HTML, DOCX, Fitz, and fixed-layout branches to render only original images, captions, and footnotes. Use a stable generic image alternative. Route `image_only_page` through source-page preview with its own scope warning.

- [ ] **Step 4: Sanitize offline IR copied by the export package**

Strip `labels`, `translated_labels`, `analysis`, and `translated_analysis` from visual `structured_content` while preserving original image references, captions, footnotes, and page disposition.

- [ ] **Step 5: Run targeted export tests**

Run: `.venv/bin/python -m pytest -q tests/test_enterprise_pipeline.py`

Expected: pass.

### Task 2: Lock Markdown behavior

**Files:**
- Modify: `tests/test_pdf_markdown.py`
- Modify: `core/pdf_markdown.py`

- [ ] **Step 1: Add a visual block regression test**

Use visual data containing all source/translated label and analysis fields plus caption and footnote. Assert Markdown contains the original image and safe surrounding text only.

- [ ] **Step 2: Add an image-only page disposition regression test**

Assert `image_only_page` or `translation_disposition=image_only_skipped` yields the dedicated scope warning rather than the parse-failure warning.

- [ ] **Step 3: Run the tests and confirm failure**

Run: `.venv/bin/python -m pytest -q tests/test_pdf_markdown.py`

Expected: failures for leaked derived visual content or missing scope warning.

- [ ] **Step 4: Implement the minimal Markdown changes**

Render only known safe visual fields and map image-only disposition to the scope warning.

- [ ] **Step 5: Re-run Markdown tests**

Run: `.venv/bin/python -m pytest -q tests/test_pdf_markdown.py`

Expected: pass.

### Task 3: Lock offline package and reader behavior

**Files:**
- Modify: `tests/test_document_package.py`
- Modify: `tests/test_document_mode_ui.py`
- Modify: `web/static/offline_reader.js`
- Modify: `web/static/offline_reader.html`

- [ ] **Step 1: Add package sanitization assertions**

Include derived visual fields in the source IR, build an offline package, and assert the packaged IR does not expose them.

- [ ] **Step 2: Add static reader assertions**

Assert the active offline reader does not reference translated label, analysis, or translated image fields and offers no translated-image or label display mode.

- [ ] **Step 3: Run package and UI tests and confirm failure**

Run: `.venv/bin/python -m pytest -q tests/test_document_package.py tests/test_document_mode_ui.py`

Expected: failures for derived fields or translated-image UI paths.

- [ ] **Step 4: Remove translated visual modes from the reader**

Keep original-image display plus language, search, and risk controls. Remove label rendering and `translated_asset_ref` selection.

- [ ] **Step 5: Re-run package and UI tests**

Run: `.venv/bin/python -m pytest -q tests/test_document_package.py tests/test_document_mode_ui.py`

Expected: pass.

### Task 4: Verify and commit

**Files:**
- Modify: all task-owned production and test files above.

- [ ] **Step 1: Review all active presentation paths**

Search HTML, DOCX, Fitz, fixed PDF, Markdown, package copying, and offline reader code for label, analysis, and translated-image rendering. Confirm remaining uses are compatibility-only.

- [ ] **Step 2: Run focused tests**

Run: `.venv/bin/python -m pytest -q tests/test_enterprise_pipeline.py tests/test_pdf_markdown.py tests/test_document_package.py tests/test_document_mode_ui.py`

Expected: pass.

- [ ] **Step 3: Run syntax and full-suite validation**

Run: `.venv/bin/python -m compileall -q .`

Run: `.venv/bin/python -m pytest -q`

Expected: pass.

- [ ] **Step 4: Commit clean task-owned changes**

Stage only task-owned files that do not overlap unrelated user edits. Commit with message `test: lock text-only PDF contract`. Leave overlapping pre-existing changes unstaged and report them.
