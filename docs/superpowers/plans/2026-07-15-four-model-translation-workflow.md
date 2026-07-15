# Four-Model Translation Workflow Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking. This project has explicitly selected inline execution; do not dispatch subagents.

**Goal:** Build the approved automatic four-model workflow: MinerU and Unlimited-OCR parse in parallel, PaddleOCR-VL and Qwen3.6 resolve only suspicious regions, Qwen3.6 translates a locked English IR, and the system publishes a verified complete result package after production-side automatic acceptance.

**Architecture:** Keep the existing official protocol clients and administrator capability probes. Add focused deterministic modules for preflight, source collection, fusion, adjudication, quality gating, artifact generation, and production acceptance; `worker.py` remains the durable coordinator and persists only safe summaries. The implementation is split into three testable milestones—locked English IR, complete result package, and production acceptance gate—but they share one versioned IR and publication contract, so they remain in one ordered plan.

**Tech Stack:** Python 3.11+, asyncio, FastAPI, SQLAlchemy, PyMuPDF, python-docx, WeasyPrint, Jinja2, vanilla JavaScript, pytest, httpx.

---

## File map

Create these focused modules:

- `core/document_preflight.py`: deterministic page inspection and page-type classification.
- `core/document_sources.py`: concurrent MinerU-medium and Unlimited-OCR evidence collection.
- `core/document_fusion.py`: block alignment, conflict detection, protected-token comparison, and confidence calculation.
- `core/document_adjudication.py`: selective MinerU-high, PaddleOCR-VL, and Qwen3.6 adjudication.
- `core/document_quality.py`: translation release gate and safe quality-report payload.
- `core/document_images.py`: original/translated image pairs and label map.
- `core/document_package.py`: HTML/JSON report, manifest, artifact verification, and deterministic ZIP.
- `core/production_acceptance.py`: generated truth corpus, automated acceptance checks, and regression comparison.
- `web/templates/quality_report.html`: offline-readable Chinese quality report.
- `web/static/offline_reader.html`, `web/static/offline_reader.js`, `web/static/offline_reader.css`: self-contained result-package reader assets with embedded document JSON.
- `tests/test_document_preflight.py`, `tests/test_document_sources.py`, `tests/test_document_fusion.py`, `tests/test_document_adjudication.py`, `tests/test_document_quality.py`, `tests/test_document_package.py`, `tests/test_production_acceptance.py`: focused unit and contract tests.

Modify these existing files:

- `core/document_ir.py`: evidence, conflict, confidence, and lock metadata.
- `core/mineru_client.py`: explicit `effort` argument without changing its official REST protocol.
- `core/ocr_adapters.py`: strict Qwen vision-adjudication request returning JSON.
- `core/document_pipeline.py`: replace the current sequential enhancement path with the new orchestrator.
- `core/model_profiles.py`: keep independent per-service concurrency limits for the four GPU services.
- `core/versioned_translation.py`: translate only locked blocks and fail closed on missing real Chinese.
- `core/document_export.py`: reusable reflow HTML/PDF and editable Word export.
- `core/doc_translator.py`: expose the existing fixed-layout PDF renderer as an IR-based adapter; do not duplicate PDF drawing code.
- `worker.py`: staged orchestration, cache reuse, artifact generation, and atomic publication.
- `config.py`, `config_store.py`: workflow gates and acceptance state.
- `models.py`, `storage_paths.py`, `migration_bootstrap.py`, `migrations/versions/20260715_0005_document_package.py`: persist the package manifest path and acceptance state safely.
- `app.py`, `web/templates/admin.html`, `web/static/admin_models.js`: one-click production acceptance and activation gate.
- `document_api.py`, `web/templates/library.html`, `web/templates/library_reader.html`, `web/static/library.js`, `web/static/library_reader.js`, `web/static/app.css`: progress, quality summary, image views, risk filter, and authenticated artifact downloads.
- `README.md`, `AGENTS.md`, `docs/DOCKPILOT_DEPLOYMENT.md`: runtime directories and production acceptance procedure.

## Milestone 1 — Locked English intermediate representation

### Task 1: Version the evidence-bearing DocumentIR

**Files:**
- Modify: `core/document_ir.py`
- Test: `tests/test_document_ir.py`

- [ ] **Step 1: Write the failing round-trip and compatibility tests**

Add tests that require candidate evidence, conflicts, page profiles, and a locked final source while retaining compatibility with existing JSON:

```python
from core.document_ir import BlockCandidate, ConflictRecord, PageProfile


def test_document_ir_roundtrip_preserves_fusion_evidence(tmp_path):
    ir = DocumentIR(
        "four-model-fusion", "1", "hash", 1,
        pages=[PageIR(0, 612, 792)],
        page_profiles=[PageProfile(0, "mixed", 320, 0.45, ["table"])],
        blocks=[BlockIR(
            "p0-b0", "paragraph", 0, 0, [10, 10, 200, 30],
            source_content="FV-101 shall remain open.",
            candidates=[
                BlockCandidate("mineru", "FV-101 shall remain open.", [10, 10, 200, 30]),
                BlockCandidate("unlimited_ocr", "FV-101 shall remain open.", []),
            ],
            final_source="consensus", confidence_level="high", locked=True,
        )],
        conflicts=[ConflictRecord("p0-b0", "text", ["mineru", "unlimited_ocr"], "resolved")],
    )
    path = tmp_path / "ir.json"
    ir.save(path)
    loaded = DocumentIR.load(path)
    assert loaded.blocks[0].locked is True
    assert loaded.blocks[0].candidates[1].service == "unlimited_ocr"
    assert loaded.conflicts[0].kind == "text"


def test_old_document_ir_json_loads_with_empty_fusion_fields():
    loaded = DocumentIR.from_dict({
        "parser_name": "mineru", "source_hash": "hash", "page_count": 0,
        "pages": [], "blocks": [],
    })
    assert loaded.page_profiles == []
    assert loaded.conflicts == []
```

- [ ] **Step 2: Run the focused tests and verify failure**

Run: `pytest tests/test_document_ir.py -v`

Expected: collection fails because `BlockCandidate`, `ConflictRecord`, and `PageProfile` are not defined.

- [ ] **Step 3: Add typed, backward-compatible IR fields**

Implement these public dataclasses and fields; `from_dict` must explicitly normalize nested dictionaries rather than relying on recursive dataclass construction:

```python
IR_SCHEMA_VERSION = 2
CONFIDENCE_LEVELS = {"high", "medium", "low", "failed"}


@dataclass
class PageProfile:
    page: int
    kind: str
    text_chars: int
    image_ratio: float
    signals: list[str] = field(default_factory=list)


@dataclass
class BlockCandidate:
    service: str
    content: str
    bbox: list[float] = field(default_factory=list)
    structured_content: dict[str, Any] = field(default_factory=dict)
    raw_ref: str = ""


@dataclass
class ConflictRecord:
    block_id: str
    kind: str
    services: list[str]
    status: str
    detail: str = ""


@dataclass
class BlockIR:
    id: str
    type: str
    page: int
    order: int
    bbox: list[float]
    angle: int = 0
    source: str = "mineru"
    confidence: float | None = None
    source_content: str = ""
    structured_content: dict[str, Any] = field(default_factory=dict)
    asset_ref: str = ""
    warnings: list[str] = field(default_factory=list)
    translation: Any = ""
    translation_status: str = "pending"
    candidates: list[BlockCandidate] = field(default_factory=list)
    final_source: str = ""
    confidence_level: str = "low"
    locked: bool = False


@dataclass
class DocumentIR:
    parser_name: str
    parser_version: str
    source_hash: str
    page_count: int
    pages: list[PageIR] = field(default_factory=list)
    blocks: list[BlockIR] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    fallback_events: list[FallbackEvent] = field(default_factory=list)
    schema_version: int = IR_SCHEMA_VERSION
    page_profiles: list[PageProfile] = field(default_factory=list)
    conflicts: list[ConflictRecord] = field(default_factory=list)
    stage_versions: dict[str, str] = field(default_factory=dict)
```

Reject unknown confidence values by normalizing them to `low`; preserve existing `FallbackEvent` behavior.

- [ ] **Step 4: Run the focused tests and verify pass**

Run: `pytest tests/test_document_ir.py -v`

Expected: all `tests/test_document_ir.py` tests pass.

- [ ] **Step 5: Commit the IR contract**

```bash
git add core/document_ir.py tests/test_document_ir.py
git commit -m "feat: add evidence-bearing document IR"
```

### Task 2: Add deterministic PDF preflight

**Files:**
- Create: `core/document_preflight.py`
- Create: `tests/test_document_preflight.py`

- [ ] **Step 1: Write classification tests with generated PDFs**

```python
import fitz

from core.document_preflight import inspect_pdf


def _pdf(path, *, text="", full_page_image=False):
    doc = fitz.open()
    page = doc.new_page(width=600, height=800)
    if text:
        page.insert_textbox(fitz.Rect(40, 40, 560, 740), text, fontsize=11)
    if full_page_image:
        pix = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, 300, 400), False)
        pix.clear_with(255)
        page.insert_image(page.rect, stream=pix.tobytes("png"))
    doc.save(path)
    doc.close()


def test_preflight_distinguishes_native_and_scanned_pages(tmp_path):
    native = tmp_path / "native.pdf"
    scan = tmp_path / "scan.pdf"
    _pdf(native, text="Process description " * 80)
    _pdf(scan, full_page_image=True)
    assert inspect_pdf(native).pages[0].kind == "native_text"
    assert inspect_pdf(scan).pages[0].kind == "scan"


def test_preflight_records_large_page_and_table_signals(tmp_path):
    path = tmp_path / "drawing.pdf"
    doc = fitz.open()
    page = doc.new_page(width=2400, height=1600)
    page.draw_rect(fitz.Rect(100, 100, 900, 500))
    page.draw_line((100, 250), (900, 250))
    page.draw_line((500, 100), (500, 500))
    doc.save(path)
    doc.close()
    profile = inspect_pdf(path).pages[0]
    assert "oversized" in profile.signals
    assert "ruled_table" in profile.signals
```

- [ ] **Step 2: Run tests and verify failure**

Run: `pytest tests/test_document_preflight.py -v`

Expected: collection fails because `core.document_preflight` does not exist.

- [ ] **Step 3: Implement preflight without model calls**

Create these stable interfaces:

```python
@dataclass(frozen=True)
class PreflightResult:
    page_count: int
    pages: list[PageProfile]
    source_sha256: str


def inspect_pdf(path: Path) -> PreflightResult:
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    pages = []
    with fitz.open(path) as pdf:
        if pdf.needs_pass:
            raise ValueError("该 PDF 受密码保护，请先解密后再上传。")
        for index, page in enumerate(pdf):
            text = page.get_text("text")
            images = page.get_images(full=True)
            image_area = _image_coverage(page)
            signals = _page_signals(page)
            replacement_ratio = text.count("�") / max(1, len(text))
            if len(text.strip()) < 20 and image_area >= 0.60:
                kind = "scan"
            elif "oversized" in signals or "dense_lines" in signals:
                kind = "drawing"
            elif replacement_ratio > 0.05:
                kind = "mixed"
            elif images and image_area >= 0.20:
                kind = "mixed"
            else:
                kind = "native_text"
            pages.append(PageProfile(index, kind, len(text.strip()), image_area, signals))
    return PreflightResult(len(pages), pages, digest)
```

`_image_coverage` must union image rectangles before dividing by page area so overlapping images are not double-counted. `_page_signals` must emit only the finite vocabulary `oversized`, `ruled_table`, `dense_lines`, `formula_like`, `multi_column`, and `low_text`.

- [ ] **Step 4: Run preflight tests**

Run: `pytest tests/test_document_preflight.py -v`

Expected: all tests pass without network access.

- [ ] **Step 5: Commit preflight**

```bash
git add core/document_preflight.py tests/test_document_preflight.py
git commit -m "feat: classify document pages before model parsing"
```

### Task 3: Collect MinerU and Unlimited-OCR evidence concurrently

**Files:**
- Create: `core/document_sources.py`
- Modify: `core/mineru_client.py`
- Create: `tests/test_document_sources.py`
- Modify: `tests/test_mineru_client.py`

- [ ] **Step 1: Write concurrency, effort, grouping, and failure tests**

```python
import asyncio

from core.document_sources import collect_primary_sources, plan_unlimited_groups


def test_unlimited_groups_use_density_budget_not_fixed_page_count():
    profiles = [
        PageProfile(0, "native_text", 200, 0.1),
        PageProfile(1, "native_text", 9000, 0.1),
        PageProfile(2, "scan", 0, 1.0),
        PageProfile(3, "native_text", 100, 0.0),
    ]
    assert plan_unlimited_groups(profiles, budget=10000) == [[0], [1], [2, 3]]


def test_primary_sources_start_in_parallel(tmp_path, monkeypatch):
    started = set()
    both_started = asyncio.Event()

    async def mineru(*args, **kwargs):
        started.add("mineru")
        if len(started) == 2:
            both_started.set()
        await asyncio.wait_for(both_started.wait(), 0.2)
        return DocumentIR("mineru", "1", "hash", 0)

    async def unlimited(*args, **kwargs):
        started.add("unlimited")
        if len(started) == 2:
            both_started.set()
        await asyncio.wait_for(both_started.wait(), 0.2)
        return [{"pages": [0], "text": "Pump P-101", "raw_ref": "raw/u.json"}]

    monkeypatch.setattr("core.document_sources.parse_document", mineru)
    monkeypatch.setattr("core.document_sources._collect_unlimited", unlimited)
    result = asyncio.run(collect_primary_sources(
        tmp_path / "source.pdf", tmp_path, "hash", {}, [],
    ))
    assert result.mineru is not None
    assert result.unlimited[0]["pages"] == [0]
```

Also add a test to `tests/test_mineru_client.py` asserting that `parse_document(src, out_dir, "hash", cfg, effort="medium", transport=transport)` sends `effort=medium`, and that values outside `{"medium", "high"}` raise `MinerUError` before any request.

- [ ] **Step 2: Run source tests and verify failure**

Run: `pytest tests/test_document_sources.py tests/test_mineru_client.py -v`

Expected: source module import fails and MinerU does not yet accept `effort`.

- [ ] **Step 3: Add explicit MinerU effort**

Change the public signature and request payload:

```python
async def parse_document(
    src: Path,
    out_dir: Path,
    source_hash: str,
    cfg: dict | None = None,
    *,
    effort: str = "high",
    transport=None,
) -> DocumentIR:
    if effort not in {"medium", "high"}:
        raise MinerUError("MinerU effort 必须是 medium 或 high")
    data = {
        "parse_method": "auto",
        "method": "auto",
        "effort": effort,
        "formula_enable": "true",
        "table_enable": "true",
        "image_analysis": "true",
        "return_md": "true",
        "return_middle_json": "true",
        "return_content_list": "true",
        "response_format_zip": "true",
    }
```

- [ ] **Step 4: Implement source collection and safe raw references**

Use this result contract:

```python
@dataclass
class PrimarySources:
    mineru: DocumentIR | None
    unlimited: list[dict]
    failures: list[FallbackEvent]


async def collect_primary_sources(src, out_dir, source_hash, cfg, profiles):
    mineru_task = asyncio.create_task(
        parse_document(src, out_dir / "mineru-medium", source_hash, cfg, effort="medium")
    )
    unlimited_task = asyncio.create_task(
        _collect_unlimited(src, out_dir / "unlimited", cfg, profiles)
    )
    mineru_result, unlimited_result = await asyncio.gather(
        mineru_task, unlimited_task, return_exceptions=True
    )
    failures = []
    mineru = None if isinstance(mineru_result, Exception) else mineru_result
    unlimited = [] if isinstance(unlimited_result, Exception) else unlimited_result
    if isinstance(mineru_result, Exception):
        failures.append(FallbackEvent(
            "MinerU", "medium 文档解析", "Unlimited-OCR + PyMuPDF几何",
            f"MinerU调用失败，使用兜底解析：{str(mineru_result)[:300]}",
        ))
    if isinstance(unlimited_result, Exception):
        failures.append(FallbackEvent(
            "Unlimited-OCR", "全文文字解析", "MinerU",
            f"Unlimited-OCR调用失败，使用MinerU兜底解析：{str(unlimited_result)[:300]}",
        ))
    if mineru is None and not unlimited:
        raise RuntimeError("MinerU 与 Unlimited-OCR 均未返回可用解析结果")
    return PrimarySources(mineru, unlimited, failures)
```

Render Unlimited-OCR input at 300 DPI. `plan_unlimited_groups` must isolate very dense pages, accumulate lighter consecutive pages until the configured character budget, and cap a group at four pages as a safety bound rather than using the current fixed eight-page rule. Each raw response is stored under `raw_responses/` and returned only through a relative `raw_ref`.

- [ ] **Step 5: Run source tests**

Run: `pytest tests/test_document_sources.py tests/test_mineru_client.py -v`

Expected: all tests pass; no test contacts a network service.

- [ ] **Step 6: Commit concurrent source collection**

```bash
git add core/document_sources.py core/mineru_client.py tests/test_document_sources.py tests/test_mineru_client.py
git commit -m "feat: collect parallel document evidence"
```

### Task 4: Align evidence and classify conflicts deterministically

**Files:**
- Create: `core/document_fusion.py`
- Create: `tests/test_document_fusion.py`
- Modify: `core/document_ir.py`

- [ ] **Step 1: Write tests for consensus, omission, protected tokens, and confidence**

```python
from core.document_fusion import extract_protected_tokens, fuse_primary_sources


def test_consensus_block_locks_without_extra_model_call():
    mineru = DocumentIR("mineru", "1", "hash", 1, [PageIR(0, 1000, 1000)], [
        BlockIR("m1", "paragraph", 0, 0, [10, 10, 500, 80], source_content="FV-101 OPEN 12 m3/h")
    ])
    fused = fuse_primary_sources(mineru, [{
        "pages": [0], "text": "FV-101 OPEN 12 m3/h", "raw_ref": "raw/u.json"
    }], [])
    assert fused.blocks[0].locked is True
    assert fused.blocks[0].confidence_level == "high"
    assert fused.conflicts == []


def test_engineering_token_difference_is_a_hard_conflict():
    mineru = DocumentIR("mineru", "1", "hash", 1, [PageIR(0, 1000, 1000)], [
        BlockIR("m1", "paragraph", 0, 0, [10, 10, 500, 80], source_content="FV-101 12 m3/h")
    ])
    fused = fuse_primary_sources(mineru, [{
        "pages": [0], "text": "FV-107 12 m3/h", "raw_ref": "raw/u.json"
    }], [])
    assert fused.blocks[0].locked is False
    assert fused.conflicts[0].kind == "protected_token"


def test_protected_token_extraction_is_ordered_and_exact():
    assert extract_protected_tokens("FV-101 / 12.5 MPa / GB 150-2011") == [
        "FV-101", "12.5", "MPa", "GB 150-2011"
    ]
```

- [ ] **Step 2: Run fusion tests and verify failure**

Run: `pytest tests/test_document_fusion.py -v`

Expected: collection fails because `core.document_fusion` does not exist.

- [ ] **Step 3: Implement canonical text and block matching**

Implement finite conflict kinds: `text`, `structure`, `omission`, `protected_token`, and `coordinate`. Use MinerU for block geometry and reading order. Match Unlimited groups to MinerU blocks by page membership and normalized token overlap; a group may contribute evidence to several MinerU blocks, but its text must never replace an unmatched MinerU block wholesale.

The public function must follow this contract:

```python
def fuse_primary_sources(
    mineru: DocumentIR | None,
    unlimited_groups: list[dict],
    preflight_pages: list[PageProfile],
) -> DocumentIR:
    base = mineru if mineru is not None else _geometry_fallback(unlimited_groups, preflight_pages)
    base.parser_name = "four-model-fusion"
    base.page_profiles = list(preflight_pages)
    for block in base.blocks:
        mineru_candidate = BlockCandidate(
            "mineru" if mineru else "pymupdf",
            _block_text(block),
            list(block.bbox),
            dict(block.structured_content),
        )
        unlimited_candidate = _best_unlimited_candidate(block, unlimited_groups)
        block.candidates = [mineru_candidate]
        if unlimited_candidate is not None:
            block.candidates.append(unlimited_candidate)
        conflict = _classify_conflict(block)
        if conflict is None:
            block.final_source = "consensus"
            block.confidence_level = "high"
            block.locked = True
        else:
            block.confidence_level = "low"
            block.locked = False
            base.conflicts.append(conflict)
    _append_unmatched_unlimited(base, unlimited_groups)
    return base
```

Text similarity must be deterministic and dependency-free: Unicode NFKC, whitespace collapse, case folding, then `difflib.SequenceMatcher`. Any protected-token difference overrides text similarity and becomes `protected_token`.

- [ ] **Step 4: Run fusion and IR tests**

Run: `pytest tests/test_document_fusion.py tests/test_document_ir.py -v`

Expected: all tests pass.

- [ ] **Step 5: Commit deterministic fusion**

```bash
git add core/document_fusion.py core/document_ir.py tests/test_document_fusion.py tests/test_document_ir.py
git commit -m "feat: fuse document parsing evidence"
```

### Task 5: Resolve only suspicious regions

**Files:**
- Create: `core/document_adjudication.py`
- Modify: `core/ocr_adapters.py`
- Modify: `core/mineru_client.py`
- Create: `tests/test_document_adjudication.py`
- Modify: `tests/test_service_capability_tests.py`

- [ ] **Step 1: Write decision-routing and strict-response tests**

```python
import asyncio

from core.document_adjudication import adjudicate_document


def test_high_confidence_blocks_do_not_call_enhancers(monkeypatch):
    ir = DocumentIR("four-model-fusion", "1", "hash", 1, blocks=[
        BlockIR("b1", "paragraph", 0, 0, [0, 0, 1, 1],
                source_content="Pump", locked=True, confidence_level="high")
    ])
    monkeypatch.setattr("core.document_adjudication.paddle_region", lambda *a, **k: (_ for _ in ()).throw(AssertionError()))
    result = asyncio.run(adjudicate_document(ir, None, None, cfg={}))
    assert result.blocks[0].locked is True


def test_qwen_choice_must_reference_a_candidate(monkeypatch, tmp_path):
    ir = DocumentIR("four-model-fusion", "1", "hash", 1, blocks=[
        BlockIR(
            "b1", "paragraph", 0, 0, [0, 0, 1000, 1000],
            source_content="FV-101 OPEN", locked=False, confidence_level="low",
            candidates=[
                BlockCandidate("mineru", "FV-101 OPEN", [0, 0, 1000, 1000]),
                BlockCandidate("unlimited_ocr", "FV-107 OPEN", []),
            ],
        )
    ], conflicts=[ConflictRecord(
        "b1", "protected_token", ["mineru", "unlimited_ocr"], "open"
    )])

    source = tmp_path / "source.pdf"
    pdf = fitz.open()
    pdf.new_page(width=100, height=100).insert_text((10, 20), "FV-101 OPEN")
    pdf.save(source)
    pdf.close()

    async def invalid(*args, **kwargs):
        return {"candidate": "invented", "corrected_text": "NEW TEXT", "reason": "guess", "evidence": []}

    async def no_paddle(*args, **kwargs):
        return {}

    monkeypatch.setattr("core.document_adjudication.vision_adjudicate", invalid)
    monkeypatch.setattr("core.document_adjudication.paddle_region", no_paddle)
    cfg = {"model_profiles": {"vision_review_model": {
        "enabled": True, "base_url": "http://vision/v1", "model": "qwen3.6"
    }}}
    result = asyncio.run(adjudicate_document(ir, source, tmp_path, cfg))
    assert result.blocks[0].confidence_level == "low"
    assert result.blocks[0].source_content != "NEW TEXT"
```

Add a test that a suspicious table calls Paddle first, and a structural page conflict calls MinerU high only for a temporary PDF containing that page.

- [ ] **Step 2: Run adjudication tests and verify failure**

Run: `pytest tests/test_document_adjudication.py tests/test_service_capability_tests.py -v`

Expected: adjudication module import fails and no strict Qwen adjudication adapter exists.

- [ ] **Step 3: Add strict Qwen visual adjudication**

Add this public adapter to `core/ocr_adapters.py`:

```python
async def vision_adjudicate(
    image: bytes,
    candidates: list[dict],
    constraints: list[str],
    cfg: dict | None = None,
) -> dict:
    profile = get_profile("vision_review_model", cfg)
    prompt = (
        "Select one supplied English OCR candidate. Do not translate and do not rewrite. "
        "Return JSON with candidate, corrected_text, reason, evidence, confidence. "
        "corrected_text may only repair characters visible in the crop. "
        + json.dumps({"candidates": candidates, "protected": constraints}, ensure_ascii=False)
    )
    raw = await _chat(profile, prompt, [image], role="vision_review_model")
    parsed = _json_value(raw)
    if not isinstance(parsed, dict):
        raise RuntimeError("Qwen视觉裁决未返回JSON对象")
    allowed = {str(item["id"]) for item in candidates}
    if str(parsed.get("candidate")) not in allowed:
        raise RuntimeError("Qwen视觉裁决选择了不存在的候选")
    return parsed
```

Never persist the crop or candidate text in logs. Raw responses may be written only under the version output directory and referenced relatively.

- [ ] **Step 4: Implement selective routing and fail-safe locking**

`adjudicate_document` must:

1. Ignore already locked, high-confidence blocks.
2. Send suspicious table/formula/chart/drawing regions to PaddleOCR-VL.
3. Rebuild only structural-conflict pages with MinerU `effort="high"` using a temporary page-only PDF.
4. Call Qwen only if candidates still disagree.
5. Set `final_source`, `source_content`, `structured_content`, `confidence_level`, and `locked` together.
6. On Qwen failure, choose the candidate supported by the most independent services, mark `low`, append a structured `FallbackEvent`, and preserve the original conflict record.
7. Leave a block `failed` and unlocked if no candidate contains usable content.

Use this terminal invariant:

```python
def assert_lockable(ir: DocumentIR) -> None:
    failed_pages = sorted({b.page for b in ir.blocks if not b.locked or b.confidence_level == "failed"})
    if failed_pages:
        labels = "、".join(str(page + 1) for page in failed_pages)
        raise RuntimeError(f"第 {labels} 页仍有无法锁定的英文内容，停止正式翻译")
```

- [ ] **Step 5: Run adjudication tests**

Run: `pytest tests/test_document_adjudication.py tests/test_service_capability_tests.py -v`

Expected: all tests pass.

- [ ] **Step 6: Commit selective adjudication**

```bash
git add core/document_adjudication.py core/ocr_adapters.py core/mineru_client.py tests/test_document_adjudication.py tests/test_service_capability_tests.py
git commit -m "feat: adjudicate suspicious document regions"
```

### Task 6: Replace the legacy parser sequence with the four-model orchestrator

**Files:**
- Modify: `core/document_pipeline.py`
- Modify: `core/model_profiles.py`
- Modify: `tests/test_enterprise_pipeline.py`
- Modify: `tests/test_model_profiles.py`
- Modify: `worker.py`

- [ ] **Step 1: Write orchestration order, cache, progress, and fallback tests**

Add tests asserting:

```python
def test_pipeline_runs_preflight_then_parallel_sources_then_fusion_then_adjudication(tmp_path, monkeypatch):
    calls = []
    source = tmp_path / "source.pdf"
    pdf = fitz.open()
    pdf.new_page().insert_text((20, 40), "Pump P-101")
    pdf.save(source)
    pdf.close()
    profile = PageProfile(0, "native_text", 10, 0.0, [])
    preflight = PreflightResult(1, [profile], "hash")
    primary_ir = DocumentIR("mineru", "1", "hash", 1, pages=[PageIR(0, 612, 792)])
    fused_ir = DocumentIR("four-model-fusion", "1", "hash", 1, pages=[PageIR(0, 612, 792)])
    locked_ir = DocumentIR("four-model-fusion", "1", "hash", 1, pages=[PageIR(0, 612, 792)], blocks=[
        BlockIR("b1", "paragraph", 0, 0, [0, 0, 100, 20], source_content="Pump P-101", locked=True)
    ])

    def inspect(_src):
        calls.append("preflight")
        return preflight

    async def collect(*args, **kwargs):
        calls.append("parallel")
        return PrimarySources(primary_ir, [], [])

    def fuse(*args, **kwargs):
        calls.append("fusion")
        return fused_ir

    async def adjudicate(*args, **kwargs):
        calls.append("adjudication")
        return locked_ir

    monkeypatch.setattr(pipeline, "inspect_pdf", inspect)
    monkeypatch.setattr(pipeline, "collect_primary_sources", collect)
    monkeypatch.setattr(pipeline, "fuse_primary_sources", fuse)
    monkeypatch.setattr(pipeline, "adjudicate_document", adjudicate)
    ir = asyncio.run(pipeline.build_document_ir(source, tmp_path / "out", "hash", {}))
    assert calls == ["preflight", "parallel", "fusion", "adjudication"]
    assert all(block.locked for block in ir.blocks)


def test_pipeline_reports_actual_fallback_in_progress(tmp_path, monkeypatch):
    stages = []
    source = tmp_path / "source.pdf"
    pdf = fitz.open()
    pdf.new_page().insert_text((20, 40), "Pump P-101")
    pdf.save(source)
    pdf.close()
    profile = PageProfile(0, "native_text", 10, 0.0, [])

    monkeypatch.setattr(
        pipeline, "inspect_pdf", lambda src: PreflightResult(1, [profile], "hash")
    )

    async def collect(*args, **kwargs):
        return PrimarySources(None, [{
            "pages": [0], "text": "Pump P-101", "raw_ref": "raw/u.json"
        }], [FallbackEvent(
            "MinerU", "medium 文档解析", "Unlimited-OCR + PyMuPDF几何",
            "MinerU调用失败，使用兜底解析",
        )])

    async def adjudicate(ir, *args, **kwargs):
        for block in ir.blocks:
            block.locked = True
        return ir

    monkeypatch.setattr(pipeline, "collect_primary_sources", collect)
    monkeypatch.setattr(pipeline, "adjudicate_document", adjudicate)
    ir = asyncio.run(pipeline.build_document_ir(
        source, tmp_path / "out", "hash", {},
        progress=lambda stage, done, total: stages.append(stage),
    ))
    assert any("MinerU调用失败" in stage and "Unlimited-OCR" in stage for stage in stages)
    assert ir.fallback_events[0].service == "MinerU"
```

Add a worker test proving that an existing `locked_english_ir.json` with matching parse fingerprint skips model parsing, while a changed model or parsing parameter invalidates it.

Add this independent-service concurrency test to `tests/test_model_profiles.py`:

```python
async def peak_independent_roles(cfg, roles):
    active = 0
    peak = 0
    entered = 0
    all_entered = asyncio.Event()

    async def run(role):
        nonlocal active, peak, entered
        async with role_limit(role, cfg):
            active += 1
            peak = max(peak, active)
            entered += 1
            if entered == len(roles):
                all_entered.set()
            await asyncio.wait_for(all_entered.wait(), 0.2)
            active -= 1

    await asyncio.gather(*(run(role) for role in roles))
    return peak


def test_four_gpu_services_do_not_share_one_global_semaphore():
    cfg = {"model_profiles": {
        "mineru_api": {"enabled": True, "concurrency": 1},
        "unlimited_ocr": {"enabled": True, "concurrency": 1},
        "paddle_ocr_vl": {"enabled": True, "concurrency": 1},
        "translation_model": {"enabled": True, "concurrency": 1},
    }}
    assert asyncio.run(peak_independent_roles(cfg, [
        "mineru_api", "unlimited_ocr", "paddle_ocr_vl", "translation_model"
    ])) == 4
```

This verifies that the 8-card deployment is not accidentally serialized by the legacy global model semaphore.

- [ ] **Step 2: Run pipeline tests and verify failure**

Run: `pytest tests/test_enterprise_pipeline.py tests/test_docx_library.py -v`

Expected: the new call-order and locked-cache assertions fail.

- [ ] **Step 3: Implement orchestration with the existing progress callback contract**

`build_document_ir` must preserve `(stage, done, total)` and use these user-facing stages:

```python
async def build_document_ir(src, out_dir, source_hash, cfg, progress=None, cancelled=lambda: False):
    await _report(progress, "分析文档…", 0, 1)
    preflight = await asyncio.to_thread(inspect_pdf, src)
    await _report(progress, "分析文档…", 1, 1)
    if cancelled():
        raise asyncio.CancelledError

    await _report(progress, "MinerU与Unlimited-OCR并行解析…", 0, preflight.page_count)
    sources = await collect_primary_sources(
        src, out_dir, source_hash, cfg, preflight.pages,
        progress=progress, cancelled=cancelled,
    )
    fused = fuse_primary_sources(sources.mineru, sources.unlimited, preflight.pages)
    fused.fallback_events.extend(sources.failures)
    await _report(progress, "检查解析分歧…", preflight.page_count, preflight.page_count)

    locked = await adjudicate_document(fused, src, out_dir, cfg, progress, cancelled)
    assert_lockable(locked)
    locked.stage_versions.update({
        "preflight": "1", "fusion": "1", "adjudication": "1",
    })
    locked.save(out_dir / "locked_english_ir.json")
    return locked
```

Every caught model exception must produce both a progress message naming the failed service and fallback, and a `FallbackEvent` containing the same service/fallback pair.

- [ ] **Step 4: Add parse-cache fingerprinting**

Extend `_parse_fingerprint` in `worker.py` to include enabled service roles, endpoint-neutral model identifiers, MinerU effort, Unlimited grouping budget, DPI, fusion version, and adjudication prompt version. Continue excluding API keys and internal addresses. Reuse only an IR whose `source_hash`, fingerprint sidecar, and `locked` invariant all match.

All new service calls must use `role_limit` for their own role. MinerU, Unlimited-OCR, PaddleOCR-VL, Qwen vision, and Qwen translation must not share the legacy `global_sem`; each role uses its configured concurrency and the deployment can map those roles to independent H20 resources. Within one document, enqueue dense/large pages first on the two parsing lines, then prioritize short Qwen translation batches and pages closest to completing the result package.

- [ ] **Step 5: Run pipeline and worker tests**

Run: `pytest tests/test_enterprise_pipeline.py tests/test_docx_library.py tests/test_document_ir.py tests/test_model_profiles.py -v`

Expected: all tests pass.

- [ ] **Step 6: Commit the locked-English milestone**

```bash
git add core/document_pipeline.py core/model_profiles.py worker.py tests/test_enterprise_pipeline.py tests/test_docx_library.py tests/test_model_profiles.py
git commit -m "feat: orchestrate four-model document parsing"
```

## Milestone 2 — Verified complete result package

### Task 7: Enforce real-Chinese translation and a release quality gate

**Files:**
- Create: `core/document_quality.py`
- Modify: `core/versioned_translation.py`
- Create: `tests/test_document_quality.py`
- Modify: `tests/test_enterprise_pipeline.py`

- [ ] **Step 1: Write tests that reject fake success**

```python
from core.document_quality import PublicationBlocked, evaluate_release


def locked_ir(rows):
    blocks = []
    for order, (block_id, source, translated) in enumerate(rows):
        blocks.append(BlockIR(
            block_id, "paragraph", 0, order, [0, order * 20, 100, order * 20 + 15],
            source_content=source, translation=translated, locked=True,
            confidence_level="high", translation_status="translated",
        ))
    return DocumentIR("four-model-fusion", "1", "hash", 1, blocks=blocks)


def test_release_rejects_source_echo_and_missing_translation():
    ir = locked_ir([
        ("b1", "Control valve", "Control valve"),
        ("b2", "Pump station", ""),
    ])
    with pytest.raises(PublicationBlocked, match="真实中文译文"):
        evaluate_release(ir, required_artifacts={})


def test_release_rejects_changed_protected_tokens():
    ir = locked_ir([("b1", "FV-101 at 12 MPa", "FV-107，压力为12 MPa")])
    with pytest.raises(PublicationBlocked, match="位号"):
        evaluate_release(ir, required_artifacts={})


def test_release_summary_contains_quality_level_and_risk_pages(tmp_path):
    artifact = tmp_path / "r.pdf"
    artifact.write_bytes(b"readable")
    ir = locked_ir([("b1", "Pump station", "泵站")])
    ir.blocks[0].page = 1
    ir.blocks[0].confidence_level = "low"
    result = evaluate_release(ir, required_artifacts={"reader_pdf": artifact})
    assert result["quality_level"] == "可用，建议抽查"
    assert result["risk_pages"] == [2]
```

- [ ] **Step 2: Run quality tests and verify failure**

Run: `pytest tests/test_document_quality.py tests/test_enterprise_pipeline.py -v`

Expected: quality module import fails and source-echo translations are not yet a terminal publication error.

- [ ] **Step 3: Make translation fail closed**

In `translate_ir`, require every locked translatable unit to receive a non-empty value containing meaningful CJK text after protected tokens are restored. Keep stable IDs and contextual batches. Before translation, call the existing `core.engineering_context` classifier once for the document, combine its industry/discipline/document type with the expert glossary and term memory, and create one task-level terminology plan reused by all batches. Each batch receives chapter title, table headers, and immediately adjacent block text as untrusted disambiguation context. After the first pass, call Qwen once with stable IDs and the task terminology plan to return strict JSON issue lists for terminology inconsistency, omission, residual English, protected-token mismatch, and cross-page inconsistency; retranslate only flagged IDs once, then rerun deterministic checks. Qwen review and back-translation difference are risk signals and may trigger retry, but neither can override protected-token truth or invent source content. Batch failure may retry individual units, but if an individual unit still fails, raise `TranslationIncomplete` after collecting all failed IDs; do not return a publishable IR with `translation_status="warning"`.

Use this guard:

```python
_CJK = re.compile(r"[\u3400-\u9fff]")


def is_real_chinese(source: str, translated: str) -> bool:
    value = " ".join(str(translated or "").split())
    return bool(value and value != " ".join(source.split()) and _CJK.search(value))
```

Mock mode remains usable for local pipeline tests, but mock output must be marked `test_only=True` in stats and must never pass the production publication gate when `use_mock` is false.

- [ ] **Step 4: Implement release evaluation and safe quality payload**

`evaluate_release` returns a JSON-safe dictionary with:

```python
{
    "status": "pass",
    "quality_level": "可靠",
    "translated_blocks": 0,
    "translation_coverage": 1.0,
    "protected_token_retention": 1.0,
    "fallback_count": 0,
    "conflict_count": 0,
    "adjudicated_count": 0,
    "risk_pages": [],
    "required_artifacts": {},
    "stage_timings_ms": {},
    "model_versions": {},
}
```

The only visible levels are `可靠`, `可用，建议抽查`, and `存在风险`. Missing translation, a failed page, protected-token mismatch, or missing required artifact raises `PublicationBlocked` and yields no completed version.

- [ ] **Step 5: Run quality and translation tests**

Run: `pytest tests/test_document_quality.py tests/test_enterprise_pipeline.py tests/test_text_protection.py -v`

Expected: all tests pass.

- [ ] **Step 6: Commit release gating**

```bash
git add core/document_quality.py core/versioned_translation.py tests/test_document_quality.py tests/test_enterprise_pipeline.py
git commit -m "feat: gate publication on real Chinese results"
```

### Task 8: Generate translated images and all primary document formats

**Files:**
- Create: `core/document_images.py`
- Modify: `core/document_export.py`
- Modify: `core/doc_translator.py`
- Create: `web/static/offline_reader.html`
- Create: `web/static/offline_reader.js`
- Create: `web/static/offline_reader.css`
- Create: `tests/test_document_package.py`
- Modify: `tests/test_doc_pdf_modes.py`

- [ ] **Step 1: Write artifact and image-map tests**

```python
from core.document_images import export_image_pairs
from core.document_export import export_editable_docx, export_reader_pdf


def test_image_export_keeps_original_and_translated_pair(tmp_path):
    assets = tmp_path / "assets"
    assets.mkdir()
    pix = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, 320, 180), False)
    pix.clear_with(255)
    pix.save(assets / "drawing.png")
    ir = DocumentIR("four-model-fusion", "1", "hash", 1, blocks=[
        BlockIR(
            "d1", "drawing", 0, 0, [0, 0, 1000, 1000],
            asset_ref="assets/drawing.png", locked=True,
            structured_content={
                "labels": [{"text": "Feed pump", "bbox": [10, 10, 120, 40]}],
                "translated_labels": ["进料泵"],
            },
        )
    ])
    result = export_image_pairs(ir, tmp_path / "images", base_dir=tmp_path)
    assert (tmp_path / "images/original/drawing.png").is_file()
    assert (tmp_path / "images/translated/drawing.png").is_file()
    mapping = json.loads((tmp_path / "images/image-map.json").read_text())
    assert mapping["images"][0]["labels"][0] == {
        "english": "Feed pump", "chinese": "进料泵", "protected": False
    }


def test_word_export_uses_native_table_cells(tmp_path):
    ir = DocumentIR("four-model-fusion", "1", "hash", 1, blocks=[
        BlockIR(
            "t1", "table", 0, 0, [0, 0, 1000, 300], locked=True,
            structured_content={
                "rows": [["Tag", "Description"], ["FV-101", "Flow control valve"]],
                "translated_rows": [["位号", "说明"], ["FV-101", "流量控制阀"]],
            },
        )
    ])
    path = export_editable_docx(ir, tmp_path / "translated.docx", base_dir=tmp_path)
    doc = Document(path)
    assert doc.tables[0].cell(1, 0).text == "FV-101"
    assert doc.tables[0].cell(1, 1).text == "流量控制阀"


def test_fixed_layout_pdf_marks_shortened_translation(tmp_path):
    source = tmp_path / "source.pdf"
    pdf = fitz.open()
    pdf.new_page(width=240, height=160).insert_textbox(
        fitz.Rect(10, 10, 80, 30), "Long instruction", fontsize=10
    )
    pdf.save(source)
    pdf.close()
    ir = DocumentIR("four-model-fusion", "1", "hash", 1, pages=[PageIR(0, 240, 160)], blocks=[
        BlockIR(
            "p0-b0", "paragraph", 0, 0, [10, 10, 80, 30],
            source_content="Long instruction",
            translation="这是一个故意超过原始狭小文本框容量的完整中文译文，用于验证明确标记的精简显示。",
            locked=True, translation_status="translated",
        )
    ])
    outputs = export_fixed_layout_pdf(ir, source, tmp_path / "layout.pdf")
    assert outputs.shortened_blocks == ["p0-b0"]
    assert "完整译文见阅读版" in fitz.open(outputs.path)[0].get_text()
```

- [ ] **Step 2: Run export tests and verify failure**

Run: `pytest tests/test_document_package.py tests/test_doc_pdf_modes.py -v`

Expected: new exporter imports fail.

- [ ] **Step 3: Implement original/translated image pairs**

`export_image_pairs` must copy each original image into `images/original/`, create a translated overlay under `images/translated/`, and write `image-map.json`. Protected labels remain unchanged. Descriptive labels are erased only inside their own text boxes; if the Chinese text cannot fit without intersecting non-text geometry, draw a numbered callout outside the drawing region and record `render_mode="callout"`. If overlay generation fails, keep the original and label table, append a block warning, and return a failed item so the quality report marks risk without losing the document.

- [ ] **Step 4: Add reusable format exporters**

Expose these exact functions:

```python
@dataclass(frozen=True)
class FixedLayoutResult:
    path: Path
    shortened_blocks: list[str]


def export_reader_pdf(ir: DocumentIR, dst: Path, *, base_dir: Path) -> Path:
    HTML(string=render_html(ir, base_dir=base_dir), base_url=str(base_dir)).write_pdf(dst)
    return dst


def export_editable_docx(ir: DocumentIR, dst: Path, *, base_dir: Path) -> Path:
    document = Document()
    for block in ir.blocks:
        _append_docx_block(document, block, base_dir)
    document.core_properties.comments = "由JCEC工译生成；服务地址和密钥未写入文档"
    document.save(dst)
    return dst


def export_bilingual_web(ir: DocumentIR, dst_dir: Path, *, base_dir: Path) -> Path:
    dst_dir.mkdir(parents=True, exist_ok=True)
    static = Path(__file__).parents[1] / "web" / "static"
    payload = json.dumps(ir.to_dict(), ensure_ascii=False).replace("</", "<\\/")
    shell = (static / "offline_reader.html").read_text(encoding="utf-8")
    (dst_dir / "index.html").write_text(
        shell.replace("__DOCUMENT_PAYLOAD__", payload), encoding="utf-8"
    )
    shutil.copy2(static / "offline_reader.js", dst_dir / "offline_reader.js")
    shutil.copy2(static / "offline_reader.css", dst_dir / "offline_reader.css")
    return dst_dir / "index.html"


def export_fixed_layout_pdf(ir: DocumentIR, source: Path, dst: Path) -> FixedLayoutResult:
    return export_ir_layout_pdf(ir, source, dst)
```

Move or wrap the existing `_fit_textbox`, redaction, callout, and page rendering logic from `core/doc_translator.py` behind `export_ir_layout_pdf`; do not keep two diverging fixed-layout implementations. Original-position text that cannot fit must use a visibly marked concise translation plus `完整译文见阅读版`; full text remains in reader PDF and web output. The offline reader assets must work without server requests and provide English/Chinese/bilingual display, search, risk filtering, and original/translated/label image modes. In Word, tables must remain native tables, equations must use an editable OMML equation when conversion succeeds and otherwise include the source image plus LaTeX, and every fallback block must receive a Word comment rather than warning text inside the document body.

- [ ] **Step 5: Run format tests**

Run: `pytest tests/test_document_package.py tests/test_doc_pdf_modes.py tests/test_docx_library.py -v`

Expected: all tests pass and generated files open successfully in their respective parsers.

- [ ] **Step 6: Commit primary format exports**

```bash
git add core/document_images.py core/document_export.py core/doc_translator.py web/static/offline_reader.html web/static/offline_reader.js web/static/offline_reader.css tests/test_document_package.py tests/test_doc_pdf_modes.py
git commit -m "feat: export complete translated document formats"
```

### Task 9: Build a verified manifest, quality report, and deterministic ZIP

**Files:**
- Create: `core/document_package.py`
- Create: `web/templates/quality_report.html`
- Modify: `tests/test_document_package.py`

- [ ] **Step 1: Write package integrity and secret-leak tests**

```python
from core.document_package import PackageInput, build_package, verify_manifest


def package_input(tmp_path, injected=None):
    artifacts = {
        "source": tmp_path / "source.pdf",
        "layout_pdf": tmp_path / "layout.pdf",
        "reader_pdf": tmp_path / "reader.pdf",
        "editable_docx": tmp_path / "translated.docx",
        "bilingual_web": tmp_path / "reader/index.html",
        "images": tmp_path / "images/image-map.json",
    }
    for role in ("source", "layout_pdf", "reader_pdf"):
        pdf = fitz.open()
        pdf.new_page().insert_text((20, 40), role)
        pdf.save(artifacts[role])
        pdf.close()
    document = Document()
    document.add_paragraph("中文")
    document.save(artifacts["editable_docx"])
    artifacts["bilingual_web"].parent.mkdir(parents=True)
    artifacts["bilingual_web"].write_text("<!doctype html><meta charset='utf-8'>中文", encoding="utf-8")
    artifacts["images"].parent.mkdir(parents=True)
    artifacts["images"].write_text('{"images":[]}', encoding="utf-8")
    return PackageInput(
        source_name="source.pdf",
        source_root=tmp_path,
        artifacts=artifacts,
        quality={"status": "pass", **(injected or {})},
        versions={"workflow": "1"},
    )


def test_package_contains_required_artifacts_and_verified_hashes(tmp_path):
    result = build_package(package_input(tmp_path), tmp_path / "publish")
    manifest = json.loads(result.manifest.read_text())
    assert {item["role"] for item in manifest["artifacts"]} == {
        "source", "layout_pdf", "reader_pdf", "editable_docx", "bilingual_web",
        "images", "quality_html", "quality_json",
    }
    assert verify_manifest(result.manifest).ok is True
    assert result.zip_path.is_file()


def test_manifest_and_report_never_contain_credentials_or_internal_urls(tmp_path):
    result = build_package(package_input(tmp_path, injected={
        "api_key": "secret-value", "base_url": "http://mineru.internal:8000"
    }), tmp_path / "publish")
    public = result.manifest.read_text() + result.quality_json.read_text()
    assert "secret-value" not in public
    assert "mineru.internal" not in public
    assert not any(Path(item.filename).is_absolute() for item in zipfile.ZipFile(result.zip_path).infolist())
```

- [ ] **Step 2: Run package tests and verify failure**

Run: `pytest tests/test_document_package.py -v`

Expected: package builder imports fail.

- [ ] **Step 3: Implement safe artifact verification**

Create the following contracts:

```python
REQUIRED_ROLES = {
    "source", "layout_pdf", "reader_pdf", "editable_docx", "bilingual_web",
    "images", "quality_html", "quality_json",
}


@dataclass(frozen=True)
class PackageResult:
    root: Path
    manifest: Path
    quality_json: Path
    quality_html: Path
    zip_path: Path


@dataclass(frozen=True)
class PackageInput:
    source_name: str
    source_root: Path
    artifacts: dict[str, Path]
    quality: dict
    versions: dict[str, str]


@dataclass(frozen=True)
class ManifestVerification:
    ok: bool
    errors: tuple[str, ...] = ()


def artifact_record(role: str, path: Path, root: Path) -> dict:
    resolved = path.resolve(strict=True)
    relative = resolved.relative_to(root.resolve(strict=True))
    if resolved.is_symlink() or any(part == ".." for part in relative.parts):
        raise ValueError("结果包包含不安全路径")
    return {
        "role": role,
        "path": relative.as_posix(),
        "sha256": _hash_path(resolved),
        "size": _path_size(resolved),
        "status": "ready",
    }
```

Validate PDF page count and readability with PyMuPDF, DOCX as a ZIP plus `python-docx`, JSON shape with `json.loads`, and web assets as relative files. Reject symlinks, absolute paths, credential-named keys, server addresses, missing artifacts, empty pages, or hash mismatches before publication.

- [ ] **Step 4: Render reports and build the ZIP**

Render `quality-report.json` from `core.document_quality`, and render `质量报告.html` with `web/templates/quality_report.html`. The HTML must be self-contained and display quality level, coverage, protected-token checks, conflicts, fallbacks, risk pages, image results, stage timings, and model version labels. Build the ZIP in sorted relative-path order with fixed timestamps so identical inputs produce an identical archive hash.

- [ ] **Step 5: Run package tests**

Run: `pytest tests/test_document_package.py tests/test_document_quality.py -v`

Expected: all tests pass.

- [ ] **Step 6: Commit package verification**

```bash
git add core/document_package.py web/templates/quality_report.html tests/test_document_package.py
git commit -m "feat: publish verified translation packages"
```

### Task 10: Publish the package atomically and expose the user workflow

**Files:**
- Modify: `models.py`
- Create: `migrations/versions/20260715_0005_document_package.py`
- Modify: `migration_bootstrap.py`
- Modify: `storage_paths.py`
- Modify: `worker.py`
- Modify: `document_api.py`
- Modify: `web/templates/library.html`
- Modify: `web/templates/library_reader.html`
- Modify: `web/static/library.js`
- Modify: `web/static/library_reader.js`
- Modify: `web/static/app.css`
- Modify: `tests/test_docx_library.py`
- Modify: `tests/test_storage_references.py`

- [ ] **Step 1: Write migration, atomic publication, API, and UI tests**

Add tests asserting:

```python
def test_completed_version_requires_verified_package_manifest(db_session, tmp_path):
    version, task = _running_version(db_session)
    with pytest.raises(RuntimeError, match="manifest"):
        _finish_document_success(
            task.id, version.id,
            version_values={"package_manifest_path": ""},
            result={"version_id": version.id},
        )


def test_authenticated_package_download_uses_manifest_role(client, completed_document):
    response = client.get(
        f"/api/documents/{completed_document.id}/exports/{completed_document.version_id}/package"
    )
    assert response.status_code == 200
    assert response.headers["content-type"] == "application/zip"


def test_reader_page_exposes_risk_filter_and_image_modes(client, completed_document):
    html = client.get(completed_document.reader_url).text
    assert 'id="reader-risk-only"' in html
    assert 'data-image-mode="original"' in html
    assert 'data-image-mode="translated"' in html
    assert 'data-image-mode="labels"' in html
```

Add a storage-reference test proving `package_manifest_path` and ZIP paths remain protected from cleanup.

- [ ] **Step 2: Run publication tests and verify failure**

Run: `pytest tests/test_docx_library.py tests/test_storage_references.py -v`

Expected: manifest model field, routes, and UI controls are missing.

- [ ] **Step 3: Add the package manifest persistence field**

Add `TranslationVersion.package_manifest_path: Text`, migration `20260715_0005`, bootstrap compatibility, and storage-reference indexing. Keep existing path fields for backward compatibility. `_version` may expose only a boolean `package_ready` and safe artifact roles; it must not expose filesystem paths.

- [ ] **Step 4: Generate and atomically publish from the worker**

After translation, run these stages with the existing progress callback contract:

```python
stages = [
    "翻译与复核…",
    "生成中文原版式PDF…",
    "生成中文阅读版PDF…",
    "生成可编辑Word…",
    "生成中文图片…",
    "生成双语网页…",
    "核验并打包结果…",
]
```

Generate into a version-local temporary directory, build and verify the manifest, then rename the completed package directory into its final location. Call `_finish_document_success_resilient` only after the final manifest and ZIP both pass verification. A single exporter failure keeps successful intermediate files but marks the task `error`; it must not display `全部完成`.

Start independent exporters concurrently after translation is locked:

```python
layout_task = asyncio.to_thread(export_fixed_layout_pdf, translated, src, layout_path)
reader_task = asyncio.to_thread(export_reader_pdf, translated, reader_path, base_dir=out_dir)
word_task = asyncio.to_thread(export_editable_docx, translated, word_path, base_dir=out_dir)
images_task = asyncio.to_thread(export_image_pairs, translated, images_dir, base_dir=out_dir)
web_task = asyncio.to_thread(export_bilingual_web, translated, web_dir, base_dir=out_dir)
layout, reader, word, images, web = await asyncio.gather(
    layout_task, reader_task, word_task, images_task, web_task,
)
```

Progress aggregation reports each completed artifact while preserving the public `(stage, done, total)` callback. Do not serialize these CPU/I/O exporters behind a GPU model semaphore.

- [ ] **Step 5: Add authenticated artifact routes**

Use one allowlisted route:

```python
EXPORT_ROLES = {
    "layout-pdf": "layout_pdf",
    "reader-pdf": "reader_pdf",
    "word": "editable_docx",
    "images": "images",
    "quality-html": "quality_html",
    "quality-json": "quality_json",
}


@router.get("/api/documents/{document_id}/exports/{version_id}/{export_role}")
async def download_export(document_id: str, version_id: str, export_role: str, db=Depends(get_db), user=Depends(current_user)):
    doc = require_document(db, user, document_id)
    version = _require_completed_version(db, doc.asset_id, version_id)
    manifest = _load_verified_manifest(version.package_manifest_path)
    if export_role == "package":
        path = Path(version.output_path)
        verify_zip_against_manifest(path, manifest)
    else:
        role = EXPORT_ROLES.get(export_role)
        if role is None:
            raise HTTPException(404, "下载类型不存在")
        path = _manifest_export_path(manifest, role)
    return FileResponse(path, filename=_download_name(doc.filename, export_role, path))
```

Reject roles not in the allowlist and re-verify that the resolved path is inside the package root. Store the generated ZIP in the existing `TranslationVersion.output_path`; do not place the ZIP hash inside its own manifest. `verify_zip_against_manifest` must compare every non-directory ZIP member, size, and SHA-256 against the already verified manifest and reject extra or missing members.

- [ ] **Step 6: Implement the non-technical completion and reader UI**

The library card must show quality level, result-package state, fallback count, and buttons for reader, both PDFs, Word, images, quality report, and ZIP. The reader must add:

- English/Chinese/bilingual mode;
- risk-only filter based on low confidence, conflict, or fallback metadata;
- original/translated/label image tabs;
- two-way block highlighting and page navigation;
- search across Chinese, English, tags, and equipment numbers.

Do not display service addresses, GPU assignments, model parameters, or raw responses to ordinary users.

- [ ] **Step 7: Run publication and UI tests**

Run: `pytest tests/test_docx_library.py tests/test_storage_references.py tests/test_document_mode_ui.py -v`

Expected: all tests pass.

- [ ] **Step 8: Commit the complete-package milestone**

```bash
git add models.py migrations/versions/20260715_0005_document_package.py migration_bootstrap.py storage_paths.py worker.py document_api.py web/templates/library.html web/templates/library_reader.html web/static/library.js web/static/library_reader.js web/static/app.css tests/test_docx_library.py tests/test_storage_references.py tests/test_document_mode_ui.py
git commit -m "feat: deliver complete document result packages"
```

## Milestone 3 — Production-side automatic acceptance

### Task 11: Generate a machine-truth acceptance corpus

**Files:**
- Create: `core/production_acceptance.py`
- Create: `tests/test_production_acceptance.py`
- Modify: `config.py`

- [ ] **Step 1: Write deterministic corpus tests**

```python
from core.production_acceptance import build_acceptance_corpus


def test_acceptance_corpus_is_repeatable_and_has_machine_truth(tmp_path):
    first = build_acceptance_corpus(tmp_path / "a", seed=20260715)
    second = build_acceptance_corpus(tmp_path / "b", seed=20260715)
    assert first.manifest["corpus_sha256"] == second.manifest["corpus_sha256"]
    assert set(first.manifest["cases"]) >= {
        "native_text", "multi_column", "table", "formula", "scan",
        "pid_labels", "flowchart", "low_contrast", "rotated", "large_drawing",
    }
    protected = first.manifest["truth"]["protected_tokens"]
    assert {"FV-101", "12.5", "MPa", "GB 150-2011"}.issubset(protected)


def test_corpus_contains_rotation_blur_contrast_noise_and_dpi_variants(tmp_path):
    corpus = build_acceptance_corpus(tmp_path, seed=1)
    variants = {item["transform"] for item in corpus.manifest["variants"]}
    assert variants == {"rotation", "blur", "low_contrast", "scan_noise", "dpi"}
```

- [ ] **Step 2: Run corpus tests and verify failure**

Run: `pytest tests/test_production_acceptance.py -v`

Expected: production acceptance module import fails.

- [ ] **Step 3: Implement deterministic corpus generation**

Use PyMuPDF to generate PDFs and PNGs from fixed strings and geometry. The truth manifest must contain:

```python
@dataclass(frozen=True)
class AcceptanceCorpus:
    root: Path
    manifest_path: Path
    manifest: dict


{
    "schema_version": 1,
    "seed": 20260715,
    "corpus_sha256": "0" * 64,
    "cases": {},
    "truth": {
        "source_blocks": [],
        "reading_order": [],
        "table_grids": {},
        "protected_tokens": [],
        "regions": {},
    },
    "variants": [],
    "thresholds": {
        "protected_token_retention": 1.0,
        "blank_result_pages": 0,
        "required_artifacts_ready": 1.0,
        "silent_fallbacks": 0,
        "source_character_accuracy": 0.97,
        "reading_order_accuracy": 0.95,
        "table_structure_accuracy": 0.95,
    },
}
```

The source truth and transforms are generated locally; no model creates the expected answers. Do not include a claimed semantic-translation accuracy threshold because no human reference translation exists.

- [ ] **Step 4: Run corpus tests**

Run: `pytest tests/test_production_acceptance.py -v`

Expected: deterministic corpus tests pass.

- [ ] **Step 5: Commit the acceptance corpus**

```bash
git add core/production_acceptance.py tests/test_production_acceptance.py config.py
git commit -m "feat: generate automatic production acceptance corpus"
```

### Task 12: Run acceptance, persist safe state, and gate rollout

**Files:**
- Modify: `core/production_acceptance.py`
- Modify: `config.py`
- Modify: `config_store.py`
- Modify: `app.py`
- Modify: `worker.py`
- Modify: `web/templates/admin.html`
- Modify: `web/static/admin_models.js`
- Modify: `web/static/app.css`
- Modify: `tests/test_production_acceptance.py`
- Modify: `tests/test_admin_model_config.py`

- [ ] **Step 1: Write acceptance runner and activation-gate tests**

```python
def test_acceptance_requires_all_service_capabilities(monkeypatch, tmp_path):
    readiness = ServiceReadiness(False, {"paddle_ocr_vl": {
        "ok": False, "message": "PaddleOCR-VL版面解析能力未通过"
    }})
    monkeypatch.setattr(
        "core.production_acceptance.verify_required_capability_results",
        lambda cfg: readiness,
    )

    async def never_called(*args, **kwargs):
        raise AssertionError("服务能力未通过时不应运行完整验收")

    result = asyncio.run(run_acceptance({}, tmp_path, pipeline=never_called))
    assert result.status == "failed"
    assert result.checks["services"]["paddle_ocr_vl"]["message"] == "PaddleOCR-VL版面解析能力未通过"


def test_failed_acceptance_reports_actual_fallback(monkeypatch, tmp_path):
    monkeypatch.setattr(
        "core.production_acceptance.verify_required_capability_results",
        lambda cfg: ServiceReadiness(True, {"all": {"ok": True, "message": "通过"}}),
    )
    monkeypatch.setattr(
        "core.production_acceptance.compare_outputs_to_truth",
        lambda outputs, manifest: {"source_character_accuracy": {"ok": False, "value": 0.8}},
    )
    monkeypatch.setattr(
        "core.production_acceptance.verify_all_manifests", lambda outputs: {"ok": True}
    )
    monkeypatch.setattr(
        "core.production_acceptance.verify_fallback_visibility", lambda outputs: {"ok": True}
    )

    async def pipeline(corpus, out_dir, cfg):
        return AcceptanceRun(
            started_at="2026-07-15T00:00:00+00:00",
            finished_at="2026-07-15T00:01:00+00:00",
            documents=[], metrics={"p95_ms": 60000},
            public_fallbacks=[{
                "service": "MinerU",
                "capability": "medium 文档解析",
                "fallback": "Unlimited-OCR + PyMuPDF几何",
            }],
        )

    result = asyncio.run(run_acceptance({}, tmp_path, pipeline=pipeline))
    assert result.status == "failed"
    assert result.fallbacks[0]["service"] == "MinerU"
    assert result.fallbacks[0]["fallback"] == "Unlimited-OCR + PyMuPDF几何"


def test_workflow_cannot_activate_before_acceptance(db_session):
    admin = User(username="accept.admin", display_name="管理员", is_admin=True)
    db_session.add(admin)
    db_session.flush()
    app.dependency_overrides[get_db] = lambda: db_session
    app.dependency_overrides[current_user] = lambda: admin
    try:
        response = TestClient(app).post(
            "/api/admin/workflow-activation", json={"mode": "canary"}
        )
    finally:
        app.dependency_overrides.clear()
    assert response.status_code == 409
    assert response.json()["detail"] == "四模型自动验收尚未通过，不能开放生产流量"


def test_changed_profile_invalidates_previous_acceptance(tmp_path, monkeypatch):
    path = _use_store(tmp_path, monkeypatch)
    cfg = config_store.get()
    fingerprint = config_store.workflow_fingerprint(cfg)
    cfg["production_acceptance"] = {
        "status": "passed", "fingerprint": fingerprint,
        "tested_at": "2026-07-15T00:00:00+00:00",
        "checks": {}, "metrics": {}, "baseline": {}, "error": "",
    }
    path.write_text(json.dumps(cfg), encoding="utf-8")
    monkeypatch.setattr(config_store, "_cache", None)
    changed = config_store.get()
    changed["model_profiles"]["unlimited_ocr"]["model"] = "Unlimited-OCR-v2"
    assert config_store.acceptance_view(changed)["status"] == "stale"
```

- [ ] **Step 2: Run acceptance and admin tests and verify failure**

Run: `pytest tests/test_production_acceptance.py tests/test_admin_model_config.py -v`

Expected: acceptance runner, state view, and activation endpoint are missing.

- [ ] **Step 3: Implement acceptance checks and regression baseline**

Use this public result shape:

```python
@dataclass
class ServiceReadiness:
    ok: bool
    checks: dict

    def as_failed_result(self) -> "AcceptanceResult":
        now = datetime.now(timezone.utc).isoformat()
        return AcceptanceResult(
            "failed", "", now, now, {"services": self.checks}, {}, [], {}
        )


@dataclass
class AcceptanceRun:
    started_at: str
    finished_at: str
    documents: list[Path]
    metrics: dict
    public_fallbacks: list[dict]


@dataclass
class AcceptanceResult:
    status: str
    fingerprint: str
    started_at: str
    finished_at: str
    checks: dict
    metrics: dict
    fallbacks: list[dict]
    baseline: dict


async def run_acceptance(cfg, work_dir, *, pipeline=run_acceptance_pipeline) -> AcceptanceResult:
    services = verify_required_capability_results(cfg)
    if not services.ok:
        return services.as_failed_result()
    corpus = build_acceptance_corpus(work_dir / "corpus", seed=20260715)
    outputs = await pipeline(corpus, work_dir / "runs", cfg)
    checks = compare_outputs_to_truth(outputs, corpus.manifest)
    checks["artifacts"] = verify_all_manifests(outputs)
    checks["silent_fallbacks"] = verify_fallback_visibility(outputs)
    metrics = aggregate_runtime_metrics(outputs)
    status = "passed" if all_required_checks_pass(checks) else "failed"
    return AcceptanceResult(
        status, acceptance_fingerprint(cfg, corpus.manifest),
        outputs.started_at, outputs.finished_at, checks, metrics,
        outputs.public_fallbacks, make_or_compare_baseline(cfg, metrics),
    )
```

`run_acceptance_pipeline` must run every corpus document through the same `build_document_ir` → `translate_ir` → exporter → `build_package` functions used by production, but write only under `data/acceptance/runs/{acceptance_id}` and never create a user document or production `TranslationVersion`. `worker.run_production_acceptance` updates a durable task with the same progress callback contract and records only the safe summarized `AcceptanceResult` in runtime configuration.

The fingerprint includes service fingerprints, model names, workflow versions, prompts, parsing parameters, export template versions, and corpus hash; it excludes secrets and internal URLs. The first passing run establishes performance metrics from the per-page and per-service observations already produced by that run. For each latency metric, store `upper_bound = median + 3 * median_absolute_deviation`; when deviation is zero, use the maximum observed value. Later runs fail performance regression only when their metric exceeds the stored upper bound, so the threshold is derived from real deployment data rather than invented before models exist. Cross-model agreement, back-translation, and Qwen self-check remain risk metrics and never substitute for machine truth.

- [ ] **Step 4: Persist secret-safe acceptance state and workflow mode**

Add runtime config keys:

```python
"four_model_workflow": {
    "mode": "off",
    "canary_user_ids": [],
    "canary_document_kinds": [],
    "paddle_enhancement": True,
    "qwen_adjudication": True,
    "restricted_recovery": False,
},
"production_acceptance": {
    "status": "unverified",
    "fingerprint": "",
    "tested_at": "",
    "checks": {},
    "metrics": {},
    "baseline": {},
    "error": "",
},
```

`config_store.save` must prevent `mode` changing from `off` to `admin`/`canary`/`on` unless the stored passing acceptance fingerprint matches current configuration. Profile, prompt, parser, or template changes make the view `stale` and return the workflow to `off`; they must not delete the previous diagnostic result.

Expose `config_store.workflow_fingerprint(cfg) -> str`, `config_store.acceptance_view(cfg) -> dict`, and `config_store.set_workflow_mode(mode) -> dict`. The fingerprint serializer must sort keys and include only secret-safe model names, service kinds, enabled flags, workflow versions, prompt/template hashes, and parsing parameters.

- [ ] **Step 5: Add one-click administrator acceptance and activation UI**

Add endpoints:

```python
@app.post("/api/admin/production-acceptance")
async def start_production_acceptance(request: Request, user=Depends(admin_user)):
    task_id = create_acceptance_task(user.id)
    enqueue(task_id, "worker.run_production_acceptance")
    return {"task_id": task_id}


@app.post("/api/admin/workflow-activation")
async def activate_workflow(body: dict, user=Depends(admin_user)):
    mode = str(body.get("mode") or "off")
    if mode not in {"off", "admin", "canary", "on"}:
        raise HTTPException(400, "四模型工作流模式无效")
    return public_acceptance_config(config_store.set_workflow_mode(mode))
```

The admin page must display: service readiness, `运行自动验收`, current stage, hard-check results, performance baseline, fallback details, last passing fingerprint time, and activation buttons. Failure copy must follow `调用失败 → 使用兜底解析`; do not expose request bodies, raw model output, source text, images, addresses, or keys.

- [ ] **Step 6: Run acceptance and admin tests**

Run: `pytest tests/test_production_acceptance.py tests/test_admin_model_config.py tests/test_service_capability_tests.py -v`

Expected: all tests pass.

- [ ] **Step 7: Commit production acceptance and rollout gates**

```bash
git add core/production_acceptance.py config.py config_store.py app.py worker.py web/templates/admin.html web/static/admin_models.js web/static/app.css tests/test_production_acceptance.py tests/test_admin_model_config.py
git commit -m "feat: gate rollout with automatic production acceptance"
```

### Task 13: Add canary routing, component recovery controls, and version rollback

**Files:**
- Modify: `document_api.py`
- Modify: `worker.py`
- Modify: `config_store.py`
- Modify: `web/templates/admin.html`
- Modify: `web/static/admin_models.js`
- Modify: `tests/test_docx_library.py`
- Modify: `tests/test_admin_model_config.py`

- [ ] **Step 1: Write routing and recovery tests**

```python
def workflow_cfg(mode, *, users=None, kinds=None, restricted_recovery=False):
    return {"four_model_workflow": {
        "mode": mode,
        "canary_user_ids": list(users or []),
        "canary_document_kinds": list(kinds or []),
        "restricted_recovery": restricted_recovery,
    }}


def test_canary_routes_only_allowlisted_user_to_four_model_pipeline():
    cfg = workflow_cfg("canary", users=["u1"], kinds=[])
    assert workflow_for_request(cfg, user_id="u1", document_kind="pdf") == "four_model"
    assert workflow_for_request(cfg, user_id="u2", document_kind="pdf") == "unavailable"


def test_restricted_recovery_still_requires_real_chinese_and_hard_checks():
    cfg = workflow_cfg("on", restricted_recovery=True)
    assert cfg["four_model_workflow"]["restricted_recovery"] is True
    ir = DocumentIR("four-model-fusion", "1", "hash", 1, blocks=[
        BlockIR(
            "b1", "paragraph", 0, 0, [0, 0, 100, 20],
            source_content="Control valve", translation="Control valve",
            locked=True, confidence_level="low", translation_status="translated",
        )
    ])
    with pytest.raises(PublicationBlocked):
        evaluate_release(ir, required_artifacts={})


def test_component_rollback_selects_last_passing_version():
    history = [
        {"version": "fusion-1", "status": "passed"},
        {"version": "fusion-2", "status": "failed"},
    ]
    assert last_passing_version(history) == "fusion-1"
```

- [ ] **Step 2: Run routing tests and verify failure**

Run: `pytest tests/test_docx_library.py tests/test_admin_model_config.py -v`

Expected: canary routing and component version history assertions fail.

- [ ] **Step 3: Implement request routing without falling back to the broken legacy workflow**

`workflow_for_request` returns `four_model` only when the current mode and allowlists permit it. Otherwise return `unavailable` with the Chinese UI message `新翻译流程尚未对当前用户开放`; do not send production traffic to the known-broken legacy workflow.

Restricted recovery may disable Paddle enhancement or Qwen visual adjudication and may proceed with one primary source, but it must mark every single-source page low confidence and still pass real-Chinese, protected-token, nonblank-page, and artifact-integrity gates.

- [ ] **Step 4: Persist versioned component history and rollback controls**

Store only safe component identifiers, prompt hashes, template hashes, acceptance status, and activation time. Implement `last_passing_version(history)` as a reverse scan returning the newest item whose status is `passed`, or an empty string when none passed. The rollback endpoint may select only a version present in history with `status="passed"`; activating it invalidates downstream caches according to these exact rules: parser/fusion/adjudication change removes parse, locked-English, translation, and export cache entries; translation prompt/model/terminology change removes translation and export entries; export template change removes only affected export entries. Every rollback reruns the affected acceptance cases before activation.

- [ ] **Step 5: Run routing and recovery tests**

Run: `pytest tests/test_docx_library.py tests/test_admin_model_config.py tests/test_document_quality.py -v`

Expected: all tests pass.

- [ ] **Step 6: Commit rollout controls**

```bash
git add document_api.py worker.py config_store.py web/templates/admin.html web/static/admin_models.js tests/test_docx_library.py tests/test_admin_model_config.py
git commit -m "feat: add controlled four-model rollout"
```

### Task 14: Document deployment, run the full verification matrix, and record known unrelated failures

**Files:**
- Modify: `AGENTS.md`
- Modify: `README.md`
- Modify: `docs/DOCKPILOT_DEPLOYMENT.md`
- Modify: `.env.example`

- [ ] **Step 1: Update runtime directory and deployment documentation**

Document these new directories and their ownership:

```text
data/outputs/documents/{asset}/{version}/
  parse/
  locked_english_ir.json
  translated_ir.json
  package/
    中文原版式.pdf
    中文阅读版.pdf
    可编辑中文版.docx
    双语网页/
    images/original/
    images/translated/
    质量报告.html
    quality-report.json
    manifest.json
  原文件名_中文结果包.zip

data/acceptance/
  corpus/{corpus_hash}/
  runs/{acceptance_id}/
```

Document that `data/acceptance/` contains generated synthetic documents and diagnostics only, remains inside the private deployment volume, and never contains keys. Explain the production procedure: configure four services, run each capability test, run automatic acceptance while workflow mode is `off`, inspect the summarized result, activate `admin`, then `canary`, then `on`.

- [ ] **Step 2: Run formatting and focused test suites**

Run:

```bash
git diff --check
pytest tests/test_document_ir.py tests/test_document_preflight.py tests/test_document_sources.py tests/test_document_fusion.py tests/test_document_adjudication.py -v
pytest tests/test_document_quality.py tests/test_document_package.py tests/test_production_acceptance.py -v
pytest tests/test_admin_model_config.py tests/test_service_capability_tests.py tests/test_enterprise_pipeline.py tests/test_docx_library.py tests/test_document_mode_ui.py tests/test_storage_references.py -v
```

Expected: all focused tests pass.

- [ ] **Step 3: Run the entire local suite**

Run: `pytest -q`

Expected: all tests related to the four-model workflow pass. If the existing user-modified DockPilot packaging test still fails because `docker-compose.yml` publishes `ports`, or migration bootstrap still fails because the existing `data/app.db` schema is incomplete, record those two pre-existing failures verbatim and do not change user-owned deployment/database state as part of this feature.

- [ ] **Step 4: Perform production acceptance after deployment**

From `/admin`:

1. Verify Qwen translation and vision capabilities.
2. Verify MinerU health and real PDF parse.
3. Verify PaddleOCR-VL complete-pipeline layout parse.
4. Verify Unlimited-OCR single-page and multi-page parse.
5. Run `自动验收`; confirm protected-token retention is 100%, blank result pages are zero, required artifacts are all readable, and silent fallbacks are zero.
6. Confirm any injected service failure is displayed as `调用失败 → 使用兜底解析` and the quality report contains the same structured event.
7. Activate `admin` mode before any user canary.

Expected: the system records a passing fingerprint and performance baseline without requiring an artificial human gold corpus or per-document human approval.

- [ ] **Step 5: Commit documentation**

```bash
git add AGENTS.md README.md docs/DOCKPILOT_DEPLOYMENT.md .env.example
git commit -m "docs: explain four-model production acceptance"
```

## Completion criteria

The plan is complete only when all of the following are true:

- MinerU medium and Unlimited-OCR start concurrently for each PDF.
- High-confidence consensus blocks do not call Paddle, MinerU high, or Qwen vision.
- Suspicious regions use the approved selective enhancement and adjudication chain.
- Every published translation comes from a locked English IR and contains real Chinese.
- Model-call failure messages name both the failed service and the actual fallback.
- Every completed version contains verified bilingual web, two PDFs, Word, image pairs, HTML/JSON report, manifest, and ZIP.
- Ordinary users never choose models or see endpoints, keys, prompts, or raw model responses.
- The workflow cannot receive production traffic until production-side automatic acceptance passes for the active fingerprint.
- Acceptance requires no newly created human gold corpus and no per-document human approval.
- The broken legacy workflow is neither a shadow baseline nor a rollback target.
