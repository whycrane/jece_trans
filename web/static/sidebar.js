/* 侧边栏「进行中任务」全局提示：跨页常驻，读 localStorage 并轮询，完成则落入最近任务 */
(function () {
  const ACTIVE = "activeJobs", RECENT = "recentJobs";
  const wrap = document.getElementById("side-busy");
  const listEl = document.getElementById("busy-list");
  const nEl = document.getElementById("busy-n");
  if (!wrap) return;

  const readActive = () => { try { return JSON.parse(localStorage.getItem(ACTIVE) || "{}"); } catch { return {}; } };
  const writeActive = m => localStorage.setItem(ACTIVE, JSON.stringify(m));
  const readRecent = () => { try { return JSON.parse(localStorage.getItem(RECENT) || "[]"); } catch { return []; } };
  function saveRecent(item) {
    const l = [item, ...readRecent().filter(x => x.id !== item.id)].slice(0, 20);
    localStorage.setItem(RECENT, JSON.stringify(l));
  }
  function drop(id) { const m = readActive(); if (m[id]) { delete m[id]; writeActive(m); } }

  function render() {
    const m = readActive();
    const ids = Object.keys(m);
    nEl.textContent = ids.length;
    wrap.hidden = ids.length === 0;
    listEl.innerHTML = "";
    ids.forEach(id => {
      const it = m[id] || {};
      const li = document.createElement("li");
      const a = document.createElement("a");
      a.href = it.kind === "excel" ? "/excel" : "/document";
      a.innerHTML = `<span class="spin"></span><span class="bf"></span>`;
      a.querySelector(".bf").textContent = (it.kind === "excel" ? "📊 " : "📄 ") + (it.filename || "(文件)");
      li.appendChild(a);
      listEl.appendChild(li);
    });
  }

  async function poll() {
    const m = readActive();
    for (const id of Object.keys(m)) {
      let j;
      try {
        const r = await fetch("/api/jobs/" + id);
        if (r.status === 404) { drop(id); continue; }
        j = await r.json();
      } catch { continue; }
      if (j.status !== "running") {
        if (j.status === "done") {
          saveRecent({ id, kind: j.kind, filename: (m[id] && m[id].filename) || j.filename, variants: j.variants, ts: Date.now() });
        }
        drop(id);
      }
    }
    render();
  }

  window.addEventListener("storage", e => { if (e.key === ACTIVE) render(); });
  render();
  setInterval(poll, 2000);
})();
