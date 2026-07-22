# MinerU Markdown Text Translation Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Replace the active PDF fast path with a fresh-per-request, full-document MinerU parse followed by page-scoped plain-text translation, original-image rendering, deterministic Markdown output, and page-synchronized bilingual reading.

**Architecture:** The source PDF remains the page-count authority, while MinerU `content_list.json`, `middle.json`, and extracted assets become the only PDF content source. A PDF-specific translator sends stable plain-text units to the configured `translation_model`; page IDs, block IDs, images, and Markdown syntax remain outside the model. Every translation request creates a new version and version-local parse directory, so historical results remain readable but are never reused.

**Tech Stack:** Python 3.11, FastAPI, SQLAlchemy, PyMuPDF, httpx/OpenAI-compatible APIs, Jinja2, vanilla JavaScript, pytest.

---

## Working-tree safety

The branch already contains user-owned uncommitted changes in deployment files, documentation, `core/document_pipeline.py`, and related tests. Before every task:

```bash
git status --short
git diff -- <files listed for this task>
```

Preserve unrelated edits. Stage only the paths listed in the task; for an overlapping file, inspect the complete staged diff before committing:

```bash
git diff --cached --check
git diff --cached --stat
```

Do not stage `.env.example`, Docker/DockPilot files, `tmp/`, or unrelated documentation unless the task explicitly lists them.

## File responsibility map

- `core/document_ir.py`: backward-compatible page parse status.
- `core/mineru_client.py`: safe MinerU ZIP normalization; preserve source order, page indices, and asset references.
- `core/document_pipeline.py`: full-document MinerU orchestration, authoritative pages, page classification, and failed-page previews.
- `core/versioned_translation.py`: shared stable translation-unit collection and assignment helpers used by existing local-document translation.
- `core/pdf_text_translation.py`: new PDF-only plain-text translation runner; no JSON batch or multimodal calls.
- `core/pdf_markdown.py`: new deterministic translated Markdown renderer.
- `core/document_images.py`: original-only PDF image export while retaining the existing compatibility exporter for non-PDF documents.
- `core/document_package.py`: optional translated Markdown package artifact.
- `worker.py`: choose the PDF-specific parser/translator/exporters and keep every run version-local.
- `document_api.py`: always create a fresh version and expose Markdown download/reader delivery summary.
- `web/templates/library_reader.html`, `web/static/library_reader.js`, `web/static/app.css`: page-grouped reader and one-way PDF synchronization.
- `web/templates/admin.html`, `web/static/admin_models.js`, `core/service_capability_tests.py`, `config_store.py`, `app.py`: generic translation-model connectivity and real translation tests.
- `README.md`, `AGENTS.md`, `CLAUDE.md`, `docs/DOCKPILOT_DEPLOYMENT.md`: active architecture and operations contract.

### Task 1: Add page status and make MinerU the complete PDF parser

**Files:**
- Modify: `core/document_ir.py`
- Modify: `core/document_pipeline.py`
- Modify: `core/mineru_client.py`
- Test: `tests/test_document_ir.py`
- Test: `tests/test_document_pipeline.py`
- Test: `tests/test_mineru_client.py`

- [ ] **Step 1: Write failing backward-compatibility and page-status tests**

Add these assertions to `tests/test_document_ir.py`:

```python
def test_page_ir_roundtrip_preserves_parse_status_and_warnings(tmp_path):
    ir = DocumentIR(
        "mineru-full-document", "1", "hash", 1,
        pages=[PageIR(0, 612, 792, parse_status="partial", warnings=["图片缺失"])],
    )
    path = tmp_path / "ir.json"
    ir.save(path)

    loaded = DocumentIR.load(path)

    assert loaded.pages[0].parse_status == "partial"
    assert loaded.pages[0].warnings == ["图片缺失"]


def test_old_page_ir_defaults_to_parsed():
    loaded = DocumentIR.from_dict({
        "parser_name": "mineru",
        "source_hash": "hash",
        "page_count": 1,
        "pages": [{"index": 0, "width": 612, "height": 792}],
        "blocks": [],
    })

    assert loaded.pages[0].parse_status == "parsed"
```

Replace the native-fast-path expectations in `tests/test_document_pipeline.py` with full-parse cases:

```python
def test_pdf_always_calls_mineru_for_the_complete_document(tmp_path, monkeypatch):
    source = _pdf(tmp_path / "source.pdf", 2, text="Pump station inlet")
    calls = []

    async def parsed(src, out_dir, source_hash, cfg, **kwargs):
        calls.append((src, out_dir, source_hash, cfg))
        return DocumentIR("mineru", "test", source_hash, 2, [
            PageIR(0, 144, 144), PageIR(1, 144, 144),
        ], [
            BlockIR("p0-b0", "paragraph", 0, 0, [0, 0, 1000, 200], source_content="Page one"),
            BlockIR("p1-b1", "paragraph", 1, 1, [0, 0, 1000, 200], source_content="Page two"),
        ])

    monkeypatch.setattr(pipeline, "parse_document", parsed)
    ir = asyncio.run(pipeline.build_document_ir(source, tmp_path / "out", "sha", {}))

    assert len(calls) == 1
    assert {block.page for block in ir.blocks} == {0, 1}
    assert all(page.parse_status == "parsed" for page in ir.pages)
    assert all(block.locked for block in ir.blocks)


def test_missing_mineru_page_becomes_original_page_figure(tmp_path, monkeypatch):
    source = _pdf(tmp_path / "source.pdf", 2, text="Source")

    async def parsed(*args, **kwargs):
        return DocumentIR("mineru", "test", "sha", 1, [PageIR(0, 144, 144)], [
            BlockIR("p0-b0", "paragraph", 0, 0, [0, 0, 1000, 200], source_content="Page one"),
        ])

    monkeypatch.setattr(pipeline, "parse_document", parsed)
    ir = asyncio.run(pipeline.build_document_ir(source, tmp_path / "out", "sha", {}))

    failed = ir.pages[1]
    fallback = next(block for block in ir.blocks if block.page == 1)
    assert failed.parse_status == "failed"
    assert fallback.type == "figure"
    assert fallback.structured_content["unparsed_page"] is True
    assert (tmp_path / "out" / fallback.asset_ref).is_file()
    assert "未提取到有效内容" in fallback.warnings[0]


def test_total_mineru_failure_delivers_all_original_pages(tmp_path, monkeypatch):
    source = _pdf(tmp_path / "source.pdf", 2, text="Source")

    async def failed(*args, **kwargs):
        raise RuntimeError("service unavailable")

    monkeypatch.setattr(pipeline, "parse_document", failed)
    ir = asyncio.run(pipeline.build_document_ir(source, tmp_path / "out", "sha", {}))

    assert [page.parse_status for page in ir.pages] == ["failed", "failed"]
    assert len([b for b in ir.blocks if b.structured_content.get("unparsed_page")]) == 2
    assert any("MinerU整篇解析失败" in warning for warning in ir.warnings)
```

- [ ] **Step 2: Run the focused tests and verify that the old pipeline fails them**

Run:

```bash
.venv/bin/python -m pytest -q \
  tests/test_document_ir.py \
  tests/test_document_pipeline.py \
  tests/test_mineru_client.py
```

Expected: failures for missing `PageIR.parse_status`, native pages bypassing MinerU, and missing failed-page figures.

- [ ] **Step 3: Extend `PageIR` without breaking positional constructors**

In `core/document_ir.py`, keep the first three fields unchanged and append defaults:

```python
PAGE_PARSE_STATUSES = frozenset({"parsed", "partial", "failed"})


@dataclass
class PageIR:
    index: int
    width: float
    height: float
    parse_status: str = "parsed"
    warnings: list[str] = field(default_factory=list)

    def __post_init__(self):
        if self.parse_status not in PAGE_PARSE_STATUSES:
            self.parse_status = "parsed"
        self.warnings = [str(value) for value in self.warnings]
```

No schema migration is required because `DocumentIR.from_dict()` already constructs `PageIR(**p)` and the new fields have defaults.

- [ ] **Step 4: Replace the active PDF pipeline with full-document MinerU parsing**

In `core/document_pipeline.py`, remove native text extraction, missing-page MinerU recovery, and `_fill_pages_with_multimodal`. Define the active version and entry point as follows:

```python
PDF_MINERU_PIPELINE_VERSION = "mineru-full-document:1"
FOUR_MODEL_PIPELINE_VERSION = PDF_MINERU_PIPELINE_VERSION
_FAILED_PAGE_DPI = 150


async def build_document_ir(
    src: Path,
    out_dir: Path,
    source_hash: str,
    cfg: dict,
    progress=None,
    cancelled=lambda: False,
) -> DocumentIR:
    source, root = Path(src), Path(out_dir)
    root.mkdir(parents=True, exist_ok=True)
    await _report(progress, "准备解析…", 0, 0)
    preflight = await asyncio.to_thread(inspect_pdf, source)
    if cancelled():
        raise asyncio.CancelledError

    await _report(progress, "MinerU整篇解析…", 0, 0)
    request_dir = root / "mineru-request"
    try:
        ir = await parse_document(
            source, request_dir, source_hash, cfg,
            effort="high", cancelled=cancelled,
        )
    except asyncio.CancelledError:
        raise
    except Exception as error:
        detail = safe_exception_detail(error)
        ir = _empty_ir(preflight, source_hash)
        ir.warnings.append(f"MinerU整篇解析失败：{detail}")
        ir.fallback_events.append(FallbackEvent(
            service="MinerU", capability="整篇PDF解析",
            fallback="显示PDF原页", message=f"MinerU整篇解析失败：{detail}",
        ))
    else:
        _promote_mineru_assets(ir, request_dir, root)

    _align_ir_to_pdf(ir, preflight)
    await _report(progress, "整理页码与图片…", 0, preflight.page_count)
    await asyncio.to_thread(_classify_and_fill_pages, ir, source, root)
    for done in range(1, preflight.page_count + 1):
        await _report(progress, "整理页码与图片…", done, preflight.page_count)

    ir.blocks.sort(key=lambda block: (block.page, block.order, block.id))
    for order, block in enumerate(ir.blocks):
        block.order = order
        block.locked = True
        block.final_source = block.final_source or block.source
    ir.parser_name = "mineru-full-document"
    ir.parser_version = PDF_MINERU_PIPELINE_VERSION
    ir.source_hash = source_hash
    ir.stage_versions["parser"] = PDF_MINERU_PIPELINE_VERSION
    ir.save(root / "locked_english_ir.json")
    ir.save(root / "document_ir.json")
    return ir
```

Add deterministic classification and failed-page rendering helpers:

```python
def _classify_and_fill_pages(ir: DocumentIR, source: Path, root: Path) -> None:
    document = fitz.open(source)
    try:
        for page in ir.pages:
            blocks = [block for block in ir.blocks if block.page == page.index]
            page_warnings = list(dict.fromkeys(
                warning for block in blocks for warning in block.warnings
            ))
            usable = any(_block_has_usable_content(block, root) for block in blocks)
            if not usable:
                page.parse_status = "failed"
                _append_failed_page(ir, document[page.index], page.index, root)
            elif page_warnings:
                page.parse_status = "partial"
                page.warnings = page_warnings
            else:
                page.parse_status = "parsed"
    finally:
        document.close()


def _block_has_usable_content(block: BlockIR, root: Path) -> bool:
    structured = block.structured_content or {}
    text_values = [block.source_content]
    text_values.extend(structured.get("items") or [])
    text_values.extend(cell for row in structured.get("rows") or [] for cell in row)
    text_values.extend(structured.get("caption") or [])
    text_values.extend(structured.get("footnote") or [])
    if any(_is_usable_text(value) for value in text_values):
        return True
    if block.asset_ref:
        candidate = (root / block.asset_ref).resolve()
        try:
            candidate.relative_to(root.resolve())
        except ValueError:
            return False
        return candidate.is_file()
    return False


def _append_failed_page(ir: DocumentIR, page: fitz.Page, page_index: int, root: Path) -> None:
    assets = root / "assets"
    assets.mkdir(parents=True, exist_ok=True)
    target = assets / f"unparsed-page-{page_index + 1:04d}.png"
    page.get_pixmap(
        matrix=fitz.Matrix(_FAILED_PAGE_DPI / 72, _FAILED_PAGE_DPI / 72),
        alpha=False,
    ).save(target)
    warning = f"第{page_index + 1}页未提取到有效内容，当前显示原始页面，未翻译"
    ir.pages[page_index].warnings = [warning]
    ir.blocks.append(BlockIR(
        id=f"p{page_index}-unparsed-page", type="figure", page=page_index,
        order=10_000_000 + page_index, bbox=[0, 0, 1000, 1000],
        source="pdf_page_fallback", asset_ref=f"assets/{target.name}",
        structured_content={"unparsed_page": True, "caption": []},
        warnings=[warning], confidence_level="failed", coordinate_space="normalized",
    ))
```

Keep `_promote_mineru_assets`, safe path validation, source-order preservation, and `_align_ir_to_pdf`. Remove any code path that invokes `llm.vision_extract`.

- [ ] **Step 5: Verify MinerU normalization preserves source order and page-local assets**

Extend `tests/test_mineru_client.py` so a ZIP containing text, image, then text on the same page asserts exactly that order and a normalized `assets/<sha>.png` reference. Do not sort blocks by `bbox` in `normalize_output()`.

Run:

```bash
.venv/bin/python -m pytest -q \
  tests/test_document_ir.py \
  tests/test_document_pipeline.py \
  tests/test_mineru_client.py
```

Expected: all selected tests pass.

- [ ] **Step 6: Commit the page-aware full MinerU parser**

```bash
git add core/document_ir.py core/document_pipeline.py core/mineru_client.py \
  tests/test_document_ir.py tests/test_document_pipeline.py tests/test_mineru_client.py
git diff --cached --check
git commit -m "feat: parse every PDF through MinerU"
```

### Task 2: Add a PDF-only plain-text translation runner

**Files:**
- Create: `core/pdf_text_translation.py`
- Modify: `core/versioned_translation.py`
- Modify: `core/document_quality.py`
- Test: `tests/test_pdf_text_translation.py`
- Create: `tests/test_versioned_translation.py`

- [ ] **Step 1: Write failing tests for plain-text calls, page-scoped context, table stability, and fallback**

Create `tests/test_pdf_text_translation.py` with an injected fake exposing only `translate_text`:

```python
import asyncio

import core.pdf_text_translation as pdf_translation
from core.document_ir import BlockIR, DocumentIR, PageIR


class PlainTextLLM:
    def __init__(self, fail_text=""):
        self.calls = []
        self.fail_text = fail_text

    async def translate_text(self, text, glossary_prompt="", cfg=None, raw_cb=None):
        self.calls.append((text, glossary_prompt))
        if self.fail_text and self.fail_text in text:
            raise RuntimeError("offline")
        translations = {
            "Page zero first": "第一页第一段",
            "Page zero second": "第一页第二段",
            "Tag": "位号",
            "Pressure": "压力",
        }
        result = translations[text]
        if raw_cb:
            raw_cb(result)
        return result


def _ir():
    return DocumentIR("mineru-full-document", "1", "hash", 2, [
        PageIR(0, 100, 100), PageIR(1, 100, 100),
    ], [
        BlockIR("p0-a", "paragraph", 0, 0, [0, 0, 1, 1], source_content="Page zero first"),
        BlockIR("p0-b", "paragraph", 0, 1, [0, 0, 1, 1], source_content="Page zero second"),
        BlockIR("p1-a", "table", 1, 2, [0, 0, 1, 1], structured_content={
            "rows": [["Tag", "Pressure"], ["P-101", "1.6 MPa"]],
        }),
    ])


def test_pdf_translation_uses_only_plain_text_calls(monkeypatch):
    fake = PlainTextLLM()
    monkeypatch.setattr(pdf_translation, "llm", fake)
    translated, stats = asyncio.run(pdf_translation.translate_pdf_ir(
        _ir(), cfg={"use_mock": False, "model_profiles": {
            "translation_model": {"enabled": True, "concurrency": 2},
        }}, glossary={},
    ))

    assert stats["total"] == 6
    assert translated.blocks[0].translation.startswith("中文")
    assert translated.blocks[2].structured_content["translated_rows"][1][0] == "P-101"
    assert all(call[0] for call in fake.calls)
    assert "Page zero first" not in next(
        prompt for text, prompt in fake.calls if "Pressure" in text
    )


def test_failed_unit_keeps_source_and_marks_warning(monkeypatch):
    fake = PlainTextLLM(fail_text="second")
    monkeypatch.setattr(pdf_translation, "llm", fake)
    translated, stats = asyncio.run(pdf_translation.translate_pdf_ir(
        _ir(), cfg={"use_mock": False, "model_profiles": {
            "translation_model": {"enabled": True, "concurrency": 1},
        }}, glossary={},
    ))

    block = next(block for block in translated.blocks if block.id == "p0-b")
    assert block.translation == "Page zero second"
    assert block.translation_status == "warning"
    assert "翻译失败，已保留原文" in block.warnings
    assert "p0-b" in stats["untranslated_units"]
```

Add a figure fixture with `caption` and `footnote` and assert both produce translated arrays. Add a synthetic `unparsed_page` figure and assert it causes zero model calls.

Create `tests/test_versioned_translation.py` to pin the shared helper contract:

```python
from core.document_ir import BlockIR, DocumentIR, PageIR
from core.versioned_translation import assign_translation, translation_units


def test_translation_units_and_assignment_include_figure_footnotes():
    block = BlockIR(
        "p0-image", "figure", 0, 0, [0, 0, 1, 1],
        structured_content={"caption": ["Figure one"], "footnote": ["Note one"]},
    )
    ir = DocumentIR("mineru", "1", "hash", 1, [PageIR(0, 100, 100)], [block])

    units, slots = translation_units(ir)
    assign_translation(slots["p0-image:caption:0"], "图一", [])
    assign_translation(slots["p0-image:footnote:0"], "注一", [])

    assert units == {
        "p0-image:caption:0": "Figure one",
        "p0-image:footnote:0": "Note one",
    }
    assert block.structured_content["translated_caption"] == ["图一"]
    assert block.structured_content["translated_footnote"] == ["注一"]
```

- [ ] **Step 2: Run the new tests and verify import/function failures**

Run:

```bash
.venv/bin/python -m pytest -q tests/test_pdf_text_translation.py
```

Expected: collection fails because `core.pdf_text_translation` does not exist.

- [ ] **Step 3: Expose shared unit collection and assignment helpers**

In `core/versioned_translation.py`, rename `_units` to `translation_units` and `_assign` to `assign_translation`, update all internal callers, and add figure footnotes:

```python
elif block.type in {"figure", "chart", "drawing"}:
    for field, kind in (("caption", "caption"), ("footnote", "footnote")):
        for idx, value in enumerate(block.structured_content.get(field) or []):
            if str(value).strip():
                key = f"{block.id}:{kind}:{idx}"
                texts[key], slots[key] = str(value), (block, kind, idx)
```

Extend `assign_translation`:

```python
elif kind in {"caption", "footnote"}:
    source_field = kind
    target_field = f"translated_{kind}"
    source = block.structured_content.get(source_field) or []
    target = block.structured_content.setdefault(target_field, [""] * len(source))
    target[indexes[0]] = value
```

Make the same footnote addition in `core/document_quality._translated_units()` so coverage statistics include it.

- [ ] **Step 4: Implement the PDF-only translator**

Create `core/pdf_text_translation.py` with this public contract:

```python
async def translate_pdf_ir(
    ir: DocumentIR,
    progress=None,
    cancelled=lambda: False,
    raw_dir: Path | None = None,
    *,
    cfg: dict | None = None,
    glossary: dict | None = None,
) -> tuple[DocumentIR, dict]:
```

The implementation must:

```python
async def _translate_one(unit_id, source, slot, *, ir, cfg, glossary_prompt, raw_dir):
    block = slot[0]
    if block.structured_content.get("unparsed_page"):
        return unit_id, source, []
    if not requires_chinese(source):
        return unit_id, source, []
    chunks = split_source(source, settings.doc_chunk_chars)
    translated_chunks = []
    for index, chunk in enumerate(chunks):
        protected = protect(chunk)
        context = page_context(ir, block, limit=200)
        raw_cb = None
        if raw_dir:
            digest = hashlib.sha256(unit_id.encode()).hexdigest()[:16]
            raw_cb = lambda raw, d=digest, i=index: (
                raw_dir / f"translation-{d}-{i:03d}.txt"
            ).write_text(raw, encoding="utf-8")
        async with role_limit("translation_model", cfg):
            candidate = await llm.translate_text(
                protected.text,
                glossary_prompt + context,
                cfg=cfg,
                raw_cb=raw_cb,
            )
        restored, missing = restore(candidate, protected.tokens)
        if missing or not is_real_chinese(chunk, restored):
            raise RuntimeError("translation quality check failed")
        translated_chunks.append(restored)
    return unit_id, " ".join(translated_chunks), []
```

Use `asyncio.gather` for units; `role_limit` enforces `translation_model.concurrency`. Catch exceptions per unit, call `assign_translation(slot, source, ["翻译失败，已保留原文"])`, and continue. Do not call `translate_batch`, `structured_json`, domain detection, term planning, `vision_extract`, or `vision_table` from this module.

`page_context()` includes the immediately previous and next title/paragraph when they exist on the same page, truncated to 200 characters each. `split_source()` must pack sentence-delimited segments up to `settings.doc_chunk_chars`, hard-splitting only a single over-limit segment.

Use these exact helper contracts:

```python
_SENTENCE_BREAK = re.compile(r"(?<=[.!?;。！？；])\s+")


def split_source(source: str, limit: int) -> list[str]:
    limit = max(1, int(limit))
    segments = [part.strip() for part in _SENTENCE_BREAK.split(source) if part.strip()]
    chunks: list[str] = []
    current = ""
    for segment in segments or [source]:
        if len(segment) > limit:
            if current:
                chunks.append(current)
                current = ""
            chunks.extend(segment[index:index + limit] for index in range(0, len(segment), limit))
        elif current and len(current) + 1 + len(segment) > limit:
            chunks.append(current)
            current = segment
        else:
            current = f"{current} {segment}".strip()
    if current:
        chunks.append(current)
    return chunks


def page_context(ir: DocumentIR, block: BlockIR, *, limit: int) -> str:
    peers = [
        item for item in sorted(ir.blocks, key=lambda value: (value.page, value.order, value.id))
        if item.page == block.page and item.type in {"title", "paragraph"}
    ]
    try:
        index = peers.index(block)
    except ValueError:
        return ""
    pieces = []
    if index:
        pieces.append(f"上文：{peers[index - 1].source_content[-limit:]}")
    if index + 1 < len(peers):
        pieces.append(f"下文：{peers[index + 1].source_content[:limit]}")
    if not pieces:
        return ""
    return "以下同页上下文只用于消歧，不要写入译文：" + "；".join(pieces) + "\n"
```

After `asyncio.gather`, preserve `translation_units()` insertion order when assigning results, count every collected unit in `stats["total"]`, and return `failed`, `untranslated`, `failed_units`, and `untranslated_units` with the same public shapes as existing `translate_ir()`.

The public function body is:

```python
async def translate_pdf_ir(
    ir: DocumentIR,
    progress=None,
    cancelled=lambda: False,
    raw_dir: Path | None = None,
    *,
    cfg: dict | None = None,
    glossary: dict | None = None,
) -> tuple[DocumentIR, dict]:
    cfg = deepcopy(cfg) if cfg is not None else config_store.get()
    glossary = deepcopy(glossary or {})
    output = deepcopy(ir)
    units, slots = translation_units(output)
    glossary_prompt = build_glossary_prompt(list(units.values()), glossary)
    if raw_dir:
        raw_dir.mkdir(parents=True, exist_ok=True)
    ordered = list(units.items())
    results = await asyncio.gather(*(
        _translate_one(
            unit_id, source, slots[unit_id], ir=output, cfg=cfg,
            glossary_prompt=glossary_prompt, raw_dir=raw_dir,
        )
        for unit_id, source in ordered
    ), return_exceptions=True)
    failed_units = []
    untranslated_units = []
    for index, ((unit_id, source), result) in enumerate(zip(ordered, results, strict=True)):
        if cancelled():
            raise asyncio.CancelledError
        if isinstance(result, asyncio.CancelledError):
            raise result
        if isinstance(result, BaseException):
            assign_translation(slots[unit_id], source, ["翻译失败，已保留原文"])
            failed_units.append({"id": unit_id, "issues": ["translation_failed"]})
            untranslated_units.append(unit_id)
        else:
            _, translated, issues = result
            assign_translation(slots[unit_id], translated, issues)
        if progress:
            value = progress("文本翻译…", index + 1, len(ordered))
            if hasattr(value, "__await__"):
                await value
    if untranslated_units:
        output.warnings.append(
            f"{len(untranslated_units)}个内容单元翻译失败，已保留原文并标记需复核"
        )
    return output, {
        "total": len(ordered),
        "failed": len(failed_units),
        "failed_units": failed_units,
        "untranslated": len(untranslated_units),
        "untranslated_units": untranslated_units,
        "partial_delivery": bool(untranslated_units),
        "test_only": bool(cfg.get("use_mock")),
    }
```

- [ ] **Step 5: Run translator and existing local-document tests**

Run:

```bash
.venv/bin/python -m pytest -q \
  tests/test_pdf_text_translation.py \
  tests/test_versioned_translation.py \
  tests/test_document_quality.py
```

Expected: all selected tests pass; existing `translate_ir` behavior remains intact for local documents.

- [ ] **Step 6: Commit the PDF plain-text translator**

```bash
git add core/pdf_text_translation.py core/versioned_translation.py \
  core/document_quality.py tests/test_pdf_text_translation.py \
  tests/test_versioned_translation.py tests/test_document_quality.py
git diff --cached --check
git commit -m "feat: translate PDF units as plain text"
```

### Task 3: Generate deterministic Markdown and original-only image artifacts

**Files:**
- Create: `core/pdf_markdown.py`
- Modify: `core/document_images.py`
- Modify: `core/document_package.py`
- Modify: `core/document_export.py`
- Test: `tests/test_pdf_markdown.py`
- Create: `tests/test_document_images.py`
- Test: `tests/test_document_package.py`
- Test: `tests/test_enterprise_pipeline.py`

- [ ] **Step 1: Write failing Markdown, original-image, and package tests**

Create `tests/test_pdf_markdown.py`:

```python
from core.document_ir import BlockIR, DocumentIR, PageIR
from core.pdf_markdown import export_translated_markdown


def test_markdown_is_page_scoped_and_keeps_original_image_path(tmp_path):
    ir = DocumentIR("mineru-full-document", "1", "hash", 2, [
        PageIR(0, 100, 100), PageIR(1, 100, 100, parse_status="failed"),
    ], [
        BlockIR("p0-text", "paragraph", 0, 0, [0, 0, 1, 1],
                source_content="Pump", translation="泵"),
        BlockIR("p0-image", "figure", 0, 1, [0, 0, 1, 1],
                asset_ref="assets/figure.png",
                structured_content={"caption": ["Figure"], "translated_caption": ["图"]}),
        BlockIR("p1-failed", "figure", 1, 2, [0, 0, 1, 1],
                asset_ref="assets/unparsed-page-0002.png",
                structured_content={"unparsed_page": True},
                warnings=["第2页未提取到有效内容，当前显示原始页面，未翻译"]),
    ])

    path = export_translated_markdown(ir, tmp_path / "translated.md")
    text = path.read_text(encoding="utf-8")

    assert text.index("<!-- page:1 -->") < text.index("<!-- page:2 -->")
    assert "泵" in text
    assert "![原始图片](assets/figure.png)" in text
    assert "第2页未提取到有效内容" in text
```

Create `tests/test_document_images.py` with self-contained helpers:

```python
import json

import fitz

from core.document_images import export_original_images
from core.document_ir import BlockIR, DocumentIR, PageIR


def _write_png(path):
    pixmap = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, 20, 20), False)
    pixmap.clear_with(220)
    pixmap.save(path)


def _visual_ir(asset_ref):
    return DocumentIR("mineru-full-document", "1", "hash", 1, [PageIR(0, 100, 100)], [
        BlockIR("p0-image", "figure", 0, 0, [0, 0, 1000, 1000], asset_ref=asset_ref),
    ])


def test_pdf_original_image_export_never_creates_translated_bitmap(tmp_path):
    source = tmp_path / "assets" / "figure.png"
    source.parent.mkdir()
    _write_png(source)
    ir = _visual_ir("assets/figure.png")

    result = export_original_images(ir, tmp_path / "images", base_dir=tmp_path)
    mapping = json.loads(result.image_map.read_text(encoding="utf-8"))

    assert (tmp_path / "images" / mapping["images"][0]["original"]).read_bytes() == source.read_bytes()
    assert mapping["images"][0].get("translated", "") == ""
    assert not (tmp_path / "images" / "translated").exists()
```

Extend `tests/test_document_package.py` to pass `translated_markdown` and assert the manifest contains that role, while an existing package without Markdown still verifies.

- [ ] **Step 2: Run focused tests and verify missing symbols**

Run:

```bash
.venv/bin/python -m pytest -q \
  tests/test_pdf_markdown.py \
  tests/test_document_images.py \
  tests/test_document_package.py
```

Expected: failures because `pdf_markdown` and `export_original_images` do not exist and the package rejects the new role.

- [ ] **Step 3: Implement deterministic Markdown rendering**

Create `core/pdf_markdown.py` with `export_translated_markdown(ir, destination) -> Path`. Sort blocks by `(page, order, id)`, emit every PDF page even when it has no normal blocks, and render:

```python
def export_translated_markdown(ir: DocumentIR, destination: Path) -> Path:
    by_page = {page.index: [] for page in ir.pages}
    for block in sorted(ir.blocks, key=lambda item: (item.page, item.order, item.id)):
        by_page.setdefault(block.page, []).append(block)
    lines = []
    for page in sorted(ir.pages, key=lambda item: item.index):
        number = page.index + 1
        lines.extend([f"<!-- page:{number} -->", "", f"## 第 {number} 页", ""])
        for block in by_page.get(page.index, []):
            lines.extend(_block_markdown(block))
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")
    return destination
```

`_block_markdown()` must escape table pipes, use translated values with source fallback, output only validated relative `asset_ref` values, and prepend a blockquote warning for `unparsed_page` figures.

Implement the renderer with explicit per-type branches:

```python
def _block_markdown(block: BlockIR) -> list[str]:
    structured = block.structured_content or {}
    warnings = [f"> ⚠ {warning}" for warning in block.warnings]
    if block.type == "title":
        level = min(6, max(1, int(structured.get("level") or 2)))
        return [f"{'#' * level} {block.translation or block.source_content}", ""]
    if block.type in {"paragraph", "equation"}:
        return [str(block.translation or block.source_content), ""]
    if block.type == "list":
        values = structured.get("translated_items") or structured.get("items") or []
        return [*(f"- {value}" for value in values), ""]
    if block.type == "table":
        rows = structured.get("translated_rows") or structured.get("rows") or []
        if not rows:
            return warnings + [""]
        width = max(len(row) for row in rows)
        normalized = [list(row) + [""] * (width - len(row)) for row in rows]
        escaped = [[str(cell).replace("|", "\\|").replace("\n", " ") for cell in row]
                   for row in normalized]
        return [
            "| " + " | ".join(escaped[0]) + " |",
            "| " + " | ".join("---" for _ in range(width)) + " |",
            *("| " + " | ".join(row) + " |" for row in escaped[1:]),
            "",
        ]
    if block.type in {"figure", "chart", "drawing"}:
        path = Path(block.asset_ref or "")
        safe = bool(path.parts) and not path.is_absolute() and ".." not in path.parts
        lines = warnings if structured.get("unparsed_page") else []
        if safe:
            lines.append(f"![原始图片]({path.as_posix().replace(' ', '%20')})")
        captions = structured.get("translated_caption") or structured.get("caption") or []
        footnotes = structured.get("translated_footnote") or structured.get("footnote") or []
        lines.extend(str(value) for value in [*captions, *footnotes] if str(value).strip())
        return [*lines, ""]
    return warnings + [""]
```

- [ ] **Step 4: Add an original-only PDF image exporter**

Keep `export_image_pairs()` for non-PDF compatibility. Add `export_original_images()` that uses `_resolve_asset()` and does not call `_render_overlay()`:

```python
def export_original_images(ir: DocumentIR, out_dir: Path, *, base_dir: Path) -> ImagePairResult:
    original_dir = out_dir / "original"
    original_dir.mkdir(parents=True, exist_ok=True)
    records, exported, failed, used_names = [], [], [], set()
    for block in ir.blocks:
        if block.type not in VISUAL_TYPES or not block.asset_ref:
            continue
        record = {"block_id": block.id, "original": "", "translated": "", "status": "ok"}
        try:
            asset = _resolve_asset(base_dir, block.asset_ref)
            name = _unique_name(asset.name or f"{block.id}.png", used_names, block.id)
            target = original_dir / name
            shutil.copy2(asset, target)
            record["original"] = f"original/{name}"
            exported.append(block.id)
        except Exception as error:
            record.update(status="failed", error=f"原图导出失败：{error}")
            failed.append(block.id)
        records.append(record)
    image_map = out_dir / "image-map.json"
    image_map.write_text(
        json.dumps({"schema_version": 2, "images": records}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return ImagePairResult(out_dir, image_map, exported, failed)
```

Update reader/export consumers later to choose this function only for PDF.

- [ ] **Step 5: Make translated Markdown an optional verified package role**

Refactor `core/document_package.py` constants so the current roles remain required and Markdown is allowed when supplied:

```python
REQUIRED_INPUT_ROLES = {
    "source", "layout_pdf", "reader_pdf", "editable_docx", "bilingual_web", "images",
}
OPTIONAL_INPUT_ROLES = {"translated_markdown"}
ALLOWED_INPUT_ROLES = REQUIRED_INPUT_ROLES | OPTIONAL_INPUT_ROLES
REQUIRED_ROLES = REQUIRED_INPUT_ROLES | {"quality_html", "quality_json"}
ALLOWED_ROLES = REQUIRED_ROLES | OPTIONAL_INPUT_ROLES
```

`build_package()` rejects missing required or unknown roles. `_copy_inputs()` copies `translated_markdown` to `outputs/中文译文.md` only when present. `verify_manifest()` requires `REQUIRED_ROLES.issubset(roles)` and rejects `roles - ALLOWED_ROLES`.

In `core/document_export.py`, make every figure exporter skip overlay work for `structured_content.unparsed_page`; reader-style exports show the page preview and warning, while the fixed-layout exporter leaves the original source page untouched.

Render translated footnotes directly after captions in `render_html()`, `_append_docx_block()`, and `_export_reader_pdf_fitz()`:

```python
footnotes = (
    block.structured_content.get("translated_footnote")
    or block.structured_content.get("footnote")
    or []
)
for footnote in footnotes:
    parts.append(f"<figcaption>{html.escape(str(footnote))}</figcaption>")
```

`export_fixed_layout_pdf()` already skips all figure/chart/drawing blocks through `export_ir_layout_pdf`; add a regression assertion rather than rasterizing the failed-page preview over the source page.

- [ ] **Step 6: Run artifact tests**

```bash
.venv/bin/python -m pytest -q \
  tests/test_pdf_markdown.py \
  tests/test_document_images.py \
  tests/test_document_package.py \
  tests/test_enterprise_pipeline.py
```

Expected: all selected tests pass.

- [ ] **Step 7: Commit deterministic Markdown and original images**

```bash
git add core/pdf_markdown.py core/document_images.py core/document_package.py \
  core/document_export.py tests/test_pdf_markdown.py tests/test_document_images.py \
  tests/test_document_package.py tests/test_enterprise_pipeline.py
git diff --cached --check
git commit -m "feat: export page-scoped Markdown and original images"
```

### Task 4: Always create and execute a fresh PDF translation version

**Files:**
- Modify: `document_api.py`
- Modify: `worker.py`
- Modify: `web/static/library.js`
- Modify: `web/templates/library_reader.html`
- Test: `tests/test_docx_library.py`
- Test: `tests/test_document_package.py`

- [ ] **Step 1: Write failing API and worker freshness tests**

Add to `tests/test_docx_library.py` using the existing `library_env` fixture:

```python
def test_pdf_translation_requests_always_create_new_versions(db_session, library_env):
    client = _client(db_session, library_env.alice)
    document_id = _upload(client, name="source.pdf", payload=_pdf_bytes()).json()["document_id"]

    first = client.post(f"/api/documents/{document_id}/translations").json()
    second = client.post(f"/api/documents/{document_id}/translations").json()

    assert first["reused"] is False
    assert second["reused"] is False
    assert first["task_id"] != second["task_id"]
    assert first["version"]["id"] != second["version"]["id"]


def test_two_pdf_versions_call_mineru_twice_and_never_read_parse_cache(
    db_session, library_env, monkeypatch,
):
    client = _client(db_session, library_env.alice)
    document_id = _upload(client, name="source.pdf", payload=_pdf_bytes()).json()["document_id"]
    calls = []

    async def build(src, out_dir, source_hash, cfg, progress, cancel):
        calls.append(Path(out_dir))
        ir = DocumentIR("mineru-full-document", "1", source_hash, 1, [PageIR(0, 100, 100)], [
            BlockIR("p0-b0", "paragraph", 0, 0, [0, 0, 1, 1],
                    source_content="Flow meter", locked=True),
        ])
        ir.save(Path(out_dir) / "locked_english_ir.json")
        return ir

    monkeypatch.setattr(worker, "build_document_ir", build)
    monkeypatch.setattr(worker, "translate_pdf_ir", _fake_translate_ir)
    first = client.post(f"/api/documents/{document_id}/translations").json()
    second = client.post(f"/api/documents/{document_id}/translations").json()
    asyncio.run(worker.run_document_task_async(first["task_id"]))
    asyncio.run(worker.run_document_task_async(second["task_id"]))

    assert len(calls) == 2
    assert calls[0] != calls[1]
    assert all("versions" in path.parts for path in calls)
```

Update the test fixture to monkeypatch `worker.translate_pdf_ir` separately from the existing local `worker.translate_ir`.

- [ ] **Step 2: Run freshness tests and observe reuse/cache failures**

```bash
.venv/bin/python -m pytest -q \
  tests/test_docx_library.py::test_pdf_translation_requests_always_create_new_versions \
  tests/test_docx_library.py::test_two_pdf_versions_call_mineru_twice_and_never_read_parse_cache
```

Expected: the second API call reports reuse or the worker reads the shared parse directory.

- [ ] **Step 3: Simplify `create_translation()` to always insert a new row**

Keep the `force` query parameter for old callers but ignore it. Replace signature lookup/resurrection with:

```python
base_signature, model_fp, glossary_fp = _provisional_signature(asset)
signature = hashlib.sha256(
    f"{base_signature}:{user.id}:{new_id()}".encode()
).hexdigest()
version = TranslationVersion(
    asset_id=asset.id,
    created_by_id=user.id,
    signature=signature,
    status="queued",
    model_fingerprint=model_fp,
    glossary_version=glossary_fp,
    parser_version=(
        LOCAL_DOCUMENT_PIPELINE_VERSION if is_local_document_suffix(asset.suffix) else ""
    ),
)
db.add(version)
db.flush()
```

Delete the `select(...signature...)`, row lock, resurrection, and `IntegrityError` winner paths. Return `{"reused": False, ...}` unconditionally. Keep upload blob hash deduplication unchanged.

- [ ] **Step 4: Make the worker use only version-local PDF state**

In `worker.py`:

- import `translate_pdf_ir`, `export_translated_markdown`, and `export_original_images`;
- remove `_parse_fingerprint()` and shared `parse-{fingerprint}` reads;
- for PDF, set `final_dir = PARSE_DIR / asset_id / "versions" / version_id` and call `build_document_ir(src, out_dir, ...)` directly;
- for local documents, retain the existing local IR path and `translate_ir()` behavior;
- call `translate_pdf_ir()` only for PDF;
- create `translated.md` and original-image outputs only for PDF;
- add Markdown to `required_artifacts` and `PackageInput.artifacts` only for PDF.

The translation selection must be explicit:

```python
if suffix == ".pdf":
    translated, stats = await translate_pdf_ir(
        ir, progress, cancel, out_dir / "raw_responses",
        cfg=cfg, glossary=glossary_snapshot,
    )
else:
    translated, stats = await translate_ir(
        ir, progress, cancel, out_dir / "raw_responses",
        cfg=cfg, glossary=glossary_snapshot, allow_partial_delivery=True,
    )
```

For PDF exports:

```python
markdown_path = export_translated_markdown(translated, out_dir / "translated.md")
images = export_original_images(translated, out_dir / "images", base_dir=out_dir)
```

Populate quality summary fields from pages and translation stats:

```python
page_statuses = {status: [] for status in ("parsed", "partial", "failed")}
for page in translated.pages:
    page_statuses[page.parse_status].append(page.index + 1)
stats["page_summary"] = {
    "total": translated.page_count,
    **{key: value for key, value in page_statuses.items()},
}
stats["mineru_total_failure"] = bool(
    translated.pages and all(page.parse_status == "failed" for page in translated.pages)
)
stats["no_effective_translation"] = bool(
    stats["mineru_total_failure"] or stats.get("total", 0) == stats.get("untranslated", 0)
)
```

Build the final stage from failed pages and untranslated units. Do not label original-page fallback as successful Chinese translation.

- [ ] **Step 5: Add Markdown API/download links and preserve local packages**

In `document_api.EXPORT_ROLES`, add `"markdown": "translated_markdown"`; add `text/markdown; charset=utf-8` media type and `_中文译文.md` filename. `_version()` already exposes `artifact_roles`, so `web/static/library.js` renders the Markdown link only when `v.artifact_roles.includes("translated_markdown")`. In `reader_page()`, pass `markdown_ready` by reading the verified manifest role list, and guard the template link with `{% if markdown_ready %}`.

Run:

```bash
.venv/bin/python -m pytest -q \
  tests/test_docx_library.py \
  tests/test_document_package.py
```

Expected: PDF freshness tests pass and existing DOCX/local document delivery remains green.

- [ ] **Step 6: Commit fresh-version worker integration**

```bash
git add document_api.py worker.py web/static/library.js web/templates/library_reader.html \
  tests/test_docx_library.py tests/test_document_package.py
git diff --cached --check
git commit -m "feat: rerun PDF parsing and translation for every version"
```

### Task 5: Group the reader by page and synchronize the source PDF

**Files:**
- Modify: `document_api.py`
- Modify: `web/templates/library_reader.html`
- Modify: `web/static/library_reader.js`
- Modify: `web/static/app.css`
- Test: `tests/test_document_mode_ui.py`
- Test: `tests/test_docx_library.py`

- [ ] **Step 1: Write failing reader payload and static UI tests**

Add to `tests/test_document_mode_ui.py`:

```python
def test_reader_is_page_grouped_and_has_one_way_pdf_sync():
    html = (ROOT / "web/templates/library_reader.html").read_text(encoding="utf-8")
    script = (ROOT / "web/static/library_reader.js").read_text(encoding="utf-8")

    assert 'class="reader-image-tabs"' not in html
    assert "IntersectionObserver" in script
    assert "200" in script
    assert "reader-page" in script
    assert "unparsed_page" in script
    assert "data-image-mode" not in script
```

Extend a reader API test in `tests/test_docx_library.py` to persist `version.stats["page_summary"]` and assert the response contains a public `delivery_summary` without paths or secrets.

- [ ] **Step 2: Run focused tests and verify the old flat/image-mode reader fails**

```bash
.venv/bin/python -m pytest -q \
  tests/test_document_mode_ui.py::test_reader_is_page_grouped_and_has_one_way_pdf_sync \
  tests/test_docx_library.py -k reader
```

Expected: missing page grouping and observer assertions fail.

- [ ] **Step 3: Attach a safe delivery summary in the reader API**

In `document_api.reader_data()`, add only aggregate fields:

```python
stats = version.stats if isinstance(version.stats, dict) else {}
payload["delivery_summary"] = {
    "page_summary": stats.get("page_summary") or {},
    "mineru_total_failure": bool(stats.get("mineru_total_failure")),
    "no_effective_translation": bool(stats.get("no_effective_translation")),
    "untranslated": int(stats.get("untranslated") or 0),
}
```

Do not expose raw model replies, local paths, service addresses, or exception text.

- [ ] **Step 4: Replace the flat reader with page containers**

In `library_reader.js`, build `Map<number, BlockIR[]>`, render every `data.pages` entry as:

```html
<section class="reader-page" data-page="0">
  <header>第 1 页</header>
  <div class="reader-page-warning"></div>
  <!-- page blocks -->
</section>
```

For figures, always use `original_image_url` or the validated `asset_ref`; remove translated-image selection. When `structured_content.unparsed_page` is true, add class `unparsed-page`, show the page preview, and show the fixed warning before it.

Track the currently linked PDF page:

```javascript
let currentPdfPage = 0;
let pageTimer = 0;
function showPdfPage(page, immediate = false) {
  if (!sourcePdf || page === currentPdfPage) return;
  const apply = () => {
    currentPdfPage = page;
    sourcePdf.src = `/api/documents/${doc}/source#page=${page + 1}`;
  };
  clearTimeout(pageTimer);
  if (immediate) apply(); else pageTimer = setTimeout(apply, 200);
}
const observer = new IntersectionObserver((entries) => {
  const visible = entries.filter(entry => entry.isIntersecting)
    .sort((a, b) => b.intersectionRatio - a.intersectionRatio)[0];
  if (visible) showPdfPage(Number(visible.target.dataset.page || 0));
}, {threshold: [0.25, 0.5, 0.75]});
```

Clicking a block calls `showPdfPage(page, true)` and highlights the block. Do not add reverse iframe-to-reader synchronization.

- [ ] **Step 5: Update reader template and styles**

Remove `.reader-image-tabs` markup and styles. Add `.reader-page`, `.reader-page > header`, `.reader-page-warning`, and `.unparsed-page` styles. The source iframe remains sticky on screens wider than 1050px.

The top banner must distinguish:

- `no_effective_translation`: “本次未生成有效译文，右侧显示原始页面”；
- failed/partial pages: “部分页面未完整解析，已显示原页或保留原文”；
- untranslated units: “部分内容翻译失败，已保留原文”。

- [ ] **Step 6: Run reader tests and commit**

```bash
.venv/bin/python -m pytest -q \
  tests/test_document_mode_ui.py \
  tests/test_docx_library.py -k "reader or source or asset"
git add document_api.py web/templates/library_reader.html \
  web/static/library_reader.js web/static/app.css \
  tests/test_document_mode_ui.py tests/test_docx_library.py
git diff --cached --check
git commit -m "feat: synchronize page-grouped translations with source PDF"
```

### Task 6: Replace multimodal admin checks with generic translation-model tests

**Files:**
- Modify: `core/service_capability_tests.py`
- Modify: `config_store.py`
- Modify: `app.py`
- Modify: `web/templates/admin.html`
- Modify: `web/static/admin_models.js`
- Test: `tests/test_admin_model_config.py`
- Test: `tests/test_model_profiles.py`
- Test: `tests/test_service_capability_tests.py`

- [ ] **Step 1: Replace old admin-test expectations with connectivity and translation**

Update tests to expect:

```python
assert app_module._profile_test_pairs("translation_model", cfg) == [
    ("openai", "connectivity"),
    ("openai", "translation"),
]
```

Add service tests using a fake with `translate_text`:

```python
class TranslationCapabilityLLM:
    def __init__(self, responses):
        self.responses = iter(responses)
        self.calls = []

    async def translate_text(self, text, glossary_prompt="", cfg=None, raw_cb=None):
        self.calls.append((text, cfg["model_profiles"]["translation_model"]["model"]))
        return next(self.responses)


def test_translation_model_connectivity_accepts_any_nonempty_response():
    fake = TranslationCapabilityLLM(["测试"])
    result = asyncio.run(run_capability(
        "openai", "connectivity", _cfg(), client=fake,
    ))
    assert result.ok is True
    assert fake.calls == [("test", "translation")]


def test_translation_sample_requires_chinese_and_protected_values():
    fake = TranslationCapabilityLLM(["泵 P-101 的设计压力为 1.6 MPa。"])
    result = asyncio.run(run_capability(
        "openai", "translation", _cfg(), client=fake,
    ))
    assert result.ok is True
    assert "工程位号、数值和单位保留" in result.summary
```

Add rejection cases for empty output, unchanged English, missing Chinese, changed `P-101`, changed `1.6`, and missing `MPa`.

- [ ] **Step 2: Run focused tests and observe old vision/schema failures**

```bash
.venv/bin/python -m pytest -q \
  tests/test_service_capability_tests.py \
  tests/test_admin_model_config.py \
  tests/test_model_profiles.py
```

Expected: failures because `connectivity` is unknown and `vision` is still required.

- [ ] **Step 3: Implement the two generic text capabilities**

In `core/service_capability_tests.py`:

```python
_ROLE_BY_CAPABILITY = {
    ("openai", "connectivity"): "translation_model",
    ("openai", "translation"): "translation_model",
    ("mineru", "health"): "mineru_api",
    ("mineru", "parse"): "mineru_api",
}


async def _connectivity_test(cfg: dict, client) -> str:
    value = str(await client.translate_text("test", cfg=cfg) or "").strip()
    if not value:
        raise RuntimeError("翻译模型返回空内容")
    return "模型请求成功"


async def _translation_test(cfg: dict, client) -> str:
    source = "The design pressure of pump P-101 is 1.6 MPa."
    value = str(await client.translate_text(source, cfg=cfg) or "").strip()
    if not value or value == source or not re.search(r"[\u3400-\u9fff]", value):
        raise RuntimeError("固定英文样例未返回真实中文译文")
    for protected in ("P-101", "1.6", "MPa"):
        if protected not in value:
            raise RuntimeError(f"固定英文样例未保留{protected}")
    return "英译中通过，工程位号、数值和单位保留"
```

Remove `_vision_test`, `_sample_image`, domain/term schema testing, and all `openai/vision` mapping. Keep MinerU health/parse tests unchanged. The capability endpoint must continue using unsaved, masked form configuration.

In `config_store.py` set:

```python
_REQUIRED_CAPABILITIES = {
    "mineru_api": ("health", "parse"),
    "translation_model": ("connectivity", "translation"),
}
```

Also extend `_TEST_FIELDS` with `concurrency`, `temperature`, and `json_mode`. In `app.py`, use one helper both when recording tests and when rendering `service_statuses`:

```python
def _capability_fingerprint_profile(role: str, cfg: dict) -> dict:
    profile = get_profile(role, cfg)
    if role == "translation_model":
        profile = {
            **profile,
            "temperature": float(cfg.get("temperature", 0.2)),
            "json_mode": bool(cfg.get("json_mode", False)),
        }
    return profile
```

This makes URL, key, model, timeout, concurrency, temperature, or JSON-mode changes invalidate both translation-model results. Add a test that records both capabilities with `temperature=0.2`, changes it to `0.3`, and expects `unverified`.

In `app.py`, update `_PROFILE_TEST_MAPPING` to the same pair. Keep the legacy `/api/admin/test` route mapped to `openai/translation` for compatibility.

- [ ] **Step 4: Make the admin UI model-neutral**

In `admin.html`, use heading “翻译模型” and description “负责英译中，不处理图片或PDF解析”. Replace buttons/results with `openai/connectivity` and `openai/translation`. Remove every multimodal, vision, read-image, and table-recognition label.

In `admin_models.js`:

```javascript
const capabilityLabels = {
  "openai/connectivity": "模型连接",
  "openai/translation": "英译中",
  "mineru/health": "健康检查",
  "mineru/parse": "PDF 解析",
};
```

The overview label is exactly “翻译模型”. “Test all” follows DOM order: connectivity, translation, MinerU health, MinerU parse.

- [ ] **Step 5: Run admin tests and commit**

```bash
.venv/bin/python -m pytest -q \
  tests/test_service_capability_tests.py \
  tests/test_admin_model_config.py \
  tests/test_model_profiles.py
git add core/service_capability_tests.py config_store.py app.py \
  web/templates/admin.html web/static/admin_models.js \
  tests/test_service_capability_tests.py tests/test_admin_model_config.py \
  tests/test_model_profiles.py
git diff --cached --check
git commit -m "feat: test generic translation model capabilities"
```

### Task 7: Align active documentation and remove active multimodal wording

**Files:**
- Modify: `AGENTS.md`
- Modify: `CLAUDE.md`
- Modify: `README.md`
- Modify: `docs/DOCKPILOT_DEPLOYMENT.md`
- Test: `tests/test_document_mode_ui.py`
- Test: `tests/test_admin_model_config.py`

- [ ] **Step 1: Add a repository-wide active-contract assertion**

In `tests/test_document_mode_ui.py`, check only active files rather than historical specs/reports:

```python
def test_active_product_contract_describes_full_mineru_and_text_translation():
    paths = [
        ROOT / "AGENTS.md",
        ROOT / "CLAUDE.md",
        ROOT / "README.md",
        ROOT / "docs/DOCKPILOT_DEPLOYMENT.md",
        ROOT / "web/templates/admin.html",
    ]
    text = "\n".join(path.read_text(encoding="utf-8") for path in paths)
    assert "MinerU整篇" in text or "MinerU 整篇" in text
    assert "翻译模型" in text
    for retired in ("多模态翻译模型", "异常页才", "按页读图兜底"):
        assert retired not in text
```

- [ ] **Step 2: Run the contract test and verify old wording fails**

```bash
.venv/bin/python -m pytest -q \
  tests/test_document_mode_ui.py::test_active_product_contract_describes_full_mineru_and_text_translation
```

Expected: failure from current native-fast-path/multimodal wording.

- [ ] **Step 3: Update active documentation precisely**

Document the two active roles without vendor/model names:

```text
mineru_api：每次任务整篇解析 PDF，返回分页内容、表格、公式和原始图片。
translation_model：只处理英译中纯文本，不读取图片，不负责 PDF 解析。
```

State that every translation creates a fresh parse and translation version; failed pages show original page previews; images remain original; page synchronization is right-to-left only. Remove instructions for configuring or testing visual capability on `translation_model`.

Do not rewrite dated files under `docs/superpowers/specs`, `plans`, or `reports`. Preserve unrelated DockPilot version/package edits already present in the working tree.

- [ ] **Step 4: Run documentation/UI tests and commit only in-scope hunks**

```bash
.venv/bin/python -m pytest -q \
  tests/test_document_mode_ui.py \
  tests/test_admin_model_config.py
git add AGENTS.md CLAUDE.md README.md docs/DOCKPILOT_DEPLOYMENT.md \
  tests/test_document_mode_ui.py tests/test_admin_model_config.py
git diff --cached --check
git commit -m "docs: describe full MinerU text translation workflow"
```

### Task 8: Run end-to-end regression, remove dead active branches, and close out

**Files:**
- Modify: `core/document_pipeline.py` only for dead-import cleanup
- Modify: `worker.py` only for dead helper cleanup
- Modify: `document_api.py` only for dead import cleanup
- Modify: tests named by the failing regression, if a real expectation must change

- [ ] **Step 1: Prove the active call graph has no PDF visual fallback or cache reuse**

Run:

```bash
rg -n "vision_extract|_fill_pages_with_multimodal|_extract_native_text_ir|复用已有解析结果|parse-\{parse_key" \
  core/document_pipeline.py worker.py document_api.py
```

Expected: no matches.

Run:

```bash
rg -n "openai/vision|多模态翻译模型|测试读图与表格" \
  app.py config_store.py core/service_capability_tests.py \
  web/templates/admin.html web/static/admin_models.js
```

Expected: no matches.

- [ ] **Step 2: Run syntax compilation**

```bash
.venv/bin/python -m compileall -q .
```

Expected: exit code 0 and no output.

- [ ] **Step 3: Run focused PDF, reader, package, and admin suites**

```bash
.venv/bin/python -m pytest -q \
  tests/test_document_ir.py \
  tests/test_mineru_client.py \
  tests/test_document_pipeline.py \
  tests/test_pdf_text_translation.py \
  tests/test_pdf_markdown.py \
  tests/test_document_images.py \
  tests/test_document_package.py \
  tests/test_docx_library.py \
  tests/test_document_mode_ui.py \
  tests/test_service_capability_tests.py \
  tests/test_admin_model_config.py \
  tests/test_model_profiles.py
```

Expected: all selected tests pass.

- [ ] **Step 4: Run the complete test suite**

```bash
.venv/bin/python -m pytest -q
```

Expected: all tests pass. Do not weaken a deterministic safety, path, permission, cancellation, terminal-state, or protected-token assertion to make the suite green.

- [ ] **Step 5: Inspect final scope and commit cleanup**

```bash
git status --short
git diff --check
git diff --stat
```

Remove only dead imports/helpers in the active PDF path that the earlier tasks made unreachable. Preserve inactive compatibility modules unless a failing test or active import proves they must change.

```bash
git add core/document_pipeline.py worker.py document_api.py
git diff --cached --check
git commit -m "refactor: remove retired PDF fast-path branches"
```

If there is no cleanup diff, do not create an empty commit.

- [ ] **Step 6: Record final verification evidence**

In the implementation handoff, report:

- compileall result;
- full pytest result and test count;
- two fresh-version IDs from the regression test;
- page-fallback, original-image, Markdown, and admin capability-test coverage;
- any pre-existing unrelated dirty files left untouched.
