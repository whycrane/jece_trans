from __future__ import annotations

from collections.abc import Iterable
from typing import Any

MAX_SAFE_ERROR_CHARS = 160
MIN_SAFE_ERROR_CHARS = 8
_SENSITIVE_MARKERS = (
    "authorization",
    "api_key",
    "api-key",
    "bearer ",
    "password",
    "secret",
    "token",
)


def _printable_text(value: Any) -> str:
    raw = value if isinstance(value, str) else str(value)
    without_controls = "".join(
        character for character in raw if character.isprintable()
    )
    return " ".join(without_controls.split())


def _contains_sensitive_value(normalized: str, sensitive: str) -> bool:
    lowered = normalized.casefold()
    sensitive_lowered = sensitive.casefold()
    if len(sensitive_lowered) != 1:
        return sensitive_lowered in lowered

    start = 0
    while (index := lowered.find(sensitive_lowered, start)) >= 0:
        end = index + 1
        if (
            (index == 0 or not lowered[index - 1].isalnum())
            and (end == len(lowered) or not lowered[end].isalnum())
        ):
            return True
        start = end
    return False


def sanitize_error_detail(
    value: Any,
    *,
    sensitive_values: Iterable[str] = (),
    fallback: str = "unknown",
    max_chars: int = MAX_SAFE_ERROR_CHARS,
) -> str:
    """Return one bounded detail safe for logs, errors, and persistence."""
    if type(max_chars) is not int or max_chars < MIN_SAFE_ERROR_CHARS:
        raise ValueError(
            f"max_chars 必须是不小于 {MIN_SAFE_ERROR_CHARS} 的整数"
        )
    normalized = _printable_text(value)
    if not normalized:
        normalized = _printable_text(fallback) or "unknown"
    lowered = normalized.casefold()
    normalized_sensitive_values = tuple(
        normalized_sensitive
        for sensitive in sensitive_values
        if isinstance(sensitive, str)
        and (normalized_sensitive := _printable_text(sensitive))
    )
    if any(marker in lowered for marker in _SENSITIVE_MARKERS) or any(
        _contains_sensitive_value(normalized, sensitive)
        for sensitive in normalized_sensitive_values
    ):
        return "[已隐藏]"
    if len(normalized) <= max_chars:
        return normalized
    return normalized[: max_chars - 3] + "..."


class PDFTransError(Exception):
    """Base exception for expected application failures."""


class ContentListError(PDFTransError):
    """Raised when a content-list file cannot be processed."""


class NormalizationError(PDFTransError):
    """Raised when cross-page normalization validation fails."""


class ArchiveError(PDFTransError):
    """Raised when a MinerU result archive cannot be processed."""


class MinerUClientError(PDFTransError):
    """Raised when communication with MinerU fails."""


class MinerUConfigError(PDFTransError):
    """Raised when MinerU backend configuration is invalid."""


class WorkflowError(PDFTransError):
    """Raised when workflow input validation fails."""


class TranslationContentError(PDFTransError):
    """Raised when translation content cannot be read or written."""


class TranslationConfigError(PDFTransError):
    """Raised when translation environment configuration is incomplete."""


class TranslationClientError(PDFTransError):
    """Raised when one translation model call fails."""


class FormulaAuditError(PDFTransError):
    """Raised when a trustworthy formula audit cannot be produced."""
