# 文档库阶段式进度提示 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 在 `/documents` 文档库加入可刷新恢复的五阶段任务进度、卡片内状态、自动兜底说明和断网重试反馈。

**Architecture:** 保留现有 `stage/done/total/percent` 和 `ProgressCb(stage, done, total)` 契约。后端只增加任务结果的安全合并与兜底事件脱敏；前端在现有 `library.js` 中加入可由 Node 测试的纯状态模型、本地活动任务登记表和轮询控制器，再由 `library.html` 与 `app.css` 提供固定 DOM 和响应式展示。

**Tech Stack:** FastAPI、SQLAlchemy、Jinja2、原生 JavaScript、CSS、pytest、Node.js `assert`

---

## 文件结构

- Modify: `task_queue.py` — 原子合并任务 `result`，并在公开任务响应中二次脱敏兜底事件。
- Modify: `worker.py` — 翻译结束、导出开始前发布运行中的脱敏兜底事件。
- Modify: `web/static/library.js` — 进度纯模型、活动任务登记、退避轮询、主任务条和卡片状态渲染。
- Modify: `web/templates/library.html` — 顶部任务条、五阶段节点和无障碍状态区。
- Modify: `web/static/app.css` — 双主题、移动端、不定进度、警告和失败样式。
- Create: `tests/test_document_progress.py` — 后端安全、模板和脚本契约，并纳入 Node 测试。
- Create: `tests/js/test_library_progress.js` — 阶段映射、任务排序、登记表、退避和兜底文案的行为测试。

### Task 1: 安全发布运行中的兜底事件

**Files:**
- Create: `tests/test_document_progress.py`
- Modify: `task_queue.py:16-84`
- Modify: `worker.py:429-446`

- [ ] **Step 1: 写入失败的后端测试**

创建 `tests/test_document_progress.py`：

```python
import json

from sqlalchemy.orm import sessionmaker

import task_queue
import worker
from models import TaskRecord, User


def test_task_result_merge_preserves_metadata_and_public_fallback_is_sanitized(
    db_session, monkeypatch,
):
    factory = sessionmaker(bind=db_session.bind, expire_on_commit=False)
    monkeypatch.setattr(task_queue, "SessionLocal", factory)
    user = User(username="progress-user", display_name="Progress User")
    db_session.add(user)
    db_session.commit()
    task = TaskRecord(
        id="a" * 32,
        kind="document_translation",
        user_id=user.id,
        status="running",
        stage="生成中文阅读版PDF…",
        result={"pipeline_version": "four-model-v1"},
    )
    db_session.add(task)
    db_session.commit()

    task_queue.update_task(
        task.id,
        result={
            "fallback_events": [{
                "service": "Unlimited-OCR",
                "capability": "扫描页解析",
                "fallback": "通用视觉模型",
                "page": 11,
                "message": "api_key=secret /private/source.pdf",
            }],
        },
        merge_result=True,
    )

    db_session.expire_all()
    saved = db_session.get(TaskRecord, task.id)
    assert saved.result["pipeline_version"] == "four-model-v1"
    public = task_queue.public_task(saved)
    assert public["result"]["fallback_events"] == [{
        "service": "Unlimited-OCR",
        "capability": "扫描页解析",
        "fallback": "通用视觉模型",
        "page": 11,
    }]
    body = json.dumps(public, ensure_ascii=False)
    assert "secret" not in body and "/private" not in body and "message" not in body


def test_worker_publishes_sanitized_fallbacks_before_exports(monkeypatch):
    calls = []
    monkeypatch.setattr(
        worker,
        "update_task",
        lambda task_id, **values: calls.append((task_id, values)),
    )
    public = worker._publish_running_fallbacks("b" * 32, [{
        "service": "MinerU",
        "capability": "PDF结构解析",
        "fallback": "PyMuPDF",
        "message": "internal transport error",
        "page": 0,
        "block_id": "p0-b1",
    }])

    assert public == [{
        "service": "MinerU",
        "capability": "PDF结构解析",
        "fallback": "PyMuPDF",
        "page": 0,
    }]
    assert calls == [("b" * 32, {
        "result": {"fallback_events": public},
        "merge_result": True,
    })]
```

- [ ] **Step 2: 运行测试并确认红灯**

Run: `pytest tests/test_document_progress.py -v`

Expected: FAIL，分别指出 `update_task()` 不接受 `merge_result`，且 `worker` 尚无 `_publish_running_fallbacks`。

- [ ] **Step 3: 实现任务结果合并和公开事件二次脱敏**

在 `task_queue.py` 中加入：

```python
_PUBLIC_FALLBACK_FIELDS = ("service", "capability", "fallback", "page")


def _public_fallback_events(value) -> list[dict]:
    if not isinstance(value, list):
        return []
    return [
        {
            key: event[key]
            for key in _PUBLIC_FALLBACK_FIELDS
            if key in event and isinstance(event[key], (str, int))
        }
        for event in value[:100]
        if isinstance(event, dict)
    ]
```

扩展 `update_task`，保持所有现有调用默认替换语义不变：

```python
def update_task(
    task_id: str, *, status=None, stage=None, done=None, total=None,
    error=None, result=None, merge_result: bool = False,
) -> None:
    with SessionLocal.begin() as db:
        task = db.get(TaskRecord, task_id)
        if not task:
            return
        if status is not None:
            task.status = status
        if stage is not None:
            task.stage = stage
        if done is not None:
            task.done = done
        if total is not None:
            task.total = total
        if error is not None:
            task.error = error
        if result is not None:
            payload = dict(result or {})
            if merge_result:
                payload = {**dict(task.result or {}), **payload}
            set_task_result(db, task, payload)
        task.updated_at = utcnow()
```

在 `public_task` 复制 `result` 后增加防御性脱敏：

```python
    result = dict(task.result or {})
    if task.kind == "document_translation" and "fallback_events" in result:
        result["fallback_events"] = _public_fallback_events(result["fallback_events"])
```

- [ ] **Step 4: 在 worker 导出前发布兜底事件**

在 `worker.py` 的文档任务辅助函数区域加入：

```python
def _publish_running_fallbacks(task_id: str, fallback_events: list[dict]) -> list[dict]:
    public = [
        {
            key: event[key]
            for key in ("service", "capability", "fallback", "page")
            if key in event and isinstance(event[key], (str, int))
        }
        for event in fallback_events[:100]
        if isinstance(event, dict)
    ]
    if public:
        update_task(
            task_id,
            result={"fallback_events": public},
            merge_result=True,
        )
    return public
```

把当前内联的 `public_fallback_events` 列表推导式替换为：

```python
        public_fallback_events = _publish_running_fallbacks(task_id, fallback_events)
```

该调用必须位于 `translated.fallback_events` 汇总完成之后、五项导出开始之前。

- [ ] **Step 5: 运行后端测试并确认绿灯**

Run: `pytest tests/test_document_progress.py tests/test_docx_library.py -q`

Expected: PASS；运行中的 `result` 保留 `pipeline_version`，公开响应不含 `message`、路径或密钥。

- [ ] **Step 6: 提交后端安全补充**

```bash
git add task_queue.py worker.py tests/test_document_progress.py
git commit -m "feat: publish safe document fallback progress"
```

### Task 2: 建立可测试的前端进度模型

**Files:**
- Create: `tests/js/test_library_progress.js`
- Modify: `tests/test_document_progress.py`
- Modify: `web/static/library.js:1-73`

- [ ] **Step 1: 写入阶段、登记表和退避策略的 Node 测试**

创建 `tests/js/test_library_progress.js`：

```javascript
"use strict";

const assert = require("node:assert/strict");
const {
  DocumentProgressModel,
  ActiveTaskRegistry,
  PollBackoff,
} = require("../../web/static/library.js");

class MemoryStorage {
  constructor() { this.values = new Map(); }
  getItem(key) { return this.values.has(key) ? this.values.get(key) : null; }
  setItem(key, value) { this.values.set(key, value); }
  removeItem(key) { this.values.delete(key); }
}

const parsed = DocumentProgressModel.view({
  status: "running", stage: "MinerU与Unlimited-OCR并行解析…",
  done: 12, total: 28, percent: 42,
}, 0);
assert.equal(parsed.stageIndex, 1);
assert.equal(parsed.stageLabel, "解析 / OCR");
assert.equal(parsed.determinate, true);
assert.equal(parsed.percent, 42);
assert.equal(parsed.countText, "12/28");

const preparing = DocumentProgressModel.view({
  status: "running", stage: "准备 DOCX 翻译…", done: 0, total: 0,
}, 0);
assert.equal(preparing.stageIndex, 0);

const unknown = DocumentProgressModel.view({
  status: "running", stage: "等待内部资源…", done: 0, total: 0,
}, 2);
assert.equal(unknown.stageIndex, 2);
assert.equal(unknown.determinate, false);
assert.equal(unknown.percent, null);

const primary = DocumentProgressModel.selectPrimary([
  {id: "1", status: "queued", created_at: "2026-07-16T10:02:00Z"},
  {id: "2", status: "running", created_at: "2026-07-16T10:01:00Z"},
  {id: "3", status: "running", created_at: "2026-07-16T10:03:00Z"},
]);
assert.equal(primary.id, "3");

const warning = DocumentProgressModel.fallbackText([{
  service: "Unlimited-OCR", capability: "扫描页解析",
  fallback: "通用视觉模型", page: 11,
  message: "must never be rendered",
}]);
assert.equal(
  warning,
  "Unlimited-OCR 扫描页解析未完成，已改用通用视觉模型；第 12 页建议抽样复核。",
);
assert.equal(warning.includes("must never"), false);

const storage = new MemoryStorage();
const registry = new ActiveTaskRegistry(storage, "tasks:user-a", 20);
for (let index = 0; index < 21; index += 1) {
  registry.upsert({
    task_id: index.toString(16).padStart(32, "0"),
    document_id: `doc-${index}`,
    version_id: `version-${index}`,
    filename: `document-${index}.pdf`,
    created_at: new Date(Date.UTC(2026, 6, 16, 0, index)).toISOString(),
  });
}
assert.equal(registry.list().length, 20);
registry.remove("00000000000000000000000000000014");
assert.equal(registry.list().some(item => item.task_id.endsWith("14")), false);
storage.setItem("tasks:user-b", "not-json");
assert.deepEqual(new ActiveTaskRegistry(storage, "tasks:user-b").list(), []);

const backoff = new PollBackoff();
assert.deepEqual(
  [backoff.failure(), backoff.failure(), backoff.failure(), backoff.failure(), backoff.failure()],
  [2000, 4000, 8000, 15000, 15000],
);
assert.equal(backoff.success(false), 1500);
assert.equal(backoff.success(true), 15000);
```

在 `tests/test_document_progress.py` 增加：

```python
import shutil
import subprocess
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_library_progress_node_contract():
    subprocess.run(
        [shutil.which("node"), "tests/js/test_library_progress.js"],
        cwd=ROOT,
        check=True,
    )
```

- [ ] **Step 2: 运行 Node 测试并确认红灯**

Run: `node tests/js/test_library_progress.js`

Expected: FAIL，因为 `library.js` 尚未导出三个进度类。

- [ ] **Step 3: 在 library.js 顶部实现纯状态模型**

把现有 IIFE 改为严格模式，并在任何 DOM 访问之前加入：

```javascript
(function () {
  "use strict";

  const TASK_ID = /^[0-9a-f]{32}$/;
  const ACTIVE_STATES = new Set(["queued", "running"]);
  const DOCUMENT_STAGES = ["准备", "解析 / OCR", "翻译", "生成", "核验"];
  const STAGE_RULES = [
    {index: 0, words: ["排队", "准备", "检查服务能力"]},
    {index: 4, words: ["版式检查", "核验", "打包", "发布", "完成"]},
    {index: 3, words: ["生成"]},
    {index: 2, words: ["一致性复核", "规划术语", "翻译"]},
    {index: 1, words: [
      "解析", "ocr", "mineru", "paddle", "识别专业场景", "检查解析分歧",
    ]},
  ];

  class DocumentProgressModel {
    static stageIndex(stage, previousIndex) {
      const prior = Math.max(0, Math.min(4, Number(previousIndex) || 0));
      const text = String(stage || "").toLowerCase();
      const rule = STAGE_RULES.find(item => item.words.some(word => text.includes(word)));
      return rule ? Math.max(prior, rule.index) : prior;
    }

    static view(task, previousIndex) {
      const source = task && typeof task === "object" ? task : {};
      const stageIndex = source.status === "done"
        ? 4
        : this.stageIndex(source.stage, previousIndex);
      const total = Number(source.total) > 0 ? Number(source.total) : 0;
      const done = Math.max(0, Number(source.done) || 0);
      const rawPercent = Number.isFinite(Number(source.percent))
        ? Number(source.percent)
        : (total ? Math.floor(done / total * 100) : 0);
      return {
        stageIndex: stageIndex,
        stageLabel: DOCUMENT_STAGES[stageIndex],
        detail: String(source.stage || "排队中…"),
        determinate: total > 0,
        percent: total > 0 ? Math.max(0, Math.min(100, Math.round(rawPercent))) : null,
        countText: total > 0 ? `${done}/${total}` : "",
      };
    }

    static selectPrimary(tasks) {
      const rank = {running: 0, queued: 1};
      return (Array.isArray(tasks) ? tasks : [])
        .filter(task => task && ACTIVE_STATES.has(task.status))
        .slice()
        .sort((left, right) => {
          const statusOrder = rank[left.status] - rank[right.status];
          if (statusOrder) return statusOrder;
          return Date.parse(right.created_at || 0) - Date.parse(left.created_at || 0);
        })[0] || null;
    }

    static fallbackText(events) {
      const safe = (Array.isArray(events) ? events : []).filter(
        event => event && typeof event === "object",
      );
      if (!safe.length) return "";
      const first = safe[0];
      const service = String(first.service || "解析服务");
      const capability = String(first.capability || "处理");
      const fallback = String(first.fallback || "安全兜底流程");
      const page = Number.isInteger(first.page) && first.page >= 0
        ? `；第 ${first.page + 1} 页`
        : "；";
      const extra = safe.length > 1 ? `另有 ${safe.length - 1} 项同类提示。` : "";
      return `${service} ${capability}未完成，已改用${fallback}${page}建议抽样复核。${extra}`;
    }
  }
```

- [ ] **Step 4: 实现可注入 storage 的活动任务登记表和退避器**

紧接纯状态模型加入：

```javascript
  class ActiveTaskRegistry {
    constructor(storage, key, limit) {
      this.storage = storage;
      this.key = key;
      this.limit = Number(limit) > 0 ? Number(limit) : 20;
    }

    static valid(record) {
      return record && TASK_ID.test(record.task_id || "")
        && typeof record.document_id === "string"
        && typeof record.filename === "string"
        && Number.isFinite(Date.parse(record.created_at || ""));
    }

    list() {
      try {
        const value = JSON.parse(this.storage.getItem(this.key) || "[]");
        return (Array.isArray(value) ? value : [])
          .filter(ActiveTaskRegistry.valid)
          .sort((left, right) => Date.parse(right.created_at) - Date.parse(left.created_at))
          .slice(0, this.limit);
      } catch (_) {
        return [];
      }
    }

    write(records) {
      try { this.storage.setItem(this.key, JSON.stringify(records.slice(0, this.limit))); }
      catch (_) {}
    }

    upsert(record) {
      if (!ActiveTaskRegistry.valid(record)) return;
      this.write([record, ...this.list().filter(item => item.task_id !== record.task_id)]);
    }

    remove(taskId) {
      this.write(this.list().filter(item => item.task_id !== taskId));
    }
  }

  class PollBackoff {
    constructor() { this.failures = 0; }
    failure() {
      this.failures += 1;
      return Math.min(15000, 1000 * (2 ** this.failures));
    }
    success(hidden) {
      this.failures = 0;
      return hidden ? 15000 : 1500;
    }
  }

  if (typeof module !== "undefined" && module.exports) {
    module.exports = {
      DocumentProgressModel: DocumentProgressModel,
      ActiveTaskRegistry: ActiveTaskRegistry,
      PollBackoff: PollBackoff,
    };
  }
  if (typeof document === "undefined") return;
```

保留现有上传、分享、删除和文档列表逻辑在同一个 IIFE 中，直到后续任务接入控制器。

- [ ] **Step 5: 运行 Node 与 pytest 包装测试**

Run: `node tests/js/test_library_progress.js && pytest tests/test_document_progress.py -q`

Expected: PASS。

- [ ] **Step 6: 提交前端纯模型**

```bash
git add web/static/library.js tests/js/test_library_progress.js tests/test_document_progress.py
git commit -m "test: define document progress state model"
```

### Task 3: 添加任务条结构、样式与无障碍语义

**Files:**
- Modify: `tests/test_document_progress.py`
- Modify: `web/templates/library.html:3-22`
- Modify: `web/static/app.css:169-189`

- [ ] **Step 1: 写入失败的模板与样式契约测试**

在 `tests/test_document_progress.py` 增加：

```python
def test_library_exposes_accessible_progress_surface():
    template = (ROOT / "web/templates/library.html").read_text(encoding="utf-8")
    styles = (ROOT / "web/static/app.css").read_text(encoding="utf-8")

    for element_id in (
        "document-library-app", "document-taskbar", "document-task-filename",
        "document-task-stage", "document-task-percent", "document-task-meter",
        "document-task-count", "document-task-warning", "document-task-live",
    ):
        assert f'id="{element_id}"' in template
    assert template.count("data-stage-index=") == 5
    assert 'role="progressbar"' in template
    assert 'aria-live="polite"' in template
    assert ".document-taskbar" in styles
    assert ".document-task-meter.indeterminate" in styles
    assert "prefers-reduced-motion" in styles
```

- [ ] **Step 2: 运行契约测试并确认红灯**

Run: `pytest tests/test_document_progress.py::test_library_exposes_accessible_progress_surface -v`

Expected: FAIL，指出 `document-taskbar` 等结构不存在。

- [ ] **Step 3: 在文档库模板加入固定任务条**

用 `document-library-app` 包住现有内容，并在 `.content-head` 后、`.library-layout` 前加入：

```html
<section id="document-taskbar" class="document-taskbar" hidden>
  <div class="document-task-head">
    <div class="document-task-copy">
      <strong id="document-task-filename"></strong>
      <span id="document-task-stage">排队中…</span>
    </div>
    <div class="document-task-meta">
      <span id="document-task-count" class="document-task-count" hidden></span>
      <strong id="document-task-percent"></strong>
    </div>
  </div>
  <div id="document-task-meter" class="document-task-meter"
       role="progressbar" aria-label="当前阶段进度"
       aria-valuemin="0" aria-valuemax="100">
    <span id="document-task-meter-bar"></span>
  </div>
  <ol class="document-task-stages" aria-label="翻译流程阶段">
    <li data-stage-index="0">准备</li>
    <li data-stage-index="1">解析 / OCR</li>
    <li data-stage-index="2">翻译</li>
    <li data-stage-index="3">生成</li>
    <li data-stage-index="4">核验</li>
  </ol>
  <div class="document-task-foot">
    <span>可继续浏览，完成后保留在文档库</span>
    <p id="document-task-warning" class="document-task-warning" hidden></p>
  </div>
  <output id="document-task-live" class="sr-only" aria-live="polite"></output>
</section>
```

关闭 `document-library-app` 包装后保留现有脚本块不变。

- [ ] **Step 4: 加入双主题、移动端和减弱动画样式**

在文档库 CSS 区域加入以下完整样式组：

```css
.sr-only { position:absolute; width:1px; height:1px; padding:0; margin:-1px; overflow:hidden; clip:rect(0,0,0,0); white-space:nowrap; border:0; }
.document-taskbar { position:sticky; top:16px; z-index:4; max-width:1080px; margin:0 0 18px; padding:14px 16px 12px; border:1px solid var(--accent-line); border-left:4px solid var(--g1); border-radius:8px; background:var(--surface); box-shadow:var(--shadow-card); }
.document-taskbar.is-error { border-color:var(--err); border-left-color:var(--err); }
.document-task-head,.document-task-meta,.document-task-foot { display:flex; align-items:center; justify-content:space-between; gap:12px; }
.document-task-copy { min-width:0; }
.document-task-copy strong,.document-task-copy span { display:block; }
.document-task-copy strong { overflow:hidden; text-overflow:ellipsis; white-space:nowrap; font-size:13px; }
.document-task-copy span,.document-task-foot { margin-top:4px; color:var(--muted); font-size:11px; }
.document-task-meta { flex:none; }
.document-task-count { padding:3px 7px; border-radius:999px; color:var(--muted); background:var(--surface-2); font-size:10px; font-weight:700; }
#document-task-percent { color:var(--accent-ink); font-size:16px; }
.document-task-meter { height:6px; margin-top:11px; overflow:hidden; border-radius:999px; background:var(--ring-track); }
.document-task-meter span { display:block; width:0; height:100%; border-radius:inherit; background:var(--grad); transition:width .2s ease; }
.document-task-meter.indeterminate span { width:35%; animation:document-progress-slide 1.2s ease-in-out infinite alternate; }
@keyframes document-progress-slide { from { transform:translateX(-25%); } to { transform:translateX(210%); } }
.document-task-stages { display:grid; grid-template-columns:repeat(5,minmax(0,1fr)); gap:0; margin:10px 0 0; padding:0; list-style:none; }
.document-task-stages li { position:relative; padding-top:11px; color:var(--faint); font-size:10px; text-align:center; }
.document-task-stages li::before { content:""; position:absolute; top:0; left:50%; z-index:1; width:7px; height:7px; border:2px solid var(--border-strong); border-radius:50%; background:var(--surface); transform:translateX(-50%); }
.document-task-stages li::after { content:""; position:absolute; top:4px; right:50%; width:100%; height:1px; background:var(--border-strong); }
.document-task-stages li:first-child::after { display:none; }
.document-task-stages li.done,.document-task-stages li.current { color:var(--accent-ink); }
.document-task-stages li.done::before { border-color:var(--g1); background:var(--g1); }
.document-task-stages li.done::after,.document-task-stages li.current::after { background:var(--g1); }
.document-task-stages li.current::before { border-color:var(--g1); box-shadow:0 0 0 3px var(--accent-soft); }
.document-task-warning { margin:5px 0 0; color:var(--warn); }
.document-task-warning::before,.doc-progress-note::before { content:"!"; display:inline-grid; place-items:center; width:14px; height:14px; margin-right:5px; border:1px solid currentColor; border-radius:50%; font-size:9px; font-weight:800; }
.doc-progress { margin-top:8px; padding-top:8px; border-top:1px solid var(--border); }
.doc-progress-head { display:flex; justify-content:space-between; gap:8px; color:var(--muted); font-size:11px; }
.doc-progress-meter { height:4px; margin-top:6px; overflow:hidden; border-radius:999px; background:var(--ring-track); }
.doc-progress-meter span { display:block; height:100%; background:var(--grad); }
.doc-progress-note { margin:6px 0 0; color:var(--warn); font-size:11px; line-height:1.45; }
.doc-progress.error .doc-progress-head,.doc-progress.error .doc-progress-note { color:var(--err); }
.doc-progress details { margin-top:6px; color:var(--muted); font-size:11px; }
.doc-progress summary { cursor:pointer; }
@media(max-width:800px){.document-taskbar{top:8px;padding:12px}.document-task-head{align-items:flex-start}.document-task-count{display:none}.document-task-foot{display:block}.document-task-stages li{font-size:9px}.doc-card{flex-wrap:wrap}.doc-actions{margin-left:auto}}
@media(prefers-reduced-motion:reduce){.document-task-meter span{transition:none}.document-task-meter.indeterminate span{animation:none;transform:none}}
```

- [ ] **Step 5: 运行模板契约与现有页面契约测试**

Run: `pytest tests/test_document_progress.py tests/test_document_mode_ui.py -q`

Expected: PASS；现有阅读器和导出入口契约不回归。

- [ ] **Step 6: 提交任务条结构和样式**

```bash
git add web/templates/library.html web/static/app.css tests/test_document_progress.py
git commit -m "feat: add document progress surface"
```

### Task 4: 接入任务创建、恢复、轮询和卡片状态

**Files:**
- Modify: `tests/test_document_progress.py`
- Modify: `web/static/library.js:1-73`

- [ ] **Step 1: 写入脚本集成契约测试**

在 `tests/test_document_progress.py` 增加：

```python
def test_library_script_tracks_restores_and_renders_document_tasks():
    script = (ROOT / "web/static/library.js").read_text(encoding="utf-8")

    for token in (
        "jcec:document-library:active-tasks:",
        "restoreActiveTasks",
        "pollTask",
        "renderTaskbar",
        "renderDocumentActivity",
        "visibilitychange",
        "document-task-meter",
        "fallback_events",
    ):
        assert token in script
    assert "queue_position" not in script
```

- [ ] **Step 2: 运行脚本契约并确认红灯**

Run: `pytest tests/test_document_progress.py::test_library_script_tracks_restores_and_renders_document_tasks -v`

Expected: FAIL，指出恢复、轮询和渲染函数尚不存在。

- [ ] **Step 3: 初始化 DOM、任务状态和用户隔离登记表**

在纯模型导出和 `typeof document` 守卫之后、现有上传逻辑之前加入：

```javascript
  const root = document.getElementById("document-library-app");
  if (!root) return;
  const file = document.getElementById("library-file");
  const upload = document.getElementById("library-upload");
  const drop = document.getElementById("library-drop");
  const msg = document.getElementById("library-message");
  const list = document.getElementById("document-list");
  const taskbar = document.getElementById("document-taskbar");
  const taskFilename = document.getElementById("document-task-filename");
  const taskStage = document.getElementById("document-task-stage");
  const taskPercent = document.getElementById("document-task-percent");
  const taskMeter = document.getElementById("document-task-meter");
  const taskMeterBar = document.getElementById("document-task-meter-bar");
  const taskCount = document.getElementById("document-task-count");
  const taskWarning = document.getElementById("document-task-warning");
  const taskLive = document.getElementById("document-task-live");
  const taskStageItems = Array.from(document.querySelectorAll("[data-stage-index]"));
  const storageKey = "jcec:document-library:active-tasks:" + document.body.dataset.userKey;
  const registry = new ActiveTaskRegistry(window.localStorage, storageKey, 20);
  const tasks = new Map();
  const stageHistory = new Map();
  const backoffs = new Map();
  const pollTimers = new Map();
  const inFlight = new Set();
  const connectionLost = new Set();
  let documentsById = new Map();
  let transientTerminal = null;
  let liveKey = "";
  const esc = value => String(value ?? "").replace(
    /[&<>"']/g,
    character => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[character]),
  );
```

删除原文件顶部重复的 DOM 常量和 `esc` 定义。

- [ ] **Step 4: 实现主任务条和卡片状态渲染**

加入以下渲染函数：

```javascript
  function activeTasks() {
    return Array.from(tasks.values()).filter(task => ACTIVE_STATES.has(task.status));
  }

  function renderTaskbar() {
    const active = activeTasks();
    const primary = DocumentProgressModel.selectPrimary(active);
    const terminalVisible = transientTerminal && (
      transientTerminal.expiresAt === null || transientTerminal.expiresAt > Date.now()
    );
    const display = primary || (
      terminalVisible
        ? transientTerminal.task
        : null
    );
    if (!display) {
      taskbar.hidden = true;
      return;
    }
    const previous = stageHistory.get(display.id) || 0;
    const view = DocumentProgressModel.view(display, previous);
    stageHistory.set(display.id, view.stageIndex);
    taskbar.hidden = false;
    taskbar.classList.toggle("is-error", display.status === "error");
    taskFilename.textContent = display._filename || "文档翻译任务";
    taskStage.textContent = connectionLost.has(display.id)
      ? "连接中断，正在重试"
      : view.detail;
    taskPercent.textContent = view.determinate ? `${view.percent}%` : "";
    taskMeter.classList.toggle("indeterminate", !view.determinate);
    taskMeterBar.style.width = view.determinate ? `${view.percent}%` : "35%";
    if (view.determinate) {
      taskMeter.setAttribute("aria-valuenow", String(view.percent));
      taskMeter.setAttribute("aria-valuetext", `${view.stageLabel} ${view.percent}%`);
    } else {
      taskMeter.removeAttribute("aria-valuenow");
      taskMeter.setAttribute("aria-valuetext", view.detail);
    }
    taskStageItems.forEach((item, index) => {
      item.classList.toggle("done", index < view.stageIndex || display.status === "done");
      item.classList.toggle("current", index === view.stageIndex && display.status !== "done");
    });
    taskCount.hidden = active.length < 2;
    taskCount.textContent = `${active.length} 个任务进行中`;
    const warning = DocumentProgressModel.fallbackText(display.result?.fallback_events);
    taskWarning.hidden = !warning;
    taskWarning.textContent = warning;
    const nextLiveKey = `${display.id}:${display.status}:${view.stageIndex}:${connectionLost.has(display.id)}`;
    if (nextLiveKey !== liveKey) {
      taskLive.textContent = `${taskFilename.textContent}，${taskStage.textContent}`;
      liveKey = nextLiveKey;
    }
  }

  function taskForDocument(documentId) {
    return Array.from(tasks.values())
      .filter(task => task.document_id === documentId && task.status !== "done")
      .sort((left, right) => Date.parse(right.created_at || 0) - Date.parse(left.created_at || 0))[0] || null;
  }

  function renderDocumentActivity(task) {
    if (!task) return "";
    const view = DocumentProgressModel.view(task, stageHistory.get(task.id) || 0);
    stageHistory.set(task.id, view.stageIndex);
    const warning = DocumentProgressModel.fallbackText(task.result?.fallback_events);
    const reconnecting = connectionLost.has(task.id);
    const failed = task.status === "error" || task.status === "cancelled";
    const label = reconnecting
      ? "连接中断，正在重试"
      : (failed ? (task.error || task.stage) : view.detail);
    const meter = view.determinate
      ? `<div class="doc-progress-meter"><span style="width:${view.percent}%"></span></div>`
      : `<div class="doc-progress-meter"><span style="width:35%"></span></div>`;
    const detail = failed
      ? `<details><summary>查看详情</summary><p>${esc(label)} · 任务 ${esc(task.id)}</p></details>`
      : "";
    return `<div class="doc-progress ${failed ? "error" : ""}">
      <div class="doc-progress-head"><span>${esc(view.stageLabel)}</span><span>${esc(view.countText)}</span></div>
      ${meter}
      ${warning ? `<p class="doc-progress-note">${esc(warning)}</p>` : ""}
      ${reconnecting ? '<p class="doc-progress-note">保留最后一次进度，连接恢复后自动继续。</p>' : ""}
      ${detail}
    </div>`;
  }
```

- [ ] **Step 5: 实现登记、并发恢复和退避轮询**

加入以下生命周期函数：

```javascript
  function recordFor(taskId) {
    return registry.list().find(item => item.task_id === taskId) || null;
  }

  function schedulePoll(taskId, delay) {
    clearTimeout(pollTimers.get(taskId));
    pollTimers.set(taskId, setTimeout(() => pollTask(taskId), delay));
  }

  function stopTracking(taskId) {
    clearTimeout(pollTimers.get(taskId));
    pollTimers.delete(taskId);
    backoffs.delete(taskId);
    connectionLost.delete(taskId);
    registry.remove(taskId);
  }

  async function pollTask(taskId) {
    const record = recordFor(taskId);
    if (!record || inFlight.has(taskId)) return;
    inFlight.add(taskId);
    const backoff = backoffs.get(taskId) || new PollBackoff();
    backoffs.set(taskId, backoff);
    try {
      const response = await fetch(`/api/tasks/${encodeURIComponent(taskId)}`);
      if (response.status === 401 || response.status === 403) {
        location.href = "/login";
        return;
      }
      if (response.status === 404) {
        stopTracking(taskId);
        tasks.delete(taskId);
        renderTaskbar();
        return;
      }
      const task = await response.json();
      if (!response.ok) throw new Error(task.detail || response.status);
      if (task.kind !== "document_translation") {
        stopTracking(taskId);
        tasks.delete(taskId);
        renderTaskbar();
        return;
      }
      task._filename = record.filename;
      connectionLost.delete(taskId);
      tasks.set(taskId, task);
      renderTaskbar();
      if (["done", "error", "cancelled"].includes(task.status)) {
        stopTracking(taskId);
        await load();
        if (task.status === "done") {
          tasks.delete(taskId);
          if (!activeTasks().length) {
            transientTerminal = {task: task, expiresAt: Date.now() + 3000};
            renderTaskbar();
            setTimeout(() => {
              if (transientTerminal?.task.id === task.id) transientTerminal = null;
              renderTaskbar();
            }, 3000);
          }
        } else {
          transientTerminal = {task: task, expiresAt: null};
          renderTaskbar();
        }
        return;
      }
      schedulePoll(taskId, backoff.success(document.hidden));
    } catch (_) {
      connectionLost.add(taskId);
      renderTaskbar();
      schedulePoll(taskId, backoff.failure());
    } finally {
      inFlight.delete(taskId);
    }
  }

  function trackCreatedTask(record) {
    transientTerminal = null;
    registry.upsert(record);
    tasks.set(record.task_id, {
      id: record.task_id,
      kind: "document_translation",
      status: "queued",
      stage: "排队中…",
      done: 0,
      total: 0,
      result: {},
      document_id: record.document_id,
      version_id: record.version_id,
      created_at: record.created_at,
      _filename: record.filename,
    });
    renderTaskbar();
    pollTask(record.task_id);
  }

  async function mapLimit(values, limit, operation) {
    let cursor = 0;
    async function workerLoop() {
      while (cursor < values.length) {
        const index = cursor;
        cursor += 1;
        await operation(values[index]);
      }
    }
    await Promise.all(Array.from({length: Math.min(limit, values.length)}, workerLoop));
  }

  async function restoreActiveTasks() {
    const records = registry.list();
    records.forEach(record => tasks.set(record.task_id, {
      id: record.task_id, kind: "document_translation", status: "queued",
      stage: "正在恢复任务状态…", done: 0, total: 0, result: {},
      document_id: record.document_id, version_id: record.version_id,
      created_at: record.created_at, _filename: record.filename,
    }));
    renderTaskbar();
    await mapLimit(records, 4, record => pollTask(record.task_id));
  }
```

- [ ] **Step 6: 把任务生命周期接入创建和文档卡片渲染**

把 `createVersion` 中旧的 `poll(out.task_id, id)` 分支替换为：

```javascript
    if (out.reused && out.version.status === "done") {
      location.href = `/documents/${id}/read/${out.version.id}`;
    } else if (out.task_id) {
      const documentRow = documentsById.get(id);
      trackCreatedTask({
        task_id: out.task_id,
        document_id: id,
        version_id: out.version.id,
        filename: documentRow?.filename || "文档翻译任务",
        created_at: new Date().toISOString(),
      });
    }
```

删除旧的无限循环 `poll()` 函数。

在 `load()` 获得文档响应后先保存索引：

```javascript
    documentsById = new Map(data.documents.map(documentRow => [documentRow.id, documentRow]));
```

在每张 `.doc-card` 的 `.doc-main` 末尾、关闭 `</div>` 前加入：

```javascript
        ${renderDocumentActivity(taskForDocument(d.id))}
```

错误版本的状态文案使用 `v.error || "翻译未完成"`，继续复用现有“重新翻译”按钮。所有来自接口的文件名、阶段、错误和兜底字段必须经过 `textContent` 或 `esc()`。

- [ ] **Step 7: 接入刷新、页签可见性和启动顺序**

把文件末尾启动代码替换为：

```javascript
  document.getElementById("library-refresh").onclick = async () => {
    await load();
    await restoreActiveTasks();
  };
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) {
      registry.list().forEach(record => schedulePoll(record.task_id, 0));
    }
  });
  window.addEventListener("beforeunload", () => {
    pollTimers.forEach(timer => clearTimeout(timer));
  });
  (async function bootstrap() {
    await load();
    await restoreActiveTasks();
  })();
```

`restoreActiveTasks()` 在同一页面被再次调用时不得复制任务、计时器或请求；`Map`、`schedulePoll()` 和 `inFlight` 共同保证每个 `task_id` 最多一个计时器和一个在途请求。

- [ ] **Step 8: 运行前端模型、脚本契约和文档库回归测试**

Run: `node tests/js/test_library_progress.js && pytest tests/test_document_progress.py tests/test_document_mode_ui.py tests/test_docx_library.py -q`

Expected: PASS。

- [ ] **Step 9: 提交任务生命周期集成**

```bash
git add web/static/library.js tests/test_document_progress.py
git commit -m "feat: track document translation progress"
```

### Task 5: 浏览器验收与完整回归

**Files:**
- Verify: no planned file changes.

- [ ] **Step 1: 运行静态和行为测试**

Run:

```bash
node tests/js/test_library_progress.js
pytest tests/test_document_progress.py tests/test_document_mode_ui.py tests/test_docx_library.py -q
```

Expected: Node exits `0`; pytest reports all selected tests passed or only environment-declared skips.

- [ ] **Step 2: 运行完整测试套件**

Run: `pytest -q`

Expected: PASS。若 Linux Docker 专属测试按既有条件跳过，记录 skip；不得把环境性 skip 改成无条件通过。

- [ ] **Step 3: 启动本地 mock 服务**

Run: `PRODUCTION_MODE=false LOCAL_AUTH=true USE_MOCK=true USE_INLINE_TASKS=true uvicorn app:app --port 8000`

Expected: 终端出现 `Uvicorn running on http://127.0.0.1:8000`。如果 `8000` 已占用，使用 `8001` 并在后续浏览器步骤保持同一端口。

- [ ] **Step 4: 验收真实文档任务流程**

在浏览器打开 `/documents`，使用当前环境已配置的本地或 LDAP 账号登录，上传 `samples/` 中可用的 PDF 并开始翻译。确认：

若接口返回“新翻译流程尚未对当前用户开放”，在现有管理员灰度配置中仅把当前测试账号加入四模型流程，再返回文档库重试；不要切换全体用户的生产灰度模式。

- 创建响应后任务条立即出现，不等待下一次轮询。
- 阶段依次推进，百分比明确属于当前阶段。
- 刷新页面后任务恢复，完成后文档卡片出现阅读和导出入口。
- 浏览器切到后台再返回时立即刷新状态，没有重复轮询或闪烁。

- [ ] **Step 5: 验收桌面、移动端和双主题**

分别在 `1440x900`、`390x844` 视口检查浅色和深色主题。确认：

- 文件名截断而不是挤压百分比。
- 五个阶段节点不换位、不重叠。
- 卡片操作区、警告和详情文本不覆盖其他内容。
- 不定进度在 `prefers-reduced-motion` 下停止移动但仍可识别。
- 正常、兜底、断网和失败均有文字，不只依赖颜色。

- [ ] **Step 6: 检查工作区和最终差异**

Run:

```bash
git diff --check
git status --short
git log -5 --oneline
```

Expected: `git diff --check` 无输出；本功能文件没有未提交修改；用户原有的无关修改仍保持原样。
