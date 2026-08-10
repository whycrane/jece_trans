# DOCX/DOC Unified Content-List Translation Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Move DOCX and DOC translation onto the same stable-ID content-list translation kernel used by `pdf_trans`, while preserving OOXML structure, producing DOCX output for DOC input, and exposing source/translation comparison data.

**Architecture:** A safe OOXML adapter will emit a JCEC content list from visible DOCX text, tables, captions, headers, footers, textboxes and hyperlinks while preserving stable source anchors and an immutable structure snapshot. A shared local content-list runner will use the vendored `pdf_trans` translation, formula protection and deterministic status rules without MinerU. A DOCX writer will atomically patch only successful text units back into the original package; a DOC converter will run LibreOffice in an isolated profile before entering the same adapter. The worker will publish canonical `translated_content_list.json`, a generic comparison manifest and compatibility `DocumentIR`/exports only after all validations pass.

**Tech Stack:** Python 3.12, `lxml`, `zipfile`, `python-docx`, LibreOffice headless, vendored `pdf_trans.translation`, FastAPI, existing JCEC result package and reader.

---

### Task 1: Build the secure DOCX content-list adapter

**Files:**
- Create: `core/docx_content_list.py`
- Create: `tests/test_docx_content_list.py`
- Modify only if required by adapter tests: `core/ooxml_docx.py`

- [ ] **Step 1: Write failing adapter contracts**

Create a DOCX fixture containing a heading, normal paragraph split across runs, table cells, hyperlink text, header/footer text, textbox text, image caption and OMML. Assert the adapter returns a JSON-serializable object with:

```python
result = build_docx_content_list(source, work_dir)
assert result.source_hash == sha256(source.read_bytes()).hexdigest()
assert result.items[0]["type"] == "text"
assert result.items[0]["source_id"] == "word/document.xml:p=0:s=0"
assert any(item["type"] == "table" for item in result.items)
assert all(item["source_id"] for item in result.items)
assert not any(item.get("translatable") for item in result.items if item["type"] == "equation")
assert result.snapshot_path.is_file()
```

Also assert macro, DTD/entity, encrypted, duplicate-member, external-relationship and path-traversal packages are rejected without creating a content list.

- [ ] **Step 2: Run the adapter tests and verify the API is absent**

Run `.venv/bin/python -m pytest -q tests/test_docx_content_list.py`; expect collection/import failure for `core.docx_content_list`.

- [ ] **Step 3: Implement deterministic content-list emission**

Expose:

```python
@dataclass(frozen=True)
class DocxContentListResult:
    source_path: Path
    source_hash: str
    items: tuple[dict, ...]
    content_list_path: Path
    snapshot_path: Path
    asset_root: Path

def build_docx_content_list(source: Path, work_dir: Path, *, cancelled=None) -> DocxContentListResult:
    """Scan safe visible OOXML and write one canonical source content list."""
```

Reuse the existing `scan_docx` safety rules and snapshot hashes. Emit only source fields plus stable anchors: `source_id`, `type`, `text`, `text_level`, `page_idx`/story index, `table_body`, `source_bboxes` when available, `image_ref`, and `translatable`. Table HTML must be generated from controlled cells, never copied from arbitrary XML. Image binaries remain under a private asset root and are never sent to the model. OMML, field codes, hidden/deleted text and unsupported relationships remain non-translatable structural items.

- [ ] **Step 4: Add snapshot and ID integrity checks**

Reject duplicate `source_id`, missing anchors, changed source hash, stale snapshot, unexpected member count and any output path outside `work_dir`. Write the source list and snapshot atomically, and remove partial files on cancellation/failure.

- [ ] **Step 5: Run focused adapter and existing OOXML tests**

Run `.venv/bin/python -m pytest -q tests/test_docx_content_list.py tests/test_ooxml_docx.py tests/test_legacy_document_security.py`; all pass.

- [ ] **Step 6: Commit the adapter boundary**

```bash
git add core/docx_content_list.py tests/test_docx_content_list.py
git diff --cached --check
git commit -m "feat: emit secure docx content lists"
```

### Task 2: Reuse the vendored translation kernel for local content lists

**Files:**
- Create: `core/content_list_translation.py`
- Create: `tests/test_content_list_translation.py`

- [ ] **Step 1: Write failing shared-kernel tests**

Use a source list containing text, title, table cells, image caption, equation, code-like engineering markers and an unsupported item. With an injected fake translator, assert only eligible text units are submitted, stable IDs are preserved, successful units have `translation_status="success"`, failures keep `translated_text` empty, equations/images are unchanged and table dimensions remain identical.

- [ ] **Step 2: Implement the local runner**

Expose:

```python
def translate_content_list(
    source_path: Path,
    translated_path: Path,
    *,
    translator,
    progress=None,
    cancelled=None,
    concurrency: int,
    max_retries: int,
) -> ContentListTranslationResult:
    """Translate local content-list text with pdf_trans protection and atomic output."""
```

Use `pdf_trans.translation.translate_content_list_file` or a thin adapter around its public kernel. The runner must never call MinerU, never send image bytes, enforce positive concurrency/retry limits, sanitize model errors, drain/cancel in-flight work, and write a JSON array only after every item is structurally validated. Unknown status values become `unknown`; source text is never copied into a successful translation field.

- [ ] **Step 3: Add table/equation/partial-failure validation**

Require source and translated table row/column counts to match, preserve formula strings exactly, preserve image refs, keep auxiliary caption/footnote slots aligned, and emit bounded stats for total/success/failed/skipped/fallback/equation/table failures.

- [ ] **Step 4: Run focused shared-kernel tests**

Run `.venv/bin/python -m pytest -q tests/test_content_list_translation.py tests/pdf_trans_upstream/test_translation.py tests/pdf_trans_upstream/test_table_translation.py`; all pass.

- [ ] **Step 5: Commit the shared local runner**

```bash
git add core/content_list_translation.py tests/test_content_list_translation.py
git diff --cached --check
git commit -m "feat: translate local content lists with pdf-trans"
```

### Task 3: Add DOCX writer and isolated DOC conversion

**Files:**
- Create: `core/docx_content_list_writer.py`
- Create: `core/doc_converter.py`
- Create: `tests/test_docx_content_list_writer.py`
- Create: `tests/test_doc_converter.py`

- [ ] **Step 1: Write failing writer/converter contracts**

Patch a source DOCX with one success, one failure and one untouched equation; assert styles, relationships, images, headers/footers and non-target ZIP members retain their snapshot hashes, successful text is replaced, failed text remains source, and a pre-existing destination remains byte-identical on failure. For DOC conversion, use a fake isolated `soffice` executable and assert the output is a safe DOCX under a private profile, with timeout, cancellation and output-name checks.

- [ ] **Step 2: Implement atomic writer**

Expose:

```python
def write_translated_docx(
    source_docx: Path,
    translated_items: list[dict],
    snapshot_path: Path,
    destination: Path,
    *,
    cancelled=None,
) -> Path:
    """Patch successful source IDs atomically and verify the original snapshot."""
```

Use `patch_docx`/`scan_docx` as the final safety boundary. Missing/duplicate IDs, source hash changes, unsafe output paths, symlink destinations or snapshot mismatch must fail closed and preserve any existing destination.

- [ ] **Step 3: Implement isolated DOC→DOCX conversion**

Expose:

```python
def convert_doc_to_docx(source_doc: Path, work_dir: Path, *, timeout_seconds: float, cancelled=None) -> Path:
    """Convert one .doc in a private LibreOffice profile and return a validated DOCX."""
```

Use a private `-env:UserInstallation=file://...` directory, a fixed timeout, no network flags, a single expected output file and the existing OOXML scanner. Reject macro/HTML/foreign outputs and clean temporary profile files on every failure.

- [ ] **Step 4: Run writer/converter/security tests**

Run `.venv/bin/python -m pytest -q tests/test_docx_content_list_writer.py tests/test_doc_converter.py tests/test_ooxml_docx.py`; all pass.

- [ ] **Step 5: Commit writer and converter**

```bash
git add core/docx_content_list_writer.py core/doc_converter.py tests/test_docx_content_list_writer.py tests/test_doc_converter.py
git diff --cached --check
git commit -m "feat: write docx translations safely"
```

### Task 4: Route DOCX/DOC worker tasks and publish generic comparison artifacts

**Files:**
- Create: `core/document_comparison.py`
- Create: `tests/test_document_comparison.py`
- Modify: `worker.py`
- Modify: `document_api.py`
- Modify: `tests/test_docx_library.py`
- Modify: `tests/test_document_package.py`

- [ ] **Step 1: Write failing worker contract**

Create DOCX and DOC tasks, monkeypatch only the shared local runner/adapter boundary, and assert the worker writes `content_list.json`, `translated_content_list.json`, `comparison_manifest.json`, `translated.docx`, `locked_english_ir.json`, `translated_ir.json` and a verified package. Assert DOC output is `.docx`, original `.doc` remains downloadable, cancellation/failure leaves no done version, and no MinerU or PDF branch is called.

- [ ] **Step 2: Implement generic comparison projection**

Expose:

```python
def build_document_comparison_manifest(
    translated_items: list[dict], *, source_kind: str, engine: str, pipeline_version: str
) -> dict:
    """Build one whitelisted, path-free source/translation comparison manifest."""
```

Use stable `source_id` as the cross-pane anchor. Publish one unit per source item, source pages/story anchors, source and translated text, safe table rows, formula/image metadata, status and bounded warnings. Reject unknown statuses, absolute paths, raw model errors, secrets, HTML injection and mismatched source IDs.

- [ ] **Step 3: Add worker branches and atomic publication**

Keep the PDF branch untouched. For `.docx`, run adapter → local translator → writer → generic manifest → compatibility IR/export. For `.doc`, convert first and retain the original source artifact while publishing only DOCX as the translated editable document. Use the existing private `.building-*` directory and database terminal commit; preserve cancellation and role limits.

- [ ] **Step 4: Add manifest-first reader/API fallback**

Extend the existing manifest reader route to accept `source_kind="docx"`/`"doc"`, render source/translation anchors and protect DOCX assets through the same permission and path checks. Keep old DocumentIR payloads for versions without a generic manifest.

- [ ] **Step 5: Run end-to-end DOCX/DOC regressions**

Run `.venv/bin/python -m pytest -q tests/test_docx_library.py tests/test_document_package.py tests/test_document_comparison.py tests/test_permissions.py tests/test_legacy_document_security.py`; all pass.

- [ ] **Step 6: Commit worker and comparison integration**

```bash
git add core/document_comparison.py tests/test_document_comparison.py
git add -p worker.py document_api.py tests/test_docx_library.py tests/test_document_package.py
git diff --cached --check
git commit -m "feat: route docx and doc through content lists"
```

### Task 5: Phase-2 documentation and release gate

**Files:**
- Modify: `README.md`, `docs/DOCKPILOT_DEPLOYMENT.md`, `AGENTS.md`, `CLAUDE.md`
- Create: `tests/test_docx_content_list_release.py`
- Modify: `docs/superpowers/plans/2026-08-10-docx-doc-unified-content-list.md`

- [ ] **Step 1: Add active contract tests**

Assert active docs state DOCX/DOC use the local safe content-list adapter, never MinerU; DOC output is DOCX; original DOC is retained; canonical content list and comparison manifest are published; images are not sent to the translation model; and no secrets or raw model response appears in docs.

- [ ] **Step 2: Update active docs**

Describe only the implemented Phase 2 behavior, keep Markdown/TXT explicitly on the Phase 1 local DocumentIR path, and point deployment operators to the existing secure environment generator.

- [ ] **Step 3: Run the phase gate**

Run `.venv/bin/python -m compileall -q .`, the DOCX/DOC focused suite, `node --test tests/js/*.js`, `.venv/bin/python -m pytest -q`, `git diff --check`, and an isolated clean snapshot focused suite. Do not build Docker or use real LDAP/model data.

- [ ] **Step 4: Mark the plan complete and commit the gate**

Mark checkboxes only after all commands pass, then commit:

```bash
git add tests/test_docx_content_list_release.py docs/superpowers/plans/2026-08-10-docx-doc-unified-content-list.md
git add -p README.md docs/DOCKPILOT_DEPLOYMENT.md AGENTS.md CLAUDE.md
git diff --cached --check
git commit -m "test: gate docx doc content-list workflow"
```
