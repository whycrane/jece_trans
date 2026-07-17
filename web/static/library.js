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
  const taskCancel = document.getElementById("document-task-cancel");
  const taskWarning = document.getElementById("document-task-warning");
  const taskLive = document.getElementById("document-task-live");
  const taskStageItems = Array.from(document.querySelectorAll("[data-stage-index]"));
  const userKey = document.body.dataset.userKey || "anonymous";
  const storage = (() => {
    try { return window.localStorage; }
    catch (_) { return {getItem: () => null, setItem: () => {}, removeItem: () => {}}; }
  })();
  const registry = new ActiveTaskRegistry(
    storage,
    `jcec:document-library:active-tasks:${userKey}`,
    20,
  );
  const tasks = new Map();
  const stageHistory = new Map();
  const backoffs = new Map();
  const pollTimers = new Map();
  const inFlight = new Set();
  const connectionLost = new Set();
  let documentsById = new Map();
  let transientTerminal = null;
  let liveKey = "";
  let displayedTask = null;
  const esc = value => String(value ?? "").replace(
    /[&<>"']/g,
    character => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[character]),
  );

  function statusLabel(status) {
    return {
      queued: "排队中",
      running: "翻译中",
      done: "已完成",
      error: "翻译未完成",
      cancelled: "已停止",
    }[status] || "尚未翻译";
  }

  function viewFor(task) {
    const view = DocumentProgressModel.view(task, stageHistory.get(task.id) || 0);
    stageHistory.set(task.id, view.stageIndex);
    return view;
  }

  function activeTasks() {
    return Array.from(tasks.values()).filter(task => ACTIVE_STATES.has(task.status));
  }

  function renderTaskbar() {
    const active = activeTasks();
    const primary = DocumentProgressModel.selectPrimary(active);
    const terminalVisible = transientTerminal && (
      transientTerminal.expiresAt === null || transientTerminal.expiresAt > Date.now()
    );
    const display = primary || (terminalVisible ? transientTerminal.task : null);
    if (!display) {
      displayedTask = null;
      taskbar.hidden = true;
      return;
    }
    displayedTask = display;
    const view = viewFor(display);
    const reconnecting = connectionLost.has(display.id);
    const detail = reconnecting
      ? "连接中断，正在重试"
      : (display.status === "error" ? (display.error || "翻译未完成")
        : (display.status === "cancelled" ? "已停止" : view.detail));
    taskbar.hidden = false;
    taskbar.classList.toggle("is-error", display.status === "error");
    taskFilename.textContent = display._filename || "文档翻译任务";
    taskStage.textContent = detail;
    taskPercent.textContent = view.determinate && !reconnecting ? `${view.percent}%` : "";
    taskMeter.classList.toggle("indeterminate", !view.determinate && !reconnecting);
    taskMeterBar.style.width = view.determinate ? `${view.percent}%` : "35%";
    if (view.determinate) {
      taskMeter.setAttribute("aria-valuenow", String(view.percent));
      taskMeter.setAttribute("aria-valuetext", `${view.stageLabel} ${view.percent}%`);
    } else {
      taskMeter.removeAttribute("aria-valuenow");
      taskMeter.setAttribute("aria-valuetext", detail);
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
    taskCancel.hidden = !ACTIVE_STATES.has(display.status);
    taskCancel.disabled = display.cancel_requested === true;
    taskCancel.textContent = display.cancel_requested ? "正在停止…" : "停止";
    const nextLiveKey = `${display.id}:${display.status}:${view.stageIndex}:${reconnecting}:${detail}`;
    if (nextLiveKey !== liveKey) {
      taskLive.textContent = `${taskFilename.textContent}，${detail}`;
      liveKey = nextLiveKey;
    }
  }

  taskCancel.addEventListener("click", async () => {
    if (!displayedTask || !ACTIVE_STATES.has(displayedTask.status)) return;
    taskCancel.disabled = true;
    taskCancel.textContent = "正在停止…";
    try {
      const response = await fetch(`/api/tasks/${encodeURIComponent(displayedTask.id)}/cancel`, {
        method: "POST",
      });
      if (!response.ok) throw new Error("停止请求未成功");
      const task = await response.json();
      tasks.set(task.id, {...tasks.get(task.id), ...task});
      renderTaskbar();
      renderDocumentActivities();
    } catch (_) {
      taskCancel.disabled = false;
      taskCancel.textContent = "停止";
      msg.textContent = "停止请求失败，请重试";
      msg.className = "msg err";
    }
  });

  function taskForDocument(documentId) {
    const rank = {running: 0, queued: 1, error: 2, cancelled: 3};
    return Array.from(tasks.values())
      .filter(task => task.document_id === documentId && task.status !== "done")
      .sort((left, right) => {
        const statusOrder = (rank[left.status] ?? 4) - (rank[right.status] ?? 4);
        if (statusOrder) return statusOrder;
        return Date.parse(right.created_at || 0) - Date.parse(left.created_at || 0);
      })[0] || null;
  }

  function renderDocumentActivity(task) {
    if (!task || task.status === "done") return "";
    const view = viewFor(task);
    const reconnecting = connectionLost.has(task.id);
    const failed = task.status === "error" || task.status === "cancelled";
    const label = reconnecting
      ? "连接中断，正在重试"
      : (task.status === "error" ? (task.error || "翻译未完成")
        : (task.status === "cancelled" ? "已停止" : view.detail));
    const warning = DocumentProgressModel.fallbackText(task.result?.fallback_events);
    const progressText = view.determinate ? `${view.countText} · ${view.percent}%` : "";
    const meter = view.determinate
      ? `<div class="doc-progress-meter"><span style="width:${view.percent}%"></span></div>`
      : `<div class="doc-progress-meter"><span style="width:35%"></span></div>`;
    const detail = failed
      ? `<details><summary>查看详情</summary><p>${esc(label)} · 任务 ${esc(task.id)}</p></details>`
      : "";
    return `<div class="doc-progress ${failed ? "error" : ""}">
      <div class="doc-progress-head"><span>${esc(failed ? statusLabel(task.status) : label)}</span><span>${esc(progressText)}</span></div>
      ${meter}
      ${warning ? `<p class="doc-progress-note">${esc(warning)}</p>` : ""}
      ${reconnecting ? '<p class="doc-progress-note">保留最后一次进度，连接恢复后自动继续。</p>' : ""}
      ${detail}
    </div>`;
  }

  function renderDocumentActivities() {
    list.querySelectorAll("[data-document-activity]").forEach(slot => {
      slot.innerHTML = renderDocumentActivity(taskForDocument(slot.dataset.documentActivity));
    });
  }

  file.onchange = () => {
    upload.disabled = !file.files[0];
    drop.classList.toggle("has-file", !!file.files[0]);
    drop.querySelector(".drop-text").textContent = file.files[0]?.name || "选择或拖入文档";
  };
  upload.onclick = async () => {
    upload.disabled = true; msg.className = "msg"; msg.textContent = "正在上传并计算文件指纹…";
    const data = new FormData(); data.append("file", file.files[0]);
    try {
      const r = await fetch("/api/documents", {method:"POST", body:data});
      const out = await r.json(); if (!r.ok) throw new Error(out.detail || r.status);
      msg.className = "msg ok"; msg.textContent = out.reused ? "发现相同文件，已加入您的文档库。" : "上传完成。";
      await load();
    } catch (e) { msg.className = "msg err"; msg.textContent = e.message; }
    upload.disabled = false;
  };
  async function createVersion(id, force=false) {
    const r = await fetch(`/api/documents/${id}/translations?force=${force}`, {method:"POST"});
    const out = await r.json(); if (!r.ok) throw new Error(out.detail || r.status);
    if (out.reused && out.version.status === "done") {
      location.href = `/documents/${id}/read/${out.version.id}`;
      return;
    }
    if (out.task_id) {
      const documentRow = documentsById.get(id);
      trackCreatedTask({
        task_id: out.task_id,
        document_id: id,
        version_id: out.version.id,
        filename: documentRow?.filename || "文档翻译任务",
        created_at: new Date().toISOString(),
      });
    } else if (out.reused) {
      msg.className = "msg";
      msg.textContent = "该翻译任务正在进行，状态会在文档卡片中更新。";
    }
    await load();
  }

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
        renderDocumentActivities();
        return;
      }
      const task = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(task.detail || response.status);
      if (task.kind !== "document_translation") {
        stopTracking(taskId);
        tasks.delete(taskId);
        renderTaskbar();
        renderDocumentActivities();
        return;
      }
      task._filename = record.filename;
      connectionLost.delete(taskId);
      tasks.set(taskId, task);
      renderTaskbar();
      renderDocumentActivities();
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
          renderDocumentActivities();
        }
        return;
      }
      schedulePoll(taskId, backoff.success(document.hidden));
    } catch (_) {
      connectionLost.add(taskId);
      renderTaskbar();
      renderDocumentActivities();
      schedulePoll(taskId, backoff.failure());
    } finally {
      inFlight.delete(taskId);
    }
  }

  function trackCreatedTask(record) {
    transientTerminal = null;
    tasks.forEach((task, taskId) => {
      if (task.document_id !== record.document_id || ACTIVE_STATES.has(task.status)) return;
      tasks.delete(taskId);
      stageHistory.delete(taskId);
    });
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
    msg.className = "msg";
    msg.textContent = "翻译任务已开始。";
    renderTaskbar();
    renderDocumentActivities();
    void pollTask(record.task_id);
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
    await Promise.all(Array.from(
      {length: Math.min(limit, values.length)},
      () => workerLoop(),
    ));
  }

  async function restoreActiveTasks() {
    const records = registry.list();
    try {
      const response = await fetch("/api/tasks");
      if (response.ok) {
        const payload = await response.json();
        for (const task of (payload.tasks || [])) {
          if (task.kind !== "document_translation" || !["queued", "running"].includes(task.status)) continue;
          registry.upsert({task_id: task.id, document_id: task.document_id, version_id: task.version_id,
            filename: "", created_at: task.created_at});
        }
      }
    } catch (_) {}
    const allRecords = registry.list();
    allRecords.forEach(record => {
      if (tasks.has(record.task_id)) return;
      tasks.set(record.task_id, {
        id: record.task_id,
        kind: "document_translation",
        status: "queued",
        stage: "正在恢复任务状态…",
        done: 0,
        total: 0,
        result: {},
        document_id: record.document_id,
        version_id: record.version_id,
        created_at: record.created_at,
        _filename: record.filename,
      });
    });
    renderTaskbar();
    renderDocumentActivities();
    await mapLimit(allRecords, 4, record => pollTask(record.task_id));
  }

  async function shareDocument(id) {
    const username=prompt("输入要分享的LDAP用户名："); if(!username) return;
    const data=new FormData(); data.append("username",username.trim());
    const r=await fetch(`/api/documents/${id}/shares`,{method:"POST",body:data}); const out=await r.json();
    if(!r.ok) throw new Error(out.detail||r.status); msg.className="msg ok"; msg.textContent=`已分享给 ${out.user.display_name||out.user.username}`;
  }
  async function deleteDocument(id) {
    if(!confirm("从您的文档库删除这份文档和入口？最后一个引用删除后将进入30天回收站。")) return;
    const r=await fetch(`/api/documents/${id}`,{method:"DELETE"}); const out=await r.json();
    if(!r.ok) throw new Error(out.detail||r.status); msg.className="msg ok"; msg.textContent="已移入回收站。"; await load();
  }
  async function load() {
    const r = await fetch("/api/documents");
    const data = await r.json().catch(() => ({}));
    if (!r.ok) { list.innerHTML = `<div class="empty">${esc(data.detail || r.status)}</div>`; return; }
    const documents = Array.isArray(data.documents) ? data.documents : [];
    documentsById = new Map(documents.map(documentRow => [documentRow.id, documentRow]));
    if (!documents.length) { list.innerHTML = '<div class="empty">还没有文档，先上传一份文档。</div>'; return; }
    list.innerHTML = documents.map(d => {
      const v=d.latest_version, done=v?.status === "done";
      const fallbackCount=Number(v?.stats?.fallback_count||0);
      const quality=v?.stats?.quality_level||"";
      const exports=v?.package_ready?`<div class="result-links"><a href="/api/documents/${d.id}/exports/${v.id}/layout-pdf">固定版PDF</a><a href="/api/documents/${d.id}/exports/${v.id}/reader-pdf">阅读版PDF</a><a href="/api/documents/${d.id}/exports/${v.id}/word">Word</a><a href="/api/documents/${d.id}/exports/${v.id}/images">图片</a><a href="/api/documents/${d.id}/exports/${v.id}/quality-html">质量报告</a><a href="/api/documents/${d.id}/exports/${v.id}/package">完整结果包</a></div>`:"";
      const extension = String(d.filename || "").split(".").pop().toUpperCase().slice(0, 5) || "DOC";
      return `<article class="doc-card"><div class="doc-icon">${esc(extension)}</div><div class="doc-main"><h3>${esc(d.filename)}</h3>
        <p>${esc(d.owner)} · ${new Date(d.created_at).toLocaleString()}</p>
        <span class="version-state ${esc(v?.status || "none")}">${esc(v?.status === "error" ? (v.error || "翻译未完成") : statusLabel(v?.status))}</span>
        ${quality?`<span class="quality-level">质量：${esc(quality)}</span>`:""}${v?.package_ready?`<span class="package-ready">完整结果包已核验</span>`:""}
        ${fallbackCount?`<span class="fallback-notice">${fallbackCount} 次模型调用失败，已使用兜底解析</span>`:""}${exports}
        <div class="document-activity" data-document-activity="${esc(d.id)}">${renderDocumentActivity(taskForDocument(d.id))}</div></div>
        <div class="doc-actions">${done ? `<a class="btn compact" href="/documents/${d.id}/read/${v.id}">阅读</a>` : ""}
        <button class="btn ghost compact translate" data-id="${d.id}" ${v?.status === "queued" || v?.status === "running" ? "disabled" : ""}>${v?.status === "queued" || v?.status === "running" ? "翻译进行中" : (v ? "重新翻译" : "开始翻译")}</button>
        ${d.can_manage?`<button class="btn ghost compact share" data-id="${d.id}">分享</button><button class="btn ghost compact remove" data-id="${d.id}">删除</button>`:""}</div></article>`;
    }).join("");
    list.querySelectorAll(".translate").forEach(b => b.onclick = () => createVersion(b.dataset.id, b.textContent.includes("重新")));
    list.querySelectorAll(".share").forEach(b => b.onclick = () => shareDocument(b.dataset.id).catch(e=>{msg.className="msg err";msg.textContent=e.message;}));
    list.querySelectorAll(".remove").forEach(b => b.onclick = () => deleteDocument(b.dataset.id).catch(e=>{msg.className="msg err";msg.textContent=e.message;}));
  }
  document.getElementById("library-refresh").onclick = async () => {
    await load();
    await restoreActiveTasks();
  };
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) registry.list().forEach(record => schedulePoll(record.task_id, 0));
  });
  window.addEventListener("beforeunload", () => {
    pollTimers.forEach(timer => clearTimeout(timer));
  });
  (async function bootstrap() {
    await load();
    await restoreActiveTasks();
  })();
})();
