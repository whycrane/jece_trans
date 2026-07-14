"""Add indexed canonical storage references and path indexes."""
from __future__ import annotations

import uuid

from alembic import op
import sqlalchemy as sa

import config as app_config
from storage_paths import deduplicate_references, extract_task_result_paths, normalize_storage_path


revision = "20260715_0003"
down_revision = "20260714_0002"
branch_labels = None
depends_on = None


def _rows(owner_type, owner_id, references):
    for item in deduplicate_references(references, app_config.DATA_DIR):
        yield {
            "id": uuid.uuid4().hex, "owner_type": owner_type, "owner_id": owner_id,
            **item,
        }


def upgrade() -> None:
    op.create_table(
        "storage_references",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("owner_type", sa.String(32), nullable=False),
        sa.Column("owner_id", sa.String(32), nullable=False),
        sa.Column("role", sa.String(64), nullable=False),
        sa.Column("normalized_path", sa.Text(), nullable=False),
        sa.Column("normalized_path_hash", sa.String(64), nullable=False),
        sa.Column("ancestor_path", sa.Text(), nullable=False),
        sa.Column("ancestor_path_hash", sa.String(64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint(
            "owner_type", "owner_id", "role", "normalized_path_hash",
            name="uq_storage_reference_owner_role_path",
        ),
    )
    op.create_index("ix_storage_references_owner", "storage_references", ["owner_type", "owner_id"])
    op.create_index("ix_storage_references_owner_type", "storage_references", ["owner_type"])
    op.create_index("ix_storage_references_owner_id", "storage_references", ["owner_id"])
    op.create_index("ix_storage_references_normalized_path_hash", "storage_references", ["normalized_path_hash"])
    op.create_index("ix_storage_references_ancestor_path_hash", "storage_references", ["ancestor_path_hash"])

    op.create_index("ix_assets_storage_path", "assets", ["storage_path"])
    for column in ("ir_path", "translated_ir_path", "pdf_path", "output_path"):
        op.create_index(f"ix_translation_versions_{column}", "translation_versions", [column])

    connection = op.get_bind()
    metadata = sa.MetaData()
    tasks = sa.Table("task_records", metadata, autoload_with=connection)
    assets = sa.Table("assets", metadata, autoload_with=connection)
    versions = sa.Table("translation_versions", metadata, autoload_with=connection)
    references = sa.Table("storage_references", metadata, autoload_with=connection)
    rows = []

    def append_rows(items) -> None:
        rows.extend(items)
        if len(rows) >= 1000:
            connection.execute(references.insert(), rows)
            rows.clear()

    for task_id, result in connection.execute(sa.select(tasks.c.id, tasks.c.result)):
        append_rows(_rows(
            "task", task_id,
            extract_task_result_paths(result or {}, app_config.DATA_DIR),
        ))
    for asset_id, storage_path in connection.execute(sa.select(assets.c.id, assets.c.storage_path)):
        path = normalize_storage_path(storage_path, app_config.DATA_DIR)
        if path:
            append_rows(_rows("asset", asset_id, (("storage_path", path),)))
    version_columns = (
        versions.c.id, versions.c.ir_path, versions.c.translated_ir_path,
        versions.c.pdf_path, versions.c.output_path,
    )
    for version_id, ir_path, translated_ir_path, pdf_path, output_path in connection.execute(
        sa.select(*version_columns)
    ):
        raw = []
        for role, value in (
            ("ir_path", ir_path), ("translated_ir_path", translated_ir_path),
            ("pdf_path", pdf_path), ("output_path", output_path),
        ):
            path = normalize_storage_path(value, app_config.DATA_DIR)
            if path:
                raw.append((role, path))
        append_rows(_rows("version", version_id, raw))
    if rows:
        connection.execute(references.insert(), rows)


def downgrade() -> None:
    for column in ("output_path", "pdf_path", "translated_ir_path", "ir_path"):
        op.drop_index(f"ix_translation_versions_{column}", table_name="translation_versions")
    op.drop_index("ix_assets_storage_path", table_name="assets")
    op.drop_table("storage_references")
