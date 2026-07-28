(() => {
  "use strict";
  const visualTypes = new Set(["figure", "chart", "drawing"]);
  const PARSE_FAILED_WARNING = "本页未提取到有效内容，当前显示原始页面，未翻译";
  const IMAGE_ONLY_WARNING = "本页仅包含图片内容，按当前文本翻译模式未翻译";
  const structured = block => (
    block?.structured_content && typeof block.structured_content === "object"
      ? block.structured_content
      : {}
  );
  const buildPageMap = pages => new Map(
    (Array.isArray(pages) ? pages : [])
      .filter(page => Number.isInteger(Number(page?.index)))
      .map(page => [Number(page.index), page])
  );
  const previewKind = (block, pagesByIndex = new Map()) => {
    const content = structured(block);
    const page = pagesByIndex.get(Number(block?.page)) || {};
    if (
      content.unparsed_page
      || page.parse_status === "failed"
      || page.translation_disposition === "parse_failed"
    ) return "parse_failed";
    if (
      content.image_only_page
      || page.translation_disposition === "image_only_skipped"
    ) return "image_only";
    return "";
  };
  const previewWarning = (block, pagesByIndex = new Map()) => {
    const kind = previewKind(block, pagesByIndex);
    if (kind === "parse_failed") return PARSE_FAILED_WARNING;
    if (kind === "image_only") return IMAGE_ONLY_WARNING;
    return "";
  };
  const reviewWarnings = (block, pagesByIndex = new Map()) => {
    const page = pagesByIndex.get(Number(block?.page)) || {};
    const values = [
      ...(Array.isArray(page.warnings) ? page.warnings : []),
      ...(Array.isArray(block?.warnings) ? block.warnings : []),
    ];
    const previewNotice = previewWarning(block, pagesByIndex);
    return [...new Set(
      values
        .map(value => String(value || "").trim())
        .filter(value => value && value !== previewNotice)
    )];
  };
  const isRiskBlock = (block, pagesByIndex = new Map()) => {
    const kind = previewKind(block, pagesByIndex);
    if (kind === "parse_failed") return true;
    return reviewWarnings(block, pagesByIndex).length > 0
      || ["low", "failed"].includes(block?.confidence_level);
  };

  if (typeof module !== "undefined" && module.exports) {
    module.exports = {
      buildPageMap,
      previewKind,
      previewWarning,
      reviewWarnings,
      isRiskBlock,
    };
    return;
  }

  const data = window.__DOCUMENT__ || {blocks: [], pages: []};
  const pagesByIndex = buildPageMap(data.pages);
  const root = document.querySelector("#document");
  const language = document.querySelector("#language-mode");
  const search = document.querySelector("#search");
  const riskOnly = document.querySelector("#risk-only");
  const count = document.querySelector("#count");

  const listText = value => (Array.isArray(value) ? value : []).flat().map(String).join(" ");
  const sourceText = block => {
    const content = structured(block);
    if (visualTypes.has(block.type)) {
      return listText([
        content.caption || [],
        content.footnote || [],
      ]);
    }
    if (block.type === "table") {
      return listText([
        content.caption || [],
        content.rows || [],
        content.footnote || [],
      ]);
    }
    if (block.type === "list") return listText(content.items);
    return String(block.source_content || "");
  };
  const translatedText = block => {
    const content = structured(block);
    if (block.type === "table") {
      return listText([
        content.translated_caption || [],
        content.translated_rows || content.rows || [],
        content.translated_footnote || [],
      ]);
    }
    if (block.type === "list") return listText(content.translated_items || content.items);
    if (visualTypes.has(block.type)) {
      return listText([
        content.translated_caption || [],
        content.translated_footnote || [],
      ]);
    }
    return String(block.translation || "");
  };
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
    const content = structured(block);
    const rows = language.value === "en"
      ? (content.rows || [])
      : (content.translated_rows || content.rows || []);
    const table = document.createElement("table");
    rows.forEach(row => {
      const tr = document.createElement("tr");
      row.forEach(cell => tr.append(textNode("td", "", String(cell), true)));
      table.append(tr);
    });
    article.append(table);
  }

  function renderVisual(block, article, kind) {
    const content = structured(block);
    const warning = previewWarning(block, pagesByIndex);
    if (warning) {
      article.append(textNode("div", "warning", warning));
    }
    const figure = document.createElement("figure");
    const source = normalizeAssetUrl(block.asset_ref);
    if (source) {
      const img = document.createElement("img");
      img.src = source;
      img.alt = "原始图片";
      figure.append(img);
    }
    if (!kind) {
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
        content.caption,
        content.translated_caption
      );
      addSurroundingText(
        "small",
        "footnote",
        content.footnote,
        content.translated_footnote
      );
    }
    article.append(figure);
  }

  function render() {
    const query = search.value.trim().toLocaleLowerCase();
    root.replaceChildren();
    let visible = 0;
    (data.blocks || []).forEach(block => {
      const kind = previewKind(block, pagesByIndex);
      const warnings = reviewWarnings(block, pagesByIndex);
      const en = kind ? "" : sourceText(block);
      const zh = kind ? "" : translatedText(block);
      const haystack = `${en}\n${zh}`.toLocaleLowerCase();
      if (query && !haystack.includes(query)) return;
      const risky = isRiskBlock(block, pagesByIndex);
      if (riskOnly.checked && !risky) return;
      visible += 1;
      const article = document.createElement("article");
      article.className = `block type-${block.type}${risky ? " risk" : ""}`;
      article.dataset.blockId = block.id;
      article.append(textNode("div", "meta", `第 ${Number(block.page || 0) + 1} 页 · ${block.id}`));
      if (["figure", "chart", "drawing"].includes(block.type)) {
        renderVisual(block, article, kind);
      } else if (block.type === "table") {
        if (block.asset_ref) renderVisual(block, article, kind);
        if (!kind) renderTable(block, article);
      } else {
        if (language.value !== "zh" && en) article.append(textNode("div", "source", en, true));
        if (language.value !== "en" && zh) article.append(textNode("div", "translation", zh, true));
      }
      if (warnings.length) {
        article.append(textNode("div", "warning", `需复核：${warnings.join("；")}`));
      } else if (risky && !kind) {
        article.append(textNode("div", "warning", "需复核：识别置信度较低"));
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
