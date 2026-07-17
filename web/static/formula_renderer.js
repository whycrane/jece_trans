/* Local, safe inline renderer for common MinerU/OCR LaTeX chemistry notation. */
(() => {
  const escape = value => String(value ?? "").replace(/[&<>"']/g, char => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  })[char]);
  const greek = {
    alpha: "α", beta: "β", gamma: "γ", delta: "δ", Delta: "Δ",
    epsilon: "ε", lambda: "λ", mu: "μ", nu: "ν", phi: "φ", Phi: "Φ",
    pi: "π", rho: "ρ", sigma: "σ", tau: "τ", theta: "θ", omega: "ω",
  };

  function normalize(latex) {
    return String(latex ?? "").trim()
      .replace(/\\complement\s*([0-9]+)\s*=/g, "C$1=")
      .replace(/\\mathtt\s*\{\s*([^{}]*)\s*\}/g, (_match, body) => String(body).replace(/\s+/g, ""))
      .replace(/\\mathsf\s*\{\s*([^{}]*)\s*\}/g, (_match, body) => String(body).replace(/\s+/g, ""))
      .replace(/\\mathrm\s*\{\s*([^{}]*)\s*\}/g, (_match, body) => String(body).replace(/\s+/g, ""))
      .replace(/\s+([_^])/g, "$1")
      .replace(/\s*([=+\-])\s*/g, "$1");
  }

  function mathHtml(latex) {
    let value = escape(normalize(latex));
    value = value.replace(/\\div\b/g, "÷").replace(/\\%/g, "%");
    value = value.replace(/\s*([÷%])\s*/g, "$1");
    value = value.replace(/\\([A-Za-z]+)/g, (_match, name) => greek[name] || `\\${name}`);
    value = value.replace(/_\s*\{\s*([^{}]+?)\s*\}/g, "<sub>$1</sub>");
    value = value.replace(/\^\s*\{\s*([^{}]+?)\s*\}/g, "<sup>$1</sup>");
    value = value.replace(/_([0-9+\-])/g, "<sub>$1</sub>");
    value = value.replace(/\^([0-9+\-])/g, "<sup>$1</sup>");
    return `<span class="inline-formula">${value}</span>`;
  }

  function html(value) {
    return String(value ?? "").split(/(\$[^$\n]+\$)/g).map(part => (
      part.length >= 2 && part.startsWith("$") && part.endsWith("$")
        ? mathHtml(part.slice(1, -1)) : escape(part)
    )).join("");
  }

  window.JcecFormula = { html };
})();
