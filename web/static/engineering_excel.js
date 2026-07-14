/* 持久工程 Excel 任务：使用独立的工程工作簿接口。 */
(function () {
  "use strict";

  class TaskGenerationGate {
    constructor() {
      this.generation = 0;
      this.taskId = null;
    }
    select(taskId) {
      this.generation += 1;
      this.taskId = taskId;
      return { taskId: taskId, generation: this.generation };
    }
    invalidate() {
      this.generation += 1;
    }
    matches(taskId, generation) {
      return this.taskId === taskId && this.generation === generation;
    }
  }

  class PendingUploadRecovery {
    static candidate(tasks, pending, now, clockSkewMs, maxAgeMs) {
      if (!pending || typeof pending.filename !== "string" || !pending.filename) return null;
      const started = Date.parse(pending.started_at);
      const current = typeof now === "number" ? now : Date.now();
      const skew = typeof clockSkewMs === "number" ? clockSkewMs : 5 * 60 * 1000;
      const maxAge = typeof maxAgeMs === "number" ? maxAgeMs : 15 * 60 * 1000;
      if (!Number.isFinite(started) || started > current + skew || current - started > maxAge) return null;
      return (Array.isArray(tasks) ? tasks : [])
        .filter(function (task) {
          const result = task && task.result && typeof task.result === "object" ? task.result : {};
          const created = task ? Date.parse(task.created_at) : NaN;
          return result.original_filename === pending.filename
            && Number.isFinite(created)
            && created >= started - skew
            && created <= current + skew;
        })
        .sort(function (left, right) { return Date.parse(right.created_at) - Date.parse(left.created_at); })[0] || null;
    }
    static clearOnHttpStatus(status) {
      return status >= 400 && status < 500;
    }
  }

  if (typeof module !== "undefined" && module.exports) {
    module.exports = { TaskGenerationGate: TaskGenerationGate, PendingUploadRecovery: PendingUploadRecovery };
  }
  const root = typeof document !== "undefined" ? document.getElementById("engineering-excel-app") : null;
  if (!root) return;

  const API = "/api/engineering-excel";
  const STAGES = ["解析工作簿", "识别专业场景", "规划术语", "翻译", "一致性复核", "生成文件", "版式检查"];
  const STATES = new Set(["idle", "uploading", "queued", "running", "done", "error", "cancelled", "expired", "deleted"]);
  const ACTIVE_STATES = new Set(["queued", "running"]);
  const TERMINAL_STATES = new Set(["done", "error", "cancelled"]);
  const TASK_ID = /^[a-f0-9]{32}$/;
  const storageKey = "jcec:engineering-excel:" + root.dataset.userKey + ":current-task";
  const pendingKey = "jcec:engineering-excel:" + root.dataset.userKey + ":pending-upload";
  const PENDING_MAX_ATTEMPTS = 7;

  const fileInput = document.getElementById("engineering-file");
  const drop = document.getElementById("engineering-drop");
  const dropText = drop.querySelector(".drop-text");
  const uploadIcon = drop.querySelector(".up-ic");
  const defaultDropText = dropText.textContent;
  const filename = document.getElementById("engineering-filename");
  const override = document.getElementById("domain-override");
  const start = document.getElementById("engineering-start");
  const taskPanel = document.getElementById("engineering-task");
  const taskTitle = document.getElementById("engineering-task-title");
  const taskFilename = document.getElementById("engineering-task-filename");
  const statusBadge = document.getElementById("engineering-status");
  const progressBar = document.getElementById("engineering-progress-bar");
  const stageText = document.getElementById("engineering-stage");
  const percentText = document.getElementById("engineering-percent");
  const stageItems = Array.from(document.querySelectorAll(".engineering-stages li"));
  const errorBox = document.getElementById("engineering-error");
  const warning = document.getElementById("engineering-warning");
  const summary = document.getElementById("engineering-summary");
  const download = document.getElementById("engineering-download");
  const report = document.getElementById("engineering-report");
  const stop = document.getElementById("engineering-stop");
  const close = document.getElementById("engineering-close");
  const remove = document.getElementById("engineering-delete");
  const retry = document.getElementById("engineering-retry");

  let state = "idle";
  let currentTask = null;
  let currentFilename = "";
  const taskGate = new TaskGenerationGate();
  let pollTimer = null;
  let pollController = null;
  let pollFailures = 0;
  let disposed = false;
  let recovering = false;
  let redirectTimer = null;
  let pendingTimer = null;
  let pendingAttempts = 0;

  function savedTask() {
    try {
      const value = JSON.parse(localStorage.getItem(storageKey) || "null");
      return value && TASK_ID.test(value.id) ? value : null;
    } catch (_) { return null; }
  }

  function saveTask(id, name) {
    try { localStorage.setItem(storageKey, JSON.stringify({ id: id, filename: name || "" })); }
    catch (_) {}
  }

  function clearSavedTask() {
    try { localStorage.removeItem(storageKey); } catch (_) {}
  }

  function pendingUpload() {
    try {
      const value = JSON.parse(localStorage.getItem(pendingKey) || "null");
      return value && typeof value.filename === "string" && typeof value.started_at === "string"
        ? value : null;
    } catch (_) { return null; }
  }

  function savePendingUpload(name) {
    const marker = { filename: name, started_at: new Date().toISOString() };
    try { localStorage.setItem(pendingKey, JSON.stringify(marker)); } catch (_) {}
    return marker;
  }

  function clearPendingUpload() {
    try { localStorage.removeItem(pendingKey); } catch (_) {}
    pendingAttempts = 0;
    clearTimeout(pendingTimer);
    pendingTimer = null;
  }

  function invalidatePolling() {
    taskGate.invalidate();
    clearTimeout(pollTimer);
    pollTimer = null;
    clearTimeout(pendingTimer);
    pendingTimer = null;
    if (pollController) pollController.abort();
    pollController = null;
  }

  function selectTask(id, name) {
    invalidatePolling();
    currentTask = id;
    currentFilename = name || "";
    taskGate.select(id);
    pollFailures = 0;
    taskFilename.textContent = currentFilename;
    return taskGate.generation;
  }

  function isCurrent(id, capturedGeneration) {
    return !disposed && currentTask === id && taskGate.matches(id, capturedGeneration);
  }

  function setState(next) {
    if (!STATES.has(next)) next = "error";
    state = next;
    taskPanel.dataset.state = next;
    statusBadge.textContent = {
      idle: "等待中", uploading: "上传中", queued: "排队中", running: "处理中",
      done: "已完成", error: "失败", cancelled: "已停止", expired: "已过期", deleted: "已删除",
    }[next];
    statusBadge.className = "task-status " + next;
    stop.hidden = !ACTIVE_STATES.has(next);
    close.hidden = !(currentTask && TERMINAL_STATES.has(next));
    remove.hidden = !(currentTask && TERMINAL_STATES.has(next));
    retry.hidden = !(next === "error" || next === "cancelled" || next === "expired" || next === "deleted");
    retry.textContent = currentTask
      ? "如需重试，请先关闭此任务，再重新选择原文件并发起新任务。"
      : "如需重试，请重新选择原文件并发起新任务。";
    start.disabled = !fileInput.files.length || currentTask !== null || next === "uploading";
  }

  function setProgress(value, label) {
    const percent = Math.max(0, Math.min(100, Number(value) || 0));
    progressBar.style.width = percent + "%";
    percentText.textContent = Math.round(percent) + "%";
    if (label) stageText.textContent = label;
  }

  function markStages(stage, terminal) {
    const index = STAGES.indexOf(stage);
    stageItems.forEach(function (item, i) {
      item.classList.toggle("complete", terminal === "done" || (index >= 0 && i < index));
      item.classList.toggle("active", terminal !== "done" && i === index);
    });
  }

  function selectedOverrideLabel(value) {
    const option = Array.from(override.options).find(function (item) { return item.value === value; });
    return option ? option.textContent : "手动指定专业";
  }

  function present(value) {
    return value === 0 || (value !== null && value !== undefined && value !== "");
  }

  function summaryValue(reportSummary, key) {
    return Object.prototype.hasOwnProperty.call(reportSummary, key) ? String(reportSummary[key]) : "—";
  }

  function renderSummary(result) {
    const data = result && typeof result === "object" ? result : {};
    const counts = data.report_summary && typeof data.report_summary === "object" ? data.report_summary : {};
    const domain = data.domain && typeof data.domain === "object" ? data.domain : {};
    const disciplines = Array.isArray(domain.disciplines)
      ? domain.disciplines.filter(function (value) { return typeof value === "string"; }) : [];
    let domainText = "—";
    if (data.domain_override) {
      domainText = "手动指定：" + selectedOverrideLabel(data.domain_override);
    } else if (disciplines.length) {
      domainText = "自动识别：" + disciplines.join("、");
      if (present(domain.document_type)) domainText += " / " + domain.document_type;
    }
    document.getElementById("summary-domain").textContent = domainText;
    document.getElementById("summary-translated").textContent = summaryValue(counts, "translated_cells");
    document.getElementById("summary-formulas").textContent = summaryValue(counts, "skipped_formula_cells");
    document.getElementById("summary-skipped").textContent = summaryValue(counts, "skipped_cells");
    document.getElementById("summary-protected").textContent = summaryValue(counts, "protected_token_count");
    document.getElementById("summary-low-confidence").textContent = summaryValue(counts, "low_confidence_cell_count");
    document.getElementById("summary-failed").textContent = summaryValue(counts, "failed_cells");
    let expiry = "—";
    if (present(data.expires_at)) {
      const date = new Date(data.expires_at);
      if (!Number.isNaN(date.getTime())) expiry = date.toLocaleString();
    }
    document.getElementById("summary-expiry").textContent = expiry;
    summary.hidden = false;

    const low = Object.prototype.hasOwnProperty.call(counts, "low_confidence_cell_count")
      ? Number(counts.low_confidence_cell_count) : null;
    const failed = Object.prototype.hasOwnProperty.call(counts, "failed_cells")
      ? Number(counts.failed_cells) : null;
    const messages = [];
    if (low > 0) messages.push("有 " + low + " 个低置信项需要人工核对");
    if (failed > 0) messages.push("有 " + failed + " 个单元格翻译失败");
    warning.textContent = messages.length ? messages.join("；") + "。请下载质量报告查看详情。" : "";
    warning.hidden = messages.length === 0;
  }

  function showError(message) {
    errorBox.textContent = typeof message === "string" && message ? message : "操作失败，请稍后重试";
    errorBox.hidden = false;
  }

  function resetMessages() {
    errorBox.textContent = "";
    errorBox.hidden = true;
    warning.textContent = "";
    warning.hidden = true;
  }

  function safeDetail(payload, fallback) {
    return payload && typeof payload.detail === "string" ? payload.detail : fallback;
  }

  function parseJson(text) {
    try { return JSON.parse(text); } catch (_) { return {}; }
  }

  function reflectFile() {
    const file = fileInput.files[0];
    const valid = !!file && file.name.toLowerCase().endsWith(".xlsx");
    drop.classList.toggle("has-file", valid);
    uploadIcon.textContent = valid ? "✓" : "⬆";
    dropText.textContent = valid ? file.name : defaultDropText;
    filename.textContent = file && !valid
      ? "仅支持 .xlsx 文件，请重新选择。" : (valid ? "文件已就绪，可开始翻译。" : "");
    start.disabled = !valid || currentTask !== null || state === "uploading";
  }

  ["dragenter", "dragover"].forEach(function (name) {
    drop.addEventListener(name, function (event) { event.preventDefault(); drop.classList.add("drag"); });
  });
  ["dragleave", "dragend", "drop"].forEach(function (name) {
    drop.addEventListener(name, function (event) { event.preventDefault(); drop.classList.remove("drag"); });
  });
  drop.addEventListener("drop", function (event) {
    if (event.dataTransfer.files && event.dataTransfer.files.length) {
      fileInput.files = event.dataTransfer.files;
      reflectFile();
    }
  });
  drop.addEventListener("keydown", function (event) {
    if (event.key === "Enter" || event.key === " ") {
      event.preventDefault();
      fileInput.click();
    }
  });
  fileInput.addEventListener("change", reflectFile);

  function handleAuthExpired() {
    invalidatePolling();
    setState("error");
    setProgress(0, "登录已过期");
    showError("登录已过期，即将返回登录页面。重新登录后可继续查看任务。");
    clearTimeout(redirectTimer);
    redirectTimer = setTimeout(function () { window.location.assign("/login"); }, 900);
  }

  function schedulePoll(id, capturedGeneration, immediate) {
    if (!isCurrent(id, capturedGeneration) || pollTimer || pollController) return;
    const normal = document.hidden ? 6000 : 1200;
    const delay = immediate ? 0 : Math.min(15000, normal * Math.pow(1.7, pollFailures));
    pollTimer = setTimeout(function () {
      pollTimer = null;
      pollTask(id, capturedGeneration);
    }, delay);
  }

  function renderTask(task) {
    if (!task || !STATES.has(task.status)) {
      setState("error");
      showError("任务返回了无法识别的状态。请保留任务并联系管理员核查。");
      return false;
    }
    resetMessages();
    setState(task.status);
    taskPanel.hidden = false;
    taskTitle.textContent = task.status === "done" ? "翻译已完成" : "工程 Excel 翻译";
    const stage = typeof task.stage === "string" ? task.stage : "处理中…";
    const index = STAGES.indexOf(stage);
    const within = Number(task.percent) || 0;
    let overall = index >= 0 ? ((index + within / 100) / STAGES.length) * 100 : 0;
    if (task.status === "done") overall = 100;
    markStages(stage, task.status);
    setProgress(overall, stage);
    if (task.status === "done") {
      renderSummary(task.result);
      download.href = API + "/tasks/" + encodeURIComponent(currentTask) + "/download";
      report.href = API + "/tasks/" + encodeURIComponent(currentTask) + "/report";
      download.hidden = false;
      report.hidden = false;
    } else {
      download.hidden = true;
      report.hidden = true;
      summary.hidden = true;
      if (task.status === "error") {
        showError(typeof task.error === "string" && task.error
          ? task.error : "翻译失败。关闭此任务后可重新上传。");
      }
    }
    return ACTIVE_STATES.has(task.status);
  }

  async function pollTask(id, capturedGeneration) {
    if (!isCurrent(id, capturedGeneration) || pollController) return;
    const controller = new AbortController();
    pollController = controller;
    let shouldContinue = false;
    try {
      const response = await fetch(API + "/tasks/" + encodeURIComponent(id), {
        credentials: "same-origin", signal: controller.signal,
      });
      if (!isCurrent(id, capturedGeneration)) return;
      if (response.status === 401 || response.status === 403) {
        handleAuthExpired();
        return;
      }
      if (response.status === 404) {
        invalidatePolling();
        clearSavedTask();
        currentTask = null;
        setState("expired");
        markStages("", "");
        setProgress(0, "任务已删除或到期清理");
        showError("该任务已删除或超过保存期限。正在检查是否有其他进行中的任务。");
        recoverLatestActive(true);
        return;
      }
      if (!response.ok) {
        const payload = await response.json().catch(function () { return {}; });
        if (!isCurrent(id, capturedGeneration)) return;
        pollFailures += 1;
        showError(safeDetail(payload, "读取任务状态失败，正在重试"));
        shouldContinue = true;
        return;
      }
      const task = await response.json();
      if (!isCurrent(id, capturedGeneration)) return;
      pollFailures = 0;
      shouldContinue = renderTask(task);
    } catch (error) {
      if (error && error.name === "AbortError") return;
      if (!isCurrent(id, capturedGeneration)) return;
      pollFailures += 1;
      stageText.textContent = "网络暂时不可用，正在重试…";
      shouldContinue = true;
    } finally {
      if (pollController === controller) pollController = null;
      if (shouldContinue && isCurrent(id, capturedGeneration)) {
        schedulePoll(id, capturedGeneration, false);
      }
    }
  }

  async function recoverLatestActive(preserveMessage) {
    if (disposed || currentTask || recovering || pollController) return;
    recovering = true;
    const capturedGeneration = taskGate.generation;
    const controller = new AbortController();
    pollController = controller;
    try {
      const response = await fetch(API + "/tasks", {
        credentials: "same-origin", signal: controller.signal,
      });
      if (disposed || taskGate.generation !== capturedGeneration || currentTask) return;
      if (response.status === 401 || response.status === 403) {
        handleAuthExpired();
        return;
      }
      if (!response.ok) {
        if (!preserveMessage) showError("暂时无法恢复进行中的任务，可稍后刷新页面。");
        return;
      }
      const payload = await response.json();
      if (disposed || taskGate.generation !== capturedGeneration || currentTask) return;
      const tasks = payload && Array.isArray(payload.tasks) ? payload.tasks : [];
      const task = tasks.find(function (item) { return item && ACTIVE_STATES.has(item.status); });
      if (!task || !TASK_ID.test(task.id)) {
        if (!preserveMessage) setState("idle");
        return;
      }
      const result = task.result && typeof task.result === "object" ? task.result : {};
      const restoredName = typeof result.original_filename === "string" ? result.original_filename : "";
      const selectedGeneration = selectTask(task.id, restoredName);
      saveTask(task.id, restoredName);
      taskPanel.hidden = false;
      const active = renderTask(task);
      if (active) schedulePoll(task.id, selectedGeneration, false);
    } catch (error) {
      if (!error || error.name !== "AbortError") {
        if (!preserveMessage && !disposed && taskGate.generation === capturedGeneration) {
          showError("网络暂时不可用，无法恢复进行中的任务。");
        }
      }
    } finally {
      if (pollController === controller) pollController = null;
      recovering = false;
    }
  }

  function schedulePendingRecovery(marker) {
    if (disposed || currentTask || pendingTimer || pendingAttempts >= PENDING_MAX_ATTEMPTS) {
      if (!disposed && !currentTask && pendingAttempts >= PENDING_MAX_ATTEMPTS) {
        clearPendingUpload();
        taskPanel.hidden = false;
        setState("error");
        setProgress(0, "未找到刚才的上传任务");
        showError("在限定时间内未找到刚才的上传任务，请重新选择原文件上传。");
      }
      return;
    }
    const delay = Math.min(10000, 800 * Math.pow(1.8, pendingAttempts));
    pendingAttempts += 1;
    pendingTimer = setTimeout(function () {
      pendingTimer = null;
      recoverPendingUpload(marker);
    }, delay);
  }

  async function recoverPendingUpload(marker) {
    if (disposed || currentTask || recovering || pollController) return;
    const currentMarker = pendingUpload();
    if (!currentMarker || currentMarker.filename !== marker.filename
        || currentMarker.started_at !== marker.started_at) return;
    taskPanel.hidden = false;
    setState("uploading");
    setProgress(0, "正在查找刚才的上传任务…");
    recovering = true;
    const capturedGeneration = taskGate.generation;
    const controller = new AbortController();
    pollController = controller;
    try {
      const response = await fetch(API + "/tasks", {
        credentials: "same-origin", signal: controller.signal,
      });
      if (disposed || taskGate.generation !== capturedGeneration || currentTask) return;
      if (response.status === 401 || response.status === 403) {
        handleAuthExpired();
        return;
      }
      if (!response.ok) {
        schedulePendingRecovery(marker);
        return;
      }
      const payload = await response.json();
      if (disposed || taskGate.generation !== capturedGeneration || currentTask) return;
      const tasks = payload && Array.isArray(payload.tasks) ? payload.tasks : [];
      const task = PendingUploadRecovery.candidate(tasks, marker);
      if (!task || !TASK_ID.test(task.id)) {
        schedulePendingRecovery(marker);
        return;
      }
      const result = task.result && typeof task.result === "object" ? task.result : {};
      const restoredName = typeof result.original_filename === "string" ? result.original_filename : marker.filename;
      const selectedGeneration = selectTask(task.id, restoredName);
      clearPendingUpload();
      saveTask(task.id, restoredName);
      const active = renderTask(task);
      if (active) schedulePoll(task.id, selectedGeneration, false);
    } catch (error) {
      if (!error || error.name !== "AbortError") schedulePendingRecovery(marker);
    } finally {
      if (pollController === controller) pollController = null;
      recovering = false;
    }
  }

  function uploadFile() {
    const file = fileInput.files[0];
    if (!file || !file.name.toLowerCase().endsWith(".xlsx") || currentTask || state === "uploading") return;
    invalidatePolling();
    const uploadGeneration = taskGate.generation;
    resetMessages();
    summary.hidden = true;
    download.hidden = true;
    report.hidden = true;
    currentFilename = file.name;
    taskFilename.textContent = file.name;
    taskTitle.textContent = "上传工程 Excel";
    taskPanel.hidden = false;
    setState("uploading");
    markStages("", "");
    setProgress(0, "正在上传，上传完成前请勿关闭页面…");

    const body = new FormData();
    body.append("file", file);
    if (override.value) body.append("domain_override", override.value);
    const pending = savePendingUpload(file.name);
    const xhr = new XMLHttpRequest();
    xhr.open("POST", API);
    xhr.upload.addEventListener("progress", function (event) {
      if (!disposed && taskGate.generation === uploadGeneration && event.lengthComputable) {
        setProgress((event.loaded / event.total) * 5, "正在上传，上传完成前请勿关闭页面…");
      }
    });
    xhr.addEventListener("load", function () {
      if (disposed || taskGate.generation !== uploadGeneration) return;
      const payload = parseJson(xhr.responseText);
      if (PendingUploadRecovery.clearOnHttpStatus(xhr.status)) clearPendingUpload();
      if (xhr.status === 401 || xhr.status === 403) {
        handleAuthExpired();
        return;
      }
      if (xhr.status < 200 || xhr.status >= 300) {
        setState("error");
        showError(safeDetail(payload, "上传失败，请检查文件后重试。"));
        if (xhr.status >= 500) recoverPendingUpload(pending);
        return;
      }
      if (!TASK_ID.test(payload.task_id)) {
        setState("error");
        showError("上传响应不完整，正在查找服务端可能已创建的任务。");
        recoverPendingUpload(pending);
        return;
      }
      const selectedGeneration = selectTask(payload.task_id, currentFilename);
      clearPendingUpload();
      saveTask(payload.task_id, currentFilename);
      const active = renderTask(payload.task);
      if (active) schedulePoll(payload.task_id, selectedGeneration, false);
    });
    xhr.addEventListener("error", function () {
      if (disposed || taskGate.generation !== uploadGeneration) return;
      setState("error");
      showError("上传连接中断。服务端可能已经收到文件，重新进入此页面后会自动查找进行中的任务。");
      recoverPendingUpload(pending);
    });
    xhr.send(body);
  }

  start.addEventListener("click", uploadFile);

  stop.addEventListener("click", async function () {
    if (!currentTask || !ACTIVE_STATES.has(state)) return;
    invalidatePolling();
    const id = currentTask;
    const capturedGeneration = taskGate.generation;
    stop.disabled = true;
    stageText.textContent = "正在停止…";
    try {
      const response = await fetch(API + "/tasks/" + encodeURIComponent(id) + "/cancel", {
        method: "POST", credentials: "same-origin",
      });
      if (!isCurrent(id, capturedGeneration)) return;
      if (response.status === 401 || response.status === 403) {
        handleAuthExpired();
        return;
      }
      const payload = await response.json().catch(function () { return {}; });
      if (!isCurrent(id, capturedGeneration)) return;
      if (!response.ok) {
        showError(safeDetail(payload, "停止任务失败，正在继续查询任务状态。"));
        schedulePoll(id, capturedGeneration, false);
      } else {
        const active = renderTask(payload);
        if (active) schedulePoll(id, capturedGeneration, false);
      }
    } catch (_) {
      if (!isCurrent(id, capturedGeneration)) return;
      showError("网络错误，停止请求状态未知，正在继续查询任务状态。");
      schedulePoll(id, capturedGeneration, false);
    } finally {
      if (isCurrent(id, capturedGeneration)) stop.disabled = false;
    }
  });

  remove.addEventListener("click", async function () {
    if (!currentTask || !TERMINAL_STATES.has(state)
        || !window.confirm("确定删除平台上的原文件、译文和质量报告吗？此操作不可恢复。")) return;
    invalidatePolling();
    const id = currentTask;
    const capturedGeneration = taskGate.generation;
    remove.disabled = true;
    try {
      const response = await fetch(API + "/tasks/" + encodeURIComponent(id), {
        method: "DELETE", credentials: "same-origin",
      });
      if (!isCurrent(id, capturedGeneration)) return;
      if (response.status === 401 || response.status === 403) {
        handleAuthExpired();
        return;
      }
      const payload = await response.json().catch(function () { return {}; });
      if (!isCurrent(id, capturedGeneration)) return;
      if (!response.ok) {
        showError(safeDetail(payload, "删除失败，平台文件仍然保留。"));
        return;
      }
      invalidatePolling();
      clearSavedTask();
      clearPendingUpload();
      currentTask = null;
      download.hidden = true;
      report.hidden = true;
      summary.hidden = true;
      setState("deleted");
      setProgress(0, "平台文件已删除");
    } catch (_) {
      if (isCurrent(id, capturedGeneration)) showError("网络错误，删除失败，平台文件仍然保留。");
    } finally {
      if (isCurrent(id, capturedGeneration)) remove.disabled = false;
    }
  });

  close.addEventListener("click", function () {
    if (!currentTask || !TERMINAL_STATES.has(state)) return;
    invalidatePolling();
    clearSavedTask();
    clearPendingUpload();
    currentTask = null;
    currentFilename = "";
    taskPanel.hidden = true;
    setState("idle");
    reflectFile();
  });

  document.addEventListener("visibilitychange", function () {
    if (currentTask && ACTIVE_STATES.has(state) && !pollTimer && !pollController) {
      schedulePoll(currentTask, taskGate.generation, true);
    }
  });
  window.addEventListener("beforeunload", function () {
    disposed = true;
    invalidatePolling();
    clearTimeout(redirectTimer);
  });

  const saved = savedTask();
  if (saved) {
    const restoredGeneration = selectTask(saved.id, saved.filename || "");
    taskPanel.hidden = false;
    setState("queued");
    setProgress(0, "正在恢复任务状态…");
    schedulePoll(saved.id, restoredGeneration, true);
  } else {
    setState("idle");
    const pending = pendingUpload();
    if (pending) recoverPendingUpload(pending);
    else recoverLatestActive(false);
  }
})();
