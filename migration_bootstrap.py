"""Safely bridge pre-Alembic production databases into the migration chain."""
from __future__ import annotations

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text

from config import settings
from models import Base

_REVISION = "20260714_0001"
_INITIAL = {
    "users": {"id", "username", "display_name", "email", "is_admin", "is_active", "created_at", "last_login_at"},
    "assets": {"id", "sha256", "size_bytes", "suffix", "storage_path", "created_at", "purge_after"},
    "user_documents": {"id", "asset_id", "user_id", "filename", "created_at", "deleted_at", "access_source"},
    "document_grants": {"id", "asset_id", "grantee_id", "granted_by_id", "created_at"},
    "translation_versions": {"id", "asset_id", "created_by_id", "signature", "status", "parser_version", "model_fingerprint", "glossary_version", "ir_path", "translated_ir_path", "pdf_path", "stats", "error", "created_at", "deleted_at"},
    "task_records": {"id", "kind", "user_id", "document_id", "version_id", "status", "stage", "done", "total", "cancel_requested", "error", "result", "created_at", "updated_at"},
    "reading_states": {"id", "user_id", "asset_id", "version_id", "progress", "anchor", "bookmarks", "updated_at"},
    "audit_events": {"id", "actor_id", "action", "asset_id", "target_user_id", "metadata_json", "created_at"},
}


def _has_unique_columns(inspector, table: str, columns: tuple[str, ...]) -> bool:
    """Accept a database-enforced unique constraint or an equivalent unique index.

    SQLite reflects ``Column(unique=True, index=True)`` as only a unique index,
    while Alembic's initial migration has a table-level unique constraint too.
    Both forms protect the identity key; a plain index does not.
    """
    expected = tuple(columns)
    constraints = inspector.get_unique_constraints(table)
    indexes = inspector.get_indexes(table)
    return any(tuple(item.get("column_names") or ()) == expected for item in constraints) or any(
        bool(item.get("unique")) and tuple(item.get("column_names") or ()) == expected
        for item in indexes
    )


def _matches_schema(engine, expected_tables: dict[str, set[str]], required_unique: dict[str, tuple[tuple[str, ...], ...]]) -> bool:
    """Require an exact known table/column footprint before stamping a database."""
    inspector = inspect(engine)
    names = set(inspector.get_table_names())
    allowed = set(expected_tables) | {"alembic_version"}
    if names - allowed or not set(expected_tables).issubset(names):
        return False
    for table, required in expected_tables.items():
        if {column["name"] for column in inspector.get_columns(table)} != required:
            return False
    return all(
        _has_unique_columns(inspector, table, columns)
        for table, unique_sets in required_unique.items()
        for columns in unique_sets
    )


def _legacy_initial_schema(engine) -> bool:
    return _matches_schema(engine, _INITIAL, {
        "users": (("username",),),
        "assets": (("sha256",),),
        "user_documents": (("asset_id", "user_id"),),
        "document_grants": (("asset_id", "grantee_id"),),
    })


def _legacy_metadata_schema(engine) -> bool:
    """Recognize the pre-Alembic SQLite schema made by ``Base.create_all``."""
    tables = {
        table.name: {column.name for column in table.columns}
        for table in Base.metadata.sorted_tables
    }
    return _matches_schema(engine, tables, {
        "users": (("username",),),
        "assets": (("sha256",),),
        "user_documents": (("asset_id", "user_id"),),
        "document_grants": (("asset_id", "grantee_id", "granted_by_id"),),
        "translation_versions": (("asset_id", "signature"),),
        "term_memories": (("source_key", "target", "discipline"),),
        "reading_states": (("user_id", "asset_id"),),
        "storage_references": (("owner_type", "owner_id", "role", "normalized_path_hash"),),
    })


def _legacy_pre_package_schema(engine) -> bool:
    """Recognize Base.create_all databases made immediately before revision 0005."""
    tables = {
        table.name: {column.name for column in table.columns}
        for table in Base.metadata.sorted_tables
    }
    tables["translation_versions"].discard("package_manifest_path")
    return _matches_schema(engine, tables, {
        "users": (("username",),),
        "assets": (("sha256",),),
        "user_documents": (("asset_id", "user_id"),),
        "document_grants": (("asset_id", "grantee_id", "granted_by_id"),),
        "translation_versions": (("asset_id", "signature"),),
        "term_memories": (("source_key", "target", "discipline"),),
        "reading_states": (("user_id", "asset_id"),),
        "storage_references": (("owner_type", "owner_id", "role", "normalized_path_hash"),),
    })


def _legacy_pre_output_package_schema(engine) -> bool:
    """Recognize a short-lived 0004 metadata build that missed output_path."""
    tables = {
        table.name: {column.name for column in table.columns}
        for table in Base.metadata.sorted_tables
    }
    tables["translation_versions"].difference_update({"output_path", "package_manifest_path"})
    common = _matches_schema(engine, tables, {
        "users": (("username",),),
        "assets": (("sha256",),),
        "user_documents": (("asset_id", "user_id"),),
        "translation_versions": (("asset_id", "signature"),),
        "term_memories": (("source_key", "target", "discipline"),),
        "reading_states": (("user_id", "asset_id"),),
        "storage_references": (("owner_type", "owner_id", "role", "normalized_path_hash"),),
    })
    if not common:
        return False
    inspector = inspect(engine)
    grant_shape = _has_unique_columns(
        inspector, "document_grants", ("asset_id", "grantee_id")
    ) or _has_unique_columns(
        inspector, "document_grants", ("asset_id", "grantee_id", "granted_by_id")
    )
    return grant_shape


def upgrade_head() -> None:
    engine = create_engine(settings.database_url)
    try:
        inspector = inspect(engine)
        names = set(inspector.get_table_names())
        if "alembic_version" in names:
            with engine.connect() as conn:
                versions = conn.execute(text("SELECT version_num FROM alembic_version")).scalars().all()
            if versions:
                command.upgrade(Config("alembic.ini"), "head")
                return
        if names <= {"alembic_version"}:
            command.upgrade(Config("alembic.ini"), "head")
            return
        if _legacy_metadata_schema(engine):
            command.stamp(Config("alembic.ini"), "head")
            command.upgrade(Config("alembic.ini"), "head")
            return
        if _legacy_pre_package_schema(engine):
            command.stamp(Config("alembic.ini"), "20260715_0004")
            command.upgrade(Config("alembic.ini"), "head")
            return
        if _legacy_pre_output_package_schema(engine):
            inspector = inspect(engine)
            pre_owner_scope = _has_unique_columns(
                inspector, "document_grants", ("asset_id", "grantee_id")
            )
            with engine.begin() as connection:
                connection.execute(text(
                    "ALTER TABLE translation_versions "
                    "ADD COLUMN output_path TEXT NOT NULL DEFAULT ''"
                ))
                connection.execute(text(
                    "CREATE INDEX ix_translation_versions_output_path "
                    "ON translation_versions (output_path)"
                ))
            command.stamp(
                Config("alembic.ini"),
                "20260715_0003" if pre_owner_scope else "20260715_0004",
            )
            command.upgrade(Config("alembic.ini"), "head")
            return
        if not _legacy_initial_schema(engine):
            raise RuntimeError("数据库架构未知或不完整；请先备份 data/app.db 并联系管理员，未执行迁移。")
        command.stamp(Config("alembic.ini"), _REVISION)
        command.upgrade(Config("alembic.ini"), "head")
    finally:
        engine.dispose()


if __name__ == "__main__":
    upgrade_head()
