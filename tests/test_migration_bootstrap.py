from dataclasses import replace
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text

import config
import migration_bootstrap
from models import Base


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


def test_bootstrap_stamps_complete_base_metadata_schema_with_empty_version(monkeypatch, tmp_path):
    url = _configure(monkeypatch, tmp_path)
    engine = create_engine(url)
    Base.metadata.create_all(engine)
    with engine.begin() as db:
        db.execute(text("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)"))
    migration_bootstrap.upgrade_head()
    assert "storage_references" in inspect(engine).get_table_names()
    with engine.connect() as db:
        assert db.execute(text("SELECT version_num FROM alembic_version")).scalar() == "20260715_0004"


def test_bootstrap_accepts_unique_indexes_but_not_plain_indexes(monkeypatch, tmp_path):
    url = _configure(monkeypatch, tmp_path)
    engine = create_engine(url)
    Base.metadata.create_all(engine)
    assert migration_bootstrap._legacy_metadata_schema(engine)
    with engine.begin() as db:
        db.execute(text("DROP INDEX ix_users_username"))
        db.execute(text("CREATE INDEX ix_users_username ON users (username)"))
    assert not migration_bootstrap._legacy_metadata_schema(engine)


def test_bootstrap_cli_upgrades_safe_copy_of_real_app_db(tmp_path):
    source = Path("data/app.db")
    if not source.exists():
        pytest.skip("没有本地 app.db 副本可验证")
    database = tmp_path / "app.db"
    shutil.copy2(source, database)
    result = subprocess.run(
        [sys.executable, "-m", "migration_bootstrap"], cwd=Path.cwd(), check=False,
        env={**os.environ, "DATABASE_URL": f"sqlite:///{database}"},
        capture_output=True, text=True,
    )
    assert result.returncode == 0, result.stderr
    with create_engine(f"sqlite:///{database}").connect() as db:
        assert db.execute(text("SELECT version_num FROM alembic_version")).scalar() == "20260715_0004"
