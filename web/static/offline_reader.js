(() => {
  "use strict";
  const data = window.__DOCUMENT__ || {blocks: []};
  const root = document.querySelector("#document");
  const language = document.querySelector("#language-mode");
  const imageMode = document.querySelector("#image-mode");
  const search = document.querySelector("#search");
  const riskOnly = document.querySelector("#risk-only");
  const count = document.querySelector("#count");

  const sourceText = block => String(block.source_content || "");
  const translatedText = block => {
    if (block.type === "table") return (block.structured_content.translated_rows || []).flat().join(" ");
    if (block.type === "list") return (block.structured_content.translated_items || []).join(" ");
    return String(block.translation || "");
  };
  const risky = block => (block.warnings || []).length > 0 || ["low", "failed"].includes(block.confidence_level);
  const normalizeAssetUrl = value => {
    const normalized = String(value || "").replaceAll("\\", "/").replace(/^\.\/+/, "");
    if (!normalized || normalized.startsWith("/") || /^[a-z][a-z0-9+.-]*:/i.test(normalized)) return "";
    const parts = normalized.split("/").filter(Boolean);
    if (!parts.length || parts.includes("..")) return "";
    if (parts.length === 2 && parts[0] === "assets") return normalized;
    return `assets/${parts.at(-1)}`;
  };

  function textNode(tag, className, value, inlineFormula = false) {
    const element = document.createElement(tag);
    element.className = className;
    if (inlineFormula) element.innerHTML = window.JcecFormula?.html(value) || String(value ?? "");
    else element.textContent = value;
    return element;
  }

  function renderTable(block, article) {
    const rows = language.value === "en"
      ? (block.structured_content.rows || [])
      : (block.structured_content.translated_rows || block.structured_content.rows || []);
    const table = document.createElement("table");
    rows.forEach(row => {
      const tr = document.createElement("tr");
      row.forEach(cell => tr.append(textNode("td", "", String(cell), true)));
      table.append(tr);
    });
    article.append(table);
  }

  function renderVisual(block, article) {
    const figure = document.createElement("figure");
    const asset = String(block.asset_ref || "");
    if (asset && imageMode.value !== "labels") {
      const translated = block.structured_content.translated_asset_ref;
      const source = normalizeAssetUrl(imageMode.value === "translated" && translated ? translated : asset);
      if (source) {
        const img = document.createElement("img");
        img.src = source;
        img.alt = sourceText(block) || block.type;
        figure.append(img);
      }
    }
    const originals = block.structured_content.labels || [];
    const translations = block.structured_content.translated_labels || [];
    if (imageMode.value === "labels" && originals.length) {
      const table = document.createElement("table");
      const heading = document.createElement("tr");
      heading.append(textNode("th", "", "原文标注"), textNode("th", "", "中文"));
      table.append(heading);
      originals.forEach((raw, index) => {
        const row = document.createElement("tr");
        row.append(
          textNode("td", "", String(raw.text || raw), true),
          textNode("td", "", String(translations[index] || raw.text || raw), true)
        );
        table.append(row);
      });
      figure.append(table);
    }
    article.append(figure);
  }

  function render() {
    const query = search.value.trim().toLocaleLowerCase();
    root.replaceChildren();
    let visible = 0;
    (data.blocks || []).forEach(block => {
      const en = sourceText(block);
      const zh = translatedText(block);
      const haystack = `${en}\n${zh}\n${JSON.stringify(block.structured_content || {})}`.toLocaleLowerCase();
      if (query && !haystack.includes(query)) return;
      if (riskOnly.checked && !risky(block)) return;
      visible += 1;
      const article = document.createElement("article");
      article.className = `block type-${block.type}${risky(block) ? " risk" : ""}`;
      article.dataset.blockId = block.id;
      article.append(textNode("div", "meta", `第 ${Number(block.page || 0) + 1} 页 · ${block.id}`));
      if (["figure", "chart", "drawing"].includes(block.type)) {
        renderVisual(block, article);
      } else if (block.type === "table") {
        if (block.asset_ref) renderVisual(block, article);
        renderTable(block, article);
      } else {
        if (language.value !== "zh" && en) article.append(textNode("div", "source", en, true));
        if (language.value !== "en" && zh) article.append(textNode("div", "translation", zh, true));
      }
      if (risky(block)) article.append(textNode("div", "warning", `需复核：${(block.warnings || []).join("；") || "识别置信度较低"}`));
      root.append(article);
    });
    if (!visible) root.append(document.querySelector("#empty").content.cloneNode(true));
    count.textContent = `${visible} 个内容单元`;
  }

  [language, imageMode, riskOnly].forEach(control => control.addEventListener("change", render));
  search.addEventListener("input", render);
  render();
})();
