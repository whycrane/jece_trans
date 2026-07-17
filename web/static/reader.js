/* 可重排双语阅读器：左原版式热区 ↔ 右重排正文/表格，悬停联动 + Ctrl 跳转 */
(function () {
  const JOB = window.JOB_ID;
  const pagesEl = document.getElementById("pages");
  const flowEl = document.getElementById("flow");
  const paneL = document.getElementById("paneL");
  const setFormulaText = (element, value) => {
    element.innerHTML = window.JcecFormula?.html(value) || String(value || "");
  };

  const byIdx = {};   // i -> { zones:[], el }
  let ITEMS = [];

  fetch(`/api/read/${JOB}/data`).then(r => {
    if (!r.ok) throw new Error("数据加载失败");
    return r.json();
  }).then(render).catch(e => {
    flowEl.innerHTML = `<p style="color:var(--err)">${e.message}</p>`;
  });

  function render(data) {
    ITEMS = data.items;
    // 左：原文页图（记录每页元素，便于把跨页/表格热区挂到对应页）
    const pageEls = data.pages.map(pg => {
      const wrap = document.createElement("div");
      wrap.className = "rpage";
      const img = document.createElement("img");
      img.src = `/api/read/${JOB}/img/${pg.img}`; img.loading = "lazy";
      wrap.appendChild(img);
      pagesEl.appendChild(wrap);
      return wrap;
    });
    const addZone = (i, r, cls, label) => {
      const pg = data.pages[r.page];
      if (!pg || !pageEls[r.page]) return;
      const z = document.createElement("div");
      z.className = cls || "rzone";
      z.style.left = (r.x / pg.w * 100) + "%";
      z.style.top = (r.y / pg.h * 100) + "%";
      z.style.width = (r.w / pg.w * 100) + "%";
      z.style.height = (r.h / pg.h * 100) + "%";
      if (label) z.textContent = label;
      bind(z, i, "zone");
      byIdx[i].zones.push(z);
      pageEls[r.page].appendChild(z);
    };

    data.items.forEach(it => {
      byIdx[it.i] = { zones: [], el: null };
      if (it.type === "table") {
        addZone(it.i, it.rect);
        flowEl.appendChild(buildTable(it));
      } else if (it.type === "figure") {
        addZone(it.i, it.rect);
        (it.ocr_lines || []).forEach(line => {
          const key = `${it.i}:${line.n}`;
          byIdx[key] = { zones: [], el: null };
          if (line.rect) addZone(key, line.rect, "rzone rocr", line.n);
        });
        flowEl.appendChild(buildFigure(it));
      } else {
        (it.rects || []).forEach(r => addZone(it.i, r));
        flowEl.appendChild(buildText(it));
      }
    });
  }

  function buildText(it) {
    const el = document.createElement("div");
    el.className = "rp";
    el.innerHTML = `<div class="zh"></div><div class="en"></div>`;
    setFormulaText(el.querySelector(".zh"), it.zh);
    setFormulaText(el.querySelector(".en"), it.en);
    bind(el, it.i, "el");
    byIdx[it.i].el = el;
    return el;
  }

  function buildTable(it) {
    const tbl = document.createElement("table");
    tbl.className = "rtable";
    it.rows.forEach(row => {
      const tr = document.createElement("tr");
      row.forEach(cell => {
        const td = document.createElement("td");
        const zh = document.createElement("div"); zh.className = "zh"; setFormulaText(zh, cell.zh);
        const en = document.createElement("div"); en.className = "en"; setFormulaText(en, cell.en);
        td.appendChild(zh); td.appendChild(en);
        tr.appendChild(td);
      });
      tbl.appendChild(tr);
    });
    bind(tbl, it.i, "el");
    byIdx[it.i].el = tbl;
    return tbl;
  }

  function buildFigure(it) {
    const el = document.createElement("figure");
    el.className = "rfigure";
    const img = document.createElement("img");
    img.src = `/api/read/${JOB}/img/${it.img}`;
    img.loading = "lazy";
    el.appendChild(img);
    const cap = document.createElement("figcaption");
    if ((it.ocr_lines || []).length) {
      const list = document.createElement("ol");
      list.className = "rline-list";
      it.ocr_lines.forEach(line => {
        const li = document.createElement("li");
        li.innerHTML = `<div class="zh"></div><div class="en"></div>`;
        setFormulaText(li.querySelector(".zh"), line.zh);
        setFormulaText(li.querySelector(".en"), line.en);
        bind(li, `${it.i}:${line.n}`, "el");
        byIdx[`${it.i}:${line.n}`].el = li;
        list.appendChild(li);
      });
      cap.appendChild(list);
    } else {
      const zh = document.createElement("div"); zh.className = "zh"; setFormulaText(zh, it.zh);
      const en = document.createElement("div"); en.className = "en"; setFormulaText(en, it.en);
      cap.appendChild(zh);
      cap.appendChild(en);
    }
    el.appendChild(cap);
    bind(el, it.i, "el");
    byIdx[it.i].el = el;
    return el;
  }

  function bind(el, i, kind) {
    el.addEventListener("mouseenter", () => hl(i, true));
    el.addEventListener("mouseleave", () => hl(i, false));
    el.addEventListener("click", e => {
      if (!(e.ctrlKey || e.metaKey)) return;
      e.preventDefault();
      const target = kind === "el" ? byIdx[i].zones[0] : byIdx[i].el;
      if (!target) return;
      target.scrollIntoView({ behavior: "smooth", block: "center" });
      target.classList.remove("jump"); void target.offsetWidth; target.classList.add("jump");
    });
  }
  function hl(i, on) {
    const g = byIdx[i]; if (!g) return;
    g.zones.forEach(z => z.classList.toggle("hl", on));
    if (g.el) g.el.classList.toggle("hl", on);
  }

  // 显示/隐藏原文
  const showEN = document.getElementById("showEN");
  showEN.addEventListener("change", () => document.body.classList.toggle("hide-en", !showEN.checked));

  // 左侧缩放
  (function () {
    let zoom = 1.0;
    const valEl = document.getElementById("zoomVal");
    function apply() { paneL.style.setProperty("--page-w", (zoom * 100) + "%"); valEl.textContent = Math.round(zoom * 100) + "%"; }
    document.getElementById("zoomIn").addEventListener("click", () => { zoom = Math.min(2.5, zoom + 0.15); apply(); });
    document.getElementById("zoomOut").addEventListener("click", () => { zoom = Math.max(0.5, zoom - 0.15); apply(); });
    apply();
  })();

  // 导出（客户端生成，无需后端）
  function itemMd(it) {
    if (it.type === "table") {
      return it.rows.map(row =>
        "| " + row.map(c => (c.zh || c.en || "").replace(/\|/g, "/")).join(" | ") + " |"
      ).join("\n");
    }
    if (it.type === "figure" && (it.ocr_lines || []).length) {
      return it.ocr_lines.map(line => `> ${line.n}. ${line.en}\n\n${line.zh}`).join("\n\n");
    }
    return `> ${it.en}\n\n${it.zh}`;
  }
  function itemTxt(it) {
    if (it.type === "table") {
      return it.rows.map(row => row.map(c => c.zh || "").join("\t")).join("\n");
    }
    if (it.type === "figure" && (it.ocr_lines || []).length) {
      return it.ocr_lines.map(line => `${line.n}. ${line.zh}`).join("\n");
    }
    return it.zh;
  }
  function dl(text, suffix) {
    const base = (window.DOC_NAME || "译文").replace(/\.[^.]+$/, "");
    const a = document.createElement("a");
    a.href = URL.createObjectURL(new Blob([text], { type: "text/plain;charset=utf-8" }));
    a.download = base + suffix;
    a.click();
  }
  document.getElementById("expMd").addEventListener("click", () =>
    dl(ITEMS.map(itemMd).join("\n\n---\n\n"), "_双语.md"));
  document.getElementById("expTxt").addEventListener("click", () =>
    dl(ITEMS.map(itemTxt).join("\n\n"), "_中文.txt"));
})();
