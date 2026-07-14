/* 持久工程 Excel 任务：使用独立的工程工作簿接口。 */
(function () {
  "use strict";

  const root = document.getElementById("engineering-excel-app");
  if (!root) return;

  const API = "/api/engineering-excel";
  const STAGES = ["解析工作簿", "识别专业场景", "规划术语", "翻译", "一致性复核", "生成文件", "版式检查"];
  const STATES = new Set(["idle", "uploading", "queued", "running", "done", "error", "cancelled", "expired", "deleted"]);
  const TASK_ID = /^[a-f0-9]{32}$/;
  const storageKey = "jcec:engineering-excel:" + root.dataset.userKey + ":current-task";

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
  let pollTimer = null;
  let pollFailures = 0;
  let activeUpload = null;
  let disposed = false;

  function savedTask() {
    try {
      const value = JSON.parse(localStorage.getItem(storageKey) || "null");
      return value && TASK_ID.test(value.id) ? value : null;
    } catch (_) {
      return null;
    }
  }

  function saveTask(id, name) {
    try { localStorage.setItem(storageKey, JSON.stringify({ id: id, filename: name || "" })); } catch (_) {}
  }

  function clearSavedTask() {
    try { localStorage.removeItem(storageKey); } catch (_) {}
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
    stop.hidden = !(next === "queued" || next === "running" || next === "uploading");
    close.hidden = next !== "done";
    remove.hidden = !currentTask || !["done", "error", "cancelled"].includes(next);
    retry.hidden = !["error", "cancelled", "expired", "deleted"].includes(next);
    start.disabled = !fileInput.files.length || ["uploading", "queued", "running"].includes(next);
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
    const disciplines = Array.isArray(domain.disciplines) ? domain.disciplines.filter(function (v) { return typeof v === "string"; }) : [];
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

    const low = Object.prototype.hasOwnProperty.call(counts, "low_confidence_cell_count") ? Number(counts.low_confidence_cell_count) : null;
    const failed = Object.prototype.hasOwnProperty.call(counts, "failed_cells") ? Number(counts.failed_cells) : null;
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
    filename.textContent = file && !valid ? "仅支持 .xlsx 文件，请重新选择。" : (valid ? "文件已就绪，可开始翻译。" : "");
    start.disabled = !valid || ["uploading", "queued", "running"].includes(state);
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

  function schedulePoll() {
    if (disposed || !currentTask) return;
    clearTimeout(pollTimer);
    const normal = document.hidden ? 6000 : 1200;
    const delay = Math.min(15000, normal * Math.pow(1.7, pollFailures));
    pollTimer = setTimeout(pollTask, delay);
  }

  async function pollTask() {
    if (disposed || !currentTask) return;
    let response;
    try {
      response = await fetch(API + "/tasks/" + encodeURIComponent(currentTask), { credentials: "same-origin" });
    } catch (_) {
      pollFailures += 1;
      stageText.textContent = "网络暂时不可用，正在重试…";
      schedulePoll();
      return;
    }
    if (response.status === 404) {
      clearSavedTask();
      currentTask = null;
      setState("expired");
      markStages("", "");
      setProgress(0, "任务已删除或到期清理");
      showError("该任务已删除或超过保存期限，请重新上传原文件。");
      return;
    }
    if (!response.ok) {
      pollFailures += 1;
      const payload = await response.json().catch(function () { return {}; });
      showError(safeDetail(payload, "读取任务状态失败，正在重试"));
      schedulePoll();
      return;
    }
    pollFailures = 0;
    renderTask(await response.json());
  }

  function renderTask(task) {
    if (!task || !STATES.has(task.status)) {
      setState("error");
      clearSavedTask();
      showError("任务返回了无法识别的状态，请重新上传。");
      return;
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
    if (task.status === "queued" || task.status === "running") {
      schedulePoll();
      return;
    }
    clearTimeout(pollTimer);
    if (task.status === "done") {
      renderSummary(task.result);
      download.href = API + "/tasks/" + encodeURIComponent(currentTask) + "/download";
      report.href = API + "/tasks/" + encodeURIComponent(currentTask) + "/report";
      download.hidden = false;
      report.hidden = false;
      return;
    }
    clearSavedTask();
    if (task.status === "error") showError(typeof task.error === "string" && task.error ? task.error : "翻译失败，请重新上传后重试。");
  }

  function uploadFile() {
    const file = fileInput.files[0];
    if (!file || !file.name.toLowerCase().endsWith(".xlsx") || ["uploading", "queued", "running"].includes(state)) return;
    resetMessages();
    summary.hidden = true;
    download.hidden = true;
    report.hidden = true;
    currentTask = null;
    currentFilename = file.name;
    taskFilename.textContent = file.name;
    taskTitle.textContent = "上传工程 Excel";
    taskPanel.hidden = false;
    setState("uploading");
    markStages("", "");
    setProgress(0, "正在上传…");

    const body = new FormData();
    body.append("file", file);
    if (override.value) body.append("domain_override", override.value);
    const xhr = new XMLHttpRequest();
    activeUpload = xhr;
    xhr.open("POST", API);
    xhr.upload.addEventListener("progress", function (event) {
      if (event.lengthComputable) setProgress((event.loaded / event.total) * 5, "正在上传…");
    });
    xhr.addEventListener("load", function () {
      activeUpload = null;
      const payload = parseJson(xhr.responseText);
      if (xhr.status < 200 || xhr.status >= 300) {
        setState("error");
        showError(safeDetail(payload, "上传失败，请检查文件后重试。"));
        return;
      }
      const id = payload.task_id;
      if (!TASK_ID.test(id)) {
        setState("error");
        showError("服务返回的任务编号无效，请联系管理员。");
        return;
      }
      currentTask = id;
      saveTask(id, currentFilename);
      setState("queued");
      setProgress(0, "排队中…");
      renderTask(payload.task);
    });
    xhr.addEventListener("error", function () {
      activeUpload = null;
      setState("error");
      showError("网络错误，上传失败，请稍后重试。");
    });
    xhr.addEventListener("abort", function () {
      activeUpload = null;
      setState("cancelled");
      setProgress(0, "上传已停止");
    });
    xhr.send(body);
  }

  start.addEventListener("click", uploadFile);

  stop.addEventListener("click", async function () {
    stop.disabled = true;
    if (state === "uploading" && activeUpload) {
      activeUpload.abort();
      stop.disabled = false;
      return;
    }
    if (!currentTask) return;
    stageText.textContent = "正在停止…";
    try {
      const response = await fetch(API + "/tasks/" + encodeURIComponent(currentTask) + "/cancel", {
        method: "POST", credentials: "same-origin",
      });
      const payload = await response.json().catch(function () { return {}; });
      if (!response.ok) showError(safeDetail(payload, "停止任务失败，请稍后重试。"));
      else renderTask(payload);
    } catch (_) {
      showError("网络错误，停止请求未能送达。");
    } finally {
      stop.disabled = false;
    }
  });

  remove.addEventListener("click", async function () {
    if (!currentTask || !window.confirm("确定删除平台上的原文件、译文和质量报告吗？此操作不可恢复。")) return;
    remove.disabled = true;
    try {
      const response = await fetch(API + "/tasks/" + encodeURIComponent(currentTask), {
        method: "DELETE", credentials: "same-origin",
      });
      const payload = await response.json().catch(function () { return {}; });
      if (!response.ok) {
        showError(safeDetail(payload, "删除失败，平台文件仍然保留。"));
        return;
      }
      clearSavedTask();
      currentTask = null;
      download.hidden = true;
      report.hidden = true;
      summary.hidden = true;
      setState("deleted");
      setProgress(0, "平台文件已删除");
    } catch (_) {
      showError("网络错误，删除失败，平台文件仍然保留。");
    } finally {
      remove.disabled = false;
    }
  });

  close.addEventListener("click", function () {
    clearSavedTask();
    currentTask = null;
    taskPanel.hidden = true;
    setState("idle");
  });

  document.addEventListener("visibilitychange", function () {
    if (currentTask && (state === "queued" || state === "running")) schedulePoll();
  });
  window.addEventListener("beforeunload", function () {
    disposed = true;
    clearTimeout(pollTimer);
  });

  const saved = savedTask();
  if (saved) {
    currentTask = saved.id;
    currentFilename = saved.filename || "";
    taskFilename.textContent = currentFilename;
    taskPanel.hidden = false;
    setState("queued");
    setProgress(0, "正在恢复任务状态…");
    pollTask();
  } else {
    setState("idle");
  }
})();
