from __future__ import annotations

import inspect
from dataclasses import replace

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect as sa_inspect

from core.term_memory import list_terms, lookup_terms, normalize_term_source, observe_terms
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

    assert first.id == second.id
    assert second.usage_count == 2
    assert second.confidence == pytest.approx(0.8)
    assert second.conflict_count == 0


def test_conflicting_mapping_records_conflicts_without_locking(db_session):
    first = _observe(db_session, "drum", "罐", confidence=0.8)
    second = _observe(db_session, "DRUM", "汽包", confidence=0.7)
    db_session.refresh(first)

    assert first.conflict_count == 1
    assert second.conflict_count == 1
    assert first.locked is False
    assert second.locked is False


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
        {"source": "x" * 501, "target": "译文"},
        {"source": "term", "target": ""},
        {"source": "term", "target": "x" * 1001},
        {"source": "term", "target": "译文", "confidence": 1.1},
    ):
        with pytest.raises(ValueError):
            observe_terms(db_session, "process", [observation])
        db_session.rollback()

    with pytest.raises(ValueError):
        lookup_terms(db_session, ["term"], "")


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

    assert columns["source"]["type"].length == 500
    assert columns["target"]["type"].length == 1000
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
