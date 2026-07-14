from __future__ import annotations

import inspect
from dataclasses import replace
from datetime import datetime, timezone

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect as sa_inspect, select
from sqlalchemy.dialects import postgresql

from core.term_memory import (
    _acquire_source_locks,
    _postgresql_advisory_lock_statement,
    _term_lock_key,
    _term_upsert_statement,
    list_terms,
    lookup_terms,
    normalize_term_source,
    observe_terms,
)
from models import TermMemory, TranslationVersion


def _observe(db_session, source: str, target: str, *, discipline: str = "process", **extra):
    return observe_terms(
        db_session,
        discipline,
        [{"source": source, "target": target, **extra}],
    )[0]


def test_locked_low_frequency_beats_frequent_unlocked(db_session):
    unlocked = _observe(db_session, "control valve", "控制阀", confidence=0.99)
    unlocked.usage_count = 100
    locked = _observe(db_session, "Control Valve", "调节阀", confidence=0.2)
    locked.locked = True
    db_session.flush()

    matches = lookup_terms(db_session, [" CONTROL   VALVE "], "process")

    assert [item.target for item in matches] == ["调节阀", "控制阀"]


def test_observation_increments_matching_usage_and_updates_evidence(db_session):
    first = _observe(db_session, "heat exchanger", "换热器", category="equipment", confidence=0.4)
    second = _observe(db_session, "Heat Exchanger", "换热器", category="equipment", confidence=0.8)
    third = _observe(db_session, "HEAT EXCHANGER", "换热器", category="other", confidence=0.3)

    assert first.id == second.id
    assert second.id == third.id
    assert third.usage_count == 3
    assert third.confidence == pytest.approx(0.8)
    assert third.category == "equipment"
    assert third.conflict_count == 0


def test_conflicting_mapping_records_conflicts_without_locking(db_session):
    first = _observe(db_session, "drum", "罐", confidence=0.8)
    second = _observe(db_session, "DRUM", "汽包", confidence=0.7)
    db_session.refresh(first)

    assert first.conflict_count == 1
    assert second.conflict_count == 0
    assert first.locked is False
    assert second.locked is False


def test_reobserving_alternative_increments_usage_not_its_conflicts(db_session):
    first = _observe(db_session, "drum", "罐", confidence=0.7)
    second = _observe(db_session, "DRUM", "汽包", confidence=0.7)
    repeated = _observe(db_session, "drum", "汽包", confidence=0.7)
    db_session.refresh(first)

    assert repeated.id == second.id
    assert repeated.usage_count == 2
    assert repeated.conflict_count == 0
    assert first.conflict_count == 2
    assert [row.target for row in lookup_terms(db_session, ["drum"], "process")] == ["汽包", "罐"]


def test_observing_conflict_refreshes_preloaded_alternative(db_session):
    first = _observe(db_session, "drum", "罐", confidence=0.7)
    assert lookup_terms(db_session, ["drum"], "process")[0] is first

    _observe(db_session, "DRUM", "汽包", confidence=0.7)
    candidates = lookup_terms(db_session, ["drum"], "process")

    assert next(row for row in candidates if row.target == "罐").conflict_count == 1


def test_batch_returns_final_conflict_state_with_nonexpiring_session(db_session):
    rows = observe_terms(
        db_session,
        "process",
        [
            {"source": "drum", "target": "罐", "confidence": 0.7},
            {"source": "DRUM", "target": "汽包", "confidence": 0.7},
            {"source": " drum ", "target": "汽包", "confidence": 0.7},
        ],
    )

    assert rows[0].conflict_count == 2
    assert rows[0].usage_count == 1
    assert rows[1].id == rows[2].id
    assert rows[2].usage_count == 2
    assert rows[2].conflict_count == 0


def test_lookup_isolated_by_discipline(db_session):
    _observe(db_session, "header", "总管", discipline="process")
    _observe(db_session, "header", "集管", discipline="piping")

    assert [row.target for row in lookup_terms(db_session, ["header"], "process")] == ["总管"]
    assert [row.target for row in lookup_terms(db_session, ["header"], "piping")] == ["集管"]


def test_case_and_whitespace_are_normalized_for_lookup(db_session):
    row = _observe(db_session, "  Pressure   Gauge  ", "压力表")

    assert row.source == "Pressure   Gauge"
    assert row.source_key == "pressure gauge"
    assert normalize_term_source(" PRESSURE\tGAUGE ") == "pressure gauge"
    assert lookup_terms(db_session, ["pressure gauge"], "process")[0].id == row.id


def test_validation_rejects_empty_overlong_and_invalid_confidence(db_session):
    for observation in (
        {"source": "", "target": "译文"},
        {"source": "x" * 201, "target": "译文"},
        {"source": "term", "target": ""},
        {"source": "term", "target": "x" * 301},
        {"source": "term", "target": "译文", "confidence": 1.1},
    ):
        with pytest.raises(ValueError):
            observe_terms(db_session, "process", [observation])
        db_session.rollback()

    with pytest.raises(ValueError):
        lookup_terms(db_session, ["term"], "")


def test_normalized_source_key_length_is_validated_after_casefold(db_session):
    assert len("İ" * 101) == 101
    assert len(normalize_term_source("İ" * 101)) == 202

    with pytest.raises(ValueError, match="source_key"):
        _observe(db_session, "İ" * 101, "译文")

    accepted = _observe(db_session, "泵" * 200, "译文")
    assert len(accepted.source_key) == 200


def test_repeated_observations_use_atomic_increment(db_session):
    for _ in range(25):
        _observe(db_session, "pump", "泵", confidence=0.5)

    rows = list(db_session.scalars(select(TermMemory)))
    assert len(rows) == 1
    assert rows[0].usage_count == 25


def test_postgresql_upsert_compiles_with_conflict_update():
    timestamp = datetime.now(timezone.utc)
    statement = _term_upsert_statement(
        "postgresql",
        {
            "id": "a" * 32,
            "source": "pump",
            "source_key": "pump",
            "target": "泵",
            "discipline": "process",
            "category": "equipment",
            "confidence": 0.8,
            "usage_count": 1,
            "conflict_count": 0,
            "locked": False,
            "created_by_id": None,
            "created_at": timestamp,
            "updated_at": timestamp,
        },
    )

    compiled = str(statement.compile(dialect=postgresql.dialect()))
    assert "ON CONFLICT (source_key, target, discipline) DO UPDATE" in compiled
    assert "usage_count = (term_memories.usage_count +" in compiled


def test_postgresql_advisory_lock_key_and_sql_are_stable():
    key = _term_lock_key("process", "pump")

    assert key == -83611079101246764
    assert key == _term_lock_key("process", "pump")
    assert key != _term_lock_key("piping", "pump")
    assert key != _term_lock_key("process", "valve")
    assert -(2**63) <= key < 2**63
    compiled = str(
        _postgresql_advisory_lock_statement(key).compile(dialect=postgresql.dialect())
    )
    assert "pg_advisory_xact_lock" in compiled


def test_postgresql_locks_are_acquired_once_in_global_key_order():
    class RecordingSession:
        def __init__(self):
            self.recorded: list[int] = []

        def execute(self, statement):
            self.recorded.append(next(iter(statement.compile().params.values())))

    session = RecordingSession()
    acquired = _acquire_source_locks(
        session,
        "postgresql",
        "process",
        ["zeta", "alpha", "zeta", "middle"],
    )

    assert acquired == tuple(sorted(set(acquired)))
    assert session.recorded == list(acquired)
    assert len(acquired) == 3


def test_observe_postgresql_path_locks_before_building_upsert(db_session, monkeypatch):
    import core.term_memory as repository

    events: list[str] = []
    original_upsert = repository._term_upsert_statement

    def record_locks(db, dialect_name, discipline, source_keys):
        assert dialect_name == "postgresql"
        events.append("locks")
        return ()

    def record_upsert(dialect_name, values):
        assert dialect_name == "postgresql"
        events.append("upsert")
        return original_upsert("sqlite", values)

    monkeypatch.setattr(repository, "_acquire_source_locks", record_locks)
    monkeypatch.setattr(repository, "_term_upsert_statement", record_upsert)
    monkeypatch.setattr(db_session.bind.dialect, "name", "postgresql")

    repository.observe_terms(
        db_session,
        "process",
        [{"source": "pump", "target": "泵"}],
    )

    assert events == ["locks", "upsert"]


def test_ranking_and_list_search_helper(db_session):
    high_usage = _observe(db_session, "pump", "泵", category="equipment", confidence=0.8)
    high_usage.usage_count = 20
    low_conflict = _observe(db_session, "pump", "水泵", category="equipment", confidence=0.8)
    low_conflict.usage_count = 20
    high_usage.conflict_count = 3
    low_conflict.conflict_count = 1
    db_session.flush()

    assert [row.target for row in lookup_terms(db_session, ["pump"], "process")] == ["水泵", "泵"]
    assert [row.target for row in list_terms(db_session, search="PUMP", discipline="process")] == ["水泵", "泵"]


def test_term_memory_has_only_bounded_term_pair_fields(db_session):
    columns = {column.name for column in TermMemory.__table__.columns}

    assert "context" not in columns
    assert "sentence" not in columns
    assert "raw_response" not in columns
    assert "model_fingerprint" not in columns
    assert {"source", "source_key", "target", "discipline", "category"} <= columns
    assert "model_fingerprint" in inspect.signature(observe_terms).parameters
    with pytest.raises(ValueError):
        observe_terms(
            db_session,
            "process",
            [{"source": "pump", "target": "泵", "context": "full source sentence"}],
        )


def test_model_fields_constraints_and_output_path(db_session):
    inspector = sa_inspect(db_session.bind)
    columns = {column["name"]: column for column in inspector.get_columns("term_memories")}
    unique_sets = {tuple(item["column_names"]) for item in inspector.get_unique_constraints("term_memories")}
    indexes = {item["name"]: tuple(item["column_names"]) for item in inspector.get_indexes("term_memories")}

    assert columns["source"]["type"].length == 200
    assert columns["source_key"]["type"].length == 200
    assert columns["target"]["type"].length == 300
    assert columns["discipline"]["type"].length == 64
    assert columns["category"]["type"].length == 64
    assert ("source_key", "target", "discipline") in unique_sets
    assert indexes["ix_term_memories_source_key"] == ("source_key",)
    assert indexes["ix_term_memories_discipline"] == ("discipline",)
    assert TranslationVersion.__table__.columns.output_path.nullable is False


def test_migration_round_trip_uses_disposable_database(tmp_path, monkeypatch):
    import config as app_config

    database_path = tmp_path / "migration.sqlite3"
    database_url = f"sqlite:///{database_path}"
    monkeypatch.setattr(
        app_config,
        "settings",
        replace(app_config.settings, database_url=database_url),
    )
    alembic_config = Config("alembic.ini")

    command.upgrade(alembic_config, "head")
    engine = create_engine(database_url)
    inspector = sa_inspect(engine)
    assert "term_memories" in inspector.get_table_names()
    version_columns = {column["name"]: column for column in inspector.get_columns("translation_versions")}
    assert version_columns["output_path"]["nullable"] is False
    command.check(alembic_config)

    command.downgrade(alembic_config, "20260714_0001")
    inspector = sa_inspect(engine)
    assert "term_memories" not in inspector.get_table_names()
    assert "output_path" not in {
        column["name"] for column in inspector.get_columns("translation_versions")
    }
    engine.dispose()
