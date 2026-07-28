# 文本优先快速翻译第一阶段 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 收口生产 PDF 流程，只翻译独立的非图片文字；关闭图片分析与图片文字翻译，区分“仅图片、按范围跳过”和“解析失败”。

**Architecture:** 新增一个不依赖 Web 或模型客户端的 `translation_scope` 纯业务边界，集中维护默认拒绝的翻译白名单和页面翻译处置。PDF 管道在 MinerU 整篇结构解析及本地文字层校正后写入页面处置，并把仅图片页替换为原页预览；翻译、质量报告、阅读 API 和导出都消费同一处置结果。旧 `/api/document` 暂时拒绝 PDF 并引导至文档库，直到后续兼容适配器能安全复用持久任务。

**Tech Stack:** Python 3、FastAPI、PyMuPDF、pytest、原生 JavaScript/Node 测试

---

## 范围边界

本计划实现设计文档中的第一阶段“翻译范围收口”，覆盖：

- MinerU `medium`、关闭图片分析、保留表格与公式解析；
- 页面 `translation_disposition`；
- 正文、列表、结构化表格、图题与图注白名单；
- 图片标签和视觉分析默认拒绝；
- 仅图片页原页预览与独立提示；
- 旧 PDF 图片翻译入口关闭；
- 文档库及阅读器的范围文案。

本计划不实现阅读优先交付、导出独立重试、并行缩小批次重试、阶段耗时 P50/P95 或版本历史 UI。这些属于可独立发布的子系统，另写计划，避免把任务状态机和性能优化混入范围修正。

实施前先运行：

```bash
git status --short
```

当前工作区可能已有用户修改。每个任务提交前必须先检查 `git diff -- <path>`，只暂存本任务新增的补丁；不得覆盖或顺带提交既有改动。若目标文件已有重叠改动，先保留工作区内容并基于当前版本做最小补丁。

### Task 1: 在 IR 中建立页面翻译处置合同

**Files:**

- Create: `core/translation_scope.py`
- Modify: `core/document_ir.py`
- Modify: `tests/test_document_ir.py`
- Create: `tests/test_translation_scope.py`

- [ ] **Step 1: 写 IR 向后兼容失败测试**

在 `tests/test_document_ir.py` 增加：

```python
def test_page_ir_roundtrip_preserves_translation_disposition(tmp_path):
    ir = DocumentIR(
        "mineru", "3.4", "hash", 1,
        pages=[PageIR(
            0, 612, 792, "parsed", [],
            translation_disposition="image_only_skipped",
        )],
    )
    path = tmp_path / "page-disposition.json"

    ir.save(path)
    loaded = DocumentIR.load(path)

    assert loaded.pages[0].translation_disposition == "image_only_skipped"


def test_old_page_ir_json_defaults_to_translated_disposition():
    loaded = DocumentIR.from_dict({
        "parser_name": "mineru",
        "source_hash": "hash",
        "page_count": 1,
        "pages": [{"index": 0, "width": 612, "height": 792}],
        "blocks": [],
    })

    assert loaded.pages[0].translation_disposition == "translated"


def test_invalid_translation_disposition_normalizes_to_translated():
    page = PageIR(
        0, 612, 792,
        translation_disposition="unknown",
    )

    assert page.translation_disposition == "translated"
```

- [ ] **Step 2: 运行测试并确认失败**

Run:

```bash
.venv/bin/python -m pytest -q tests/test_document_ir.py
```

Expected: 新测试因 `PageIR` 没有 `translation_disposition` 而失败。

- [ ] **Step 3: 给 `PageIR` 增加向后兼容字段**

在 `core/document_ir.py`：

```python
IR_SCHEMA_VERSION = 3
PAGE_TRANSLATION_DISPOSITIONS = {
    "translated",
    "image_only_skipped",
    "parse_failed",
    "no_translation_required",
}


@dataclass
class PageIR:
    index: int
    width: float
    height: float
    parse_status: str = "parsed"
    warnings: list[str] = field(default_factory=list)
    translation_disposition: str = "translated"

    def __post_init__(self):
        if self.parse_status not in PAGE_PARSE_STATUSES:
            self.parse_status = "parsed"
        if self.translation_disposition not in PAGE_TRANSLATION_DISPOSITIONS:
            self.translation_disposition = "translated"
        self.warnings = [str(value) for value in (self.warnings or [])]
```

字段必须追加在 `warnings` 后面，不能改变现有 `PageIR` 的 `parse_status`、`warnings`
位置参数含义。

- [ ] **Step 4: 写默认拒绝白名单测试**

在 `tests/test_translation_scope.py` 创建以下测试：

```python
from core.document_ir import BlockIR, DocumentIR, PageIR, PageProfile
from core.document_quality import requires_chinese
from core.translation_scope import (
    apply_page_translation_dispositions,
    translation_units,
)


def test_translation_units_include_document_text_but_exclude_visual_derivatives():
    ir = DocumentIR(
        "mineru", "1", "hash", 1,
        pages=[PageIR(0, 100, 100)],
        blocks=[
            BlockIR(
                "body", "paragraph", 0, 0, [0, 0, 1, 1],
                source_content="Pump station",
            ),
            BlockIR(
                "figure", "figure", 0, 1, [0, 0, 1, 1],
                structured_content={
                    "caption": ["Figure 1"],
                    "footnote": ["Design pressure"],
                    "labels": [{"text": "INLET"}],
                    "analysis": "A pump with an inlet arrow",
                },
            ),
        ],
    )

    units, _slots = translation_units(ir)

    assert units == {
        "body": "Pump station",
        "figure:caption:0": "Figure 1",
        "figure:footnote:0": "Design pressure",
    }
    assert all(":label:" not in key and not key.endswith(":analysis") for key in units)


def test_translation_units_skip_pages_outside_translation_scope():
    ir = DocumentIR(
        "mineru", "1", "hash", 3,
        pages=[
            PageIR(0, 100, 100, translation_disposition="translated"),
            PageIR(1, 100, 100, translation_disposition="image_only_skipped"),
            PageIR(2, 100, 100, parse_status="failed"),
        ],
        blocks=[
            BlockIR("body", "paragraph", 0, 0, [0, 0, 1, 1], source_content="Valve"),
            BlockIR("ocr", "paragraph", 1, 0, [0, 0, 1, 1], source_content="Scanned label"),
            BlockIR("failed", "paragraph", 2, 0, [0, 0, 1, 1], source_content="Bad parse"),
        ],
    )

    units, _slots = translation_units(ir)

    assert units == {"body": "Valve"}


def test_page_disposition_separates_image_only_failure_and_no_translation_required():
    ir = DocumentIR(
        "mineru", "1", "hash", 4,
        pages=[
            PageIR(0, 100, 100),
            PageIR(1, 100, 100),
            PageIR(2, 100, 100, parse_status="failed"),
            PageIR(3, 100, 100),
        ],
        page_profiles=[
            PageProfile(0, "native_text", 50, 0.0),
            PageProfile(1, "image_heavy", 0, 0.9),
            PageProfile(2, "image_heavy", 0, 0.9),
            PageProfile(3, "native_text", 12, 0.0),
        ],
        blocks=[
            BlockIR("body", "paragraph", 0, 0, [0, 0, 1, 1], source_content="Valve"),
            BlockIR("ocr", "paragraph", 1, 0, [0, 0, 1, 1], source_content="Scanned label"),
            BlockIR("tag", "paragraph", 3, 0, [0, 0, 1, 1], source_content="FV-101"),
        ],
    )

    apply_page_translation_dispositions(ir, requires_translation=requires_chinese)

    assert [page.translation_disposition for page in ir.pages] == [
        "translated",
        "image_only_skipped",
        "parse_failed",
        "no_translation_required",
    ]
```

- [ ] **Step 5: 运行新测试并确认失败**

Run:

```bash
.venv/bin/python -m pytest -q tests/test_translation_scope.py
```

Expected: `core.translation_scope` 尚不存在，测试在收集阶段失败。

- [ ] **Step 6: 实现纯业务范围模块**

在 `core/translation_scope.py` 实现：

```python
"""Default-deny translation scope for document IR."""
from __future__ import annotations

from collections.abc import Callable

from core.document_ir import DocumentIR


TRANSLATED_PAGE = "translated"
IMAGE_ONLY_SKIPPED_PAGE = "image_only_skipped"
PARSE_FAILED_PAGE = "parse_failed"
NO_TRANSLATION_REQUIRED_PAGE = "no_translation_required"
_VISUAL_TYPES = {"figure", "chart", "drawing"}


def translation_units(ir: DocumentIR) -> tuple[dict[str, str], dict[str, tuple]]:
    return _collect_translation_units(ir, respect_page_disposition=True)


def apply_page_translation_dispositions(
    ir: DocumentIR,
    *,
    requires_translation: Callable[[str], bool],
) -> None:
    profiles = {profile.page: profile for profile in ir.page_profiles}
    raw_units, raw_slots = _collect_translation_units(
        ir,
        respect_page_disposition=False,
    )
    units_by_page: dict[int, list[str]] = {}
    for unit_id, source in raw_units.items():
        units_by_page.setdefault(raw_slots[unit_id][0].page, []).append(source)

    blocks_by_page: dict[int, list] = {}
    for block in ir.blocks:
        blocks_by_page.setdefault(block.page, []).append(block)

    for page in ir.pages:
        if page.parse_status == "failed":
            page.translation_disposition = PARSE_FAILED_PAGE
            continue
        profile = profiles.get(page.index)
        visual_asset_only = (
            not units_by_page.get(page.index)
            and any(
                block.asset_ref and block.type in {*_VISUAL_TYPES, "table"}
                for block in blocks_by_page.get(page.index, [])
            )
        )
        scanned_image_page = bool(
            profile
            and profile.text_chars == 0
            and profile.image_ratio >= 0.40
        )
        if scanned_image_page or visual_asset_only:
            page.translation_disposition = IMAGE_ONLY_SKIPPED_PAGE
        elif any(
            requires_translation(source)
            for source in units_by_page.get(page.index, [])
        ):
            page.translation_disposition = TRANSLATED_PAGE
        else:
            page.translation_disposition = NO_TRANSLATION_REQUIRED_PAGE
```

同一文件内实现 `_collect_translation_units`。只允许：

```python
title.source_content
paragraph.source_content
equation.source_content
list.items
table.rows
table.caption
figure/chart/drawing.caption
figure/chart/drawing.footnote
```

不得通过遍历任意 `structured_content` 字段来收集文字；不得加入 `labels`、`analysis`、`translated_labels`、`translated_analysis`。
当页面有记录时，`parse_status == "failed"` 也必须直接排除，以兼容尚无
`translation_disposition` 字段的旧 IR。

- [ ] **Step 7: 运行 IR 与范围测试**

Run:

```bash
.venv/bin/python -m pytest -q \
  tests/test_document_ir.py \
  tests/test_translation_scope.py
```

Expected: 全部通过。

- [ ] **Step 8: 提交检查点**

先检查差异，再只暂存本任务补丁：

```bash
git diff -- core/document_ir.py core/translation_scope.py tests/test_document_ir.py tests/test_translation_scope.py
git add -p core/document_ir.py tests/test_document_ir.py
git add core/translation_scope.py tests/test_translation_scope.py
git diff --cached --check
git commit -m "feat: define text-only translation scope"
```

### Task 2: 固定 MinerU 文本优先请求参数

**Files:**

- Modify: `core/mineru_client.py`
- Modify: `core/document_pipeline.py`
- Modify: `tests/test_mineru_client.py`
- Modify: `tests/test_document_pipeline.py`

- [ ] **Step 1: 将请求参数测试改成精确合同**

把 `tests/test_mineru_client.py::test_parse_document_sends_explicit_medium_effort`
扩展为：

```python
def test_parse_document_sends_text_only_medium_contract(tmp_path):
    source = tmp_path / "sample.pdf"
    source.write_bytes(b"%PDF-test")
    captured = {}

    async def handler(request):
        captured["body"] = await request.aread()
        return httpx.Response(200, content=_zip_result())

    cfg = {"model_profiles": {
        "mineru_api": _profile(),
        "translation_model": {"enabled": False},
    }}
    asyncio.run(parse_document(
        source,
        tmp_path / "out",
        "hash",
        cfg,
        transport=httpx.MockTransport(handler),
    ))

    body = captured["body"]
    assert b'name="effort"' in body and b"\r\n\r\nmedium\r\n" in body
    assert b'name="image_analysis"' in body and b"\r\n\r\nfalse\r\n" in body
    assert b'name="formula_enable"' in body and b"\r\n\r\ntrue\r\n" in body
    assert b'name="table_enable"' in body and b"\r\n\r\ntrue\r\n" in body
    assert b'name="return_md"' in body and b"\r\n\r\nfalse\r\n" in body
```

在 `tests/test_document_pipeline.py::test_native_text_pdf_calls_mineru_once_for_complete_document`
把期望改为：

```python
assert calls[0][4]["effort"] == "medium"
```

- [ ] **Step 2: 运行测试并确认失败**

Run:

```bash
.venv/bin/python -m pytest -q \
  tests/test_mineru_client.py::test_parse_document_sends_text_only_medium_contract \
  tests/test_document_pipeline.py::test_native_text_pdf_calls_mineru_once_for_complete_document
```

Expected: 当前默认 `high`、`image_analysis=true`、`return_md=true` 导致断言失败。

- [ ] **Step 3: 修改 MinerU 客户端和生产调用**

在 `core/mineru_client.py` 将 `parse_document` 的默认参数行改为：

```python
effort: str = "medium",
```

并用以下字典替换现有 `data`：

```python
data = {
    "parse_method": "auto",
    "method": "auto",
    "effort": effort,
    "formula_enable": "true",
    "table_enable": "true",
    "image_analysis": "false",
    "return_md": "false",
    "return_middle_json": "true",
    "return_content_list": "true",
    "response_format_zip": "true",
}
```

在 `core/document_pipeline.py`：

```python
PDF_MINERU_PIPELINE_VERSION = "mineru-full-document+native-text+text-only:3"
ir = await parse_document(
    source,
    parser_dir,
    source_hash,
    cfg,
    effort="medium",
    cancelled=cancelled,
)
```

不要添加 MinerU 失败时回退到 `high` 或打开图片分析的逻辑。

- [ ] **Step 4: 运行 MinerU 与管道测试**

Run:

```bash
.venv/bin/python -m pytest -q \
  tests/test_mineru_client.py \
  tests/test_document_pipeline.py
```

Expected: 全部通过。

- [ ] **Step 5: 提交检查点**

```bash
git diff -- core/mineru_client.py core/document_pipeline.py tests/test_mineru_client.py tests/test_document_pipeline.py
git add -p core/mineru_client.py core/document_pipeline.py tests/test_mineru_client.py tests/test_document_pipeline.py
git diff --cached --check
git commit -m "perf: disable MinerU image analysis"
```

### Task 3: 在 PDF 管道中识别并替换仅图片页

**Files:**

- Modify: `core/document_pipeline.py`
- Modify: `tests/test_document_pipeline.py`
- Modify: `tests/test_translation_scope.py`

- [ ] **Step 1: 写仅图片页行为测试**

修改 `tests/test_document_pipeline.py::test_valid_image_without_text_counts_as_parsed`，
断言页面成功解析但按范围跳过，并只保留原页预览：

```python
assert ir.pages[0].parse_status == "parsed"
assert ir.pages[0].translation_disposition == "image_only_skipped"
assert ir.pages[0].warnings == ["本页仅包含图片内容，按当前文本翻译模式未翻译"]
assert len(ir.blocks) == 1
preview = ir.blocks[0]
assert preview.source == "pdf_page_scope_skip"
assert preview.structured_content == {
    "image_only_page": True,
    "caption": [],
}
assert (output / preview.asset_ref).is_file()
```

在扫描页场景中让 MinerU 返回伪 OCR 段落，同时源 PDF 页面包含高占比图片：

```python
def test_scanned_page_ocr_text_is_removed_and_original_page_is_preserved(
    tmp_path, monkeypatch,
):
    source = tmp_path / "scan.pdf"
    pixmap = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, 140, 140), False)
    pixmap.clear_with(220)
    document = fitz.open()
    page = document.new_page(width=144, height=144)
    page.insert_image(page.rect, pixmap=pixmap)
    document.save(source)
    document.close()

    async def parsed(_src, _parser_dir, source_hash, _cfg, **_kwargs):
        return _mineru_ir(source_hash, 1, [
            BlockIR(
                "ocr", "paragraph", 0, 0, [0, 0, 1000, 1000],
                source_content="SCANNED PUMP LABEL",
            ),
        ])

    monkeypatch.setattr(pipeline, "parse_document", parsed)
    ir = asyncio.run(
        pipeline.build_document_ir(source, tmp_path / "output", "sha", {})
    )

    assert ir.pages[0].parse_status == "parsed"
    assert ir.pages[0].translation_disposition == "image_only_skipped"
    assert [block.source for block in ir.blocks] == ["pdf_page_scope_skip"]
    assert all("SCANNED PUMP LABEL" not in block.source_content for block in ir.blocks)
```

在既有解析失败测试中增加：

```python
assert ir.pages[1].translation_disposition == "parse_failed"
```

- [ ] **Step 2: 运行管道测试并确认失败**

Run:

```bash
.venv/bin/python -m pytest -q \
  tests/test_document_pipeline.py::test_valid_image_without_text_counts_as_parsed \
  tests/test_document_pipeline.py::test_scanned_page_ocr_text_is_removed_and_original_page_is_preserved \
  tests/test_document_pipeline.py::test_missing_mineru_page_becomes_failed_original_page_figure
```

Expected: 页面尚无处置结果，且扫描 OCR 段落仍保留。

- [ ] **Step 3: 在分类完成后应用页面处置**

在 `core/document_pipeline.py` 导入：

```python
from core.document_quality import requires_chinese
from core.translation_scope import (
    IMAGE_ONLY_SKIPPED_PAGE,
    apply_page_translation_dispositions,
)
```

在 `_classify_and_fill_pages` 调用之后执行：

```python
apply_page_translation_dispositions(
    ir,
    requires_translation=requires_chinese,
)
await asyncio.to_thread(
    _replace_image_only_pages,
    ir,
    source,
    root,
    cancelled=cancelled,
)
```

同时从 `_block_has_usable_content` 中移除 `structured["analysis"]`。服务端即使忽略
`image_analysis=false` 返回分析文本，也不能靠视觉分析把页面判成有效文字页。

- [ ] **Step 4: 实现原页替换**

在 `core/document_pipeline.py` 增加 `_replace_image_only_pages`，对每个
`image_only_skipped` 页面：

1. 删除该页全部 MinerU 文本、标签和视觉分析块；
2. 以 150 DPI 渲染完整原页；
3. 添加唯一的 `figure` 块；
4. 使用 `source="pdf_page_scope_skip"`；
5. 使用 `structured_content={"image_only_page": True, "caption": []}`；
6. 保持 `parse_status` 为 `parsed` 或 `partial`；
7. 写入固定提示“本页仅包含图片内容，按当前文本翻译模式未翻译”。

把失败页和范围跳过页共用的渲染代码抽成 `_render_original_page_preview`，但不得把
`image_only_page` 标成 `unparsed_page`。

- [ ] **Step 5: 验证可译混合页和图片页**

Run:

```bash
.venv/bin/python -m pytest -q \
  tests/test_document_pipeline.py \
  tests/test_translation_scope.py
```

Expected: 全部通过；混合页仍翻译独立文字，仅图片页不保留 OCR 段落。

- [ ] **Step 6: 提交检查点**

```bash
git diff -- core/document_pipeline.py tests/test_document_pipeline.py tests/test_translation_scope.py
git add -p core/document_pipeline.py tests/test_document_pipeline.py tests/test_translation_scope.py
git diff --cached --check
git commit -m "feat: skip image-only PDF pages"
```

### Task 4: 让翻译和质量报告共用同一白名单

**Files:**

- Modify: `core/versioned_translation.py`
- Modify: `core/document_quality.py`
- Modify: `core/pdf_text_translation.py`
- Modify: `tests/test_versioned_translation.py`
- Modify: `tests/test_document_quality.py`
- Modify: `tests/test_pdf_text_translation.py`

- [ ] **Step 1: 写视觉派生文字不会进入模型的测试**

在 `tests/test_versioned_translation.py` 增加：

```python
def test_translation_units_exclude_image_labels_and_visual_analysis():
    block = BlockIR(
        "figure", "figure", 0, 0, [0, 0, 1, 1],
        structured_content={
            "caption": ["Figure caption"],
            "footnote": ["Figure footnote"],
            "labels": [{"text": "INLET"}],
            "analysis": "A pump diagram",
        },
    )
    ir = DocumentIR("mineru", "1", "hash", 1, blocks=[block])

    units, _slots = translation_units(ir)

    assert units == {
        "figure:caption:0": "Figure caption",
        "figure:footnote:0": "Figure footnote",
    }
```

在 `tests/test_pdf_text_translation.py` 增加一个捕获 `llm.translate_batch` payload
的异步测试，IR 同时包含正文、图注、图片标签和 `analysis`，最后精确断言：

```python
assert set(captured_payload) == {
    "body",
    "figure:caption:0",
    "figure:footnote:0",
}
assert all("INLET" not in value for value in captured_payload.values())
assert all("pump diagram" not in value.lower() for value in captured_payload.values())
```

该测试需关闭单条修复分支，方法沿用本文件既有的成功批量翻译 fake，不创建新的网络桩模式。

- [ ] **Step 2: 写质量覆盖率同源测试**

在 `tests/test_document_quality.py` 增加：

```python
def test_release_ignores_visual_labels_analysis_and_image_only_pages():
    translated = BlockIR(
        "body", "paragraph", 0, 0, [0, 0, 1, 1],
        source_content="Pump station", translation="泵站",
        locked=True, translation_status="done",
    )
    visual = BlockIR(
        "figure", "figure", 0, 1, [0, 0, 1, 1],
        locked=True,
        structured_content={
            "labels": [{"text": "INLET"}],
            "analysis": "A pump diagram",
        },
    )
    skipped = BlockIR(
        "ocr", "paragraph", 1, 0, [0, 0, 1, 1],
        source_content="SCANNED LABEL",
        locked=True,
    )
    ir = DocumentIR(
        "mineru", "1", "hash", 2,
        pages=[
            PageIR(0, 100, 100),
            PageIR(1, 100, 100, translation_disposition="image_only_skipped"),
        ],
        blocks=[translated, visual, skipped],
    )

    result = evaluate_release(ir, required_artifacts={})

    assert result["translated_blocks"] == 1
    assert result["translation_coverage"] == 1.0
```

补充 `PageIR` import。

- [ ] **Step 3: 运行测试并确认失败**

Run:

```bash
.venv/bin/python -m pytest -q \
  tests/test_versioned_translation.py \
  tests/test_document_quality.py \
  tests/test_pdf_text_translation.py
```

Expected: 标签/分析仍在翻译或质量集合中，新增断言失败。

- [ ] **Step 4: 统一翻译单元来源**

在 `core/versioned_translation.py` 删除本地 `translation_units` 实现，改为：

```python
from core.translation_scope import translation_units
```

保留该导入名称，使现有 `from core.versioned_translation import translation_units`
调用方兼容。

`core/pdf_text_translation.py` 继续使用这个兼容导出；由于范围模块已经按页面处置过滤，
删除重复的 `unparsed_page` 白名单判断，只保留防御性展示逻辑。不要增加任何图片字段
回退。

- [ ] **Step 5: 让质量报告读取共享槽位**

在 `core/document_quality.py`：

```python
from core.translation_scope import translation_units
```

把 `_translated_units` 改为先调用：

```python
units, slots = translation_units(ir)
```

然后通过一个穷举 `text/list/cell/caption/footnote` 的 `_translation_at_slot`
读取对应译文。未知槽位返回空字符串，不得泛化遍历结构字段。删除原来单独计算
`labels` 的分支。

- [ ] **Step 6: 验证白名单、翻译和质量**

Run:

```bash
.venv/bin/python -m pytest -q \
  tests/test_versioned_translation.py \
  tests/test_document_quality.py \
  tests/test_pdf_text_translation.py
```

Expected: 全部通过，且模型 payload、翻译统计、覆盖率使用同一白名单。

- [ ] **Step 7: 提交检查点**

```bash
git diff -- core/versioned_translation.py core/document_quality.py core/pdf_text_translation.py tests/test_versioned_translation.py tests/test_document_quality.py tests/test_pdf_text_translation.py
git add -p core/versioned_translation.py core/document_quality.py core/pdf_text_translation.py tests/test_versioned_translation.py tests/test_document_quality.py tests/test_pdf_text_translation.py
git diff --cached --check
git commit -m "refactor: enforce one translation whitelist"
```

### Task 5: 关闭遗留 PDF 图片翻译入口

**Files:**

- Modify: `app.py`
- Modify: `web/templates/document.html`
- Modify: `web/static/app.js`
- Modify: `tests/test_legacy_document_security.py`
- Modify: `tests/test_document_mode_ui.py`

- [ ] **Step 1: 写接口拒绝测试**

在 `tests/test_legacy_document_security.py` 增加：

```python
import pytest
from fastapi import HTTPException


def test_legacy_document_api_rejects_pdf_before_starting_old_pipeline(monkeypatch):
    async def forbidden(*_args, **_kwargs):
        raise AssertionError("legacy PDF pipeline must not run")

    monkeypatch.setattr(app_module, "translate_document", forbidden)

    async def request():
        return await app_module.api_document(
            UploadFile(file=io.BytesIO(b"%PDF-test"), filename="source.pdf"),
            mode=["reader"],
            user=SimpleNamespace(id="legacy-user", is_admin=False, username="alice"),
        )

    with pytest.raises(HTTPException) as caught:
        asyncio.run(request())

    assert caught.value.status_code == 409
    assert caught.value.detail == "PDF 请从文档库上传，以使用文本翻译流程"


def test_legacy_document_api_rejects_image_translation_mode(monkeypatch):
    async def forbidden(*_args, **_kwargs):
        raise AssertionError("legacy image translation must not run")

    monkeypatch.setattr(app_module, "translate_document", forbidden)

    async def request():
        return await app_module.api_document(
            UploadFile(file=io.BytesIO(b"%PDF-test"), filename="source.pdf"),
            mode=["images"],
            user=SimpleNamespace(id="legacy-user", is_admin=False, username="alice"),
        )

    with pytest.raises(HTTPException) as caught:
        asyncio.run(request())

    assert caught.value.status_code == 400
    assert caught.value.detail == "当前仅保留原始图片，不提供图片文字翻译"
```

- [ ] **Step 2: 运行测试并确认失败**

Run:

```bash
.venv/bin/python -m pytest -q tests/test_legacy_document_security.py
```

Expected: 普通 PDF 仍可能进入旧内存任务，`images` 仍可触发图片翻译。

- [ ] **Step 3: 在创建内存任务前拒绝所有 PDF**

在 `app.py::api_document` 中先归一化 `modes`，然后：

```python
modes = mode or ["reader"]
if ext == ".pdf" and "images" in modes:
    raise HTTPException(400, "当前仅保留原始图片，不提供图片文字翻译")
if ext == ".pdf":
    raise HTTPException(409, "PDF 请从文档库上传，以使用文本翻译流程")
if "images" in modes:
    raise HTTPException(400, "图片文字翻译不适用于当前文档格式")
```

删除这里的 `workflow_for_request` 条件以及不再使用的 import。
DOCX/TXT/MD 的兼容流程保持不变。

这是第一阶段的安全适配：先确保没有第二条 PDF 生产流程。后续兼容适配器计划再把旧请求
转换为 `/api/documents` 的持久上传和版本任务，届时可恢复兼容响应字段。

- [ ] **Step 4: 从遗留页面移除图片翻译选项**

在 `web/templates/document.html` 删除 `value="images"` 选项，并在说明中写明：

```html
<span class="hint">PDF 请使用文档库；图片及图片内文字保持原样</span>
```

在 `web/static/app.js` 删除 `images: "⤓ 翻译图片 ZIP"` 文案。不要修改文档库的
“图片”下载项；该下载项是原始图片目录，不是翻译图片。

更新 `tests/test_document_mode_ui.py`：

```python
assert 'value="images"' not in template
assert "图片及图片内文字保持原样" in template
assert 'images: "⤓ 翻译图片 ZIP"' not in script
```

- [ ] **Step 5: 验证遗留入口**

Run:

```bash
.venv/bin/python -m pytest -q \
  tests/test_legacy_document_security.py \
  tests/test_document_mode_ui.py
```

Expected: 全部通过；旧入口不能调用 PDF OCR、视觉表格或译图代码。

- [ ] **Step 6: 提交检查点**

```bash
git diff -- app.py web/templates/document.html web/static/app.js tests/test_legacy_document_security.py tests/test_document_mode_ui.py
git add -p app.py web/templates/document.html web/static/app.js tests/test_legacy_document_security.py tests/test_document_mode_ui.py
git diff --cached --check
git commit -m "fix: close legacy PDF image translation path"
```

### Task 6: 向阅读器公开页面范围状态并修正文案

**Files:**

- Modify: `document_api.py`
- Modify: `web/static/library_reader.js`
- Modify: `web/templates/library.html`
- Modify: `web/static/library.js`
- Modify: `tests/test_docx_library.py`
- Modify: `tests/test_document_mode_ui.py`
- Modify: `tests/js/test_library_progress.js`

- [ ] **Step 1: 写阅读 API 合同测试**

在 `tests/test_docx_library.py` 现有阅读 payload 测试中把页面字段期望改为：

```python
assert set(payload["pages"][0]) == {
    "index",
    "width",
    "height",
    "parse_status",
    "translation_disposition",
    "warnings",
}
```

在 `test_reader_distinguishes_reviewed_translation_from_source_fallback` 后增加独立的纯函数
投影测试：

```python
def test_reader_payload_exposes_image_scope_skip_without_visual_derivatives():
    ir = DocumentIR(
        "mineru", "1", "hash", 1,
        pages=[PageIR(
            0, 100, 100,
            translation_disposition="image_only_skipped",
        )],
        blocks=[BlockIR(
            "preview", "figure", 0, 0, [0, 0, 1000, 1000],
            asset_ref="assets/page.png",
            structured_content={
                "image_only_page": True,
                "caption": [],
                "labels": [{"text": "INLET"}],
                "translated_labels": ["入口"],
                "analysis": "A pump diagram",
                "translated_analysis": "泵图",
            },
        )],
    )

    payload = document_api._public_reader_payload(ir)

    assert payload["pages"][0] == {
        "index": 0,
        "width": 100,
        "height": 100,
        "parse_status": "parsed",
        "translation_disposition": "image_only_skipped",
        "warnings": ["本页仅包含图片内容，按当前文本翻译模式未翻译"],
    }
    structured = payload["blocks"][0]["structured_content"]
    assert structured["image_only_page"] is True
    assert not {
        "labels", "translated_labels", "analysis", "translated_analysis",
    } & set(structured)
```

将 `image_only_page` 加入 `_public_reader_structured` 的布尔字段允许列表；原图 URL 和
caption/footnote 仍可公开。

- [ ] **Step 2: 写阅读器提示测试**

在 `tests/test_document_mode_ui.py` 的 Node harness 页面数据中增加：

```javascript
{index:1,parse_status:"parsed",translation_disposition:"image_only_skipped"}
```

并断言生成 HTML 包含一次：

```javascript
const skipped = "本页仅包含图片内容，按当前文本翻译模式未翻译";
assert.strictEqual(html.split(skipped).length - 1, 1);
```

保留原有解析失败提示断言，证明两个状态没有合并。

- [ ] **Step 3: 运行测试并确认失败**

Run:

```bash
.venv/bin/python -m pytest -q \
  tests/test_docx_library.py \
  tests/test_document_mode_ui.py
```

Expected: API 尚未公开处置字段，阅读器也没有范围跳过提示。

- [ ] **Step 4: 修改阅读 API 安全投影**

在 `document_api.py::_public_reader_payload` 中：

```python
disposition = (
    page.translation_disposition
    if page.translation_disposition in PAGE_TRANSLATION_DISPOSITIONS
    else "translated"
)
if disposition == "image_only_skipped":
    warnings = ["本页仅包含图片内容，按当前文本翻译模式未翻译"]
elif status == "failed":
    warnings = ["本页未提取到有效内容，当前显示原始页面，未翻译"]
elif status == "partial":
    warnings = ["本页未完整解析，部分内容已保留原文"]
elif page.warnings:
    warnings = ["本页包含需复核内容"]
else:
    warnings = []
```

页面 payload 加入 `"translation_disposition": disposition`。从
`_public_reader_structured` 的允许字段中移除 `labels` 和 `translated_labels`，且不要
加入 `analysis` 或 `translated_analysis`。

- [ ] **Step 5: 修改阅读器提示与视觉块渲染**

在 `web/static/library_reader.js::pageWarning` 中优先判断：

```javascript
if(page.translation_disposition==="image_only_skipped")
  return "本页仅包含图片内容，按当前文本翻译模式未翻译";
```

然后保留现有 `parse_status==="failed"` 逻辑。视觉块只展示原图、翻译后的 caption 和
footnote；删除 `labels`/`translated_labels` 的双语列表渲染。

- [ ] **Step 6: 修正文档库范围和进度文案**

在 `web/templates/library.html` 分别替换对应的介绍、阶段和上传提示：

```html
<p>上传英文 PDF、DOCX、TXT 或 Markdown 后长期保存。相同文件只复用底层存储；每次翻译创建新版本。</p>
<li data-stage-index="1">结构解析</li>
<span class="hint">翻译正文、结构化表格和图注；图片及图片内文字保持原样</span>
```

在 `web/static/library.js`：

```javascript
const DOCUMENT_STAGES = ["准备", "结构解析", "翻译", "生成", "核验"];
```

阶段识别词仍可保留小写 `ocr`，用于正确归类旧任务记录，但用户界面不再显示 OCR 为默认
流程。同步把 `tests/js/test_library_progress.js` 的 `stageLabel` 期望改为“结构解析”。

- [ ] **Step 7: 验证阅读器与文案**

Run:

```bash
.venv/bin/python -m pytest -q \
  tests/test_docx_library.py \
  tests/test_document_mode_ui.py
node tests/js/test_library_progress.js
```

Expected: 全部通过，图片范围跳过、解析失败和翻译失败分别显示。

- [ ] **Step 8: 提交检查点**

```bash
git diff -- document_api.py web/static/library_reader.js web/templates/library.html web/static/library.js tests/test_docx_library.py tests/test_document_mode_ui.py tests/js/test_library_progress.js
git add -p document_api.py web/static/library_reader.js web/templates/library.html web/static/library.js tests/test_docx_library.py tests/test_document_mode_ui.py tests/js/test_library_progress.js
git diff --cached --check
git commit -m "feat: expose text-only page status"
```

### Task 7: 回归导出、生产合同与全套测试

**Files:**

- Modify: `core/document_export.py`
- Modify: `core/pdf_markdown.py`
- Modify: `web/static/offline_reader.js`
- Modify: `tests/test_enterprise_pipeline.py`
- Modify: `tests/test_document_package.py`
- Modify: `tests/test_pdf_markdown.py`
- Modify: `tests/test_document_mode_ui.py`

- [ ] **Step 1: 写导出不泄露视觉派生文字的测试**

在 `tests/test_enterprise_pipeline.py` 增加一个带 caption、footnote、labels 和 analysis
的视觉块，断言 HTML/Word/Fitz PDF：

```python
assert "图题" in html
assert "图注" in html
assert "INLET" not in html
assert "A pump diagram" not in html

docx = export_editable_docx(ir, tmp_path / "reader.docx", base_dir=tmp_path)
docx_text = "\n".join(
    [paragraph.text for paragraph in Document(docx).paragraphs]
    + [cell.text for table in Document(docx).tables for row in table.rows for cell in row.cells]
)
assert "图题" in docx_text and "图注" in docx_text
assert "INLET" not in docx_text and "A pump diagram" not in docx_text
```

在 `tests/test_pdf_markdown.py` 增加等价断言，确保 Markdown 只包含原图引用、图题和图注。
在 `tests/test_document_package.py` 的离线阅读器 payload 测试中给视觉块加入同样四个视觉
派生字段，断言生成的 `window.__DOCUMENT__` 已删除这些字段。

- [ ] **Step 2: 运行导出测试并确认失败**

Run:

```bash
.venv/bin/python -m pytest -q \
  tests/test_enterprise_pipeline.py \
  tests/test_document_package.py \
  tests/test_pdf_markdown.py
```

Expected: HTML 或 Word 仍可能回退显示 `analysis`/旧标签翻译，测试失败。

- [ ] **Step 3: 收紧所有活跃导出**

在 `core/document_export.py` 的 HTML、Word、Fitz 阅读版和固定版分支中删除视觉块的
`translated_labels` 表格和 `translated_analysis/analysis` 输出。保留：

- 原始图片；
- `translated_caption`，没有译文时才回退 `caption`；
- `translated_footnote`，没有译文时才回退 `footnote`；
- `image_only_page` 或 `unparsed_page` 的固定状态提示。

固定版 PDF 必须把 `image_only_page` 和 `unparsed_page` 都加入“不覆盖源页”的集合；
阅读版把两者都按整页原图预览处理，但使用各自页面 warnings，不能共用失败文案。

`core/pdf_markdown.py` 已不渲染标签和分析，只补上 `image_only_page` 的页面警告合并，
并确认其不回退到任意未知结构字段。

在 `core/document_export.py::_copy_web_assets` 复制离线 IR 时，删除视觉块的
`labels`、`translated_labels`、`analysis`、`translated_analysis`。同步从
`web/static/offline_reader.js` 删除图片标签双语列表渲染，形成服务端净化和客户端不渲染
两道保护。

- [ ] **Step 4: 加强生产合同静态断言**

在 `tests/test_document_mode_ui.py::test_active_docs_describe_full_mineru_plain_text_translation_contract`
后追加对活跃代码的断言：

```python
mineru = (ROOT / "core/mineru_client.py").read_text(encoding="utf-8")
pipeline = (ROOT / "core/document_pipeline.py").read_text(encoding="utf-8")
scope = (ROOT / "core/translation_scope.py").read_text(encoding="utf-8")

assert '"image_analysis": "false"' in mineru
assert 'effort="medium"' in pipeline
assert "labels" not in scope
assert "analysis" not in scope
```

该静态测试是防止未来误开图片链路的补充，不替代 Task 2 和 Task 4 的行为测试。

- [ ] **Step 5: 跑目标回归**

Run:

```bash
.venv/bin/python -m pytest -q \
  tests/test_document_ir.py \
  tests/test_translation_scope.py \
  tests/test_mineru_client.py \
  tests/test_document_pipeline.py \
  tests/test_versioned_translation.py \
  tests/test_pdf_text_translation.py \
  tests/test_document_quality.py \
  tests/test_enterprise_pipeline.py \
  tests/test_document_package.py \
  tests/test_pdf_markdown.py \
  tests/test_legacy_document_security.py \
  tests/test_document_mode_ui.py \
  tests/test_docx_library.py
```

Expected: 全部通过。

- [ ] **Step 6: 跑项目规定的完整验证**

Run:

```bash
.venv/bin/python -m compileall -q .
.venv/bin/python -m pytest -q
```

Expected: 两条命令退出码均为 0。

- [ ] **Step 7: 检查图片翻译生产可达性**

Run:

```bash
rg -n "export_image_pairs|ocr_extract|vision_table|translated_labels|translated_analysis" \
  app.py document_api.py worker.py core web
```

Expected:

- `worker.py` 的 PDF 分支只选择 `export_original_images`；
- `/api/document` 在调用 `translate_document` 前拒绝 PDF；
- `translated_labels`/`translated_analysis` 只允许存在于兼容或历史数据清理代码，不得存在于
  活跃 PDF 翻译单元、阅读器或导出渲染路径；
- 没有新增视觉模型、OCR 或读图兜底。

- [ ] **Step 8: 提交最终检查点**

```bash
git diff -- core/document_export.py core/pdf_markdown.py web/static/offline_reader.js tests/test_enterprise_pipeline.py tests/test_document_package.py tests/test_pdf_markdown.py tests/test_document_mode_ui.py
git add -p core/document_export.py core/pdf_markdown.py web/static/offline_reader.js tests/test_enterprise_pipeline.py tests/test_document_package.py tests/test_pdf_markdown.py tests/test_document_mode_ui.py
git diff --cached --check
git commit -m "test: lock text-only PDF contract"
```

## 第一阶段完成定义

- MinerU 请求实际发送 `medium`、`image_analysis=false`、`table_enable=true`、
  `formula_enable=true`；
- 模型 payload 不可能包含图片标签或视觉分析；
- 扫描整页只保留原页，不展示或翻译 MinerU OCR 文本；
- 图题、图注、正文和结构化表格仍正常翻译；
- 图片范围跳过不算解析失败或翻译覆盖率失败；
- 旧 `/api/document` 不能启动 PDF OCR、视觉表格或译图；
- 阅读器与所有导出不展示视觉分析或图片标签翻译；
- 文档库明确告知翻译范围及每次翻译创建新版本；
- 全套编译和测试通过。
