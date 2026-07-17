"""Safe plain-text rendering for common OCR LaTeX found in document readers."""
from __future__ import annotations

import re


_INLINE_MATH = re.compile(r"\$([^$\n]+)\$")
_FONT_COMMAND = re.compile(r"\\(?:mathtt|mathsf|mathrm)\s*\{\s*([^{}]*)\s*\}")
_SUBSCRIPT = re.compile(r"_\s*\{\s*([^{}]+?)\s*\}|_([0-9+\-])")
_SUPERSCRIPT = re.compile(r"\^\s*\{\s*([^{}]+?)\s*\}|\^([0-9+\-])")
_GREEK = {
    "alpha": "α", "beta": "β", "gamma": "γ", "delta": "δ", "Delta": "Δ",
    "epsilon": "ε", "lambda": "λ", "mu": "μ", "nu": "ν", "phi": "φ",
    "Phi": "Φ", "pi": "π", "rho": "ρ", "sigma": "σ", "tau": "τ",
    "theta": "θ", "omega": "ω",
}
_SUBSCRIPT_CHARS = str.maketrans("0123456789+-=()", "₀₁₂₃₄₅₆₇₈₉₊₋₌₍₎")
_SUPERSCRIPT_CHARS = str.maketrans("0123456789+-=()", "⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻⁼⁽⁾")


def normalize_formula_text(value: str) -> str:
    """Replace inline LaTeX with readable Unicode without requiring JavaScript."""
    return _INLINE_MATH.sub(lambda match: _render_math(match.group(1)), str(value or ""))


def normalize_formula_payload(value):
    """Deep-copy-safe normalization for JSON-ready document reader data."""
    if isinstance(value, str):
        return normalize_formula_text(value)
    if isinstance(value, list):
        return [normalize_formula_payload(item) for item in value]
    if isinstance(value, dict):
        return {key: normalize_formula_payload(item) for key, item in value.items()}
    return value


def _render_math(value: str) -> str:
    rendered = str(value).strip()
    rendered = re.sub(r"\\complement\s*([0-9]+)\s*=", r"C\1=", rendered)
    rendered = _FONT_COMMAND.sub(lambda match: re.sub(r"\s+", "", match.group(1)), rendered)
    rendered = re.sub(r"\s+([_^])", r"\1", rendered)
    rendered = rendered.replace("\\div", "÷").replace("\\%", "%")
    rendered = re.sub(r"\\([A-Za-z]+)", lambda match: _GREEK.get(match.group(1), match.group(0)), rendered)
    rendered = _SUBSCRIPT.sub(lambda match: (match.group(1) or match.group(2) or "").translate(_SUBSCRIPT_CHARS), rendered)
    rendered = _SUPERSCRIPT.sub(lambda match: (match.group(1) or match.group(2) or "").translate(_SUPERSCRIPT_CHARS), rendered)
    rendered = re.sub(r"\s*([=+\-÷%])\s*", r"\1", rendered)
    return rendered
