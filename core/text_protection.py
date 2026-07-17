"""Protect engineering identifiers and non-translatable tokens around LLM calls."""
from __future__ import annotations

import re
from dataclasses import dataclass


PATTERN = re.compile(
    r"https?://\S+|www\.\S+|\$\$.*?\$\$|\$[^$\n]+\$|"
    r"(?<![A-Za-z0-9])(?:[A-Z]{1,6}[-/]?\d{1,6}[A-Z0-9-/]*)(?![A-Za-z0-9])|"
    r"(?<![A-Za-z0-9.])\d+(?:\.\d+)?\s*(?:mm|cm|m|km|kg|g|MPa|kPa|Pa|bar|°C|K|m3/h|m³/h|%|Hz|kW|MW)(?![A-Za-z0-9])|"
    r"(?<![A-Za-z0-9])(?:API|ASME|ASTM|ISO|GB|HG|SH)[ -]?\d[A-Za-z0-9_.-]*(?![A-Za-z0-9])",
    re.IGNORECASE | re.DOTALL,
)
PLACEHOLDER_PATTERN = re.compile(r"⟦KEEP_\d{4}⟧")


@dataclass
class ProtectedText:
    text: str
    tokens: dict[str, str]


def protect(text: str) -> ProtectedText:
    tokens: dict[str, str] = {}

    def repl(match):
        key = f"⟦KEEP_{len(tokens):04d}⟧"
        tokens[key] = match.group(0)
        return key

    return ProtectedText(PATTERN.sub(repl, text or ""), tokens)


def placeholder_sequence(text: str) -> tuple[str, ...]:
    """Return protected placeholders exactly as they occur in model output."""
    return tuple(PLACEHOLDER_PATTERN.findall(str(text or "")))


def restore(text: str, tokens: dict[str, str]) -> tuple[str, list[str]]:
    out = text or ""
    missing = []
    for key, value in tokens.items():
        if key not in out:
            missing.append(value)
        out = out.replace(key, value)
    return out, missing
