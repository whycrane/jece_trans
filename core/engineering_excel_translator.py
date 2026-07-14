"""Engineering-workbook translation orchestration and deterministic QA.

The orchestration layer deliberately depends on a small injectable service
surface.  Web/database code can provide term-memory repositories, while unit
tests and offline workers can use deterministic fakes without importing
FastAPI or opening a network connection.
"""
from __future__ import annotations

import asyncio
import inspect
import json
import os
import re
import shutil
import subprocess
import tempfile
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Protocol

import config_store
from config import settings
from core.engineering_context import (
    DomainProfile,
    TaskTerm,
    TaskTermPlan,
    detect_domain,
    plan_terms,
)
from core.engineering_protection import (
    ProtectedText,
    protect_engineering_text,
    restore_engineering_text,
    validate_placeholders,
)
from core.glossary import load_glossary
from core.llm_client import llm
from core.ooxml_excel import (
    ExcelTextItem,
    WorkbookSnapshot,
    patch_workbook,
    scan_workbook,
    workbook_snapshot,
)
from core.term_memory import lookup_terms as lookup_memory_terms
from core.term_memory import observe_terms as persist_term_observations


STAGES = (
    "解析工作簿",
    "识别专业场景",
    "规划术语",
    "翻译",
    "一致性复核",
    "生成文件",
    "版式检查",
)
ProgressCb = Callable[[str, int, int], None]
CancelledCb = Callable[[], bool]
_ENGLISH = re.compile(r"[A-Za-z]{2,}")
_WORD = re.compile(r"[A-Za-z][A-Za-z0-9&+./'-]*")
_MAX_REPORT_IDS = 2_000
_MEMORY_CONFIDENCE = 0.85
_MAX_TERM_SOURCE = 80
_MAX_TERM_TARGET = 40
_MAX_TERM_WORDS = 8
_MAX_MODEL_BATCH = 50
_MAX_CONTEXT_VALUE_CHARS = 60
_MAX_CONTEXT_VALUES = 3
_MAX_CONTEXT_PROMPT_CHARS = 30_000
_TERM_CATEGORIES = {"equipment", "process", "instrument", "control", "material", "document", "other"}
_MAX_LOCKED_TERMS = 250
_MAX_TASK_TERMS = 500
_MAX_MEMORY_TEXTS = 100
_MAX_MEMORY_CANDIDATES = 500
_GUARANTEED_MEMORY_WIDTHS = tuple(range(1, _MAX_TERM_WORDS + 1))
TERM_OBSERVE_TIMEOUT_SECONDS = 3.0
_PROCESS_TERMINATE_GRACE_SECONDS = 2.0


@dataclass(frozen=True)
class EngineeringExcelResult:
    output_path: Path
    report_path: Path
    report: dict


class EngineeringServices(Protocol):
    """Injectable boundary for model calls and term-memory persistence."""

    async def detect_domain(self, samples: Iterable[Mapping[str, Any]]) -> DomainProfile: ...

    async def plan_terms(
        self,
        texts: Iterable[str],
        profile: DomainProfile,
        locked_terms: Mapping[str, str],
        memory_terms: Iterable[Any],
    ) -> TaskTermPlan: ...

    async def translate_batch(
        self,
        items: Mapping[str, str],
        *,
        profile: DomainProfile,
        terms: tuple[TaskTerm, ...],
        contexts: Mapping[str, Mapping[str, Any]],
    ) -> Any: ...

    async def observe_terms(self, discipline: str, observations: Iterable[Mapping[str, Any]]) -> Any: ...

    def locked_terms(self) -> Mapping[str, str]: ...

    def memory_terms(self, profile: DomainProfile, texts: Iterable[str]) -> Any: ...


class DefaultEngineeringServices:
    """Internal-model defaults; database term memory remains explicitly injected.

    ``session_factory`` must expose SQLAlchemy's ``begin()`` context manager.
    Lookup and observation each receive a fresh short transaction; no session is
    retained across model or rendering waits. Callback adapters remain available
    when the worker owns an equivalent short-transaction repository boundary.
    """

    def __init__(
        self,
        *,
        cfg: dict | None = None,
        session_factory: Any | None = None,
        memory_loader: Callable[[DomainProfile, Iterable[str]], Iterable[Any]] | None = None,
        term_observer: Callable[[str, Iterable[Mapping[str, Any]]], Any] | None = None,
    ) -> None:
        self.cfg = cfg
        self._session_factory = session_factory
        self._memory_loader = memory_loader
        self._term_observer = term_observer
        self.memory_enabled = bool(
            session_factory is not None or memory_loader is not None or term_observer is not None
        )
        self.memory_write_enabled = bool(session_factory is not None or term_observer is not None)

    def _cfg(self) -> dict:
        return self.cfg if self.cfg is not None else config_store.get()

    def locked_terms(self) -> Mapping[str, str]:
        return load_glossary()

    def _memory_terms_from_db(
        self, discipline: str, candidates: tuple[str, ...]
    ) -> tuple[dict[str, Any], ...]:
        """Synchronous repository boundary; only call through ``to_thread``."""
        with self._session_factory.begin() as db:
            rows = lookup_memory_terms(
                db, candidates, discipline, limit=min(_MAX_MEMORY_CANDIDATES, len(candidates))
            )
            return tuple({
                "source": row.source,
                "target": row.target,
                "category": row.category,
                "confidence": row.confidence,
                "protected": row.locked,
                "ambiguous": row.conflict_count > 0,
            } for row in rows)

    async def memory_terms(
        self, profile: DomainProfile, texts: Iterable[str]
    ) -> Iterable[Any]:
        texts = tuple(texts)
        if self._memory_loader:
            result = await asyncio.to_thread(self._memory_loader, profile, texts)
            return await result if inspect.isawaitable(result) else result
        if self._session_factory is None:
            return ()
        candidates = _memory_lookup_candidates(texts)
        if not candidates:
            return ()
        # The Session is created, consumed and closed entirely inside one worker
        # thread. Deployments should additionally configure database-side
        # statement_timeout/lock_timeout; thread offloading protects the event
        # loop but cannot abort a database driver blocked below Python.
        return await asyncio.to_thread(
            self._memory_terms_from_db, profile.disciplines[0], candidates
        )

    async def detect_domain(self, samples: Iterable[Mapping[str, Any]]) -> DomainProfile:
        return await detect_domain(samples, llm, self._cfg())

    async def plan_terms(
        self,
        texts: Iterable[str],
        profile: DomainProfile,
        locked_terms: Mapping[str, str],
        memory_terms: Iterable[Any],
    ) -> TaskTermPlan:
        return await plan_terms(texts, profile, locked_terms, memory_terms, llm, self._cfg())

    async def translate_batch(
        self,
        items: Mapping[str, str],
        *,
        profile: DomainProfile,
        terms: tuple[TaskTerm, ...],
        contexts: Mapping[str, Mapping[str, Any]],
    ) -> Any:
        lines = [f"当前专业：{_bounded_context_text(profile.prompt_profile)}。"]
        if terms:
            lines.append("本批术语（仅在语义命中时采用）：")
            lines.extend(
                f"- {_bounded_context_text(term.source)} => {_bounded_context_text(term.target)}"
                for term in terms[:50]
            )
        context_payload = _bounded_model_context(items, contexts)
        lines.append("以下 context 按业务 ID 提供有限同行/同列表头和邻接信息，仅用于消歧：")
        lines.append(json.dumps(context_payload, ensure_ascii=False, separators=(",", ":")))
        return await llm.translate_engineering_batch(
            dict(items), "\n".join(lines) + "\n", cfg=self._cfg()
        )

    async def observe_terms(self, discipline: str, observations: Iterable[Mapping[str, Any]]) -> Any:
        observations = tuple(observations)
        if self._term_observer is not None:
            result = await asyncio.to_thread(self._term_observer, discipline, observations)
            return await result if inspect.isawaitable(result) else result
        if self._session_factory is None:
            return None

        return await asyncio.to_thread(
            self._observe_terms_in_db, discipline, observations
        )

    def _observe_terms_in_db(
        self, discipline: str, observations: tuple[Mapping[str, Any], ...]
    ) -> tuple[Any, ...]:
        """Synchronous repository boundary; Session never crosses threads."""
        with self._session_factory.begin() as db:
            rows = persist_term_observations(db, discipline, observations)
            return tuple(row.id for row in rows)


def _bounded_context_text(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    return " ".join(value.split())[:_MAX_CONTEXT_VALUE_CHARS]


def _bounded_model_context(
    items: Mapping[str, str], contexts: Mapping[str, Mapping[str, Any]]
) -> dict[str, dict[str, Any]]:
    if set(items) != set(contexts):
        raise ValueError("翻译上下文 ID 集必须与输入 ID 集一致")
    result: dict[str, dict[str, Any]] = {}

    def values(value: Any) -> list[str]:
        raw = [value] if isinstance(value, str) else (
            list(value) if isinstance(value, (list, tuple)) else []
        )
        return [
            text for item in raw[:_MAX_CONTEXT_VALUES]
            if (text := _bounded_context_text(item))
        ]

    for item_id in items:
        source = contexts[item_id]
        result[item_id] = {
            "sheet": _bounded_context_text(source.get("sheet")),
            "cell": _bounded_context_text(source.get("cell")),
            "row": values(source.get("row")),
            "column": values(source.get("column")),
        }
    encoded = json.dumps(result, ensure_ascii=False, separators=(",", ":"))
    if len(encoded) > _MAX_CONTEXT_PROMPT_CHARS:
        raise ValueError("工程翻译批次上下文超过安全上限")
    return result


def _fair_index_order(length: int) -> tuple[int, ...]:
    """Return endpoints first, then recursively fill the largest visible gaps."""
    if length <= 0:
        return ()
    if length == 1:
        return (0,)
    order = [0, length - 1]
    intervals = [(0, length - 1)]
    while intervals:
        next_intervals: list[tuple[int, int]] = []
        for left, right in intervals:
            if right - left <= 1:
                continue
            middle = (left + right) // 2
            order.append(middle)
            next_intervals.extend(((left, middle), (middle, right)))
        intervals = next_intervals
    return tuple(dict.fromkeys(order))


def _memory_width_candidates(tokenised: list[list[str]], width: int) -> tuple[str, ...]:
    offset_orders = [
        _fair_index_order(max(0, len(words) - width + 1)) for words in tokenised
    ]
    cell_order = _fair_index_order(len(tokenised))
    phrases: list[str] = []
    emitted: set[tuple[int, int]] = set()

    def add(cell_index: int, depth: int) -> None:
        offsets = offset_orders[cell_index]
        if depth >= len(offsets):
            return
        offset = offsets[depth]
        position = (cell_index, offset)
        if position in emitted:
            return
        emitted.add(position)
        phrase = " ".join(tokenised[cell_index][offset:offset + width])
        if len(phrase) <= _MAX_TERM_SOURCE:
            phrases.append(phrase)

    # Preserve both ends of the first and last representative cells. This keeps
    # terms at either end of a late worksheet cell visible even with a 62-item
    # per-width budget, while the next layer still covers cells across the sheet.
    for cell_index in cell_order[:2]:
        add(cell_index, 0)
        add(cell_index, 1)
    for cell_index in cell_order:
        add(cell_index, 0)

    max_depth = max((len(offsets) for offsets in offset_orders), default=0)
    for depth in range(1, max_depth):
        for cell_index in cell_order:
            add(cell_index, depth)
    return tuple(phrases)


def _memory_lookup_candidates(texts: Iterable[str]) -> tuple[str, ...]:
    all_texts = list(texts)
    if len(all_texts) > _MAX_MEMORY_TEXTS:
        all_texts = [
            all_texts[(index * (len(all_texts) - 1)) // (_MAX_MEMORY_TEXTS - 1)]
            for index in range(_MAX_MEMORY_TEXTS)
        ]
    tokenised: list[list[str]] = []
    for text in all_texts:
        tokenised.append(_WORD.findall(text)[:40])

    candidates: list[str] = []
    seen: set[str] = set()
    by_width = {
        width: _memory_width_candidates(tokenised, width)
        for width in range(1, _MAX_TERM_WORDS + 1)
    }

    def add(phrase: str) -> bool:
        key = _normalise_phrase(phrase)
        if not key or key in seen:
            return False
        seen.add(key)
        candidates.append(phrase)
        return True

    quota = _MAX_MEMORY_CANDIDATES // len(_GUARANTEED_MEMORY_WIDTHS)
    positions = {width: 0 for width in by_width}
    for width in _GUARANTEED_MEMORY_WIDTHS:
        accepted = 0
        phrases = by_width[width]
        while positions[width] < len(phrases) and accepted < quota:
            phrase = phrases[positions[width]]
            positions[width] += 1
            accepted += int(add(phrase))

    # Sparse workbooks may not use every guaranteed width. Fill any remainder
    # round-robin so no single n-gram width or early worksheet cell monopolises it.
    widths = tuple(by_width)
    while len(candidates) < _MAX_MEMORY_CANDIDATES:
        advanced = False
        for width in widths:
            phrases = by_width[width]
            while positions[width] < len(phrases):
                phrase = phrases[positions[width]]
                positions[width] += 1
                advanced = True
                if add(phrase):
                    break
            if len(candidates) >= _MAX_MEMORY_CANDIDATES:
                break
        if not advanced:
            break
    return tuple(candidates)


def _cancel(cancelled: CancelledCb) -> None:
    if cancelled():
        raise asyncio.CancelledError("工程 Excel 翻译已取消")


def _progress(progress: ProgressCb, stage: str, done: int, total: int) -> None:
    progress(stage, done, total)


def _business_id(item: ExcelTextItem) -> str:
    # Sheet names may legally contain '#'; the two trailing fragments are the
    # OOXML storage identity and source digest.
    return item.id.rsplit("#", 2)[0]


def _domain_samples(source: Path, items: tuple[ExcelTextItem, ...]) -> list[dict[str, Any]]:
    grouped: dict[str, list[ExcelTextItem]] = {}
    for item in items:
        grouped.setdefault(item.sheet_name, []).append(item)
    samples = []
    for sheet, sheet_items in grouped.items():
        representatives = sheet_items if len(sheet_items) <= 8 else (
            sheet_items[:4] + sheet_items[-4:]
        )
        samples.append({
            "filename": source.name,
            "sheet_name": sheet,
            "title": representatives[0].text if representatives else "",
            "representative_phrases": [item.text for item in representatives],
        })
    return samples


def _normalise_response(response: Any) -> tuple[dict[str, str], bool]:
    """Return a response mapping and whether duplicate keys were observed."""
    if isinstance(response, Mapping):
        pairs = list(response.items())
    elif isinstance(response, (list, tuple)):
        pairs = list(response)
        if any(not isinstance(pair, (list, tuple)) or len(pair) != 2 for pair in pairs):
            return {}, False
    else:
        return {}, False
    result: dict[str, str] = {}
    duplicate = False
    for key, value in pairs:
        if not isinstance(key, str) or not isinstance(value, str):
            return {}, duplicate
        if key in result:
            duplicate = True
        result[key] = value.strip()
    return result, duplicate


def _term_tokens(value: str) -> tuple[str, ...]:
    normalised = unicodedata.normalize("NFKC", value).casefold()
    return tuple(
        token for token in re.findall(r"\w+|[^\w\s]", normalised, re.UNICODE)
        if token not in {"-", "‐", "‑", "–", "—"}
    )


def _select_active_terms(plan: TaskTermPlan) -> tuple[TaskTerm, ...]:
    conflicts = {source.casefold() for source in plan.conflicts}
    ranked = sorted(
        plan.terms,
        key=lambda term: (
            not term.protected,
            term.ambiguous or term.source.casefold() in conflicts,
            -term.confidence,
            -len(term.source),
            _normalise_phrase(term.source),
        ),
    )
    return tuple(ranked[:_MAX_TASK_TERMS])


def select_matching_engineering_terms(
    plan: TaskTermPlan,
    texts: Iterable[str],
    *,
    limit: int = _MAX_TASK_TERMS,
    protected_limit: int = _MAX_LOCKED_TERMS,
) -> tuple[TaskTerm, ...]:
    """Boundary-match and rank terms without ever displacing locked terms."""
    values = tuple(str(text) for text in texts)
    protected = tuple(term for term in plan.terms if term.protected)
    ordinary = tuple(term for term in plan.terms if not term.protected)

    def matched(terms: tuple[TaskTerm, ...]) -> set[TaskTerm]:
        if not terms:
            return set()
        matcher = _TermMatcher(terms)
        return {term for text in values for term in matcher.find(text)}

    protected_hits = matched(protected)
    if len(protected_hits) > protected_limit:
        raise ValueError(f"当前文件实际命中锁定术语超过 {protected_limit} 条，无法安全翻译")
    if len(protected_hits) > limit:
        raise ValueError(f"当前文件实际命中锁定术语超过术语批次上限 {limit} 条")
    ordinary_hits = matched(ordinary)
    conflicts = {source.casefold() for source in plan.conflicts}
    ranked_protected = sorted(
        protected_hits,
        key=lambda term: (-term.confidence, -len(term.source), _normalise_phrase(term.source)),
    )
    ranked_ordinary = sorted(
        ordinary_hits,
        key=lambda term: (
            term.ambiguous or term.source.casefold() in conflicts,
            -term.confidence, -len(term.source), _normalise_phrase(term.source),
        ),
    )
    return tuple((ranked_protected + ranked_ordinary)[:limit])


class _TermMatcher:
    """One Unicode tokenization plus a bounded trie walk per text."""

    def __init__(self, terms: tuple[TaskTerm, ...]) -> None:
        self.terms = terms
        self._trie: dict[str, Any] = {}
        for index, term in enumerate(terms):
            node = self._trie
            for token in _term_tokens(term.source):
                node = node.setdefault(token, {})
            node.setdefault(None, []).append(index)
        self.scan_count = 0

    def find(self, text: str) -> tuple[TaskTerm, ...]:
        self.scan_count += 1
        tokens = _term_tokens(text)
        found: list[TaskTerm] = []
        seen: set[int] = set()
        for start in range(len(tokens)):
            node = self._trie
            end = start
            while end < len(tokens):
                token = tokens[end]
                child = node.get(token)
                if child is None:
                    break
                node = child
                for index in node.get(None, ()):
                    if index not in seen:
                        seen.add(index)
                        found.append(self.terms[index])
                end += 1
        return tuple(found)

    def index(
        self,
        items: Iterable[ExcelTextItem],
        protected_texts: Mapping[str, ProtectedText] | None = None,
    ) -> dict[str, tuple[TaskTerm, ...]]:
        return {
            item.id: self.find(
                protected_texts[item.id].text if protected_texts is not None else item.text
            )
            for item in items
        }


def _matched_locked_terms(
    locked: Mapping[str, str],
    items: tuple[ExcelTextItem, ...],
    protected_texts: Mapping[str, ProtectedText],
) -> dict[str, str]:
    return match_locked_engineering_terms(
        locked, (protected_texts[item.id].text for item in items)
    )


def match_locked_engineering_terms(
    locked: Mapping[str, str], texts: Iterable[str], *, limit: int = _MAX_LOCKED_TERMS,
) -> dict[str, str]:
    """Return only token-boundary locked-term hits in deterministic order."""
    entries = sorted(
        ((str(source).strip(), str(target).strip()) for source, target in locked.items()),
        key=lambda item: (_normalise_phrase(item[0]), item[1]),
    )
    terms = tuple(TaskTerm(source, target, "locked", 1.0, protected=True)
                  for source, target in entries if source and target)
    matcher = _TermMatcher(terms)
    matched = {term for text in texts for term in matcher.find(str(text))}
    if len(matched) > limit:
        raise ValueError(f"当前文件实际命中锁定术语超过 {limit} 条，无法安全翻译")
    ordered = sorted(matched, key=lambda term: (_normalise_phrase(term.source), term.target))
    return {term.source: term.target for term in ordered}


def _contexts(items: Iterable[ExcelTextItem]) -> dict[str, dict[str, Any]]:
    return {
        _business_id(item): {
            "sheet": item.sheet_name,
            "cell": item.cell_ref,
            "row": list(item.row_context),
            "column": list(item.column_context),
            "source_digest": item.id.rsplit("#source=", 1)[-1],
        }
        for item in items
    }


async def _request_exact(
    services: EngineeringServices,
    batch: list[ExcelTextItem],
    protected: Mapping[str, ProtectedText],
    profile: DomainProfile,
    plan: TaskTermPlan,
    hit_index: Mapping[str, tuple[TaskTerm, ...]],
    cancelled: CancelledCb,
) -> tuple[dict[str, str], str | None]:
    payload = {_business_id(item): protected[item.id].text for item in batch}
    contexts = _contexts(batch)
    conflict_keys = {source.casefold() for source in plan.conflicts}
    batch_terms = tuple(dict.fromkeys(
        term
        for item in batch
        for term in hit_index.get(item.id, ())
        if term.protected or (
            not term.ambiguous
            and term.confidence >= _MEMORY_CONFIDENCE
            and term.source.casefold() not in conflict_keys
        )
    ))
    expected = set(payload)
    _cancel(cancelled)
    try:
        response = await services.translate_batch(
            payload, profile=profile, terms=batch_terms, contexts=contexts
        )
    except asyncio.CancelledError:
        raise
    except Exception:
        return {}, "模型请求失败"
    values, duplicate = _normalise_response(response)
    if duplicate or set(values) != expected or any(not value for value in values.values()):
        return {}, "模型返回的 ID 或空值校验失败"
    if any(not validate_placeholders(protected[item.id], values[_business_id(item)]) for item in batch):
        return {}, "工程占位符校验失败"
    for item in batch:
        translated = values[_business_id(item)]
        for term in hit_index.get(item.id, ()):
            if term.protected and term.target not in translated:
                return {}, "锁定术语校验失败"
    return values, None


async def _translate_items(
    items: tuple[ExcelTextItem, ...],
    services: EngineeringServices,
    profile: DomainProfile,
    plan: TaskTermPlan,
    hit_index: Mapping[str, tuple[TaskTerm, ...]],
    protected: Mapping[str, ProtectedText],
    progress: ProgressCb,
    cancelled: CancelledCb,
    *,
    batch_size: int,
    retries: int,
) -> tuple[dict[str, str], list[dict[str, str]], int, list[str]]:
    translations = {item.id: item.text for item in items}
    candidates = [item for item in items if _ENGLISH.search(protected[item.id].text)]
    failures: dict[str, str] = {}
    translated_ids: list[str] = []
    _progress(progress, STAGES[3], 0, len(candidates))
    done = 0
    effective_batch = min(_MAX_MODEL_BATCH, max(1, batch_size))
    for offset in range(0, len(candidates), effective_batch):
        _cancel(cancelled)
        batch = candidates[offset : offset + effective_batch]
        values, reason = await _request_exact(
            services, batch, protected, profile, plan, hit_index, cancelled
        )
        if reason is not None:
            # The first whole-batch attempt consumes one retry unit for every ID.
            # Remaining budget is spent on isolated cells, so no ID can trigger
            # more than ``retries`` endpoint requests.
            values = {}
            for item in batch:
                single_reason = reason
                for _ in range(max(0, retries - 1)):
                    single, single_reason = await _request_exact(
                        services, [item], protected, profile, plan, hit_index, cancelled
                    )
                    if single_reason is None:
                        values.update(single)
                        break
                if single_reason is not None:
                    failures[_business_id(item)] = single_reason

        for item in batch:
            business_id = _business_id(item)
            if business_id not in values:
                continue
            try:
                restored = restore_engineering_text(values[business_id], protected[item.id].tokens)
            except ValueError:
                failures[business_id] = "工程占位符恢复失败"
                continue
            translations[item.id] = restored
            translated_ids.append(item.id)
        done += len(batch)
        _progress(progress, STAGES[3], done, len(candidates))
    failure_records = [
        {"id": item_id, "reason": reason} for item_id, reason in failures.items()
    ]
    return translations, failure_records[:_MAX_REPORT_IDS], len(failures), translated_ids


def _quality_findings(
    items: tuple[ExcelTextItem, ...],
    translations: Mapping[str, str],
    translated_ids: Iterable[str],
    plan: TaskTermPlan,
    hit_index: Mapping[str, tuple[TaskTerm, ...]],
) -> tuple[list[str], list[dict[str, str]], list[str], int]:
    translated_set = set(translated_ids)
    residual: list[str] = []
    term_issues: list[dict[str, str]] = []
    low_confidence: list[str] = []
    conflict_keys = {source.casefold() for source in plan.conflicts}
    for item in items:
        if item.id not in translated_set:
            continue
        translated = translations[item.id]
        remainder = protect_engineering_text(translated).text
        if _ENGLISH.search(remainder):
            residual.append(_business_id(item))
        for term in hit_index.get(item.id, ()):
            if term.ambiguous or term.source.casefold() in conflict_keys or term.confidence < _MEMORY_CONFIDENCE:
                low_confidence.append(_business_id(item))
                continue
            if term.target not in translated:
                term_issues.append({"id": _business_id(item), "reason": "术语未采用"})
    unique_low_confidence = list(dict.fromkeys(low_confidence))
    return (
        list(dict.fromkeys(residual))[:_MAX_REPORT_IDS],
        term_issues[:_MAX_REPORT_IDS],
        unique_low_confidence[:_MAX_REPORT_IDS],
        len(unique_low_confidence),
    )


def _memory_observations(
    items: tuple[ExcelTextItem, ...],
    translations: Mapping[str, str],
    translated_ids: Iterable[str],
    plan: TaskTermPlan,
    hit_index: Mapping[str, tuple[TaskTerm, ...]],
) -> list[dict[str, Any]]:
    translated_set = set(translated_ids)
    full_cells = {
        _normalise_phrase(value)
        for item in items
        for value in (item.text, translations[item.id])
        if value.strip()
    }
    context_leaks: set[str] = set()
    for item in items:
        for values in (item.row_context, item.column_context):
            cleaned = [value for value in values if value.strip()]
            for width in range(1, len(cleaned) + 1):
                for offset in range(len(cleaned) - width + 1):
                    context_leaks.add(
                        _normalise_phrase(" ".join(cleaned[offset:offset + width]))
                    )
    conflicts = {source.casefold() for source in plan.conflicts}
    observations = []
    cells_by_term: dict[TaskTerm, list[str]] = {}
    for item_id, terms in hit_index.items():
        for term in terms:
            cells_by_term.setdefault(term, []).append(item_id)
    for term, matching_ids in cells_by_term.items():
        source = term.source.strip()
        target = term.target.strip()
        used = any(
            item_id in translated_set and target in translations[item_id]
            for item_id in matching_ids
        )
        if safe_term_observation(
            term, full_values=full_cells, context_values=context_leaks,
            conflict_keys=conflicts, used=used,
        ):
            observations.append({
                "source": source,
                "target": target,
                "category": term.category,
                "confidence": term.confidence,
            })
    return observations


def _normalise_phrase(value: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", value).split()).casefold()


def _safe_term_phrase(value: str) -> bool:
    if not value or any(marker in value for marker in ("{{P", "\n", "\r", "\t", "|", ";")):
        return False
    if protect_engineering_text(value).tokens:
        return False
    punctuation = re.findall(r"[^\w\s\u3400-\u9fff]", value, flags=re.UNICODE)
    return len(punctuation) <= 3


def safe_term_observation(
    term: TaskTerm,
    *,
    full_values: set[str],
    context_values: set[str],
    conflict_keys: set[str],
    used: bool,
    reject_context_containment: bool = False,
) -> bool:
    """Shared privacy/quality gate for persistent automatic term memory.

    Inputs are normalized values. Full segments are equality-only guards;
    bounded context fragments additionally reject containment in either
    direction so proprietary phrases cannot masquerade as terminology.
    """
    source = term.source.strip()
    target = term.target.strip()
    source_key = _normalise_phrase(source)
    target_key = _normalise_phrase(target)
    context_leak = any(
        source_key == value or target_key == value or (
            reject_context_containment and (
                source_key in value or value in source_key
                or target_key in value or value in target_key
            )
        ) for value in context_values if value
    )
    return bool(
        used
        and not term.protected
        and not term.ambiguous
        and term.confidence >= _MEMORY_CONFIDENCE
        and source.casefold() not in conflict_keys
        and source_key not in full_values
        and target_key not in full_values
        and not context_leak
        and len(source) <= _MAX_TERM_SOURCE
        and len(target) <= _MAX_TERM_TARGET
        and len(_WORD.findall(source)) <= _MAX_TERM_WORDS
        and term.category in _TERM_CATEGORIES
        and _safe_term_phrase(source)
        and _safe_term_phrase(target)
    )


def _snapshot_changes(before: WorkbookSnapshot, after: WorkbookSnapshot) -> list[str]:
    changes = []
    for field in before.__dataclass_fields__:
        if getattr(before, field) != getattr(after, field):
            changes.append(field)
    return changes


def _cell_statistics(total: int, translated: int, failed: int) -> dict[str, int]:
    skipped = total - translated - failed
    if min(total, translated, failed, skipped) < 0:
        raise ValueError("工程 Excel 单元格统计不一致")
    return {
        "total_text_cells": total,
        "translated_cells": translated,
        "skipped_cells": skipped,
        "failed_cells": failed,
    }


def _safe_report_label(value: str, source_values: set[str], limit: int = 40) -> str:
    cleaned = " ".join(value.split())[:limit]
    normalised = _normalise_phrase(cleaned)
    if not cleaned or protect_engineering_text(cleaned).tokens:
        return ""
    for source in source_values:
        if normalised == source or normalised in source or source in normalised:
            return ""
    return cleaned


def _report_domain(profile: DomainProfile, items: tuple[ExcelTextItem, ...]) -> dict[str, Any]:
    source_values = {_normalise_phrase(item.text) for item in items if item.text.strip()}

    def label(value: str, fallback: str = "未公开") -> str:
        return _safe_report_label(value, source_values) or fallback

    return {
        "industry": label(profile.industry),
        "disciplines": [label(value) for value in profile.disciplines[:8]],
        "document_type": label(profile.document_type),
        "subdomains": [label(value) for value in profile.subdomains[:8]],
        "confidence": profile.confidence,
        "evidence_count": len(profile.evidence),
        "prompt_profile": label(profile.prompt_profile),
    }


def _atomic_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_name: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", prefix=f".{path.name}.", suffix=".tmp",
            dir=path.parent, delete=False,
        ) as handle:
            temp_name = handle.name
            json.dump(payload, handle, ensure_ascii=False, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, path)
        temp_name = None
    finally:
        if temp_name:
            Path(temp_name).unlink(missing_ok=True)


def _best_effort_unlink(path: Path | None) -> None:
    if path is None:
        return
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


def _prepare_report_backup(report_path: Path) -> tuple[Path | None, bool]:
    if not report_path.exists():
        return None, False
    with tempfile.NamedTemporaryFile(
        prefix=f".{report_path.name}.", suffix=".backup", dir=report_path.parent, delete=False
    ) as handle:
        backup = Path(handle.name)
    shutil.copy2(report_path, backup)
    return backup, True


def _publish_artifacts(
    staged_report: Path,
    report_path: Path,
    staged_output: Path,
    output_path: Path,
    report_backup: Path | None,
    report_existed: bool,
) -> None:
    """Publish report first and output as the final commit marker.

    No call after the output ``os.replace`` may fail. If output publication fails,
    the prior report is restored so callers never observe a new report paired with
    an old workbook.
    """
    try:
        os.replace(staged_report, report_path)
        os.replace(staged_output, output_path)
    except Exception:
        if report_existed and report_backup is not None and report_backup.exists():
            os.replace(report_backup, report_path)
        elif not report_existed:
            report_path.unlink(missing_ok=True)
        raise


async def _observe_after_commit(
    services: EngineeringServices,
    discipline: str,
    observations: list[dict[str, Any]],
) -> str:
    """Bounded best-effort observation after the delivery commit point."""
    task = asyncio.create_task(services.observe_terms(discipline, observations))

    def consume(done: asyncio.Task) -> None:
        try:
            done.exception()
        except BaseException:
            pass

    try:
        await asyncio.wait_for(
            asyncio.shield(task), timeout=TERM_OBSERVE_TIMEOUT_SECONDS
        )
    except asyncio.TimeoutError:
        task.cancel()
        task.add_done_callback(consume)
        return "warning"
    except asyncio.CancelledError:
        task.cancel()
        task.add_done_callback(consume)
        current = asyncio.current_task()
        if current is not None and hasattr(current, "uncancel"):
            current.uncancel()
        return "warning"
    except Exception:
        return "warning"
    return "ok"


def _finalize_report_after_commit(report_path: Path, report: dict[str, Any]) -> dict[str, Any]:
    """Persist the final observation state without invalidating delivered output.

    Publication has already committed at this point, so a report rewrite failure is
    best-effort. In that case return the report which is actually readable on disk
    (normally the already-published ``pending`` report) instead of claiming a state
    which was never persisted.
    """
    try:
        _atomic_json(report_path, report)
        return report
    except Exception:
        try:
            persisted = json.loads(report_path.read_text(encoding="utf-8"))
            if isinstance(persisted, dict):
                return persisted
        except (OSError, UnicodeError, json.JSONDecodeError):
            pass
        fallback = dict(report)
        fallback["term_memory"] = dict(report.get("term_memory", {}))
        fallback["term_memory"]["status"] = "warning"
        return fallback


def render_smoke_check(path: Path, soffice: str = "soffice", timeout: int = 180) -> dict:
    """Render with an isolated LibreOffice profile; every render failure is a warning."""
    binary = shutil.which(soffice)
    if binary is None:
        return {"status": "warning", "reason": "服务器未安装LibreOffice"}
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        profile = root / "profile"
        output = root / "output"
        profile.mkdir()
        output.mkdir()
        command = [
            binary,
            "--headless",
            f"-env:UserInstallation={profile.as_uri()}",
            "--convert-to",
            "pdf",
            "--outdir",
            str(output),
            str(path),
        ]
        try:
            completed = subprocess.run(
                command, capture_output=True, text=True, timeout=timeout, check=False
            )
        except (subprocess.TimeoutExpired, OSError):
            return {"status": "warning", "reason": "LibreOffice渲染超时或无法启动"}
        pdf = output / f"{path.stem}.pdf"
        if completed.returncode != 0 or not pdf.is_file() or pdf.stat().st_size == 0:
            return {"status": "warning", "reason": "LibreOffice无法导出文件"}
        try:
            import fitz

            with fitz.open(pdf) as rendered:
                pages = rendered.page_count
        except Exception:
            return {"status": "warning", "reason": "LibreOffice导出的PDF无法验证"}
        return {"status": "ok", "pages": pages} if pages else {
            "status": "warning", "reason": "LibreOffice导出的PDF页数为零", "pages": 0,
        }


async def _read_bounded_stream(stream: Any, limit: int = 64 * 1024) -> bytes:
    if stream is None:
        return b""
    kept = bytearray()
    while True:
        chunk = await stream.read(8192)
        if not chunk:
            break
        if len(kept) < limit:
            kept.extend(chunk[: limit - len(kept)])
    return bytes(kept)


async def _stop_process(
    process: Any, wait_task: asyncio.Task, grace: float | None = None
) -> None:
    grace = _PROCESS_TERMINATE_GRACE_SECONDS if grace is None else grace
    if process.returncode is not None:
        await asyncio.shield(wait_task)
        return
    try:
        process.terminate()
    except ProcessLookupError:
        pass
    try:
        await asyncio.wait_for(asyncio.shield(wait_task), timeout=grace)
        return
    except asyncio.TimeoutError:
        pass
    if process.returncode is None:
        try:
            process.kill()
        except ProcessLookupError:
            pass
    await asyncio.shield(wait_task)


async def _cleanup_render_process(
    process: Any,
    wait_task: asyncio.Task,
    stdout_task: asyncio.Task,
    stderr_task: asyncio.Task,
) -> None:
    try:
        await _stop_process(process, wait_task)
    finally:
        await asyncio.gather(stdout_task, stderr_task, return_exceptions=True)


async def _cleanup_render_uninterruptibly(
    process: Any,
    wait_task: asyncio.Task,
    stdout_task: asyncio.Task,
    stderr_task: asyncio.Task,
) -> bool:
    """Finish child cleanup despite repeated cancellation of the caller.

    Returns whether an additional cancellation arrived while cleanup was running.
    The cleanup itself lives in an independent task so shielding it cannot be
    defeated by repeated ``Task.cancel()`` calls on the translation task.
    """
    cleanup = asyncio.create_task(
        _cleanup_render_process(process, wait_task, stdout_task, stderr_task)
    )
    interrupted = False
    while True:
        try:
            await asyncio.shield(cleanup)
        except asyncio.CancelledError:
            if cleanup.done():
                cleanup.result()
            interrupted = True
            current = asyncio.current_task()
            if current is not None and hasattr(current, "uncancel"):
                current.uncancel()
            continue
        break
    cleanup.result()
    return interrupted


async def async_render_smoke_check(
    path: Path,
    soffice: str = "soffice",
    timeout: float = 180,
    cancelled: CancelledCb | None = None,
) -> dict:
    """Cancellable LibreOffice render used by the async translation pipeline."""
    cancelled = cancelled or (lambda: False)
    binary = shutil.which(soffice)
    if binary is None:
        return {"status": "warning", "reason": "服务器未安装LibreOffice"}
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        profile = root / "profile"
        output = root / "output"
        profile.mkdir()
        output.mkdir()
        command = [
            binary,
            "--headless",
            f"-env:UserInstallation={profile.as_uri()}",
            "--convert-to",
            "pdf",
            "--outdir",
            str(output),
            str(path),
        ]
        try:
            process = await asyncio.create_subprocess_exec(
                *command,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except OSError:
            return {"status": "warning", "reason": "LibreOffice无法启动"}

        wait_task = asyncio.create_task(process.wait())
        stdout_task = asyncio.create_task(_read_bounded_stream(process.stdout))
        stderr_task = asyncio.create_task(_read_bounded_stream(process.stderr))
        deadline = asyncio.get_running_loop().time() + max(0.01, timeout)
        cleanup_complete = False
        try:
            while not wait_task.done():
                if cancelled():
                    raise asyncio.CancelledError("LibreOffice版式检查已取消")
                remaining = deadline - asyncio.get_running_loop().time()
                if remaining <= 0:
                    interrupted = await _cleanup_render_uninterruptibly(
                        process, wait_task, stdout_task, stderr_task
                    )
                    cleanup_complete = True
                    if interrupted:
                        raise asyncio.CancelledError("LibreOffice版式检查已取消")
                    return {"status": "warning", "reason": "LibreOffice渲染超时"}
                try:
                    await asyncio.wait_for(asyncio.shield(wait_task), min(0.1, remaining))
                except asyncio.TimeoutError:
                    continue
            await asyncio.gather(stdout_task, stderr_task, return_exceptions=True)
        except BaseException:
            if not cleanup_complete:
                await _cleanup_render_uninterruptibly(
                    process, wait_task, stdout_task, stderr_task
                )
            raise

        pdf = output / f"{path.stem}.pdf"
        if process.returncode != 0 or not pdf.is_file() or pdf.stat().st_size == 0:
            return {"status": "warning", "reason": "LibreOffice无法导出文件"}
        try:
            import fitz

            with fitz.open(pdf) as rendered:
                pages = rendered.page_count
        except Exception:
            return {"status": "warning", "reason": "LibreOffice导出的PDF无法验证"}
        return {"status": "ok", "pages": pages} if pages else {
            "status": "warning", "reason": "LibreOffice导出的PDF页数为零", "pages": 0,
        }


async def translate_engineering_excel(
    source: str | os.PathLike[str],
    output: str | os.PathLike[str],
    *,
    services: EngineeringServices | None = None,
    progress: ProgressCb | None = None,
    cancelled: CancelledCb | None = None,
    report_path: str | os.PathLike[str] | None = None,
    batch_size: int | None = None,
    max_retries: int | None = None,
    soffice: str = "soffice",
) -> EngineeringExcelResult:
    """Translate ordinary XLSX text constants while preserving package structure."""
    source_path = Path(source)
    output_path = Path(output)
    report_file = Path(report_path) if report_path else output_path.with_name("quality-report.json")
    if source_path.resolve() == output_path.resolve():
        raise ValueError("工程 Excel 输出路径不能覆盖源文件")
    if report_file.resolve() in {source_path.resolve(), output_path.resolve()}:
        raise ValueError("质量报告路径必须与源文件和输出文件不同")
    services = services or DefaultEngineeringServices()
    progress = progress or (lambda _stage, _done, _total: None)
    cancelled = cancelled or (lambda: False)
    retries = max(1, max_retries if max_retries is not None else settings.max_retries)
    batch_size = max(1, batch_size if batch_size is not None else settings.excel_batch_size)

    _cancel(cancelled)
    _progress(progress, STAGES[0], 0, 1)
    scan = scan_workbook(source_path)
    before = scan.snapshot
    items = scan.items
    _progress(progress, STAGES[0], 1, 1)

    _cancel(cancelled)
    _progress(progress, STAGES[1], 0, 1)
    profile = await services.detect_domain(_domain_samples(source_path, items))
    if not isinstance(profile, DomainProfile):
        raise ValueError("专业场景识别服务必须返回 DomainProfile")
    _progress(progress, STAGES[1], 1, 1)

    _cancel(cancelled)
    _progress(progress, STAGES[2], 0, 1)
    texts = tuple(dict.fromkeys(item.text for item in items))
    protected_texts = {item.id: protect_engineering_text(item.text) for item in items}
    locked = _matched_locked_terms(dict(services.locked_terms()), items, protected_texts)
    memory_result = services.memory_terms(profile, texts)
    if inspect.isawaitable(memory_result):
        memory_result = await memory_result
    memories = tuple(memory_result)
    plan = await services.plan_terms(texts, profile, locked, memories)
    if not isinstance(plan, TaskTermPlan):
        raise ValueError("术语规划服务必须返回 TaskTermPlan")
    active_terms = select_matching_engineering_terms(
        plan, (protected.text for protected in protected_texts.values())
    )
    matcher = _TermMatcher(active_terms)
    hit_index = matcher.index(items, protected_texts)
    _progress(progress, STAGES[2], 1, 1)

    _cancel(cancelled)
    translations, failures, failed_count, translated_ids = await _translate_items(
        items, services, profile, plan, hit_index, protected_texts, progress, cancelled,
        batch_size=batch_size, retries=retries,
    )

    _cancel(cancelled)
    _progress(progress, STAGES[4], 0, 1)
    residual, term_issues, low_confidence, low_confidence_count = _quality_findings(
        items, translations, translated_ids, plan, hit_index
    )
    _progress(progress, STAGES[4], 1, 1)

    _cancel(cancelled)
    _progress(progress, STAGES[5], 0, 1)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    report_file.parent.mkdir(parents=True, exist_ok=True)
    staging_path: Path | None = None
    staging_report: Path | None = None
    report_backup: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            prefix=f".{output_path.name}.", suffix=".xlsx", dir=output_path.parent, delete=False
        ) as handle:
            staging_path = Path(handle.name)
        with tempfile.NamedTemporaryFile(
            prefix=f".{report_file.name}.", suffix=".json", dir=report_file.parent, delete=False
        ) as handle:
            staging_report = Path(handle.name)
        patch_workbook(source_path, staging_path, translations)
        _cancel(cancelled)
        after = workbook_snapshot(staging_path)
        structural_changes = _snapshot_changes(before, after)
        if structural_changes:
            raise ValueError("工程工作簿结构校验失败：" + ", ".join(structural_changes))
        _cancel(cancelled)
        _progress(progress, STAGES[5], 1, 1)

        _cancel(cancelled)
        _progress(progress, STAGES[6], 0, 1)
        render = await async_render_smoke_check(
            staging_path, soffice=soffice, cancelled=cancelled
        )
        _cancel(cancelled)
        _progress(progress, STAGES[6], 1, 1)

        memory_enabled = bool(getattr(services, "memory_enabled", True))
        memory_write_enabled = bool(getattr(services, "memory_write_enabled", memory_enabled))
        observations = (
            _memory_observations(items, translations, translated_ids, plan, hit_index)
            if memory_write_enabled else []
        )
        _cancel(cancelled)
        if not memory_enabled:
            memory_status = "disabled"
        elif not memory_write_enabled:
            memory_status = "readonly"
        elif observations:
            memory_status = "pending"
        else:
            memory_status = "skipped"

        translated_set = set(translated_ids)
        cell_statistics = _cell_statistics(len(items), len(translated_set), failed_count)
        protected_count = sum(len(protect_engineering_text(item.text).tokens) for item in items)
        preexisting_errors = sum(1 for value in before.nontext_values if value[2] == "e")
        report: dict[str, Any] = {
            "domain": _report_domain(profile, items),
            "term_plan": {
                "term_count": min(len(plan.terms), _MAX_TASK_TERMS),
                "active_term_count": len(active_terms),
                "dropped_term_count": max(0, len(plan.terms) - len(active_terms)),
                "conflict_count": len(plan.conflicts),
            },
            **cell_statistics,
            "failures": failures,
            "low_confidence_cells": low_confidence,
            "low_confidence_cell_count": low_confidence_count,
            "skipped_formula_cells": len(before.formulas),
            "protected_token_count": protected_count,
            "preexisting_error_cells": preexisting_errors,
            "drawing_parts": len(before.drawing_parts),
            "drawing_text_warning": bool(before.drawing_parts),
            "formula_changes": 0,
            "structural_changes": [],
            "term_issues": term_issues,
            "english_residual_cells": residual,
            "term_memory": {"status": memory_status, "observed": len(observations)},
            "render_check": render,
        }
        _atomic_json(staging_report, report)
        report_backup, report_existed = _prepare_report_backup(report_file)
        _cancel(cancelled)
        # Explicit commit point: no await, model call, render, callback, or report
        # construction follows this check. Output replacement is the final marker.
        _publish_artifacts(
            staging_report, report_file, staging_path, output_path,
            report_backup, report_existed,
        )
        staging_report = None
        staging_path = None
        # The output replacement above is the commit point. From here onward a
        # cancellation request cannot turn a successfully delivered task into a
        # failure. Term memory is strictly best-effort and only sees committed work.
        if observations and memory_write_enabled:
            report["term_memory"]["status"] = await _observe_after_commit(
                services, profile.disciplines[0], observations
            )
            report = _finalize_report_after_commit(report_file, report)
        return EngineeringExcelResult(output_path, report_file, report)
    finally:
        _best_effort_unlink(staging_path)
        _best_effort_unlink(staging_report)
        _best_effort_unlink(report_backup)


__all__ = [
    "DefaultEngineeringServices",
    "EngineeringExcelResult",
    "EngineeringServices",
    "STAGES",
    "async_render_smoke_check",
    "render_smoke_check",
    "safe_term_observation",
    "select_matching_engineering_terms",
    "match_locked_engineering_terms",
    "translate_engineering_excel",
]
