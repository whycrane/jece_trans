"""Deterministic protection for non-translatable engineering text fragments."""
from __future__ import annotations

import re
from dataclasses import dataclass
from heapq import merge
from typing import Iterable


Token = tuple[str, str]
_PLACEHOLDER_RE = re.compile(r"\{\{P\d{4,}\}\}")


@dataclass(frozen=True)
class ProtectedText:
    """Source text and its ordered, immutable placeholder mapping."""

    original: str
    text: str
    tokens: tuple[Token, ...]


@dataclass(frozen=True)
class _Candidate:
    start: int
    end: int
    priority: int


_URL = re.compile(r"(?i)\b(?:https?://|www\.)[^\s<>\"{}]+")
_STANDARD = re.compile(
    r"(?<!\w)(?:"
    r"ASME\s+[A-Z]?\d+(?:\.\d+)*(?:-\d{4})?"
    r"|ASTM\s+[A-Z]\d+(?:/[A-Z]\d+[A-Z]?)?(?:-\d{2,4})?"
    r"(?:\s+(?i:GR)\.?\s*(?:[A-Z]\d*|\d+))?"
    r"|API\s+\d+[A-Z]?(?:\s+[A-Z]\d+)?(?:-\d{4})?"
    r"|(?:ISO|IEC)\s+\d+(?:-\d+)*(?::\d{4})?"
    r"|(?:GB|HG|SH)(?:/T)?\s+\d+(?:\.\d+)*(?:-\d{4})?"
    r")(?=$|[^\w])"
)
_DOCUMENT_LABEL = re.compile(
    r"(?<!\w)(?:"
    r"(?i:P&ID)\s+(?:(?i:NO\.?|NUMBER|#)\s+)?"
    r"|(?i:DRAWING|DOCUMENT|DOC|DWG\.?)\s+(?i:NO\.?|NUMBER|#)\s+"
    r")"
    r"(?=[A-Za-z0-9._/-]*\d)"
    r"[A-Za-z0-9](?:[A-Za-z0-9._/-]*[A-Za-z0-9])?(?!\w)"
)
_PID_NUMBER = re.compile(r"(?<!\w)(?i:P&ID)(?!\w)")
_DOCUMENT_NUMBER = re.compile(
    r"(?<![A-Za-z0-9])(?=[A-Z0-9.-]*\d)(?:[A-Z][A-Z0-9]*-){2,}"
    r"[A-Z0-9](?:[A-Z0-9.-]*[A-Z0-9])?(?![A-Za-z0-9])"
)
_TAG = re.compile(
    r"(?<![A-Za-z0-9])(?:[A-Z]{1,5}(?:/[A-Z]{1,5})*)-"
    r"\d{1,6}[A-Z]?(?:/[A-Z])*(?![A-Za-z0-9])"
)

_UNIT = (
    r"(?:kgf/cm(?:2|²)G?|kg/m(?:3|³)|g/cm(?:3|³)|"
    r"N?m(?:3|³)/(?:h|d|s)|(?:kg|g|t)/(?:h|min|s)|[Ll]/(?:h|min)|"
    r"mPa\.s|cP|MPaG|MPa|kPaG|kPa|PaG|Pa|"
    r"psig|psi|barg|bara|bar|degC|°C|°F|"
    r"rpm|Hz|kW|MW|ppm|PPM|ppb|PPB|%|K|mm|cm|km|m|kg|g|t)"
)
_NUMBER = r"[-+]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?"
_VALUE_WITH_UNIT = re.compile(
    rf"(?<![\w.]){_NUMBER}(?:\s*(?:-|–|—|~|to)\s*{_NUMBER})?\s*{_UNIT}(?!\w)"
)
_UNIT_ONLY = re.compile(rf"(?<!\w){_UNIT}(?!\w)")
_DATE = re.compile(
    r"(?<![\w.])(?:\d{4}[-/.]\d{1,2}[-/.]\d{1,2}|\d{1,2}[-/.]\d{1,2}[-/.]\d{2,4})(?![\w.])"
)
_NUMERIC_VALUE = re.compile(
    rf"(?<![\w.]){_NUMBER}(?:\s*(?:-|–|—|~|to)\s*{_NUMBER})?%?(?![\w.])"
)
_MATERIAL = re.compile(
    r"(?<!\w)(?:SS\d{3,4}[A-Z]?|A\d{3}[A-Z]?|316L|304L|CS|SS|PVC|PTFE|FRP|HDPE)(?!\w)"
)
_CHEMICAL = re.compile(
    r"(?<![A-Za-z0-9])(?:O2|N2|H2|Cl2|"
    r"(?=[A-Za-z0-9]*[a-z0-9])(?:[A-Z][a-z]?\d*){2,})(?![A-Za-z0-9])"
)
_ABBREVIATION = re.compile(
    r"(?<!\w)(?:D/P|DCS|SIS|ESD|PLC|HMI|TSO|FC|FO|NO|NC|LO|LC)(?!\w)"
)

# Earlier entries are higher priority. Length breaks ties within a class.
_PATTERNS: tuple[tuple[int, re.Pattern[str]], ...] = (
    (120, _PLACEHOLDER_RE),
    (115, _URL),
    (112, _DOCUMENT_LABEL),
    (110, _STANDARD),
    (108, _PID_NUMBER),
    (105, _DOCUMENT_NUMBER),
    (100, _TAG),
    (90, _VALUE_WITH_UNIT),
    (85, _DATE),
    (80, _MATERIAL),
    (78, _CHEMICAL),
    (75, _UNIT_ONLY),
    (70, _NUMERIC_VALUE),
    (60, _ABBREVIATION),
)


def _candidate_spans(text: str) -> list[_Candidate]:
    candidates: list[_Candidate] = []
    for priority, pattern in _PATTERNS:
        for match in pattern.finditer(text):
            end = match.end()
            if pattern is _URL:
                # Trim prose punctuation, retaining balanced URL delimiters.
                while end > match.start():
                    value = text[match.start() : end]
                    if value[-1] in ".,;:!?":
                        end -= 1
                    elif value[-1] == ")" and value.count(")") > value.count("("):
                        end -= 1
                    elif value[-1] == "]" and value.count("]") > value.count("["):
                        end -= 1
                    else:
                        break
            if end > match.start():
                candidates.append(_Candidate(match.start(), end, priority))
    return candidates


def _select_spans(text: str) -> list[_Candidate]:
    candidates_by_priority: dict[int, list[_Candidate]] = {}
    for candidate in _candidate_spans(text):
        candidates_by_priority.setdefault(candidate.priority, []).append(candidate)

    selected: list[_Candidate] = []
    for priority in sorted(candidates_by_priority, reverse=True):
        # Each priority belongs to one regex, whose finditer spans cannot overlap.
        candidates = sorted(candidates_by_priority[priority], key=lambda item: item.start)
        accepted: list[_Candidate] = []
        selected_index = 0
        for candidate in candidates:
            while (
                selected_index < len(selected)
                and selected[selected_index].end <= candidate.start
            ):
                selected_index += 1
            if (
                selected_index == len(selected)
                or selected[selected_index].start >= candidate.end
            ):
                accepted.append(candidate)
        selected = list(merge(selected, accepted, key=lambda item: item.start))
    return selected


def protect_engineering_text(text: str) -> ProtectedText:
    """Replace engineering identifiers with stable placeholders in source order."""

    original = text or ""
    spans = _select_spans(original)
    if not spans:
        return ProtectedText(original=original, text=original, tokens=())

    chunks: list[str] = []
    tokens: list[Token] = []
    cursor = 0
    for index, span in enumerate(spans, start=1):
        placeholder = f"{{{{P{index:04d}}}}}"
        value = original[span.start : span.end]
        chunks.extend((original[cursor : span.start], placeholder))
        tokens.append((placeholder, value))
        cursor = span.end
    chunks.append(original[cursor:])
    return ProtectedText(original=original, text="".join(chunks), tokens=tuple(tokens))


def _placeholder_sequence(text: str) -> tuple[str, ...]:
    return tuple(_PLACEHOLDER_RE.findall(text or ""))


def _expected_placeholders(tokens: Iterable[Token]) -> tuple[str, ...]:
    return tuple(placeholder for placeholder, _ in tokens)


def validate_placeholders(protected: ProtectedText, translated: str) -> bool:
    """Return whether placeholders are unchanged in set, count, and order."""

    return _placeholder_sequence(translated) == _expected_placeholders(protected.tokens)


def restore_engineering_text(translated: str, tokens: tuple[Token, ...]) -> str:
    """Restore protected spans, rejecting any altered placeholder sequence."""

    expected = _expected_placeholders(tokens)
    actual = _placeholder_sequence(translated)
    if actual != expected:
        raise ValueError(
            "Invalid engineering placeholder sequence: "
            f"expected {expected!r}, received {actual!r}"
        )

    replacements = dict(tokens)
    return _PLACEHOLDER_RE.sub(lambda match: replacements[match.group(0)], translated or "")
