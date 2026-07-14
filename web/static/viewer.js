/* 交互式中英对照：双栏同步 + 悬停联动 + Ctrl 点击跳转 */
(function () {
  const JOB = window.JOB_ID;
  const paneEN = document.getElementById("paneEN");
  const paneZH = document.getElementById("paneZH");
  const pagesEN = document.getElementById("pagesEN");
  const pagesZH = document.getElementById("pagesZH");
  const tip = document.getElementById("tip");
  const syncBox = document.getElementById("sync");

  const byIdx = {};      // 块序号 -> [该块在两栏的所有 DOM]
  const blockText = {};  // 块序号 -> { en, zh }

  fetch(`/api/view/${JOB}/data`).then(r => {
    if (!r.ok) throw new Error("数据加载失败");
    return r.json();
  }).then(render).catch(e => {
    pagesEN.innerHTML = `<p style="color:var(--err);padding:20px">${e.message}</p>`;
  });

  function render(data) {
    data.blocks.forEach(b => { blockText[b.i] = { en: b.en, zh: b.zh }; });
    buildPane(pagesEN, data, "en");
    buildPane(pagesZH, data, "zh");
    wireSync();
  }

  function buildPane(container, data, side) {
    data.pages.forEach((pg, pi) => {
      const wrap = document.createElement("div");
      wrap.className = "vpage";
      const img = document.createElement("img");
      img.src = `/api/view/${JOB}/img/${side === "en" ? pg.en : pg.zh}`;
      img.loading = "lazy";
      wrap.appendChild(img);

      data.blocks.filter(b => b.page === pi).forEach(b => {
        const el = document.createElement("div");
        el.className = "vblock";
        el.style.left = (b.x / pg.w * 100) + "%";
        el.style.top = (b.y / pg.h * 100) + "%";
        el.style.width = (b.w / pg.w * 100) + "%";
        el.style.height = (b.h / pg.h * 100) + "%";
        el.dataset.i = b.i;
        el.dataset.side = side;
        bindBlock(el, b.i);
        (byIdx[b.i] = byIdx[b.i] || []).push(el);
        wrap.appendChild(el);
      });
      container.appendChild(wrap);
    });
  }

  function bindBlock(el, i) {
    el.addEventListener("mouseenter", e => {
      (byIdx[i] || []).forEach(x => x.classList.add("hl"));
      showTip(e, i);
    });
    el.addEventListener("mousemove", moveTip);
    el.addEventListener("mouseleave", () => {
      (byIdx[i] || []).forEach(x => x.classList.remove("hl"));
      tip.hidden = true;
    });
    el.addEventListener("click", e => {
      if (!(e.ctrlKey || e.metaKey)) return;
      e.preventDefault();
      jumpOther(el, i);
    });
  }

  function showTip(e, i) {
    const t = blockText[i] || {};
    tip.innerHTML =
      `<div class="en"><span class="k">原文</span>${esc(t.en)}</div>` +
      `<div class="zh"><span class="k">译文</span>${esc(t.zh)}</div>`;
    tip.hidden = false;
    moveTip(e);
  }
  function moveTip(e) {
    if (tip.hidden) return;
    const pad = 14, w = tip.offsetWidth, h = tip.offsetHeight;
    let x = e.clientX + pad, y = e.clientY + pad;
    if (x + w > innerWidth) x = e.clientX - w - pad;
    if (y + h > innerHeight) y = e.clientY - h - pad;
    tip.style.left = Math.max(4, x) + "px";
    tip.style.top = Math.max(4, y) + "px";
  }

  function jumpOther(srcEl, i) {
    const otherSide = srcEl.dataset.side === "en" ? "zh" : "en";
    const target = (byIdx[i] || []).find(x => x.dataset.side === otherSide);
    if (!target) return;
    target.scrollIntoView({ behavior: "smooth", block: "center" });
    target.classList.remove("jump"); void target.offsetWidth; target.classList.add("jump");
  }

  // ---- 双栏滚动联动 ----
  function wireSync() {
    let lock = false;
    function mirror(from, to) {
      if (!syncBox.checked || lock) return;
      lock = true;
      const fr = from.scrollHeight - from.clientHeight;
      const tr = to.scrollHeight - to.clientHeight;
      to.scrollTop = fr > 0 ? from.scrollTop / fr * tr : 0;
      requestAnimationFrame(() => { lock = false; });
    }
    paneEN.addEventListener("scroll", () => mirror(paneEN, paneZH));
    paneZH.addEventListener("scroll", () => mirror(paneZH, paneEN));
  }

  function esc(s) { return (s || "").replace(/[&<>]/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;" }[c])); }

  // ---- 页面缩放（放大看清小字）----
  (function () {
    const panes = document.querySelector(".vpanes");
    const valEl = document.getElementById("zoomVal");
    let zoom = 1.0;
    function apply() {
      panes.style.setProperty("--page-w", (zoom * 100) + "%");
      valEl.textContent = Math.round(zoom * 100) + "%";
    }
    document.getElementById("zoomIn").addEventListener("click", () => { zoom = Math.min(2.5, zoom + 0.15); apply(); });
    document.getElementById("zoomOut").addEventListener("click", () => { zoom = Math.max(0.5, zoom - 0.15); apply(); });
    apply();
  })();
})();
