"""Safely bridge pre-Alembic production databases into the migration chain."""
from __future__ import annotations

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text

from config import settings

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


def _legacy_initial_schema(engine) -> bool:
    inspector = inspect(engine)
    names = set(inspector.get_table_names())
    allowed = set(_INITIAL) | {"alembic_version"}
    if names - allowed or not set(_INITIAL).issubset(names):
        return False
    for table, required in _INITIAL.items():
        if {column["name"] for column in inspector.get_columns(table)} != required:
            return False
    # Critical initial uniqueness constraints prevent stamping an unrelated DB.
    unique = {table: {tuple(item["column_names"]) for item in inspector.get_unique_constraints(table)} for table in _INITIAL}
    return ({("username",)} <= unique["users"] and {("sha256",)} <= unique["assets"]
            and {("asset_id", "user_id")} <= unique["user_documents"]
            and {("asset_id", "grantee_id")} <= unique["document_grants"])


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
        if not _legacy_initial_schema(engine):
            raise RuntimeError("数据库架构未知或不完整；请先备份 data/app.db 并联系管理员，未执行迁移。")
        command.stamp(Config("alembic.ini"), _REVISION)
        command.upgrade(Config("alembic.ini"), "head")
    finally:
        engine.dispose()


if __name__ == "__main__":
    upgrade_head()
