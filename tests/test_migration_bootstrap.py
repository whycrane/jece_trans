from dataclasses import replace

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text

import config
import migration_bootstrap


def _configure(monkeypatch, tmp_path):
    url = f"sqlite:///{tmp_path / 'app.db'}"
    configured = replace(config.settings, database_url=url)
    monkeypatch.setattr(migration_bootstrap, "settings", configured)
    monkeypatch.setattr(config, "settings", configured)
    return url


def test_bootstrap_stamps_complete_legacy_initial_schema(monkeypatch, tmp_path):
    url = _configure(monkeypatch, tmp_path)
    cfg = Config("alembic.ini")
    command.upgrade(cfg, "20260714_0001")
    engine = create_engine(url)
    with engine.begin() as db:
        db.execute(text("DELETE FROM alembic_version"))
    migration_bootstrap.upgrade_head()
    assert "storage_references" in inspect(engine).get_table_names()
    with engine.connect() as db:
        assert db.execute(text("SELECT version_num FROM alembic_version")).scalar() == "20260715_0004"


def test_bootstrap_rejects_unknown_schema_without_stamping(monkeypatch, tmp_path):
    url = _configure(monkeypatch, tmp_path)
    engine = create_engine(url)
    with engine.begin() as db:
        db.execute(text("CREATE TABLE mystery (id integer)"))
    with pytest.raises(RuntimeError, match="备份"):
        migration_bootstrap.upgrade_head()
    assert "alembic_version" not in inspect(engine).get_table_names()


def test_bootstrap_fresh_database(monkeypatch, tmp_path):
    url = _configure(monkeypatch, tmp_path)
    migration_bootstrap.upgrade_head()
    assert "users" in inspect(create_engine(url)).get_table_names()
