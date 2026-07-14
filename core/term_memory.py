"""Repository operations for the company-wide memory of engineering term pairs."""
from __future__ import annotations

import hashlib
from collections.abc import Iterable, Mapping
from typing import Any

from sqlalchemy import BigInteger, Select, case, func, literal, or_, select, update
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from models import TermMemory, new_id, utcnow


MAX_SOURCE_LENGTH = 200
MAX_TARGET_LENGTH = 300
MAX_DISCIPLINE_LENGTH = 64
MAX_CATEGORY_LENGTH = 64
MAX_LOOKUP_TERMS = 500
MAX_RESULT_LIMIT = 500
_UNSET = object()


class DuplicateTermError(ValueError):
    """The same discipline/source/target mapping already exists."""


class ConcurrentTermChangeError(RuntimeError):
    """A term moved after its lock groups were selected."""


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
    return _acquire_term_group_locks(
        db, dialect_name, ((discipline, source_key) for source_key in source_keys),
    )


def _acquire_term_group_locks(
    db: Session,
    dialect_name: str,
    groups: Iterable[tuple[str, str]],
) -> tuple[int, ...]:
    """Lock discipline/source groups in one deterministic global order."""
    if dialect_name == "sqlite":
        # SQLite serializes writers at the database level; uniqueness and the
        # post-write recount below provide the atomic result.
        return ()
    if dialect_name != "postgresql":
        raise RuntimeError(
            f"术语记忆仅支持 PostgreSQL 和 SQLite，当前数据库为 {dialect_name!r}"
        )
    lock_keys = tuple(sorted({
        _term_lock_key(discipline, source_key) for discipline, source_key in groups
    }))
    for lock_key in lock_keys:
        db.execute(_postgresql_advisory_lock_statement(lock_key))
    return lock_keys


def _admin_term_values(
    *, source: Any, target: Any, discipline: Any, category: Any,
) -> dict[str, str]:
    source = _bounded_text(source, "source", MAX_SOURCE_LENGTH)
    source_key = _validated_source_key(source)
    return {
        "source": source,
        "source_key": source_key,
        "target": _bounded_text(target, "target", MAX_TARGET_LENGTH),
        "discipline": _bounded_text(discipline, "discipline", MAX_DISCIPLINE_LENGTH),
        "category": _bounded_text(category, "category", MAX_CATEGORY_LENGTH),
    }


def _recalculate_conflict_groups(
    db: Session, groups: Iterable[tuple[str, str]],
) -> None:
    """Make conflict state reflect the currently persisted alternatives."""
    for discipline, source_key in sorted(set(groups)):
        rows = db.scalars(select(TermMemory).where(
            TermMemory.discipline == discipline,
            TermMemory.source_key == source_key,
        )).all()
        conflict_count = max(0, len(rows) - 1)
        for row in rows:
            if row.conflict_count != conflict_count:
                row.conflict_count = conflict_count
                row.updated_at = utcnow()
    db.flush()


def create_locked_terms(
    db: Session,
    entries: Iterable[Mapping[str, Any]],
    *,
    created_by_id: str | None,
    ignore_duplicates: bool = False,
) -> list[tuple[TermMemory, bool]]:
    """Atomically create administrator-locked terms under source-group locks."""
    validated = [_admin_term_values(
        source=entry.get("source"), target=entry.get("target"),
        discipline=entry.get("discipline", "process"),
        category=entry.get("category", "other"),
    ) for entry in entries]
    if len(validated) > MAX_LOOKUP_TERMS:
        raise ValueError(f"一次最多记录 {MAX_LOOKUP_TERMS} 个术语")
    dialect_name = db.get_bind().dialect.name
    groups = {(item["discipline"], item["source_key"]) for item in validated}
    with db.no_autoflush:
        _acquire_term_group_locks(db, dialect_name, groups)
    db.flush()
    results: list[tuple[TermMemory, bool]] = []
    for item in validated:
        if ignore_duplicates:
            existing = db.scalar(select(TermMemory).where(
                TermMemory.discipline == item["discipline"],
                TermMemory.source_key == item["source_key"],
                TermMemory.target == item["target"],
            ))
            if existing is not None:
                results.append((existing, False))
                continue
        timestamp = utcnow()
        term = TermMemory(
            id=new_id(), **item, confidence=1.0, usage_count=0,
            conflict_count=0, locked=True, created_by_id=created_by_id,
            created_at=timestamp, updated_at=timestamp,
        )
        try:
            with db.begin_nested():
                db.add(term)
                db.flush()
        except IntegrityError as err:
            if not ignore_duplicates:
                raise DuplicateTermError("该术语映射已存在") from err
            existing = db.scalar(select(TermMemory).where(
                TermMemory.discipline == item["discipline"],
                TermMemory.source_key == item["source_key"],
                TermMemory.target == item["target"],
            ))
            if existing is None:
                raise ConcurrentTermChangeError("并发术语写入后无法读取") from err
            results.append((existing, False))
        else:
            results.append((term, True))
    _recalculate_conflict_groups(db, groups)
    return results


def create_locked_term(
    db: Session, *, source: str, target: str, discipline: str,
    category: str, created_by_id: str | None,
) -> TermMemory:
    return create_locked_terms(db, [{
        "source": source, "target": target, "discipline": discipline, "category": category,
    }], created_by_id=created_by_id)[0][0]


def update_managed_term(
    db: Session,
    term_id: str,
    *,
    source: Any = _UNSET,
    target: Any = _UNSET,
    discipline: Any = _UNSET,
    category: Any = _UNSET,
) -> TermMemory | None:
    initial = db.get(TermMemory, term_id)
    if initial is None:
        return None
    old_group = (initial.discipline, initial.source_key)
    candidate_source = initial.source if source is _UNSET else _bounded_text(
        source, "source", MAX_SOURCE_LENGTH,
    )
    candidate_discipline = initial.discipline if discipline is _UNSET else _bounded_text(
        discipline, "discipline", MAX_DISCIPLINE_LENGTH,
    )
    new_group = (candidate_discipline, _validated_source_key(candidate_source))
    dialect_name = db.get_bind().dialect.name
    with db.no_autoflush:
        _acquire_term_group_locks(db, dialect_name, (old_group, new_group))
    current = db.scalar(select(TermMemory).where(
        TermMemory.id == term_id,
    ).with_for_update().execution_options(populate_existing=True))
    if current is None:
        return None
    # An explicit refresh is required for sessions whose identity map was
    # populated before another transaction committed a non-group field update.
    db.refresh(current)
    if (current.discipline, current.source_key) != old_group:
        raise ConcurrentTermChangeError("术语已被并发移动，请重试")
    values = _admin_term_values(
        source=current.source if source is _UNSET else source,
        target=current.target if target is _UNSET else target,
        discipline=current.discipline if discipline is _UNSET else discipline,
        category=current.category if category is _UNSET else category,
    )
    try:
        with db.begin_nested():
            if source is not _UNSET:
                current.source = values["source"]
                current.source_key = values["source_key"]
            if target is not _UNSET:
                current.target = values["target"]
            if discipline is not _UNSET:
                current.discipline = values["discipline"]
            if category is not _UNSET:
                current.category = values["category"]
            current.updated_at = utcnow()
            db.flush()
    except IntegrityError as err:
        raise DuplicateTermError("该术语映射已存在") from err
    _recalculate_conflict_groups(db, (old_group, new_group))
    return current


def delete_managed_term(db: Session, term_id: str) -> TermMemory | None:
    initial = db.get(TermMemory, term_id)
    if initial is None:
        return None
    old_group = (initial.discipline, initial.source_key)
    dialect_name = db.get_bind().dialect.name
    with db.no_autoflush:
        _acquire_term_group_locks(db, dialect_name, (old_group,))
    current = db.scalar(select(TermMemory).where(
        TermMemory.id == term_id,
    ).with_for_update().execution_options(populate_existing=True))
    if current is None:
        return None
    if (current.discipline, current.source_key) != old_group:
        raise ConcurrentTermChangeError("术语已被并发移动，请重试")
    db.delete(current)
    db.flush()
    _recalculate_conflict_groups(db, (old_group,))
    return current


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
