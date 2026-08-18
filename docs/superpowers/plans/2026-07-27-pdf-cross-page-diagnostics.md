# PDF 跨页候选诊断 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 在每次 PDF 翻译版本中持久化可审计的跨页段落候选报告，不改变现有稳定 ID 批量翻译与页面渲染边界。

**Architecture:** `core/pdf_text_translation.py` 已使用 `_cross_page_continuation` 判断相邻正文块是否应在同一语义批次中翻译。将该判断抽取为报告生成器：报告逐条保存相邻块 ID、页码、边界框、原文和通过/未通过的明确原因。`translate_pdf_ir` 仅在本任务的 `raw_dir` 原子写入 `cross_page_candidates.json`；不读取旧版本结果，也不跳过任何模型调用，符合 PDF 每次请求新建版本的约束。

**Tech Stack:** Python 3.11+、asyncio、DocumentIR、pytest。

---

## File structure

- Modify: `core/pdf_text_translation.py` — 生成候选诊断、以单一判定函数驱动报告和语义分组、原子写入本版本诊断文件。
- Modify: `tests/test_pdf_text_translation.py` — 覆盖合格跨页候选、句末拒绝、原子报告输出及报告不改变翻译 ID 顺序。
- No new persisted model fields — 报告属于版本输出目录的诊断附件，不能进入 `DocumentIR` 或 API 任务结果，避免泄露原文到列表接口。

### Task 1: Define deterministic cross-page diagnostics

**Files:**
- Modify: `core/pdf_text_translation.py`
- Test: `tests/test_pdf_text_translation.py`

- [ ] **Step 1: Write the failing report-shape test**

```python
def test_cross_page_diagnostics_describe_accepted_and_rejected_neighbors():
    tail = BlockIR("tail", "paragraph", 0, 0, [80, 820, 900, 980], source_content="Continue")
    head = BlockIR("head", "paragraph", 1, 0, [82, 40, 900, 180], source_content="on next page")
    ended = BlockIR("ended", "paragraph", 3, 0, [82, 40, 900, 180], source_content="Finished.")
    report = pdf_translation.cross_page_candidates(_ir(tail, head, ended))
    assert report == [
        {"left_id": "tail", "right_id": "head", "left_page": 1, "right_page": 2,
         "accepted": True, "reason": "adjacent_pages_open_sentence_geometry", "left_text": "Continue", "right_text": "on next page"},
        {"left_id": "head", "right_id": "ended", "left_page": 2, "right_page": 4,
         "accepted": False, "reason": "not_adjacent_pages", "left_text": "on next page", "right_text": "Finished."},
    ]
```

- [ ] **Step 2: Run the test and verify it fails**

Run: `.venv/bin/python -m pytest -q tests/test_pdf_text_translation.py::test_cross_page_diagnostics_describe_accepted_and_rejected_neighbors`

Expected: FAIL because `cross_page_candidates` does not exist.

- [ ] **Step 3: Implement a reason-returning predicate and report builder**

Add a private `_cross_page_continuation_reason(left, right) -> str` which returns exactly one of `"adjacent_pages_open_sentence_geometry"`, `"not_paragraph_pair"`, `"not_adjacent_pages"`, `"sentence_ended"`, `"missing_text"`, or `"geometry_or_case_mismatch"`. Make `_cross_page_continuation` return `reason == "adjacent_pages_open_sentence_geometry"`. Add `cross_page_candidates(ir)` that sorts blocks by `(page, order, id)`, considers only consecutive paragraph blocks, and returns dictionaries with one-based page numbers and text capped at 800 characters. This preserves the existing translation condition while making every qualifying adjacency auditable.

- [ ] **Step 4: Run the focused test**

Run: `.venv/bin/python -m pytest -q tests/test_pdf_text_translation.py::test_cross_page_diagnostics_describe_accepted_and_rejected_neighbors`

Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add core/pdf_text_translation.py tests/test_pdf_text_translation.py
git commit -m "feat: describe PDF cross-page candidates"
```

### Task 2: Persist the report per new PDF version

**Files:**
- Modify: `core/pdf_text_translation.py`
- Test: `tests/test_pdf_text_translation.py`

- [ ] **Step 1: Write the failing persistence test**

```python
def test_translate_pdf_ir_writes_version_local_cross_page_diagnostics(monkeypatch, tmp_path):
    monkeypatch.setattr(pdf_translation, "llm", TextOnlyFake())
    ir = _ir(
        BlockIR("tail", "paragraph", 0, 0, [80, 820, 900, 980], source_content="Pump"),
        BlockIR("head", "paragraph", 1, 0, [82, 40, 900, 180], source_content="station"),
    )
    asyncio.run(pdf_translation.translate_pdf_ir(ir, raw_dir=tmp_path, cfg=_cfg()))
    report = json.loads((tmp_path / "cross_page_candidates.json").read_text(encoding="utf-8"))
    assert report["schema_version"] == 1
    assert report["candidates"][0]["accepted"] is True
    assert report["candidates"][0]["left_id"] == "tail"
```

- [ ] **Step 2: Run the test and verify it fails**

Run: `.venv/bin/python -m pytest -q tests/test_pdf_text_translation.py::test_translate_pdf_ir_writes_version_local_cross_page_diagnostics`

Expected: FAIL because the report file is absent.

- [ ] **Step 3: Add atomic write before model calls**

When `raw_dir is not None`, call `cross_page_candidates(output)` after cancellation checking and before `llm.translate_batch`. Serialize exactly `{"schema_version": 1, "candidates": candidates}` with `ensure_ascii=False` and `indent=2` to `raw_dir / ".cross_page_candidates.json.tmp"`; replace the final `cross_page_candidates.json` with `Path.replace`. Remove the temporary file in a `finally` block if cancellation or I/O fails. Do not add candidate content to task progress, task API responses, logs, or `DocumentIR`.

- [ ] **Step 4: Run focused tests**

Run: `.venv/bin/python -m pytest -q tests/test_pdf_text_translation.py -k 'cross_page or raw_reply_files'`

Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add core/pdf_text_translation.py tests/test_pdf_text_translation.py
git commit -m "feat: save PDF cross-page diagnostics"
```

### Task 3: Verify pipeline compatibility and source filtering

**Files:**
- Test: `tests/test_mineru_client.py`
- Test: `tests/test_pdf_text_translation.py`

- [ ] **Step 1: Add a MinerU filtering regression assertion**

Extend the MinerU normalization fixture with `header`, `footer`, and `page_number` elements, then assert normalized block IDs/types contain only the content `text` and `table` objects. This documents that the reference project’s cleanup rule is already satisfied at the authoritative parser adapter.

- [ ] **Step 2: Add a no-reuse regression test**

Run `translate_pdf_ir` twice with different empty `raw_dir` directories and a fake model; assert each directory receives its own diagnostics file and the fake model receives two batch calls. This confirms diagnostics do not implement resume/reuse semantics.

- [ ] **Step 3: Run focused suite**

Run: `.venv/bin/python -m pytest -q tests/test_mineru_client.py tests/test_pdf_text_translation.py`

Expected: PASS.

- [ ] **Step 4: Run required repository validation**

Run:

```bash
.venv/bin/python -m compileall -q .
.venv/bin/python -m pytest -q
```

Expected: both commands exit 0.

- [ ] **Step 5: Commit**

```bash
git add tests/test_mineru_client.py tests/test_pdf_text_translation.py
git commit -m "test: cover PDF parse filtering and fresh diagnostics"
```

## Self-review

- **Spec coverage:** Adds only the useful missing reference behavior—cross-page diagnostics—and confirms existing MinerU header/footer/page-number filtering. Stable IDs, table translation, structured QA, fresh PDF translations, and output privacy remain unchanged.
- **Placeholder scan:** No TBD/TODO or unspecified implementation steps remain.
- **Type consistency:** The report is a JSON object with `schema_version: 1` and `candidates: list[dict]`; all described writers and tests use that same shape.
