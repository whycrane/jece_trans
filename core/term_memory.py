"""Repository operations for the company-wide memory of engineering term pairs."""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

from sqlalchemy import Select, or_, select
from sqlalchemy.orm import Session

from models import TermMemory


MAX_SOURCE_LENGTH = 500
MAX_TARGET_LENGTH = 1000
MAX_DISCIPLINE_LENGTH = 100
MAX_CATEGORY_LENGTH = 100
MAX_LOOKUP_TERMS = 500
MAX_RESULT_LIMIT = 500


def normalize_term_source(source: str) -> str:
    """Return the case- and whitespace-insensitive lookup key for a term."""
    if not isinstance(source, str):
        raise ValueError("source 必须是字符串")
    return " ".join(source.split()).casefold()


def _bounded_text(value: Any, field: str, max_length: int) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{field} 必须是字符串")
    value = value.strip()
    if not value:
        raise ValueError(f"{field} 必须是非空字符串")
    if len(value) > max_length:
        raise ValueError(f"{field} 最长为 {max_length} 个字符")
    return value


def _confidence(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("confidence 必须是 0 到 1 之间的数字")
    result = float(value)
    if not 0 <= result <= 1:
        raise ValueError("confidence 必须是 0 到 1 之间的数字")
    return result


def _limit(value: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= MAX_RESULT_LIMIT:
        raise ValueError(f"limit 必须是 1 到 {MAX_RESULT_LIMIT} 之间的整数")
    return value


def _ranked(statement: Select[tuple[TermMemory]]) -> Select[tuple[TermMemory]]:
    return statement.order_by(
        TermMemory.locked.desc(),
        TermMemory.confidence.desc(),
        TermMemory.usage_count.desc(),
        TermMemory.conflict_count.asc(),
        TermMemory.created_at.asc(),
        TermMemory.id.asc(),
    )


def lookup_terms(
    db: Session,
    sources: Iterable[str],
    discipline: str,
    limit: int = 100,
) -> list[TermMemory]:
    """Return ranked candidate mappings for normalized sources in one discipline."""
    discipline = _bounded_text(discipline, "discipline", MAX_DISCIPLINE_LENGTH)
    limit = _limit(limit)
    source_list = list(sources)
    if len(source_list) > MAX_LOOKUP_TERMS:
        raise ValueError(f"一次最多查询 {MAX_LOOKUP_TERMS} 个术语")
    source_keys: list[str] = []
    for source in source_list:
        source = _bounded_text(source, "source", MAX_SOURCE_LENGTH)
        key = normalize_term_source(source)
        if key not in source_keys:
            source_keys.append(key)
    if not source_keys:
        return []
    statement = select(TermMemory).where(
        TermMemory.discipline == discipline,
        TermMemory.source_key.in_(source_keys),
    )
    return list(db.scalars(_ranked(statement).limit(limit)))


def _observation_value(observation: Any, field: str, default: Any = None) -> Any:
    if isinstance(observation, Mapping):
        return observation.get(field, default)
    return getattr(observation, field, default)


def _validated_observation(observation: Any) -> dict[str, Any]:
    if isinstance(observation, Mapping):
        unexpected = set(observation) - {"source", "target", "category", "confidence"}
        if unexpected:
            raise ValueError("observation 只能包含术语对、分类和置信度")
    source = _bounded_text(_observation_value(observation, "source"), "source", MAX_SOURCE_LENGTH)
    target = _bounded_text(_observation_value(observation, "target"), "target", MAX_TARGET_LENGTH)
    category = _bounded_text(
        _observation_value(observation, "category", "other"),
        "category",
        MAX_CATEGORY_LENGTH,
    )
    confidence = _confidence(_observation_value(observation, "confidence", 0.0))
    return {
        "source": source,
        "source_key": normalize_term_source(source),
        "target": target,
        "category": category,
        "confidence": confidence,
    }


def observe_terms(
    db: Session,
    discipline: str,
    observations: Iterable[Any],
    model_fingerprint: str = "",
) -> list[TermMemory]:
    """Record term-pair evidence without committing or retaining source context.

    ``model_fingerprint`` is intentionally ignored: the schema is limited to term
    pairs and contains no model metadata or secret-bearing raw payload fields.
    """
    del model_fingerprint
    discipline = _bounded_text(discipline, "discipline", MAX_DISCIPLINE_LENGTH)
    validated = [_validated_observation(item) for item in observations]
    results: list[TermMemory] = []
    for item in validated:
        candidates = list(db.scalars(select(TermMemory).where(
            TermMemory.discipline == discipline,
            TermMemory.source_key == item["source_key"],
        )))
        matching = next((row for row in candidates if row.target == item["target"]), None)
        conflicting = [row for row in candidates if row.target != item["target"]]

        if matching is None:
            matching = TermMemory(discipline=discipline, usage_count=1, **item)
            if conflicting:
                matching.conflict_count = 1
            db.add(matching)
        else:
            matching.usage_count += 1
            matching.confidence = max(matching.confidence, item["confidence"])
            if matching.category == "other" and item["category"] != "other":
                matching.category = item["category"]
            if conflicting:
                matching.conflict_count += 1

        for row in conflicting:
            row.conflict_count += 1
        db.flush()
        results.append(matching)
    return results


def list_terms(
    db: Session,
    *,
    discipline: str | None = None,
    search: str = "",
    limit: int = 100,
    offset: int = 0,
) -> list[TermMemory]:
    """List ranked term candidates for a later administrator interface."""
    limit = _limit(limit)
    if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
        raise ValueError("offset 必须是非负整数")
    statement = select(TermMemory)
    if discipline is not None:
        discipline = _bounded_text(discipline, "discipline", MAX_DISCIPLINE_LENGTH)
        statement = statement.where(TermMemory.discipline == discipline)
    if search:
        search = _bounded_text(search, "search", MAX_SOURCE_LENGTH)
        search_key = normalize_term_source(search)
        statement = statement.where(or_(
            TermMemory.source_key.contains(search_key),
            TermMemory.target.contains(search),
        ))
    return list(db.scalars(_ranked(statement).offset(offset).limit(limit)))
