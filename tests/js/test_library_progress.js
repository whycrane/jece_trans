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
