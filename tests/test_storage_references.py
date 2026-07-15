from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect as sa_inspect, select, text

from models import Asset, StorageReference, TaskRecord, TranslationVersion, User
from storage_paths import path_hash


def test_direct_task_result_assignment_syncs_and_clears_references(
    db_session, tmp_path, monkeypatch,
):
    import config as app_config

    data_dir = tmp_path / "data"
    monkeypatch.setattr(app_config, "DATA_DIR", data_dir)
    user = User(username="reference-owner")
    db_session.add(user)
    db_session.flush()
    task = TaskRecord(kind="engineering_excel", user_id=user.id)
    db_session.add(task)
    db_session.flush()

    first = data_dir / "outputs" / ("1" * 32) / "translated.xlsx"
    task.result = {"output_path": str(first)}
    db_session.commit()
    reference = db_session.scalar(select(StorageReference).where(
        StorageReference.owner_type == "task",
        StorageReference.owner_id == task.id,
    ))
    assert reference is not None
    assert reference.normalized_path == str(first.resolve())
    assert reference.ancestor_path == str(first.parent.resolve())

    second = data_dir / "outputs" / ("2" * 32) / "translated.xlsx"
    task.result = {"nested": {"files": [str(second)]}}
    db_session.commit()
    references = db_session.scalars(select(StorageReference).where(
        StorageReference.owner_type == "task",
        StorageReference.owner_id == task.id,
    )).all()
    assert [item.normalized_path for item in references] == [str(second.resolve())]

    task.result = {}
    db_session.commit()
    assert not db_session.scalars(select(StorageReference).where(
        StorageReference.owner_type == "task",
        StorageReference.owner_id == task.id,
    )).all()


def test_asset_and_version_paths_sync_to_indexed_references(db_session, tmp_path, monkeypatch):
    import config as app_config

    data_dir = tmp_path / "data"
    monkeypatch.setattr(app_config, "DATA_DIR", data_dir)
    user = User(username="version-owner")
    asset = Asset(
        sha256="a" * 64, size_bytes=1, suffix=".pdf",
        storage_path="content/aa/source.pdf",
    )
    db_session.add_all([user, asset])
    db_session.flush()
    version = TranslationVersion(
        asset_id=asset.id, created_by_id=user.id, signature="b" * 64,
        ir_path="parsed/v1/ir.json", translated_ir_path="outputs/v1/translated.json",
        pdf_path="outputs/v1/translated.pdf", output_path="outputs/v1/bundle.zip",
        package_manifest_path="outputs/v1/package/manifest.json",
    )
    db_session.add(version)
    db_session.commit()

    references = db_session.scalars(select(StorageReference)).all()
    assert {(item.owner_type, item.role) for item in references} == {
        ("asset", "storage_path"),
        ("version", "ir_path"),
        ("version", "translated_ir_path"),
        ("version", "pdf_path"),
        ("version", "output_path"),
        ("version", "package_manifest_path"),
    }
    inspector = sa_inspect(db_session.bind)
    asset_indexes = {item["name"] for item in inspector.get_indexes("assets")}
    version_indexes = {item["name"] for item in inspector.get_indexes("translation_versions")}
    assert "ix_assets_storage_path" in asset_indexes
    assert {
        "ix_translation_versions_ir_path",
        "ix_translation_versions_translated_ir_path",
        "ix_translation_versions_pdf_path",
        "ix_translation_versions_output_path",
        "ix_translation_versions_package_manifest_path",
    } <= version_indexes


def test_cleanup_reference_lookup_uses_hash_index(db_session):
    plan = db_session.execute(text(
        "EXPLAIN QUERY PLAN SELECT normalized_path FROM storage_references "
        "WHERE normalized_path_hash = :digest OR ancestor_path_hash = :digest"
    ), {"digest": path_hash("/tmp/example")}).all()
    description = " ".join(str(part) for row in plan for part in row).lower()
    assert "ix_storage_references_normalized_path_hash" in description
    assert "ix_storage_references_ancestor_path_hash" in description


def test_storage_reference_migration_backfills_and_round_trips(tmp_path, monkeypatch):
    import config as app_config

    data_dir = tmp_path / "data"
    database_url = f"sqlite:///{tmp_path / 'migration.sqlite3'}"
    monkeypatch.setattr(app_config, "DATA_DIR", data_dir)
    monkeypatch.setattr(
        app_config, "settings", replace(app_config.settings, database_url=database_url),
    )
    alembic_config = Config("alembic.ini")
    command.upgrade(alembic_config, "20260714_0002")
    engine = create_engine(database_url)
    metadata = __import__("sqlalchemy").MetaData()
    metadata.reflect(bind=engine)
    now = datetime.now(timezone.utc)
    ids = {"user": "1" * 32, "asset": "2" * 32, "version": "3" * 32, "task": "4" * 32}
    with engine.begin() as connection:
        connection.execute(metadata.tables["users"].insert(), {
            "id": ids["user"], "username": "history", "display_name": "", "email": "",
            "is_admin": False, "is_active": True, "created_at": now, "last_login_at": None,
        })
        connection.execute(metadata.tables["assets"].insert(), {
            "id": ids["asset"], "sha256": "c" * 64, "size_bytes": 1, "suffix": ".pdf",
            "storage_path": "content/cc/source.pdf", "created_at": now, "purge_after": None,
        })
        connection.execute(metadata.tables["translation_versions"].insert(), {
            "id": ids["version"], "asset_id": ids["asset"], "created_by_id": ids["user"],
            "signature": "d" * 64, "status": "done", "parser_version": "1",
            "model_fingerprint": "", "glossary_version": "", "ir_path": "parsed/v1/ir.json",
            "translated_ir_path": "outputs/v1/zh.json", "pdf_path": "outputs/v1/zh.pdf",
            "output_path": "outputs/v1/result.zip", "stats": {}, "error": "",
            "created_at": now, "deleted_at": None,
        })
        connection.execute(metadata.tables["task_records"].insert(), {
            "id": ids["task"], "kind": "engineering_excel", "user_id": ids["user"],
            "document_id": None, "version_id": ids["version"], "status": "done", "stage": "完成",
            "done": 1, "total": 1, "cancel_requested": False, "error": "",
            "result": {"output_path": "outputs/cross-id/result.xlsx"},
            "created_at": now, "updated_at": now,
        })

    command.upgrade(alembic_config, "head")
    inspector = sa_inspect(engine)
    assert "storage_references" in inspector.get_table_names()
    indexes = {item["name"] for item in inspector.get_indexes("storage_references")}
    assert {
        "ix_storage_references_normalized_path_hash",
        "ix_storage_references_ancestor_path_hash",
    } <= indexes
    with engine.connect() as connection:
        owners = set(connection.execute(text(
            "SELECT owner_type, owner_id FROM storage_references"
        )).all())
    assert {("task", ids["task"]), ("asset", ids["asset"]), ("version", ids["version"])} <= owners
    command.check(alembic_config)

    command.downgrade(alembic_config, "20260714_0002")
    inspector = sa_inspect(engine)
    assert "storage_references" not in inspector.get_table_names()
    assert "ix_assets_storage_path" not in {
        item["name"] for item in inspector.get_indexes("assets")
    }
    engine.dispose()
