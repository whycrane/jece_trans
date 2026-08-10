# DOCX/DOC Table Cell Fallback Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Preserve every safely translated DOCX/DOC table cell while falling back only ambiguous cells, and expose the exact partial-translation state through the comparison manifest, API, reader, and worker statistics.

**Architecture:** The DOCX adapter records an immutable per-cell `writeback_safe` capability derived from the frozen OOXML scan. The local `pdf_trans` adapter replaces unsafe translated cells with their source HTML before publishing the canonical translated content list and merges those cells into bounded fallback metadata. The writer permits changes only for safe one-to-one cells; downstream comparison/API/reader/worker layers preserve successful rows while surfacing fallback counts and fixed warnings.

**Tech Stack:** Python 3.12, `python-docx`, `lxml`, vendored `pdf_trans`, FastAPI, pytest, browser-side JavaScript, Node.js test runner.

---

## File map and boundaries

- `core/docx_content_list.py`: derive and emit immutable cell writeback capability from the frozen DOCX scan.
- `core/content_list_translation.py`: validate the cell contract, force ambiguous translated cells back to source, and merge fallback metadata.
- `core/docx_content_list_writer.py`: enforce the capability again against the secure OOXML scan before creating replacements.
- `core/document_comparison.py`: project partial-table counts and a fixed warning into the comparison manifest.
- `document_api.py`: whitelist and validate the new public structured table fields.
- `web/static/library_reader.js`: render warnings without replacing successful translated rows.
- `worker.py`: include fallback cells in the task's untranslated count. This file already has unrelated unstaged edits; stage only the task hunk.
- `tests/test_docx_content_list.py`, `tests/test_content_list_translation.py`, `tests/test_docx_content_list_writer.py`, `tests/test_document_comparison.py`, `tests/test_docx_library.py`, `tests/js/test_library_reader.js`: TDD and end-to-end coverage.

Do not modify PDF, Markdown/TXT, engineering Excel, active documentation, or unrelated dirty files. Before every commit, inspect `git diff --cached` and ensure only the task's files/hunks are staged.

### Task 1: Emit the immutable per-cell writeback capability

**Files:**
- Modify: `core/docx_content_list.py:536-599`
- Modify: `tests/test_docx_content_list.py`

- [ ] **Step 1: Write the failing adapter test**

Add a real DOCX fixture whose first cell contains an English paragraph plus an independent engineering-tag paragraph, while the second cell contains one ordinary translatable paragraph:

```python
def test_table_cells_publish_static_writeback_capability(tmp_path: Path):
    source = tmp_path / "mixed-table.docx"
    document = Document()
    table = document.add_table(rows=1, cols=2)
    table.cell(0, 0).text = "English description"
    table.cell(0, 0).add_paragraph("FC-101")
    table.cell(0, 1).text = "Service description FC-102"
    document.save(source)

    built = build_docx_content_list(source, tmp_path / "work")
    table_item = next(item for item in built.items if item["type"] == "table")
    first, second = table_item["rows"][0]["cells"]

    assert first["translatable"] is True
    assert first["writeback_safe"] is False
    assert second["translatable"] is True
    assert second["writeback_safe"] is True
    persisted = json.loads(built.content_list_path.read_text(encoding="utf-8"))
    assert persisted == list(built.items)
```

Import `Document` from `docx`. Extend the strict field inventory test so each table cell accepts exactly the existing fields plus `writeback_safe`.

- [ ] **Step 2: Run the test and verify RED**

Run:

```bash
.venv/bin/python -m pytest -q tests/test_docx_content_list.py::test_table_cells_publish_static_writeback_capability
```

Expected: failure because `writeback_safe` is absent.

- [ ] **Step 3: Implement the minimal frozen-scan derivation**

In `_table_item`, collect the already filtered visible segments once per cell and derive the capability without inspecting model output:

```python
cell_segments = [
    value
    for paragraph in cell.iter(f"{{{W}}}p")
    if _ancestor(paragraph, "tbl") is table
    for value in segments.get(paragraph_indexes.get(paragraph, -1), ())
]
values = [str(value["text"]) for value in cell_segments]
translatable = any(bool(value["translatable"]) for value in cell_segments)
writeback_safe = (
    len(cell_segments) == 1
    and bool(cell_segments[0]["translatable"])
)
```

Emit both booleans on the cell:

```python
cells_json.append({
    "source_id": cell_id,
    "text": text,
    "source_anchor": cell_anchor,
    "translatable": translatable,
    "writeback_safe": writeback_safe,
})
```

Do not infer safety from the number of model-returned strings.

- [ ] **Step 4: Run adapter regression tests**

Run:

```bash
.venv/bin/python -m pytest -q tests/test_docx_content_list.py tests/test_ooxml_docx.py
```

Expected: all pass.

- [ ] **Step 5: Commit only Task 1 files**

```bash
git add core/docx_content_list.py tests/test_docx_content_list.py
git diff --cached --check
git commit -m "feat: mark safe docx table writebacks"
```

### Task 2: Force ambiguous cells to source fallback in the canonical translation

**Files:**
- Modify: `core/content_list_translation.py:237-281, 640-735`
- Modify: `tests/test_content_list_translation.py`

- [ ] **Step 1: Extend source fixtures and write failing fallback tests**

Add `translatable` and `writeback_safe` to every cell in `_source_items`. Add a test with one unsafe translatable cell and one safe cell. Stub the vendored kernel so it returns translations for both, then assert the local adapter discards only the unsafe cell:

```python
def test_unsafe_table_cell_forces_single_cell_fallback_and_deduplicates_kernel_fallback(
    tmp_path: Path, monkeypatch,
):
    source = tmp_path / "content_list.json"
    output = tmp_path / "translated_content_list.json"
    items = _source_items()
    table = items[3]
    table["table_body"] = (
        "<table><tbody><tr><td>English description FC-101</td>"
        "<td>Service description</td></tr></tbody></table>"
    )
    first, second = table["rows"][0]["cells"]
    first.update(text="English description FC-101", translatable=True, writeback_safe=False)
    second.update(text="Service description", translatable=True, writeback_safe=True)
    _write(source, items)

    def kernel(kernel_source, kernel_output, *_args, **_kwargs):
        produced = _read(kernel_source)
        produced_table = next(item for item in produced if item["type"] == "table")
        protected_body = produced_table["table_body"]
        produced_table.update(
            translation_status="success",
            translated_table_body=(
                protected_body
                .replace("English description", "中文说明")
                .replace("Service description", "介质说明")
            ),
            table_translation_partial=False,
            table_translation_success_cell_count=2,
            table_translation_fallback_cell_count=0,
            table_translation_fallbacks=[],
        )
        _write(kernel_output, produced)
        return content_list_translation.TranslationStats(2, 2, 0, 1, 0, 0)

    monkeypatch.setattr(content_list_translation, "translate_content_list_file", kernel)
    translate_content_list(source, output, translator=FakeTranslator({}), concurrency=1)
    translated = next(item for item in _read(output) if item["type"] == "table")

    assert "<td>English description FC-101</td>" in translated["translated_table_body"]
    assert "<td>介质说明</td>" in translated["translated_table_body"]
    assert translated["table_translation_partial"] is True
    assert translated["table_translation_fallback_cell_count"] == 1
    assert translated["table_translation_fallbacks"] == [
        {"cell_id": "cell-0001", "error": "单元格无法安全回写，已保留原文"}
    ]
```

Add a second case where the kernel already reports `cell-0001` as fallback and assert the final list still contains exactly one entry and count `1`.

- [ ] **Step 2: Run the tests and verify RED**

Run:

```bash
.venv/bin/python -m pytest -q tests/test_content_list_translation.py -k "unsafe_table_cell or table_metadata"
```

Expected: the unsafe cell still contains the model translation or the new cell contract is rejected as unknown.

- [ ] **Step 3: Validate the static cell contract**

In `_validate_rows`, require both fields to be booleans and reject missing/malformed values before any model call:

```python
if (
    type(cell.get("translatable")) is not bool
    or type(cell.get("writeback_safe")) is not bool
    or (cell["writeback_safe"] and not cell["translatable"])
):
    raise TranslationContentError(
        f"本地内容清单第 {index} 项表格单元格回写合同无效"
    )
```

Add a parameterized test for missing, non-boolean, and `writeback_safe=True` with `translatable=False`; assert no translator calls and no output file.

- [ ] **Step 4: Add deterministic cell replacement and fallback merge helpers**

Use `_TABLE_CELL_CONTENT` matches so source HTML entities are copied byte-for-byte instead of re-escaping row text:

```python
def _replace_table_cell_contents(body: str, replacements: dict[int, str]) -> str:
    matches = tuple(_TABLE_CELL_CONTENT.finditer(body))
    if len(matches) != sum(_table_shape(body)):
        raise TranslationContentError("表格单元格结构无效")
    chunks: list[str] = []
    cursor = 0
    for ordinal, match in enumerate(matches, start=1):
        chunks.append(body[cursor:match.start(2)])
        chunks.append(replacements.get(ordinal, match.group(2)))
        cursor = match.end(2)
    chunks.append(body[cursor:])
    return "".join(chunks)
```

After `_restore_table_value` and `_safe_table_metadata`, flatten source cells and source HTML matches in the same row-major order. For each cell where `translatable is True` and `writeback_safe is False`:

```python
cell_id = f"cell-{ordinal:04d}"
translated = _replace_table_cell_contents(
    translated,
    {ordinal: source_match.group(2)},
)
if cell_id not in fallbacks_by_id:
    fallbacks_by_id[cell_id] = {
        "cell_id": cell_id,
        "error": "单元格无法安全回写，已保留原文",
    }
    success_count = max(0, success_count - 1)
```

Rebuild fallback entries in ordinal order, set `fallback_count=len(fallbacks_by_id)`, and set `partial=(fallback_count > 0)`. Preserve only sanitized kernel errors or the fixed local classification. Re-run table shape, formula, and per-cell engineering-placeholder validation after replacement.

- [ ] **Step 5: Run translation and upstream kernel regressions**

Run:

```bash
.venv/bin/python -m pytest -q \
  tests/test_content_list_translation.py \
  tests/pdf_trans_upstream/test_translation.py \
  tests/pdf_trans_upstream/test_translation_engineering.py
```

Expected: all pass; fallback metadata has no source text, raw response, path, URL, or secret.

- [ ] **Step 6: Commit only Task 2 files**

```bash
git add core/content_list_translation.py tests/test_content_list_translation.py
git diff --cached --check
git commit -m "fix: fallback ambiguous docx table cells"
```

### Task 3: Enforce the contract at DOCX writeback

**Files:**
- Modify: `core/docx_content_list_writer.py:310-374`
- Modify: `tests/test_docx_content_list_writer.py`

- [ ] **Step 1: Replace the old whole-table rejection test with a mixed-cell publication test**

Create a two-cell DOCX. The first cell has an independent `FC-101` paragraph and its canonical translated cell remains source; the second cell has a safe Chinese translation:

```python
def test_writer_falls_back_only_ambiguous_cell_and_never_duplicates_marker(
    tmp_path: Path, monkeypatch,
):
    monkeypatch.chdir(tmp_path)
    source = _source_docx(tmp_path / "source.docx")
    document = Document(source)
    table = document.tables[0]
    first = table.cell(0, 0)
    first.add_paragraph("FC-101")
    table.add_column(2000000).cells[0].text = "Service English"
    document.save(source)

    built = build_docx_content_list(source, tmp_path / "work")
    items = copy.deepcopy(list(built.items))
    table_item = next(item for item in items if item["type"] == "table")
    table_item.update(
        translation_status="success",
        translated_table_body=table_item["table_body"].replace(
            "Service English", "介质说明"
        ),
        table_translation_partial=True,
        table_translation_success_cell_count=1,
        table_translation_fallback_cell_count=1,
        table_translation_fallbacks=[{
            "cell_id": "cell-0001",
            "error": "单元格无法安全回写，已保留原文",
        }],
    )
    for item in items:
        item.setdefault("translation_status", "skipped")

    output = write_translated_docx(
        source, items, built.snapshot_path, Path("translated.docx")
    )
    rendered = Document(output)
    values = [paragraph.text for cell in rendered.tables[0].rows[0].cells for paragraph in cell.paragraphs]
    assert values.count("FC-101") == 1
    assert "English description" in values or "Cell English" in values
    assert "介质说明" in values
```

Keep a separate fail-closed test that maliciously changes an unsafe cell while claiming success and assert the existing destination is untouched.

- [ ] **Step 2: Run the writer tests and verify RED**

Run:

```bash
.venv/bin/python -m pytest -q tests/test_docx_content_list_writer.py -k "ambiguous_cell or multi_paragraph"
```

Expected: the current writer either rejects the valid partial result or can still accept a malicious unsafe-cell change.

- [ ] **Step 3: Require both immutable capability and live one-to-one scan evidence**

Inside the changed-cell branch, require the source cell contract before creating a replacement:

```python
if translated != cell.get("text", ""):
    if cell.get("writeback_safe") is not True or len(scan_items) != 1:
        raise ValueError("DOCX 表格单元格无法安全回写")
    replacements[scan_items[0].id] = translated
```

The existing static-item comparison must continue to reject any mutation of `writeback_safe`, cell IDs, anchors, source text, or row/column shape. Do not weaken snapshot or second-scan checks.

- [ ] **Step 4: Run writer and OOXML regressions**

Run:

```bash
.venv/bin/python -m pytest -q \
  tests/test_docx_content_list_writer.py \
  tests/test_ooxml_docx.py
```

Expected: all pass; output remains `0600`, atomic, and snapshot-equivalent.

- [ ] **Step 5: Commit only Task 3 files**

```bash
git add core/docx_content_list_writer.py tests/test_docx_content_list_writer.py
git diff --cached --check
git commit -m "fix: enforce safe docx table cell writes"
```

### Task 4: Preserve partial-table state in comparison, API, and reader

**Files:**
- Modify: `core/document_comparison.py:300-375`
- Modify: `document_api.py:780-865`
- Modify: `web/static/library_reader.js:1-110`
- Modify: `tests/test_document_comparison.py`
- Modify: `tests/js/test_library_reader.js`

- [ ] **Step 1: Write failing comparison and API tests**

Extend the table fixture with canonical metadata:

```python
table["translated_table_body"] = (
    "<table><tbody><tr><td>位号</td><td>Service</td></tr></tbody></table>"
)
table.update(
    table_translation_partial=True,
    table_translation_success_cell_count=1,
    table_translation_fallback_cell_count=1,
    table_translation_fallbacks=[{
        "cell_id": "cell-0002",
        "error": "单元格翻译失败，已保留原文",
    }],
)
```

Assert the private manifest and public API retain translated rows while exposing only safe counts and a fixed warning:

```python
manifest = _build(items)
unit = next(value for value in manifest["units"] if value["type"] == "table")
assert unit["translation_status"] == "success"
assert unit["structured_content"]["translation_partial"] is True
assert unit["structured_content"]["success_cell_count"] == 1
assert unit["structured_content"]["fallback_cell_count"] == 1
assert unit["warnings"] == ["表格有 1 个单元格未翻译，已保留原文"]
assert unit["structured_content"]["translated_rows"] == [["位号", "Service"]]

public = document_api.public_comparison_manifest(
    manifest_path, "doc", "version", expected_source_kind="docx"
)
public_table = next(value for value in public["units"] if value["type"] == "table")
assert public_table["structured_content"]["fallback_cell_count"] == 1
assert "error" not in json.dumps(public_table, ensure_ascii=False)
```

Parameterize invalid negative counts, non-boolean partial, fallback larger than the table cell count, `partial=False` with positive fallback, and unknown structured keys; each must raise or return 404 through the public endpoint.

- [ ] **Step 2: Run the comparison tests and verify RED**

Run:

```bash
.venv/bin/python -m pytest -q tests/test_document_comparison.py -k "partial or structured_metadata"
```

Expected: metadata is absent or rejected by the API whitelist.

- [ ] **Step 3: Add bounded manifest projection and strict API validation**

For successful table items, validate the three canonical metadata fields against the source cell count. When `table_translation_partial` is true, add:

```python
structured.update({
    "translation_partial": True,
    "success_cell_count": success_count,
    "fallback_cell_count": fallback_count,
})
warnings = [f"表格有 {fallback_count} 个单元格未翻译，已保留原文"]
```

Otherwise keep the existing empty warnings. Do not project `table_translation_fallbacks` or their error strings.

In `document_api.py`, add only the three public keys to the table whitelist. Require exact `bool`/`int` types, non-negative counts, `fallback_cell_count > 0` when partial, and `success + fallback <= cell_count`. Continue stripping translated fields from non-success units.

- [ ] **Step 4: Write the failing reader warning test**

Add a pure helper test in `tests/js/test_library_reader.js`:

```javascript
test("partial successful table keeps translated rows and shows its bounded warning", () => {
  const unit = {
    type:"table", translation_status:"success",
    warnings:["表格有 1 个单元格未翻译，已保留原文"],
    structured_content:{
      source_rows:[["Tag","Service"]],
      translated_rows:[["位号","Service"]],
      translation_partial:true, success_cell_count:1, fallback_cell_count:1,
    },
  };
  const block = comparisonAsReaderData({source_kind:"docx",page_count:1,units:[unit]}).blocks[0];
  assert.deepEqual(block.structured_content.translated_rows, [["位号","Service"]]);
  assert.equal(comparisonWarning(block), "表格有 1 个单元格未翻译，已保留原文");
});
```

- [ ] **Step 5: Render success warnings without downgrading the table**

Add and export a bounded helper used by `renderComparisonDom`:

```javascript
function comparisonWarning(block){
  const warnings=Array.isArray(block?.warnings)?block.warnings:[];
  return warnings.length?String(warnings[0]).slice(0,512):"";
}
```

After rendering the table, append an `.ir-warning` element when this helper returns text. Avoid a duplicate element for existing fallback handling. Do not change `translation_status`; successful translated rows remain selected.

```javascript
const warningText=comparisonWarning(block);
if(warningText && !fallback){
  const warning=document.createElement("small");
  warning.className="ir-warning";
  warning.textContent=warningText;
  item.append(warning);
}
```

- [ ] **Step 6: Run comparison/API/Node regressions**

Run:

```bash
.venv/bin/python -m pytest -q tests/test_document_comparison.py tests/test_docx_library.py -k "comparison or manifest or partial or reader"
node --test tests/js/test_library_reader.js
```

Expected: Python and Node suites pass; raw fallback error text is absent from public JSON.

- [ ] **Step 7: Commit only Task 4 files**

```bash
git add core/document_comparison.py document_api.py web/static/library_reader.js \
  tests/test_document_comparison.py tests/js/test_library_reader.js
git diff --cached --check
git commit -m "feat: expose partial docx table translations"
```

### Task 5: Count fallbacks in worker stats and prove the complete workflow

**Files:**
- Modify selected hunk only: `worker.py:675-705`
- Modify: `tests/test_docx_library.py`

- [ ] **Step 1: Write the failing real-boundary worker test**

Build and upload a real two-cell DOCX as in Task 1. Use the real adapter, writer, comparison builder, API, and package flow; monkeypatch only `translate_content_list` so it returns the approved partial canonical list and stats:

```python
def _partial_table_docx_bytes() -> bytes:
    stream = io.BytesIO()
    document = Document()
    table = document.add_table(rows=1, cols=2)
    table.cell(0, 0).text = "English description"
    table.cell(0, 0).add_paragraph("FC-101")
    table.cell(0, 1).text = "Service English"
    document.save(stream)
    return stream.getvalue()

def translate_partial_table(source_path: Path, translated_path: Path, **_kwargs):
    items = json.loads(Path(source_path).read_text(encoding="utf-8"))
    table = next(item for item in items if item["type"] == "table")
    table.update(
        translation_status="success",
        translated_table_body=table["table_body"].replace(
            "Service English", "介质说明"
        ),
        table_translation_partial=True,
        table_translation_success_cell_count=1,
        table_translation_fallback_cell_count=1,
        table_translation_fallbacks=[{
            "cell_id": "cell-0001",
            "error": "单元格无法安全回写，已保留原文",
        }],
    )
    for item in items:
        item.setdefault("translation_status", "skipped")
    Path(translated_path).write_text(
        json.dumps(items, ensure_ascii=False), encoding="utf-8"
    )
    stats = ContentListTranslationStats(
        total_count=len(items), translated_unit_count=2,
        success_count=1, failed_count=0, skipped_count=len(items) - 1,
        fallback_count=1, equation_count=0, table_count=1,
        table_failed_count=0, auxiliary_count=0, model_call_count=1,
    )
    return ContentListTranslationResult(
        Path(source_path), Path(translated_path), stats,
        TranslationStats(2, 1, 1, 1, 0, 0),
    )

client = _client(db_session, library_env.alice)
uploaded = _upload(
    client, name="partial-table.docx", payload=_partial_table_docx_bytes()
).json()
created = client.post(
    f"/api/documents/{uploaded['document_id']}/translations"
).json()
monkeypatch.setattr(worker, "translate_content_list", translate_partial_table)
monkeypatch.setattr(
    worker, "run_pdf_translation",
    lambda *_args, **_kwargs: pytest.fail("PDF branch called"),
)
asyncio.run(worker.run_document_task_async(created["task_id"]))
db_session.expire_all()
version = db_session.get(TranslationVersion, created["version"]["id"])
document_id = uploaded["document_id"]
```

After `run_document_task_async`, assert all boundaries:

```python
assert version.status == "done"
assert version.stats["untranslated"] == 1
assert version.stats["translation_stats"]["fallback_count"] == 1

published = Path(version.translated_ir_path).parent
document = Document(published / "translated.docx")
values = [
    paragraph.text
    for cell in document.tables[0].rows[0].cells
    for paragraph in cell.paragraphs
]
assert values.count("FC-101") == 1
assert "介质说明" in values

manifest = json.loads((published / "comparison_manifest.json").read_text("utf-8"))
table = next(unit for unit in manifest["units"] if unit["type"] == "table")
assert table["structured_content"]["fallback_cell_count"] == 1
assert table["warnings"] == ["表格有 1 个单元格未翻译，已保留原文"]

public = client.get(
    f"/api/documents/{document_id}/read/{version.id}"
).json()
public_table = next(unit for unit in public["units"] if unit["type"] == "table")
assert public_table["structured_content"]["translated_rows"][0][1] == "介质说明"
assert public_table["structured_content"]["fallback_cell_count"] == 1
```

- [ ] **Step 2: Run the integration test and verify RED**

Run:

```bash
.venv/bin/python -m pytest -q tests/test_docx_library.py -k "partial_table_cell_fallback"
```

Expected: `version.stats["untranslated"]` is `0`, or partial metadata/warning is missing downstream.

- [ ] **Step 3: Add fallback cells to untranslated statistics**

Keep the existing non-success unit count and add the already sanitized local count exactly once:

```python
unit_failures = sum(
    unit["translation_status"] not in {"success", "skipped"}
    for unit in comparison["units"]
    if unit["source_content"] or unit["type"] == "table"
)
raw_fallback_cells = local_stats.get("fallback_count", 0)
if type(raw_fallback_cells) is not int or raw_fallback_cells < 0:
    raise ValueError("DOCX 表格 fallback 统计无效")
fallback_cells = raw_fallback_cells
untranslated = unit_failures + fallback_cells
```

Because partial tables remain top-level `success`, their fallback cells are not double-counted. Validate the count is an exact non-negative integer before publishing stats.

- [ ] **Step 4: Run the phase-focused regression suites**

Run:

```bash
.venv/bin/python -m pytest -q \
  tests/test_docx_content_list.py \
  tests/test_content_list_translation.py \
  tests/test_docx_content_list_writer.py \
  tests/test_document_comparison.py \
  tests/test_docx_library.py \
  tests/test_document_package.py \
  tests/test_document_permissions.py
node --test tests/js/test_library_reader.js
```

Expected: all pass.

- [ ] **Step 5: Stage only the new worker hunk and its test**

Record the pre-existing `worker.py` diff before staging. Use a focused index patch or interactive hunk selection; never stage the unrelated `native_text_summary` change:

```bash
git diff -- worker.py
git add tests/test_docx_library.py
git add -p worker.py
git diff --cached -- worker.py tests/test_docx_library.py
git diff --cached --check
git commit -m "fix: count docx table cell fallbacks"
```

The cached worker diff must contain only the `unit_failures`/`fallback_cells` statistics change.

### Task 6: Full verification and independent reviews

**Files:**
- Verify only; no planned production changes.

- [ ] **Step 1: Compile the complete workspace**

```bash
.venv/bin/python -m compileall -q .
```

Expected: exit code `0`.

- [ ] **Step 2: Run the full Python and reader suites**

```bash
.venv/bin/python -m pytest -q
node --test tests/js/test_library_reader.js
```

Expected: zero failures; platform skips must be identified and unchanged.

- [ ] **Step 3: Audit commit scope and workspace residue**

```bash
git status --short
git diff --check
git diff --cached --check
git log --oneline --decorate -8
```

Expected: index empty; all pre-existing unrelated worktree changes remain unstaged; task commits contain no secrets, business text, raw model response, generated artifacts, or task output.

- [ ] **Step 4: Run clean-snapshot verification**

Create an explicit temporary directory, export `HEAD` with `git archive`, and run the phase-focused suites there. Do not delete or reset the shared worktree. Expected: the same focused Python and Node results as the shared workspace.

- [ ] **Step 5: Complete two-stage review**

First request an independent spec review against
`docs/superpowers/specs/2026-08-11-docx-table-cell-fallback-design.md` and this plan. Repair every blocking finding and re-run the focused/full gates. Only after spec approval, request an independent quality/security review covering table-ID/shape integrity, engineering-token duplication, source/error leakage, API schema, cancellation, atomic publication, stats de-duplication, and dirty-worktree commit scope. The task is complete only after both reviewers return `APPROVED` for the exact final commits.
