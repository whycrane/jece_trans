# PDF Structured Translation Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Build a structured PDF translation pipeline that filters repeated headers/footers, preserves drawing title blocks, translates merged paragraphs, inserts figures into the bilingual reader, and exports translated page PNGs.

**Architecture:** Keep `core/doc_translator.py` as the high-level document dispatcher while moving PDF-specific extraction, classification, grouping, translation, and rendering into focused modules. The first pass uses PyMuPDF plus the existing LLM/VLM client; it avoids heavy OCR dependencies and degrades gracefully when no vision model is configured.

**Tech Stack:** Python 3, FastAPI, PyMuPDF, existing OpenAI-compatible LLM client, pytest for pure-function tests, existing HTML/CSS/JS reader UI.

---

## File Structure

- Create `core/pdf_models.py`: typed dictionaries and helpers for rects, raw blocks, and structured PDF items.
- Create `core/pdf_classify.py`: text normalization, repeated header/footer detection, title-block preservation, and artifact marking.
- Create `core/pdf_group.py`: reading-order sorting and body paragraph reconstruction.
- Create `core/pdf_render.py`: reader JSON rendering, translated page image zip output, and shared image helpers.
- Modify `core/doc_translator.py`: route PDF processing through the new structured modules while keeping public `translate_document()` behavior.
- Modify `core/llm_client.py`: no interface change expected; only use existing `vision_extract()` and `vision_table()`.
- Modify `app.py`: add download label support for the new `images` output if needed.
- Modify `web/templates/document.html`: add the PDF-oriented `翻译图片` checkbox.
- Modify `web/static/app.js`: add a visible result label for `images`.
- Modify `web/static/reader.js`: render `figure` items.
- Modify `web/static/reader.css`: style inline figure blocks.
- Modify `requirements.txt`: add `pytest`.
- Create `tests/test_pdf_classify.py`: pure classification tests.
- Create `tests/test_pdf_group.py`: paragraph grouping tests.
- Create `tests/test_doc_pdf_modes.py`: mode normalization tests that do not call the network.

## Task 1: Test Setup

**Files:**
- Modify: `requirements.txt`
- Create: `tests/test_pdf_classify.py`
- Create: `tests/test_pdf_group.py`

- [ ] **Step 1: Add pytest dependency**

Append this line to `requirements.txt`:

```text
pytest>=8.0
```

- [ ] **Step 2: Create initial failing classification test**

Create `tests/test_pdf_classify.py`:

```python
from core.pdf_classify import normalize_artifact_text, looks_like_title_block


def test_normalize_artifact_text_removes_page_numbers():
    assert normalize_artifact_text("Page 1 of 20") == "page <n> of <n>"
    assert normalize_artifact_text("Page 2 of 20") == "page <n> of <n>"


def test_title_block_keywords_are_preserved():
    assert looks_like_title_block("DWG NO. 123 REV 0 TITLE PIPING PLAN")
    assert looks_like_title_block("DRAWN CHECKED APPROVED SHEET 1")
```

- [ ] **Step 3: Create initial failing grouping test**

Create `tests/test_pdf_group.py`:

```python
from core.pdf_group import group_body_paragraphs


def test_group_body_paragraphs_merges_wrapped_lines():
    blocks = [
        {"page": 0, "bbox": [72, 100, 300, 114], "text": "This sentence continues", "size": 10},
        {"page": 0, "bbox": [72, 116, 310, 130], "text": "onto the next visual line.", "size": 10},
    ]
    pages = [{"w": 595, "h": 842}]

    items = group_body_paragraphs(blocks, pages)

    assert len(items) == 1
    assert items[0]["type"] == "text"
    assert items[0]["text"] == "This sentence continues onto the next visual line."
    assert len(items[0]["rects"]) == 2
```

- [ ] **Step 4: Run tests and verify they fail because modules do not exist**

Run:

```bash
pytest tests/test_pdf_classify.py tests/test_pdf_group.py -v
```

Expected: FAIL with `ModuleNotFoundError: No module named 'core.pdf_classify'` or `core.pdf_group`.

- [ ] **Step 5: Commit**

```bash
git add requirements.txt tests/test_pdf_classify.py tests/test_pdf_group.py
git commit -m "test: add pdf structure test scaffolding"
```

## Task 2: PDF Models and Classification

**Files:**
- Create: `core/pdf_models.py`
- Create: `core/pdf_classify.py`
- Modify: `tests/test_pdf_classify.py`

- [ ] **Step 1: Create shared PDF model helpers**

Create `core/pdf_models.py`:

```python
from __future__ import annotations

from typing import Literal, TypedDict


class RectDict(TypedDict):
    page: int
    x: float
    y: float
    w: float
    h: float


class RawTextBlock(TypedDict):
    page: int
    bbox: list[float]
    text: str
    size: float


PdfItemType = Literal["text", "table", "figure", "repeated_artifact"]


def rect_of(page: int, bbox: list[float] | tuple[float, float, float, float]) -> RectDict:
    x0, y0, x1, y1 = bbox
    return {"page": page, "x": x0, "y": y0, "w": x1 - x0, "h": y1 - y0}


def bbox_from_rect(rect: RectDict) -> tuple[float, float, float, float]:
    return (rect["x"], rect["y"], rect["x"] + rect["w"], rect["y"] + rect["h"])
```

- [ ] **Step 2: Implement classification helpers**

Create `core/pdf_classify.py`:

```python
from __future__ import annotations

import re
from collections import Counter

from core.pdf_models import RawTextBlock

TITLE_BLOCK_RE = re.compile(
    r"\b(DWG|DRAWING|TITLE|REV|SHEET|DRAWN|CHECKED|APPROVED|PROJECT|CLIENT)\b",
    re.IGNORECASE,
)


def normalize_artifact_text(text: str) -> str:
    value = re.sub(r"\b\d+\b", "<n>", text.lower())
    value = re.sub(r"\s+", " ", value).strip()
    return value


def looks_like_title_block(text: str) -> bool:
    return bool(TITLE_BLOCK_RE.search(text or ""))


def is_top_or_bottom_band(block: RawTextBlock, page_height: float, band_ratio: float = 0.10) -> bool:
    y0, y1 = block["bbox"][1], block["bbox"][3]
    band = page_height * band_ratio
    return y1 <= band or y0 >= page_height - band


def artifact_key(block: RawTextBlock, page_height: float) -> tuple[str, str, int]:
    y0 = block["bbox"][1]
    band = "top" if y0 < page_height / 2 else "bottom"
    x_bucket = int(block["bbox"][0] // 24)
    return (band, normalize_artifact_text(block["text"]), x_bucket)


def mark_repeated_artifacts(
    blocks: list[RawTextBlock],
    page_dims: list[dict],
    min_pages: int = 2,
) -> tuple[list[RawTextBlock], list[RawTextBlock]]:
    candidates: list[tuple[RawTextBlock, tuple[str, str, int]]] = []
    for block in blocks:
        page_height = page_dims[block["page"]]["h"]
        if is_top_or_bottom_band(block, page_height):
            candidates.append((block, artifact_key(block, page_height)))

    counts = Counter(key for _, key in candidates)
    repeated_ids = {id(block) for block, key in candidates if counts[key] >= min_pages}

    body: list[RawTextBlock] = []
    artifacts: list[RawTextBlock] = []
    for block in blocks:
        if id(block) in repeated_ids and not looks_like_title_block(block["text"]):
            artifacts.append(block)
        else:
            body.append(block)
    return body, artifacts
```

- [ ] **Step 3: Extend tests for repeated artifact filtering**

Add to `tests/test_pdf_classify.py`:

```python
from core.pdf_classify import mark_repeated_artifacts


def test_mark_repeated_artifacts_filters_footer_but_keeps_body():
    pages = [{"w": 595, "h": 842}, {"w": 595, "h": 842}]
    blocks = [
        {"page": 0, "bbox": [72, 812, 200, 824], "text": "Page 1 of 2", "size": 9},
        {"page": 1, "bbox": [72, 812, 200, 824], "text": "Page 2 of 2", "size": 9},
        {"page": 0, "bbox": [72, 200, 400, 214], "text": "Real body text.", "size": 10},
    ]

    body, artifacts = mark_repeated_artifacts(blocks, pages)

    assert [b["text"] for b in body] == ["Real body text."]
    assert len(artifacts) == 2


def test_mark_repeated_artifacts_preserves_title_block():
    pages = [{"w": 595, "h": 842}, {"w": 595, "h": 842}]
    blocks = [
        {"page": 0, "bbox": [300, 790, 560, 835], "text": "DWG NO A-1 REV 0 TITLE", "size": 8},
        {"page": 1, "bbox": [300, 790, 560, 835], "text": "DWG NO A-2 REV 0 TITLE", "size": 8},
    ]

    body, artifacts = mark_repeated_artifacts(blocks, pages)

    assert len(body) == 2
    assert artifacts == []
```

- [ ] **Step 4: Run classification tests**

Run:

```bash
pytest tests/test_pdf_classify.py -v
```

Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add core/pdf_models.py core/pdf_classify.py tests/test_pdf_classify.py
git commit -m "feat: classify repeated pdf artifacts"
```

## Task 3: Paragraph Grouping

**Files:**
- Create: `core/pdf_group.py`
- Modify: `tests/test_pdf_group.py`

- [ ] **Step 1: Implement paragraph grouping**

Create `core/pdf_group.py`:

```python
from __future__ import annotations

from core.pdf_models import RawTextBlock, rect_of

SENT_END = (".", "!", "?", "。", "！", "？", ":", "；", ";", "…")


def block_sort_key(block: RawTextBlock) -> tuple[int, int, float, float]:
    x0, y0 = block["bbox"][0], block["bbox"][1]
    column = int(x0 // 240)
    return (block["page"], column, y0, x0)


def is_continuation(prev: dict, block: RawTextBlock, page_dims: list[dict]) -> bool:
    if prev["text"].rstrip().endswith(SENT_END):
        return False
    last = prev["rects"][-1]
    x0, y0, _x1, y1 = block["bbox"]
    if block["page"] == last["page"]:
        vertical_gap = y0 - (last["y"] + last["h"])
        return abs(x0 - last["x"]) < 28 and -2 <= vertical_gap < max(20, block.get("size", 10) * 2)
    if block["page"] == last["page"] + 1:
        prev_h = page_dims[last["page"]]["h"]
        cur_h = page_dims[block["page"]]["h"]
        near_bottom = (last["y"] + last["h"]) > prev_h * 0.82
        near_top = y1 < cur_h * 0.22
        return near_bottom and near_top
    return False


def group_body_paragraphs(blocks: list[RawTextBlock], page_dims: list[dict]) -> list[dict]:
    items: list[dict] = []
    for block in sorted(blocks, key=block_sort_key):
        rect = rect_of(block["page"], block["bbox"])
        if items and is_continuation(items[-1], block, page_dims):
            items[-1]["text"] += " " + block["text"]
            items[-1]["rects"].append(rect)
            continue
        items.append({"type": "text", "text": block["text"], "rects": [rect], "size": block.get("size", 10)})
    return items
```

- [ ] **Step 2: Add non-merge tests**

Append to `tests/test_pdf_group.py`:

```python
def test_group_body_paragraphs_does_not_merge_after_period():
    blocks = [
        {"page": 0, "bbox": [72, 100, 300, 114], "text": "First sentence.", "size": 10},
        {"page": 0, "bbox": [72, 116, 310, 130], "text": "Second sentence.", "size": 10},
    ]
    pages = [{"w": 595, "h": 842}]

    items = group_body_paragraphs(blocks, pages)

    assert [it["text"] for it in items] == ["First sentence.", "Second sentence."]


def test_group_body_paragraphs_merges_cross_page_continuation():
    blocks = [
        {"page": 0, "bbox": [72, 760, 300, 780], "text": "The paragraph continues", "size": 10},
        {"page": 1, "bbox": [72, 60, 300, 80], "text": "on the next page.", "size": 10},
    ]
    pages = [{"w": 595, "h": 842}, {"w": 595, "h": 842}]

    items = group_body_paragraphs(blocks, pages)

    assert len(items) == 1
    assert items[0]["text"] == "The paragraph continues on the next page."
```

- [ ] **Step 3: Run grouping tests**

Run:

```bash
pytest tests/test_pdf_group.py -v
```

Expected: PASS.

- [ ] **Step 4: Commit**

```bash
git add core/pdf_group.py tests/test_pdf_group.py
git commit -m "feat: group pdf text into paragraphs"
```

## Task 4: Structured PDF Extraction

**Files:**
- Modify: `core/doc_translator.py`
- Create: `core/pdf_extract.py`

- [ ] **Step 1: Create extraction module**

Create `core/pdf_extract.py`:

```python
from __future__ import annotations

from pathlib import Path

import fitz

from core.pdf_models import RawTextBlock, rect_of


def open_pdf_or_error(src: Path) -> fitz.Document:
    try:
        pdf = fitz.open(src)
    except Exception as e:
        raise ValueError("无法打开该 PDF：文件可能被加密或已损坏，请使用解密后的 PDF 重新上传。") from e
    if pdf.needs_pass:
        pdf.close()
        raise ValueError("该 PDF 受密码保护，请先解密后再上传。")
    return pdf


def extract_pdf_structure(src: Path) -> tuple[list[RawTextBlock], list[dict], list[dict], list[dict]]:
    pdf = open_pdf_or_error(src)
    try:
        page_dims = [{"w": p.rect.width, "h": p.rect.height} for p in pdf]
        text_blocks: list[RawTextBlock] = []
        tables: list[dict] = []
        figures: list[dict] = []
        for pno, page in enumerate(pdf):
            table_rects = []
            try:
                found = page.find_tables(strategy="lines_strict").tables
            except Exception:
                found = []
            for table in found:
                rows = _clean_rows(table.extract())
                if not rows:
                    continue
                bbox = list(table.bbox)
                region = fitz.Rect(bbox)
                png = page.get_pixmap(matrix=fitz.Matrix(2.0, 2.0), clip=region).tobytes("png")
                tables.append({"type": "table", "rows": rows, "png": png, "rect": rect_of(pno, bbox), "_bbox": region})
                table_rects.append(region)

            page_chars = 0
            page_has_large_image = False
            for block in page.get_text("dict")["blocks"]:
                bbox = list(block["bbox"])
                if block.get("type") != 0:
                    ib = fitz.Rect(bbox)
                    if ib.width >= 80 and ib.height >= 80:
                        page_has_large_image = True
                        png = page.get_pixmap(matrix=fitz.Matrix(2.0, 2.0), clip=ib).tobytes("png")
                        figures.append({"type": "figure", "rect": rect_of(pno, bbox), "png": png, "text": "", "zh": ""})
                    continue
                bb = fitz.Rect(bbox)
                center = fitz.Point((bb.x0 + bb.x1) / 2, (bb.y0 + bb.y1) / 2)
                if any(r.contains(center) for r in table_rects):
                    continue
                spans = [s for line in block["lines"] for s in line["spans"]]
                text = " ".join(" ".join(s["text"].split()) for s in spans).strip()
                if not text:
                    continue
                text_blocks.append({"page": pno, "bbox": bbox, "text": text, "size": spans[0]["size"] if spans else 10.0})
                page_chars += len(text)

            if page_chars < 20 and page_has_large_image and not any(f["rect"]["page"] == pno for f in figures):
                png = page.get_pixmap(matrix=fitz.Matrix(2.0, 2.0)).tobytes("png")
                figures.append({"type": "figure", "rect": rect_of(pno, list(page.rect)), "png": png, "text": "", "zh": ""})
        return text_blocks, tables, figures, page_dims
    finally:
        pdf.close()


def _clean_rows(rows: list) -> list:
    rows = [[(c or "").strip() for c in row] for row in rows]
    rows = [r for r in rows if any(r)]
    if not rows:
        return []
    ncol = max(len(r) for r in rows)
    keep = [c for c in range(ncol) if any(c < len(r) and r[c] for r in rows)]
    return [[r[c] if c < len(r) else "" for c in keep] for r in rows]
```

- [ ] **Step 2: Add structured item builder in `core/doc_translator.py`**

Add these imports near the existing imports:

```python
from core.pdf_classify import mark_repeated_artifacts
from core.pdf_extract import extract_pdf_structure
from core.pdf_group import group_body_paragraphs
```

Add this function near the PDF section:

```python
def _extract_structured_pdf(src: Path) -> tuple[list[dict], list[dict]]:
    text_blocks, tables, figures, page_dims = extract_pdf_structure(src)
    body_blocks, _artifacts = mark_repeated_artifacts(text_blocks, page_dims)
    text_items = group_body_paragraphs(body_blocks, page_dims)
    items = sorted(text_items + tables + figures, key=_item_sort_key)
    if not items:
        raise ValueError(
            "未能从该 PDF 提取到文字或图片：可能是扫描件/图片型 PDF（需在 /admin 配置视觉模型），或文件已加密。"
        )
    return items, page_dims
```

- [ ] **Step 3: Run current sample through syntax/import check**

Run:

```bash
python3 -m compileall core
```

Expected: PASS, no syntax errors.

- [ ] **Step 4: Commit**

```bash
git add core/pdf_extract.py core/doc_translator.py
git commit -m "feat: extract structured pdf content"
```

## Task 5: Translate Structured Figures and Tables

**Files:**
- Modify: `core/doc_translator.py`

- [ ] **Step 1: Update `_translate_items` to handle figure items**

Replace `_translate_items` with:

```python
async def _translate_items(items: list[dict], progress) -> None:
    """Translate structured PDF items: paragraphs, table cells, and figure OCR text."""
    cfg = config_store.get()
    figures = [it for it in items if it["type"] == "figure" and it.get("png")]
    for idx, it in enumerate(figures):
        if cfg.get("vision_model") or cfg.get("use_mock"):
            async with global_sem():
                try:
                    it["text"] = (await llm.vision_extract(it["png"], cfg)).strip()
                except Exception:
                    it["text"] = ""
        await _report(progress, "识别图片文字…", idx + 1, len(figures))

    units: list[str] = []
    slots: list[tuple] = []
    for it in items:
        if it["type"] == "text":
            slots.append(("text", it))
            units.append(it["text"])
        elif it["type"] == "figure":
            if it.get("text", "").strip():
                slots.append(("figure", it))
                units.append(it["text"])
        else:
            it["cells"] = [[{"en": c, "zh": ""} for c in row] for row in it["rows"]]
            for ri, row in enumerate(it["rows"]):
                for ci, c in enumerate(row):
                    if c.strip():
                        slots.append(("cell", it, ri, ci))
                        units.append(c)

    translations = await translate_segments(units, progress)
    for tr, slot in zip(translations, slots):
        if slot[0] == "text":
            slot[1]["zh"] = tr
        elif slot[0] == "figure":
            slot[1]["zh"] = tr
        else:
            _, it, ri, ci = slot
            it["cells"][ri][ci]["zh"] = tr
```

- [ ] **Step 2: Wire reader mode to structured extraction**

In `_emit_pdf`, replace the current reader extraction block:

```python
items, page_dims, ocr_targets = await asyncio.to_thread(_extract_pdf_paras, src)
await _ocr_into_items(items, ocr_targets, progress)
await _vlm_read_tables(items, progress)
```

with:

```python
items, page_dims = await asyncio.to_thread(_extract_structured_pdf, src)
await _vlm_read_tables(items, progress)
```

Keep the existing empty-item error and `_translate_items()` call.

- [ ] **Step 3: Compile**

Run:

```bash
python3 -m compileall core
```

Expected: PASS.

- [ ] **Step 4: Commit**

```bash
git add core/doc_translator.py
git commit -m "feat: translate structured pdf figures"
```

## Task 6: Reader Rendering for Figures

**Files:**
- Modify: `core/doc_translator.py`
- Modify: `web/static/reader.js`
- Modify: `web/static/reader.css`

- [ ] **Step 1: Save figure crops in `_build_reader`**

In `_build_reader`, before building `out_items`, add:

```python
    figure_no = 0
```

Replace the `out_items` loop with:

```python
    out_items = []
    figure_no = 0
    for idx, it in enumerate(items):
        if it["type"] == "table":
            out_items.append({"i": idx, "type": "table", "rect": it["rect"], "rows": it["cells"]})
        elif it["type"] == "figure":
            figure_no += 1
            img_name = f"fig{figure_no}.png"
            (rdir / img_name).write_bytes(it.get("png", b""))
            out_items.append({
                "i": idx,
                "type": "figure",
                "rect": it["rect"],
                "img": img_name,
                "en": it.get("text", ""),
                "zh": it.get("zh", ""),
            })
        else:
            out_items.append({
                "i": idx,
                "type": "text",
                "rects": it["rects"],
                "en": it["text"],
                "zh": it.get("zh", ""),
            })
```

- [ ] **Step 2: Update reader API image guard**

In `app.py`, change `read_img()` validation from:

```python
if "/" in name or "\\" in name or ".." in name or not name.endswith(".png"):
```

to:

```python
if "/" in name or "\\" in name or ".." in name or not name.endswith(".png"):
```

No behavior change is required if it already allows all PNG names; verify `fig1.png` is accepted.

- [ ] **Step 3: Render figure items in reader JS**

In `web/static/reader.js`, update the item loop:

```javascript
if (it.type === "table") {
  addZone(it.i, it.rect);
  flowEl.appendChild(buildTable(it));
} else if (it.type === "figure") {
  addZone(it.i, it.rect);
  flowEl.appendChild(buildFigure(it));
} else {
  (it.rects || []).forEach(r => addZone(it.i, r));
  flowEl.appendChild(buildText(it));
}
```

Add this function after `buildTable`:

```javascript
function buildFigure(it) {
  const el = document.createElement("figure");
  el.className = "rfigure";
  const img = document.createElement("img");
  img.src = `/api/read/${JOB}/img/${it.img}`;
  img.loading = "lazy";
  el.appendChild(img);
  const cap = document.createElement("figcaption");
  const zh = document.createElement("div"); zh.className = "zh"; zh.textContent = it.zh || "";
  const en = document.createElement("div"); en.className = "en"; en.textContent = it.en || "";
  cap.appendChild(zh);
  cap.appendChild(en);
  el.appendChild(cap);
  bind(el, it.i, "el");
  byIdx[it.i].el = el;
  return el;
}
```

- [ ] **Step 4: Add figure styles**

Append to `web/static/reader.css`:

```css
.rfigure {
  margin: 0 0 18px;
  padding: 10px;
  border: 1px solid var(--line);
  border-radius: 8px;
  background: var(--card);
}

.rfigure img {
  display: block;
  max-width: 100%;
  height: auto;
  margin-bottom: 10px;
}

.rfigure figcaption {
  display: grid;
  gap: 6px;
}
```

- [ ] **Step 5: Compile and run smoke test**

Run:

```bash
python3 -m compileall core
```

Expected: PASS.

- [ ] **Step 6: Commit**

```bash
git add core/doc_translator.py web/static/reader.js web/static/reader.css app.py
git commit -m "feat: render pdf figures in reader"
```

## Task 7: Translated Page Images Output

**Files:**
- Modify: `core/doc_translator.py`
- Modify: `app.py`
- Modify: `web/templates/document.html`
- Modify: `web/static/app.js`

- [ ] **Step 1: Add `images` mode to PDF mode filter**

In `_emit_pdf`, allow `images`:

```python
mset &= {"reader", "layout", "pure", "images"}
```

Update the mode docstring for PDF:

```python
- PDF：reader（重排双语阅读）| layout（固定版面对照）| pure（纯中文）| images（翻译页 PNG）。
```

- [ ] **Step 2: Add translated image renderer**

Add to `core/doc_translator.py`:

```python
def _render_translated_images(src, out_dir, items, page_dims) -> Path:
    import zipfile

    idir = out_dir / "translated_images"
    idir.mkdir(parents=True, exist_ok=True)
    pdf = fitz.open(src)
    mat = fitz.Matrix(2.0, 2.0)
    try:
        for pno, page in enumerate(pdf):
            pix = page.get_pixmap(matrix=mat)
            img_pdf = fitz.open()
            try:
                out_page = img_pdf.new_page(width=page.rect.width, height=page.rect.height)
                out_page.insert_image(page.rect, pixmap=pix)
                for it in items:
                    if it["type"] == "text":
                        for r in it.get("rects", []):
                            if r["page"] == pno and it.get("zh"):
                                _fit_textbox(out_page, fitz.Rect(r["x"], r["y"], r["x"] + r["w"], r["y"] + r["h"] + 40), it["zh"], 9, (0, 0, 1), r["y"] + r["h"] + 40)
                    elif it["type"] == "figure" and it["rect"]["page"] == pno and it.get("zh"):
                        r = it["rect"]
                        box = fitz.Rect(r["x"], r["y"] + r["h"] + 2, r["x"] + r["w"], min(page.rect.height - 2, r["y"] + r["h"] + 70))
                        _fit_textbox(out_page, box, it["zh"], 8, (0, 0, 1), box.y1)
                png_name = f"page-{pno + 1}.png"
                out_page.get_pixmap(matrix=mat).save(idir / png_name)
            finally:
                img_pdf.close()
    finally:
        pdf.close()

    zpath = out_dir / "translated_images.zip"
    with zipfile.ZipFile(zpath, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for p in sorted(idir.glob("*.png")):
            zf.write(p, arcname=p.name)
    return zpath
```

- [ ] **Step 3: Generate images from structured reader path**

In `_emit_pdf`, after `_translate_items(items, progress)` and reader rendering, add:

```python
        if "images" in modes:
            await _report(progress, "生成翻译图片…", 0, 0)
            out["images"] = await asyncio.to_thread(_render_translated_images, src, out_dir, items, page_dims)
```

If `images` is requested without `reader`, extract and translate structured items in the `images` branch too:

```python
    if "images" in modes and "reader" not in modes:
        items, page_dims = await asyncio.to_thread(_extract_structured_pdf, src)
        await _vlm_read_tables(items, progress)
        await _translate_items(items, progress)
        out["images"] = await asyncio.to_thread(_render_translated_images, src, out_dir, items, page_dims)
        total = total or len(items)
```

- [ ] **Step 4: Add UI checkbox**

In `web/templates/document.html`, add another mode label:

```html
<label><input type="checkbox" name="mode" value="images"> <span class="mt">🖼 翻译图片<small>按页PNG·中文覆盖</small></span></label>
```

- [ ] **Step 5: Add download labels**

In `web/static/app.js`, update `VARIANT_LABEL`:

```javascript
images: "⤓ 翻译图片 ZIP",
```

In `app.py`, update suffix mapping:

```python
suffix = {"result": "_译文", "pure": "_中文", "bilingual": "_中英对照", "images": "_翻译图片"}.get(variant, "")
```

- [ ] **Step 6: Compile**

Run:

```bash
python3 -m compileall core app.py
```

Expected: PASS.

- [ ] **Step 7: Commit**

```bash
git add core/doc_translator.py web/templates/document.html web/static/app.js app.py
git commit -m "feat: export translated pdf page images"
```

## Task 8: Preserve Existing Layout/Pure Outputs

**Files:**
- Modify: `core/doc_translator.py`
- Create: `tests/test_doc_pdf_modes.py`

- [ ] **Step 1: Add mode normalization test**

Create `tests/test_doc_pdf_modes.py`:

```python
from pathlib import Path

from core.doc_translator import SUPPORTED


def test_pdf_extension_is_supported():
    assert ".pdf" in SUPPORTED


def test_sample_pdf_exists_for_manual_smoke():
    assert Path("samples/test.pdf").exists()
```

- [ ] **Step 2: Ensure old `layout` and `pure` branches still use existing block renderer**

In `_emit_pdf`, keep this branch intact:

```python
if modes & {"layout", "pure"}:
    texts, blocks = await asyncio.to_thread(_extract_pdf, src)
    btrans = await translate_segments(texts, progress)
```

Do not route fixed-layout output through paragraph items in this first implementation unless all existing layout tests and manual sample checks pass. This keeps blast radius lower while reader/images improve accuracy.

- [ ] **Step 3: Run tests**

Run:

```bash
pytest tests -v
```

Expected: PASS.

- [ ] **Step 4: Commit**

```bash
git add core/doc_translator.py tests/test_doc_pdf_modes.py
git commit -m "test: preserve pdf output mode coverage"
```

## Task 9: Manual End-to-End Verification

**Files:**
- No code changes expected unless verification finds issues.

- [ ] **Step 1: Start the app**

Run:

```bash
uvicorn app:app --host 127.0.0.1 --port 8000
```

Expected: server starts and logs FastAPI startup.

- [ ] **Step 2: Upload sample PDF**

Open:

```text
http://127.0.0.1:8000/document
```

Upload `samples/test.pdf` and select:

```text
对照阅读
翻译图片
```

Expected:

- Job completes.
- Result includes `打开对照阅读`.
- Result includes `翻译图片 ZIP`.

- [ ] **Step 3: Verify reader**

Open the reader result.

Expected:

- Text appears as translated paragraph blocks.
- If the sample contains images, figure blocks display inline.
- No JavaScript error appears in the browser console.

- [ ] **Step 4: Verify translated image zip**

Download the ZIP.

Expected:

- ZIP contains `page-1.png` and subsequent page PNGs.
- PNGs open and preserve the original PDF page appearance.
- Chinese overlay appears where translated structured items exist.

- [ ] **Step 5: Commit any verification fixes**

If fixes were needed:

```bash
git add <changed-files>
git commit -m "fix: stabilize structured pdf verification"
```

If no fixes were needed, do not create an empty commit.

## Self-Review

- Spec coverage: tasks cover repeated header/footer filtering, title-block preservation, paragraph merging, figure insertion, VLM/OCR translation, translated page PNG ZIP output, UI exposure, and testing.
- Placeholder scan: no task contains open-ended placeholder instructions; every code-changing step includes concrete code or exact replacement guidance.
- Type consistency: structured item names use existing reader-compatible `type` values: `text`, `table`, and new `figure`; repeated artifacts are filtered before rendering and are not emitted to reader JSON.
