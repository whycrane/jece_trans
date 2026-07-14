"""Repository operations for the company-wide memory of engineering term pairs."""
from __future__ import annotations

import hashlib
from collections.abc import Iterable, Mapping
from typing import Any

from sqlalchemy import BigInteger, Select, case, func, literal, or_, select, update
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from models import TermMemory, new_id, utcnow


MAX_SOURCE_LENGTH = 200
MAX_TARGET_LENGTH = 300
MAX_DISCIPLINE_LENGTH = 64
MAX_CATEGORY_LENGTH = 64
MAX_LOOKUP_TERMS = 500
MAX_RESULT_LIMIT = 500


def normalize_term_source(source: str) -> str:
    """Return the case- and whitespace-insensitive lookup key for a term."""
    if not isinstance(source, str):
        raise ValueError("source 必须是字符串")
    return " ".join(source.split()).casefold()


def _validated_source_key(source: str) -> str:
    source_key = normalize_term_source(source)
    if len(source_key) > MAX_SOURCE_LENGTH:
        raise ValueError(f"source_key 最长为 {MAX_SOURCE_LENGTH} 个字符")
    return source_key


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
        key = _validated_source_key(source)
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
        "source_key": _validated_source_key(source),
        "target": target,
        "category": category,
        "confidence": confidence,
    }


def _term_upsert_statement(dialect_name: str, values: Mapping[str, Any]):
    """Build the native atomic increment for supported production/test databases."""
    if dialect_name == "postgresql":
        statement = postgresql_insert(TermMemory).values(**values)
    elif dialect_name == "sqlite":
        statement = sqlite_insert(TermMemory).values(**values)
    else:
        raise RuntimeError(
            f"术语记忆仅支持 PostgreSQL 和 SQLite，当前数据库为 {dialect_name!r}"
        )
    excluded = statement.excluded
    return statement.on_conflict_do_update(
        index_elements=["source_key", "target", "discipline"],
        set_={
            "usage_count": TermMemory.usage_count + 1,
            "confidence": case(
                (excluded.confidence > TermMemory.confidence, excluded.confidence),
                else_=TermMemory.confidence,
            ),
            "category": case(
                (
                    (TermMemory.category == "other") & (excluded.category != "other"),
                    excluded.category,
                ),
                else_=TermMemory.category,
            ),
            "updated_at": values["updated_at"],
        },
    ).returning(TermMemory.id)


def _term_lock_key(discipline: str, source_key: str) -> int:
    """Map a discipline/source pair to a stable signed PostgreSQL lock key."""
    discipline_bytes = discipline.encode("utf-8")
    source_bytes = source_key.encode("utf-8")
    payload = (
        len(discipline_bytes).to_bytes(2, "big")
        + discipline_bytes
        + len(source_bytes).to_bytes(2, "big")
        + source_bytes
    )
    digest = hashlib.blake2b(
        payload,
        digest_size=8,
        person=b"JCECterms",
    ).digest()
    return int.from_bytes(digest, "big", signed=True)


def _postgresql_advisory_lock_statement(lock_key: int):
    return select(func.pg_advisory_xact_lock(literal(lock_key, type_=BigInteger())))


def _acquire_source_locks(
    db: Session,
    dialect_name: str,
    discipline: str,
    source_keys: Iterable[str],
) -> tuple[int, ...]:
    """Acquire every transaction lock in one global order before term writes."""
    if dialect_name == "sqlite":
        # SQLite serializes writers at the database level; no process lock is used.
        return ()
    if dialect_name != "postgresql":
        raise RuntimeError(
            f"术语记忆仅支持 PostgreSQL 和 SQLite，当前数据库为 {dialect_name!r}"
        )
    lock_keys = tuple(sorted({
        _term_lock_key(discipline, source_key) for source_key in source_keys
    }))
    for lock_key in lock_keys:
        db.execute(_postgresql_advisory_lock_statement(lock_key))
    return lock_keys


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
    if len(validated) > MAX_LOOKUP_TERMS:
        raise ValueError(f"一次最多记录 {MAX_LOOKUP_TERMS} 个术语")
    bind = db.get_bind()
    dialect_name = bind.dialect.name
    if dialect_name not in {"postgresql", "sqlite"}:
        raise RuntimeError(
            f"术语记忆仅支持 PostgreSQL 和 SQLite，当前数据库为 {dialect_name!r}"
        )
    # PostgreSQL sessions must lock all sources before any flush or term mutation.
    # A global signed-key order prevents multi-source transactions from inverting.
    with db.no_autoflush:
        _acquire_source_locks(
            db,
            dialect_name,
            discipline,
            (item["source_key"] for item in validated),
        )
    db.flush()
    matching_ids: list[str] = []
    for item in validated:
        timestamp = utcnow()
        values = {
            "id": new_id(),
            "discipline": discipline,
            "usage_count": 1,
            "conflict_count": 0,
            "locked": False,
            "created_by_id": None,
            "created_at": timestamp,
            "updated_at": timestamp,
            **item,
        }
        matching_id = db.execute(
            _term_upsert_statement(dialect_name, values)
        ).scalar_one()
        db.execute(update(TermMemory).where(
            TermMemory.discipline == discipline,
            TermMemory.source_key == item["source_key"],
            TermMemory.target != item["target"],
        ).values(
            conflict_count=TermMemory.conflict_count + 1,
            updated_at=timestamp,
        ).execution_options(synchronize_session=False))
        matching_ids.append(matching_id)
    if not matching_ids:
        return []

    # Core UPDATEs bypass the identity map. Refresh every candidate for each
    # affected source so preloaded alternatives also reflect contradictions.
    affected_keys = {item["source_key"] for item in validated}
    refreshed = list(db.scalars(select(TermMemory).where(
        TermMemory.discipline == discipline,
        TermMemory.source_key.in_(affected_keys),
    ).execution_options(populate_existing=True)))
    refreshed_by_id = {item.id: item for item in refreshed}
    try:
        return [refreshed_by_id[matching_id] for matching_id in matching_ids]
    except KeyError as exc:  # Defensive: RETURNING must identify persisted rows.
        raise RuntimeError("术语记忆写入后无法读取") from exc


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
