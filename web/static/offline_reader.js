(() => {
  "use strict";
  const data = window.__DOCUMENT__ || {blocks: []};
  const root = document.querySelector("#document");
  const language = document.querySelector("#language-mode");
  const search = document.querySelector("#search");
  const riskOnly = document.querySelector("#risk-only");
  const count = document.querySelector("#count");

  const visualTypes = new Set(["figure", "chart", "drawing"]);
  const listText = value => (Array.isArray(value) ? value : []).flat().map(String).join(" ");
  const sourceText = block => {
    const structured = block.structured_content || {};
    if (visualTypes.has(block.type)) {
      return listText([
        structured.caption || [],
        structured.footnote || [],
      ]);
    }
    if (block.type === "table") {
      return listText([
        structured.caption || [],
        structured.rows || [],
        structured.footnote || [],
      ]);
    }
    if (block.type === "list") return listText(structured.items);
    return String(block.source_content || "");
  };
  const translatedText = block => {
    const structured = block.structured_content || {};
    if (block.type === "table") {
      return listText([
        structured.translated_caption || [],
        structured.translated_rows || structured.rows || [],
        structured.translated_footnote || [],
      ]);
    }
    if (block.type === "list") return listText(structured.translated_items || structured.items);
    if (visualTypes.has(block.type)) {
      return listText([
        structured.translated_caption || [],
        structured.translated_footnote || [],
      ]);
    }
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
    const structured = block.structured_content || {};
    const imageOnlyPage = Boolean(structured.image_only_page);
    if (imageOnlyPage) {
      article.append(textNode(
        "div",
        "warning",
        "本页仅包含图片内容，按当前文本翻译模式未翻译"
      ));
    }
    const figure = document.createElement("figure");
    const source = normalizeAssetUrl(block.asset_ref);
    if (source) {
      const img = document.createElement("img");
      img.src = source;
      img.alt = "原始图片";
      figure.append(img);
    }
    if (!imageOnlyPage) {
      const addSurroundingText = (tag, className, sourceValues, translatedValues) => {
        const originals = Array.isArray(sourceValues) ? sourceValues : [];
        const translations = Array.isArray(translatedValues) ? translatedValues : [];
        const length = Math.max(originals.length, translations.length);
        Array.from({length}).forEach((_, index) => {
          const original = originals[index];
          const translated = String(translations[index] || "").trim();
          if (language.value !== "en" && translated) {
            figure.append(textNode(tag, className, translated, true));
          }
          if (language.value !== "zh" && String(original || "").trim()) {
            figure.append(textNode(tag, `${className} source`, String(original), true));
          }
          if (language.value === "zh" && !translated && String(original || "").trim()) {
            figure.append(textNode(tag, `${className} source`, String(original), true));
          }
        });
      };
      addSurroundingText(
        "figcaption",
        "caption",
        structured.caption,
        structured.translated_caption
      );
      addSurroundingText(
        "small",
        "footnote",
        structured.footnote,
        structured.translated_footnote
      );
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
      const haystack = `${en}\n${zh}`.toLocaleLowerCase();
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
      if (risky(block) && !block.structured_content?.image_only_page) {
        article.append(textNode("div", "warning", `需复核：${(block.warnings || []).join("；") || "识别置信度较低"}`));
      }
      root.append(article);
    });
    if (!visible) root.append(document.querySelector("#empty").content.cloneNode(true));
    count.textContent = `${visible} 个内容单元`;
  }

  [language, riskOnly].forEach(control => control.addEventListener("change", render));
  search.addEventListener("input", render);
  render();
})();
