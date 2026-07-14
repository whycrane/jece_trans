"""Deterministic translation checks; model review is reserved for flagged units."""
from __future__ import annotations

import re


NUMBER = re.compile(r"\d+(?:\.\d+)?")
TAG = re.compile(r"\b[A-Z]{1,6}[-/]?\d{1,6}[A-Z0-9-]*\b")


def validate_translation(source: str, translated: str, glossary: dict[str, str] | None = None) -> list[str]:
    issues = []
    src, zh = (source or "").strip(), (translated or "").strip()
    if not zh:
        return ["empty"]
    if src == zh and re.search(r"[A-Za-z]{3}", src):
        issues.append("same_as_source")
    if sorted(NUMBER.findall(src)) != sorted(NUMBER.findall(zh)):
        issues.append("numbers_changed")
    if sorted(TAG.findall(src)) != sorted(TAG.findall(zh)):
        issues.append("tags_changed")
    if src and (len(zh) > len(src) * 5 + 50 or len(zh) < max(1, len(src) // 20)):
        issues.append("length_ratio")
    for en, required in (glossary or {}).items():
        if en.lower() in src.lower() and required not in zh:
            issues.append(f"term:{en}")
    return issues
