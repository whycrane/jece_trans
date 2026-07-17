# Tiered Production Acceptance Repair Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 修复真实四模型流水线的工程标记误判和证据不足问题，并将生产自动验收改为“核心失败阻断、压力失败告警”。

**Architecture:** 翻译层让无需中文的受保护文本走同一占位符恢复链；解析层把 PyMuPDF 原生文字作为 MinerU、Unlimited-OCR 之外的只读证据并抑制重复 OCR；验收层分别记录成功解析与完整产出的案例，并对核心与压力失败分组。管理员界面只消费安全摘要，不暴露语料正文、服务地址或密钥。

**Tech Stack:** Python 3、asyncio、PyMuPDF、pytest、原生 JavaScript、FastAPI 配置持久化。

---

### Task 1: 修复无需中文单元的工程占位符恢复

**Files:**
- Modify: `core/versioned_translation.py:195-265`
- Test: `tests/test_enterprise_pipeline.py`

- [ ] **Step 1: 写入纯工程标记的失败回归测试**

```python
def test_protected_only_units_bypass_model_and_restore_without_missing(monkeypatch):
    ir = DocumentIR("mineru", "1", "hash", 1, [PageIR(0, 100, 100)], [
        BlockIR("p0-b0", "paragraph", 0, 0, [0, 0, 100, 20], source_content="FV-101"),
        BlockIR("p0-b1", "paragraph", 0, 1, [0, 20, 100, 40], source_content="12.5 MPa"),
        BlockIR("p0-b2", "paragraph", 0, 2, [0, 40, 100, 60], source_content="GB 150-2011"),
    ])

    async def unexpected(*args, **kwargs):
        raise AssertionError("纯工程标记不应调用翻译模型")

    monkeypatch.setattr(versioned_translation.llm, "translate_batch", unexpected)
    monkeypatch.setattr(versioned_translation.llm, "translate_text", unexpected)
    translated, stats = asyncio.run(versioned_translation.translate_ir(
        ir, cfg=_translation_cfg(), glossary={},
    ))

    assert [block.translation for block in translated.blocks] == [
        "FV-101", "12.5 MPa", "GB 150-2011",
    ]
    assert all("protected_tokens_missing" not in block.warnings for block in translated.blocks)
    assert stats["untranslated"] == 0
```

- [ ] **Step 2: 运行测试并确认旧代码失败**

Run: `pytest -q tests/test_enterprise_pipeline.py::test_protected_only_units_bypass_model_and_restore_without_missing`

Expected: FAIL，旧代码把原文而非 `⟦KEEP_*⟧` 交给 `restore()`，触发 `TranslationIncomplete`。

- [ ] **Step 3: 让无需翻译的单元使用受保护文本**

```python
for idx, (key, source) in enumerate(units.items()):
    needs_translation = requires_chinese(source)
    translated = got.get(key, "") if needs_translation else protected[key].text
    if needs_translation and not translated:
        try:
            async with role_limit("translation_model", cfg):
                translated = await llm.translate_text(
                    protected[key].text,
                    gp + _context_prompt([key], contexts),
                    cfg=cfg,
                    raw_cb=(
                        lambda raw, k=key: (
                            raw_dir / f"translation-fallback-{hashlib.sha256(k.encode()).hexdigest()[:16]}.txt"
                        ).write_text(raw, encoding="utf-8")
                    ) if raw_dir else None,
                )
        except Exception:
            translated = ""
    translated, missing = restore(translated, protected[key].tokens)
```

在该循环内统一复用 `needs_translation`，其他质量门禁保持不变；不得为纯工程标记调用模型或放宽 `is_real_chinese()`。

- [ ] **Step 4: 运行翻译层回归测试**

Run: `pytest -q tests/test_enterprise_pipeline.py tests/test_text_protection.py tests/test_document_quality.py`

Expected: PASS。

- [ ] **Step 5: 提交该自包含修复**

```bash
git add core/versioned_translation.py tests/test_enterprise_pipeline.py
git commit -m "fix: restore protected-only translation units"
```

### Task 2: 引入原生文字证据并消除重复 Unlimited-OCR 单元

**Files:**
- Modify: `core/document_pipeline.py:29-91`
- Modify: `core/document_fusion.py:32-241`
- Test: `tests/test_document_fusion.py`
- Test: `tests/test_enterprise_pipeline.py`

- [ ] **Step 1: 写入原生证据锁定与结构保留测试**

```python
def test_native_text_is_independent_consensus_evidence():
    mineru = DocumentIR("mineru", "1", "hash", 1, [PageIR(0, 600, 800)], [
        BlockIR("m1", "paragraph", 0, 0, [90, 100, 900, 180],
                source_content="Flow control valve FV-101", coordinate_space="normalized"),
    ])
    native = DocumentIR("pymupdf", "1", "hash", 1, [PageIR(0, 600, 800)], [
        BlockIR("n1", "paragraph", 0, 0, [54, 80, 540, 144], source="native",
                source_content="Flow control valve FV-101", coordinate_space="native"),
    ])

    fused = fuse_primary_sources(mineru, [], [], native=native)

    assert [candidate.service for candidate in fused.blocks[0].candidates] == [
        "mineru", "pymupdf_native",
    ]
    assert fused.blocks[0].locked is True
    assert fused.blocks[0].final_source == "consensus"
```

```python
def test_native_table_evidence_does_not_replace_mineru_structure():
    rows = [["Tag", "Description"], ["FV-101", "Flow valve"]]
    mineru = DocumentIR("mineru", "1", "hash", 1, [PageIR(0, 600, 800)], [
        BlockIR("m1", "table", 0, 0, [90, 100, 900, 300],
                structured_content={"rows": rows, "html": "<table>trusted</table>"},
                coordinate_space="normalized"),
    ])
    native = DocumentIR("pymupdf", "1", "hash", 1, [PageIR(0, 600, 800)], [
        BlockIR("n1", "table", 0, 0, [54, 80, 540, 240], source="native",
                structured_content={"rows": rows}, coordinate_space="native"),
    ])

    fused = fuse_primary_sources(mineru, [], [], native=native)

    block = fused.blocks[0]
    assert block.structured_content == {"rows": rows, "html": "<table>trusted</table>"}
    assert block.bbox == [90.0, 100.0, 900.0, 300.0]
    assert block.coordinate_space == "normalized"
```

- [ ] **Step 2: 写入重复 OCR 抑制测试**

```python
def test_duplicate_unlimited_chunk_is_not_appended_as_extra_block():
    mineru = DocumentIR("mineru", "1", "hash", 1, [PageIR(0, 1000, 1000)], [
        BlockIR("m1", "paragraph", 0, 0, [10, 10, 500, 80],
                source_content="Feed enters pump P-101A"),
    ])
    fused = fuse_primary_sources(mineru, [{
        "pages": [0],
        "text": "Feed enters pump P-101A\nFeed enters pump P-101A",
        "raw_ref": "raw/u.json",
    }], [])

    assert not any("unlimited-extra" in block.id for block in fused.blocks)
```

```python
def test_novel_unlimited_chunk_is_still_appended():
    mineru = DocumentIR("mineru", "1", "hash", 1, [PageIR(0, 1000, 1000)], [
        BlockIR("m1", "paragraph", 0, 0, [10, 10, 500, 80],
                source_content="Feed enters pump P-101A"),
    ])
    fused = fuse_primary_sources(mineru, [{
        "pages": [0],
        "text": "Feed enters pump P-101A\nEmergency shutdown valve XV-900",
        "raw_ref": "raw/u.json",
    }], [])

    assert any(
        block.source_content == "Emergency shutdown valve XV-900"
        for block in fused.blocks
    )
```

- [ ] **Step 3: 运行测试并确认原生证据接口尚不存在**

Run: `pytest -q tests/test_document_fusion.py`

Expected: FAIL，`fuse_primary_sources()` 尚不接受 `native` 参数，重复 chunk 会追加 extra。

- [ ] **Step 4: 实现可靠的原生候选匹配**

```python
def _best_native_candidate(block: BlockIR, native: DocumentIR | None) -> BlockCandidate | None:
    if native is None:
        return None
    candidates = []
    for candidate_block in native.blocks:
        if candidate_block.page != block.page or not _compatible_types(block, candidate_block):
            continue
        content = _block_text(candidate_block)
        if not _reliable_native_text(content):
            continue
        bbox = _normalized_native_bbox(candidate_block, native)
        similarity = _text_similarity(_block_text(block), content)
        overlap = _bbox_iou(block.bbox, bbox)
        if similarity >= 0.82 or (similarity >= 0.55 and overlap >= 0.35):
            candidates.append((similarity + overlap * 0.25, BlockCandidate(
                "pymupdf_native", content, bbox,
                dict(candidate_block.structured_content),
            )))
    return max(candidates, key=lambda item: item[0])[1] if candidates else None
```

把 `fuse_primary_sources()` 的签名改为 `def fuse_primary_sources(mineru, unlimited_groups, preflight_pages, *, native=None)`，并在 Unlimited 候选匹配前插入以下代码：

```python
native_match = _best_native_candidate(block, native)
if native_match is not None:
    block.candidates.append(native_match)
```

`_compatible_types()` 返回 `left.type == right.type or {left.type, right.type} <= {"title", "paragraph"}`；`_normalized_native_bbox()` 按 `PageIR.width/height` 转成 0–1000 坐标；`_reliable_native_text()` 要求非空、无 `\ufffd`、至少 95% 字符可打印且至少 20% 字符为字母或数字。

- [ ] **Step 5: 实现页面级重复覆盖判断**

```python
def _covered_by_existing_blocks(ir: DocumentIR, page: int, text: str) -> bool:
    existing = [_block_text(block) for block in ir.blocks if block.page == page]
    if any(_text_similarity(text, value) >= 0.82 for value in existing if value):
        return True
    joined = " ".join(_canonical(value) for value in existing if value)
    candidate = _canonical(text)
    return bool(candidate and joined and (
        candidate in joined
        or difflib.SequenceMatcher(None, candidate, joined).ratio() >= 0.82
    ))
```

在 `_append_unmatched_unlimited()` 创建 extra 前调用该函数；只有被现有 MinerU/原生块充分覆盖时跳过。

- [ ] **Step 6: 生产流水线始终提取本地只读证据并保存 prelock**

```python
sources = await collect_primary_sources(
    src, out_dir, source_hash, cfg, preflight.pages,
    progress=progress, cancelled=cancelled,
)
native = await asyncio.to_thread(_legacy_ir, src, source_hash)
structural = sources.mineru or native
ir = fuse_primary_sources(
    structural,
    sources.unlimited,
    preflight.pages,
    native=native if sources.mineru is not None else None,
)
ir.source_hash = source_hash
ir.fallback_events.extend(sources.failures)
await _fill_scan_pages(ir, src, out_dir, cfg, progress, cancelled)
await _enhance_visuals(ir, src, out_dir, cfg, progress, cancelled)
ir = await adjudicate_document(
    ir, src, out_dir, cfg, progress=progress, cancelled=cancelled,
)
ir.save(Path(out_dir) / "prelock_english_ir.json")
assert_lockable(ir)
```

`prelock_english_ir.json` 必须在 `assert_lockable()` 之前写入，正式输出仍只读取后续的 `locked_english_ir.json`。

- [ ] **Step 7: 运行解析与裁决回归测试**

Run: `pytest -q tests/test_document_fusion.py tests/test_document_adjudication.py tests/test_document_sources.py tests/test_enterprise_pipeline.py`

Expected: PASS。

- [ ] **Step 8: 提交解析证据修复**

```bash
git add core/document_pipeline.py core/document_fusion.py tests/test_document_fusion.py tests/test_enterprise_pipeline.py
git commit -m "fix: add native evidence to document fusion"
```

### Task 3: 将验收结果拆成核心阻断与压力告警

**Files:**
- Modify: `core/production_acceptance.py:42-370`
- Test: `tests/test_production_acceptance.py`

- [ ] **Step 1: 写入分级状态测试**

```python
def test_only_advisory_case_failures_pass_with_warning(monkeypatch, tmp_path):
    _passing_acceptance_dependencies(monkeypatch)
    failure = {
        "case": "variant_1_blur",
        "stage": "parse",
        "type": "RuntimeError",
        "unit_ids": [],
        "rules": ["pipeline_failed"],
        "reason": "解析流程失败（RuntimeError）",
    }

    async def pipeline(corpus, out_dir, cfg):
        return AcceptanceRun("started", "finished", [], {"document_ms": [10]}, [],
                             [failure])

    result = asyncio.run(run_acceptance({}, tmp_path, pipeline=pipeline))

    assert result.status == "passed"
    assert result.checks["case_execution"]["ok"] is True
    assert result.checks["case_execution"]["blocking_count"] == 0
    assert result.checks["case_execution"]["advisory_count"] == 1
```

```python
@pytest.mark.parametrize("case_name", ["native_text", "future_core_case"])
def test_core_and_unknown_case_failures_remain_blocking(monkeypatch, tmp_path, case_name):
    _passing_acceptance_dependencies(monkeypatch)
    failure = {
        "case": case_name,
        "stage": "parse",
        "type": "RuntimeError",
        "unit_ids": [],
        "rules": ["pipeline_failed"],
        "reason": "解析流程失败（RuntimeError）",
    }

    async def pipeline(corpus, out_dir, cfg):
        return AcceptanceRun("started", "finished", [], {"document_ms": [10]}, [],
                             [failure])

    result = asyncio.run(run_acceptance({}, tmp_path, pipeline=pipeline))
    assert result.status == "failed"
    assert result.checks["case_execution"]["blocking_items"] == [failure]
```

- [ ] **Step 2: 写入 parsed_documents 指标隔离测试**

```python
def test_truth_metrics_use_parsed_documents_before_translation(tmp_path):
    directory = tmp_path / "native_text"
    directory.mkdir()
    DocumentIR("four-model-fusion", "1", "hash", 1, [PageIR(0, 100, 100)], [
        BlockIR("p0-b0", "paragraph", 0, 0, [0, 0, 100, 20],
                source_content="OPERATING INSTRUCTION", locked=True),
    ]).save(directory / "locked_english_ir.json")
    run = AcceptanceRun("start", "finish", [], {}, [], parsed_documents=[directory])
    manifest = {
        "truth": {
            "source_blocks": [{"case": "native_text", "id": "n1",
                               "text": "OPERATING INSTRUCTION"}],
            "protected_tokens": [],
            "table_grids": {"table": []},
        },
        "thresholds": {
            "source_character_accuracy": 0.97,
            "reading_order_accuracy": 0.95,
            "protected_token_retention": 1.0,
            "blank_result_pages": 0,
        },
    }

    checks = compare_outputs_to_truth(run, manifest)
    assert checks["source_character_accuracy"] == {"ok": True, "value": 1.0}
    assert checks["reading_order_accuracy"] == {"ok": True, "value": 1.0}
```

- [ ] **Step 3: 运行测试并确认当前全部失败均阻断**

Run: `pytest -q tests/test_production_acceptance.py`

Expected: FAIL，当前 `case_execution.ok` 直接取决于所有 `case_failures`。

- [ ] **Step 4: 实现案例分级和兼容结果结构**

```python
_CORE_CASES = frozenset({
    "native_text", "multi_column", "table", "formula", "scan",
    "pid_labels", "flowchart", "large_drawing",
})
_ADVISORY_CASES = frozenset({"low_contrast", "rotated"})

def _is_advisory_case(case_name: str) -> bool:
    return case_name in _ADVISORY_CASES or case_name.startswith("variant_")

def _case_execution_check(failures: list[dict]) -> dict:
    blocking = [item for item in failures if not _is_advisory_case(item.get("case", ""))]
    advisory = [item for item in failures if _is_advisory_case(item.get("case", ""))]
    return {
        "ok": not blocking,
        "failed_count": len(failures),
        "blocking_count": len(blocking),
        "advisory_count": len(advisory),
        "blocking_items": blocking,
        "advisory_items": advisory,
        "items": list(failures),
    }
```

`run_acceptance()` 使用该结果；保持 `status="passed"` 的配置兼容性，不增加新的持久化状态枚举。

- [ ] **Step 5: 记录成功解析与完整产出两个集合**

```python
@dataclass
class AcceptanceRun:
    started_at: str
    finished_at: str
    documents: list[Path]
    metrics: dict
    public_fallbacks: list[dict]
    case_failures: list[dict] = field(default_factory=list)
    parsed_documents: list[Path] = field(default_factory=list)
```

每个案例结束或抛出受控异常后，只要 `locked_english_ir.json` 存在就加入 `parsed_documents`；只有全部阶段完成才加入 `documents`。`compare_outputs_to_truth()` 遍历 `parsed_documents`（为空时兼容回退 `documents`），并排除压力案例；制品和包检查继续遍历 `documents`。

- [ ] **Step 6: 运行验收层回归测试**

Run: `pytest -q tests/test_production_acceptance.py tests/test_production.py`

Expected: PASS。

- [ ] **Step 7: 提交分级验收实现**

```bash
git add core/production_acceptance.py tests/test_production_acceptance.py
git commit -m "feat: tier production acceptance failures"
```

### Task 4: 输出安全、可执行的失败原因并更新管理员界面

**Files:**
- Modify: `core/production_acceptance.py:250-305`
- Modify: `worker.py:619-647`
- Modify: `web/static/admin_models.js:198-228`
- Test: `tests/test_production_acceptance.py`
- Test: `tests/test_admin_model_config.py`

- [ ] **Step 1: 写入安全原因测试**

```python
def test_case_failure_exposes_lock_reason_without_secret_or_body():
    locked = _public_case_failure(
        "formula", "parse", RuntimeError("第 1 页仍有无法锁定的英文内容，停止正式翻译"),
    )
    secret = _public_case_failure(
        "formula", "parse", RuntimeError("Authorization: Bearer abc source document text"),
    )

    assert locked["reason"] == "第 1 页仍有无法锁定的英文内容"
    assert secret["reason"] == "解析流程失败（RuntimeError）"
    assert "abc" not in json.dumps(secret)
    assert "source document text" not in json.dumps(secret)
```

- [ ] **Step 2: 实现白名单式失败原因**

```python
_UNLOCKED_REASON = re.compile(r"^第 ([0-9、]+) 页仍有无法锁定的英文内容")

def _safe_case_reason(stage: str, err: Exception) -> str:
    if isinstance(err, TranslationIncomplete):
        return "翻译单元未通过完整性校验"
    if isinstance(err, PublicationBlocked):
        return "质量门禁或结果包完整性检查未通过"
    if isinstance(err, OSError):
        return "验收文件读写失败（OSError）"
    raw = " ".join(str(err).split())
    match = _UNLOCKED_REASON.match(raw)
    if match:
        return f"第 {match.group(1)} 页仍有无法锁定的英文内容"
    if raw.startswith("MinerU 与 Unlimited-OCR 均未返回可用解析结果"):
        return "MinerU 与 Unlimited-OCR 均未返回可用解析结果"
    stage_label = {"parse": "解析", "translation": "翻译", "export": "导出",
                   "quality": "质量校验", "package": "打包"}.get(stage, "案例")
    return f"{stage_label}流程失败（{type(err).__name__}）"
```

`_public_case_failure()` 增加 `reason`。后台日志只记录案例名、阶段、异常类型和 `reason`，不记录 `str(err)`。

- [ ] **Step 3: 分组渲染阻断和告警**

```javascript
const blocking=Array.isArray(item?.blocking_items)?item.blocking_items:[];
const advisory=Array.isArray(item?.advisory_items)?item.advisory_items:[];
state.textContent=ok&&advisory.length?"通过（有告警）":ok?"通过":"未通过";
appendFailures("核心阻断",blocking,"failure");
appendFailures("压力告警",advisory,"warning");
```

详情继续通过 `textContent` 赋值，追加 `failure.reason`；验收总状态在 `passed && advisory_count > 0` 时显示“已通过 · 有告警”。

- [ ] **Step 4: 更新 worker 的终态提示**

```python
case_check = result.checks.get("case_execution") or {}
has_warnings = result.status == "passed" and int(case_check.get("advisory_count") or 0) > 0
stage = (
    "自动验收通过（有告警）" if has_warnings
    else "自动验收通过" if result.status == "passed"
    else "自动验收未通过"
)
```

- [ ] **Step 5: 运行 Python 与 JavaScript 展示测试**

Run: `pytest -q tests/test_production_acceptance.py tests/test_admin_model_config.py`

Run: `node --check web/static/admin_models.js`

Expected: 两条命令均 PASS/退出码 0。

- [ ] **Step 6: 提交诊断与 UI**

```bash
git add core/production_acceptance.py worker.py web/static/admin_models.js tests/test_production_acceptance.py tests/test_admin_model_config.py
git commit -m "feat: show blocking and advisory acceptance results"
```

### Task 5: 验证 MinerU 无健康接口模式并完成全量回归

**Files:**
- Verify: `config_store.py`
- Verify: `app.py`
- Verify: `core/mineru_client.py`
- Verify: `core/service_capability_tests.py`
- Verify: `web/static/admin_models.js`
- Test: `tests/test_admin_model_config.py`
- Test: `tests/test_mineru_client.py`
- Test: `tests/test_service_capability_tests.py`

- [ ] **Step 1: 验证模式能力矩阵**

Run: `pytest -q tests/test_mineru_client.py tests/test_service_capability_tests.py tests/test_admin_model_config.py`

Expected: `service-default` 仅真实 PDF parse 即 connected；`vlm-http-client` 和 `hybrid-http-client` 仍需 health + parse；完整服务模式不发 `/health` 请求。

- [ ] **Step 2: 运行受影响测试集合**

Run: `pytest -q tests/test_document_fusion.py tests/test_document_adjudication.py tests/test_document_sources.py tests/test_document_quality.py tests/test_enterprise_pipeline.py tests/test_production_acceptance.py tests/test_production.py`

Expected: PASS。

- [ ] **Step 3: 运行 JavaScript 与差异检查**

Run: `node --check web/static/admin_models.js`

Run: `git diff --check`

Expected: 两条命令退出码均为 0。

- [ ] **Step 4: 运行完整测试套件**

Run: `pytest -q`

Expected: 全部测试 PASS；不得通过删除或跳过失败测试获得绿色结果。

- [ ] **Step 5: 记录实现结果但暂不构建镜像**

镜像构建与覆盖推送按用户后续指令单独执行。本计划完成时交付改动文件、测试数量和仍存在的外部服务验收风险。
