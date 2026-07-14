/* 侧边栏「进行中任务」：按当前 LDAP 用户隔离并分别轮询旧任务与工程 Excel。 */
(function () {
  "use strict";

  const userKey = document.body.dataset.userKey;
  const wrap = document.getElementById("side-busy");
  const listEl = document.getElementById("busy-list");
  const nEl = document.getElementById("busy-n");
  if (!wrap || !userKey) return;

  const ACTIVE = "activeJobs";
  const RECENT = "recentJobs";
  const ENGINEERING = "jcec:engineering-excel:" + userKey + ":current-task";
  const TASK_ID = /^[a-f0-9]{32}$/;
  let engineering = { id: null, filename: "", active: false, checked: false };
  let polling = false;

  function readJson(key, fallback) {
    try { return JSON.parse(localStorage.getItem(key) || JSON.stringify(fallback)); }
    catch (_) { return fallback; }
  }
  const readActive = function () { return readJson(ACTIVE, {}); };
  const writeActive = function (value) {
    try { localStorage.setItem(ACTIVE, JSON.stringify(value)); } catch (_) {}
  };
  const readRecent = function () { return readJson(RECENT, []); };

  function saveRecent(item) {
    const recent = [item].concat(readRecent().filter(function (old) { return old.id !== item.id; })).slice(0, 20);
    try { localStorage.setItem(RECENT, JSON.stringify(recent)); } catch (_) {}
  }

  function dropLegacy(id) {
    const active = readActive();
    if (active[id]) {
      delete active[id];
      writeActive(active);
    }
  }

  function readEngineering() {
    const value = readJson(ENGINEERING, null);
    return value && TASK_ID.test(value.id) ? value : null;
  }

  function syncEngineering() {
    const saved = readEngineering();
    if (!saved) {
      engineering = { id: null, filename: "", active: false, checked: false };
    } else if (saved.id !== engineering.id) {
      engineering = { id: saved.id, filename: saved.filename || "", active: true, checked: false };
    } else {
      engineering.filename = saved.filename || engineering.filename;
    }
  }

  function busyItem(href, icon, name) {
    const li = document.createElement("li");
    const link = document.createElement("a");
    const spin = document.createElement("span");
    const text = document.createElement("span");
    link.href = href;
    spin.className = "spin";
    text.className = "bf";
    text.textContent = icon + " " + (name || "(文件)");
    link.appendChild(spin);
    link.appendChild(text);
    li.appendChild(link);
    return li;
  }

  function render() {
    syncEngineering();
    const active = readActive();
    const ids = Object.keys(active);
    const count = ids.length + (engineering.active ? 1 : 0);
    nEl.textContent = String(count);
    wrap.hidden = count === 0;
    listEl.replaceChildren();
    ids.forEach(function (id) {
      const item = active[id] || {};
      const excel = item.kind === "excel";
      listEl.appendChild(busyItem(excel ? "/excel" : "/document", excel ? "📊" : "📄", item.filename));
    });
    if (engineering.active) {
      listEl.appendChild(busyItem("/engineering-excel", "🧰", engineering.filename));
    }
  }

  async function pollLegacy() {
    const active = readActive();
    for (const id of Object.keys(active)) {
      let response;
      try { response = await fetch("/api/jobs/" + encodeURIComponent(id)); }
      catch (_) { continue; }
      if (response.status === 404) {
        dropLegacy(id);
        continue;
      }
      let task;
      try { task = await response.json(); } catch (_) { continue; }
      if (task.status !== "running") {
        if (task.status === "done") {
          saveRecent({
            id: id, kind: task.kind,
            filename: (active[id] && active[id].filename) || task.filename,
            variants: task.variants, ts: Date.now(),
          });
        }
        dropLegacy(id);
      }
    }
  }

  async function pollEngineering() {
    syncEngineering();
    if (!engineering.id || (engineering.checked && !engineering.active)) return;
    const captured = engineering.id;
    let response;
    try {
      response = await fetch(
        "/api/engineering-excel/tasks/" + encodeURIComponent(captured),
        { credentials: "same-origin" }
      );
    } catch (_) { return; }
    if (captured !== engineering.id) return;
    if (response.status === 404) {
      const saved = readEngineering();
      if (saved && saved.id === captured) {
        try { localStorage.removeItem(ENGINEERING); } catch (_) {}
      }
      engineering = { id: null, filename: "", active: false, checked: true };
      return;
    }
    if (response.status === 401 || response.status === 403) {
      engineering.active = false;
      engineering.checked = true;
      return;
    }
    if (!response.ok) return;
    let task;
    try { task = await response.json(); } catch (_) { return; }
    if (captured !== engineering.id) return;
    engineering.active = task.status === "queued" || task.status === "running";
    engineering.checked = true;
  }

  async function poll() {
    if (polling) return;
    polling = true;
    try {
      await pollLegacy();
      await pollEngineering();
    } finally {
      polling = false;
      render();
    }
  }

  window.addEventListener("storage", function (event) {
    if (event.key === ACTIVE || event.key === ENGINEERING) {
      syncEngineering();
      render();
      poll();
    }
  });
  render();
  poll();
  setInterval(poll, 2000);
})();
