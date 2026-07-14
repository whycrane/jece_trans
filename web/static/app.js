/* 上传 / 进度轮询 / 停止 / 最近任务 / 跨页续跑 —— 两模块共用，按 data-kind 区分 */
(function () {
  const VARIANT_LABEL = {
    result: "下载译文 Excel", translated: "⤓ 下载中文 Word", pure: "⤓ 纯中文 PDF", bilingual: "⤓ 并排对照 PDF",
    images: "⤓ 翻译图片 ZIP",
    viewer: "🖼 打开原版式对照", reader: "📖 打开对照阅读",
  };
  const OPEN_PATH = { viewer: "view", reader: "read" };  // 这两个是打开页面，不是下载
  const RING_C = 326.7;            // 2π·52，与 app.css 一致
  const ACTIVE_KEY = "activeJobs"; // 进行中任务（跨页/刷新续跑）

  const card = document.querySelector("section.card[data-kind]");
  if (!card) { renderRecent(); return; }

  const kind   = card.dataset.kind;
  const input  = card.querySelector("input[type=file]");
  const fname  = card.querySelector(".fname");
  const btn    = card.querySelector(".btn");
  const drop   = card.querySelector(".drop");
  const upIc   = drop.querySelector(".up-ic");
  const dropText = drop.querySelector(".drop-text");
  const DROP_DEFAULT = dropText.textContent;
  const pdfModes = card.querySelector("[data-pdf-modes]");
  const docxModeNote = card.querySelector("[data-docx-mode-note]");
  let isDocx = false;

  const prog   = card.querySelector(".progress");
  const ringBar = prog.querySelector(".ring-bar");
  const pctEl  = prog.querySelector(".pct");
  const subEl  = prog.querySelector(".sub");
  const stage  = prog.querySelector(".stage");
  const stopBtn = prog.querySelector(".stop");
  const dl     = card.querySelector(".dl");

  let boundJob = null;   // 当前在进度环里展示的任务
  let boundName = "";
  let startTs = 0;       // 任务开始时间，用于「已用时长」
  function elapsedStr() {
    if (!startTs) return "";
    return " · 已用 " + Math.round((Date.now() - startTs) / 1000) + "s";
  }

  // ---- 选择 / 拖拽 ----
  function reflectFile() {
    const f = input.files[0];
    isDocx = kind === "document" && !!f && f.name.toLowerCase().endsWith(".docx");
    if (pdfModes) pdfModes.hidden = isDocx;
    if (docxModeNote) docxModeNote.hidden = !isDocx;
    drop.classList.toggle("has-file", !!f);
    upIc.textContent = f ? "✓" : "⬆";
    dropText.textContent = f ? f.name : DROP_DEFAULT;
    fname.textContent = f ? "已就绪，点击下方「开始翻译」（可再次点击此处更换文件）" : "";
    btn.disabled = !f || !!boundJob;
  }
  input.addEventListener("change", reflectFile);
  ["dragenter", "dragover"].forEach(ev =>
    drop.addEventListener(ev, e => { e.preventDefault(); drop.classList.add("drag"); }));
  ["dragleave", "dragend", "drop"].forEach(ev =>
    drop.addEventListener(ev, e => { e.preventDefault(); drop.classList.remove("drag"); }));
  drop.addEventListener("drop", e => {
    const files = e.dataTransfer.files;
    if (files && files.length) { input.files = files; input.dispatchEvent(new Event("change")); }
  });

  // ---- 进度环 ----
  function setRing(pct) {
    ringBar.style.strokeDashoffset = RING_C * (1 - Math.max(0, Math.min(100, pct)) / 100);
    pctEl.textContent = Math.round(pct) + "%";
  }
  function setState(cls) { prog.className = "progress show" + (cls ? " " + cls : ""); }

  // ---- 开始 ----
  btn.addEventListener("click", async () => {
    if (!input.files[0] || boundJob) return;
    const name = input.files[0].name;
    btn.disabled = true; dl.innerHTML = "";
    setState("indet"); pctEl.textContent = ""; subEl.textContent = ""; stage.textContent = "上传中…";
    stopBtn.hidden = false; stopBtn.disabled = false;

    const fd = new FormData();
    fd.append("file", input.files[0]);
    let url = "/api/excel";
    if (kind === "document") {
      url = "/api/document";
      if (isDocx) {
        fd.append("mode", "reader");
      } else {
        const picked = card.querySelectorAll("input[name=mode]:checked");
        if (!picked.length) { return fail("请至少勾选一种产出方式"); }
        picked.forEach(c => fd.append("mode", c.value));
      }
    }
    let res;
    try { res = await fetch(url, { method: "POST", body: fd }); }
    catch { return fail("网络错误，上传失败"); }
    if (!res.ok) { const e = await res.json().catch(() => ({})); return fail(e.detail || "上传失败"); }
    const { job_id } = await res.json();
    boundJob = job_id; boundName = name; startTs = Date.now();
    setActive(job_id, { kind, filename: name, ts: startTs });
    stage.textContent = "解析中…";
    poll(job_id, true);
  });

  // ---- 停止 ----
  stopBtn.addEventListener("click", async () => {
    if (!boundJob) return;
    stopBtn.disabled = true; stage.textContent = "正在停止…";
    try { await fetch(`/api/jobs/${boundJob}/cancel`, { method: "POST" }); } catch {}
  });

  // ---- 轮询（bound=是否驱动可见进度环）----
  async function poll(id, bound) {
    if (bound && boundJob !== id) return;   // 已被更新的任务取代
    let res;
    try { res = await fetch("/api/jobs/" + id); }
    catch { return setTimeout(() => poll(id, bound), 1500); }
    if (res.status === 404) { clearActive(id); if (bound) finishBound(); return; }
    const j = await res.json();

    if (j.status === "running") {
      if (bound) {
        const label = (j.stage || "处理中…") + elapsedStr();
        if (j.total > 0) {
          prog.classList.remove("indet"); setRing(j.percent);
          stage.textContent = label; subEl.textContent = `${j.done}/${j.total}`;
        } else {
          setState("indet"); stage.textContent = label; subEl.textContent = "";
        }
      }
      return setTimeout(() => poll(id, bound), 1000);
    }

    // 终态
    clearActive(id);
    if (j.status === "done") {
      saveRecent({ id, kind: j.kind, filename: activeName(id, j), variants: j.variants, ts: Date.now() });
    }
    if (!bound) return;
    if (j.status === "cancelled") {
      prog.classList.remove("indet"); setState("stopped");
      setRing(j.percent || 0); pctEl.textContent = "停止"; subEl.textContent = "";
      stage.textContent = "已停止，可重新开始"; return finishBound();
    }
    if (j.status === "error") return fail("失败：" + (j.error || "未知错误"));

    // done（可见）
    prog.classList.remove("indet"); setState("done"); setRing(100); subEl.textContent = "";
    const used = elapsedStr();
    const s = j.stats || {};
    if (s.failed) {
      const rows = (s.failed_rows || []).slice(0, 30).join(", ");
      stage.textContent = `完成 · 共 ${s.total} 条，成功 ${s.translated}，失败 ${s.failed}`
        + (rows ? `（标黄：${rows}${s.failed > 30 ? " …" : ""}）` : "") + used;
    } else {
      stage.textContent = `完成 · 共 ${s.total ?? j.total} 条` + used;
    }
    j.variants.forEach(v => dl.appendChild(makeLink(id, v)));
    finishBound();
  }

  function finishBound() {
    stopBtn.hidden = true; boundJob = null; startTs = 0;
    btn.disabled = !(input.files && input.files[0]);
  }
  function fail(msg) {
    if (boundJob) clearActive(boundJob);
    prog.classList.remove("indet"); setState("fail");
    pctEl.textContent = "×"; subEl.textContent = ""; stage.textContent = msg;
    finishBound();
  }
  function activeName(id, j) {
    const m = readActive()[id];
    return (m && m.filename) || (id === boundJob ? boundName : "") || j.filename || "(文件)";
  }

  // ---- 进行中任务：localStorage 续跑 ----
  function readActive() { try { return JSON.parse(localStorage.getItem(ACTIVE_KEY) || "{}"); } catch { return {}; } }
  function writeActive(m) { localStorage.setItem(ACTIVE_KEY, JSON.stringify(m)); }
  function setActive(id, meta) { const m = readActive(); m[id] = meta; writeActive(m); }
  function clearActive(id) { const m = readActive(); if (m[id]) { delete m[id]; writeActive(m); } }

  // 进入页面：恢复进行中任务（本模块的接到进度环，其它模块的静默跟到完成写入最近任务）
  function resume() {
    const m = readActive();
    Object.keys(m).forEach(id => {
      const meta = m[id] || {};
      if (meta.kind === kind && !boundJob) {
        boundJob = id; boundName = meta.filename || ""; startTs = meta.ts || Date.now();
        btn.disabled = true; dl.innerHTML = "";
        setState("indet"); pctEl.textContent = ""; subEl.textContent = "";
        stage.textContent = "恢复进度…"; stopBtn.hidden = false; stopBtn.disabled = false;
        poll(id, true);
      } else {
        poll(id, false);
      }
    });
  }

  // ---- 最近任务 ----
  function makeLink(id, v) {
    const a = document.createElement("a");
    if (OPEN_PATH[v]) {                         // 打开查看/阅读页（新标签），不是下载
      a.href = `/${OPEN_PATH[v]}/${id}`; a.target = "_blank"; a.className = "view";
      a.textContent = VARIANT_LABEL[v];
      return a;
    }
    a.href = `/api/download/${id}/${v}`;
    a.textContent = VARIANT_LABEL[v] || v;
    return a;
  }
  function readRecent() { try { return JSON.parse(localStorage.getItem("recentJobs") || "[]"); } catch { return []; } }
  function saveRecent(item) {
    const list = [item, ...readRecent().filter(x => x.id !== item.id)].slice(0, 20);
    localStorage.setItem("recentJobs", JSON.stringify(list));
    renderRecent();
  }
  function renderRecent() {
    const wrap = document.getElementById("recent");
    if (!wrap) return;
    const k = wrap.dataset.kind;
    const list = readRecent().filter(it => it.kind === k).slice(0, 8);
    const ul = wrap.querySelector("ul");
    ul.innerHTML = "";
    if (!list.length) { wrap.style.display = "none"; return; }
    wrap.style.display = "block";
    list.forEach(it => {
      const li = document.createElement("li");
      const f = document.createElement("span");
      f.className = "rf";
      f.textContent = (it.kind === "excel" ? "📊 " : "📄 ") + (it.filename || "(文件)");
      li.appendChild(f);
      const d = document.createElement("span"); d.className = "dl";
      (it.variants || []).forEach(v => d.appendChild(makeLink(it.id, v)));
      li.appendChild(d);
      const t = document.createElement("span");
      t.className = "rt";
      t.textContent = new Date(it.ts).toLocaleString();
      li.appendChild(t);
      ul.appendChild(li);
    });
  }

  renderRecent();
  resume();
})();
