# PDF 宽松翻译交付 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 让 PDF 翻译在模型已返回非空内容时交付该内容，仅在请求失败或空响应时保留英文原文。

**Architecture:** `core/pdf_text_translation.py` 将每个单元的模型结果分成“可交付”“需复核”和“请求失败”三类。阅读 API 依据保留原文的失败标记展示失败提示，其他质量问题显示复核提示。仅 PDF 链路变更。

**Tech Stack:** Python 3、asyncio、FastAPI、pytest。

---

### Task 1: 为宽松交付添加回归测试

**Files:**

- Modify: `tests/test_pdf_text_translation.py`
- Test: `tests/test_pdf_text_translation.py`

- [ ] **Step 1: 写出占位符错序仍交付的失败测试**

```python
assert translated.blocks[0].translation == "泵 1.6 MPa，压力 P-101"
assert translated.blocks[0].translation_status == "warning"
assert "protected_token_order_changed" in translated.blocks[0].warnings
assert stats["untranslated_units"] == []
assert stats["review_units"] == [{"id": "protected-order", "issues": ["protected_token_order_changed"]}]
```

- [ ] **Step 2: 运行该测试，确认现有实现会把内容退回英文**

Run: `.venv/bin/python -m pytest -q tests/test_pdf_text_translation.py::test_assembled_translation_delivers_reordered_placeholders_for_review`

Expected: FAIL，现有实现将 `translation` 赋回 `source`。

- [ ] **Step 3: 写出“模型返回英文仍展示、空响应仍回退”的测试**

```python
assert translated.blocks[0].translation == "Pump station"
assert "translation_not_chinese" in translated.blocks[0].warnings
assert translated.blocks[1].translation == "Empty reply"
assert "翻译失败，已保留原文" in translated.blocks[1].warnings
```

- [ ] **Step 4: 运行测试并确认失败**

Run: `.venv/bin/python -m pytest -q tests/test_pdf_text_translation.py -k 'reordered or empty_reply or non_chinese'`

Expected: FAIL，现有实现把前两类均识别为翻译失败。

### Task 2: 实现 PDF 单元的宽松结果分类

**Files:**

- Modify: `core/pdf_text_translation.py`
- Test: `tests/test_pdf_text_translation.py`

- [ ] **Step 1: 定义单元结果数据结构**

```python
@dataclass(frozen=True)
class _TranslationResult:
    text: str
    issues: tuple[str, ...] = ()
    failed: bool = False
    failure_reason: str = ""
```

- [ ] **Step 2: 只将异常、空响应或空恢复结果标记为失败**

`_translate_one` 捕获模型异常并返回 `failed=True`；成功的非空结果即使没有中文、缺少保护标记或标记错序，也恢复可替换的标记并返回文本，同时附加枚举质量原因。

- [ ] **Step 3: 在任务统计中分离失败与复核单元**

```python
{
    "failed_units": [{"id": unit_id, "issues": ["translation_failed"], "reason": safe_reason}],
    "untranslated_units": [unit_id],
    "review_units": [{"id": unit_id, "issues": quality_issues}],
}
```

失败原因只能使用异常类型和脱敏消息，不能写入原文、模型密钥或 Authorization 值。

- [ ] **Step 4: 运行 PDF 翻译测试**

Run: `.venv/bin/python -m pytest -q tests/test_pdf_text_translation.py`

Expected: PASS。

### Task 3: 区分阅读器中的失败与复核提示

**Files:**

- Modify: `document_api.py`
- Modify: `tests/test_docx_library.py`

- [ ] **Step 1: 写 API 序列化测试**

```python
assert payload["blocks"][0]["warnings"] == ["该内容可能不完整，请复核"]
assert payload["blocks"][1]["warnings"] == ["翻译未完整完成，已保留原文"]
```

- [ ] **Step 2: 调整 `_public_reader_payload` 的告警分支**

仅当块警告包含“翻译失败，已保留原文”或状态为 `source_fallback`/`failed` 时返回失败文案；其他 `warning` 状态返回复核文案。

- [ ] **Step 3: 运行 API 和 UI 合约测试**

Run: `.venv/bin/python -m pytest -q tests/test_docx_library.py tests/test_document_mode_ui.py`

Expected: PASS。

### Task 4: 全量验证与提交

**Files:**

- Modify: `core/pdf_text_translation.py`
- Modify: `document_api.py`
- Modify: `tests/test_pdf_text_translation.py`
- Modify: `tests/test_docx_library.py`

- [ ] **Step 1: 编译检查**

Run: `.venv/bin/python -m compileall -q .`

Expected: exit code 0。

- [ ] **Step 2: 全量测试**

Run: `.venv/bin/python -m pytest -q`

Expected: exit code 0。

- [ ] **Step 3: 审查工作区并提交本功能文件**

Run: `git diff --check && git status --short`

Expected: 无空白错误；仅暂存本任务涉及文件，保留其他既有改动。
