"""Initial enterprise document library schema."""
from alembic import op
import sqlalchemy as sa

revision = "20260714_0001"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table("users",
        sa.Column("id", sa.String(32), primary_key=True), sa.Column("username", sa.String(255), nullable=False),
        sa.Column("display_name", sa.String(255), nullable=False), sa.Column("email", sa.String(255), nullable=False),
        sa.Column("is_admin", sa.Boolean(), nullable=False), sa.Column("is_active", sa.Boolean(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False), sa.Column("last_login_at", sa.DateTime(timezone=True)),
        sa.UniqueConstraint("username"))
    op.create_index("ix_users_username", "users", ["username"], unique=True)
    op.create_table("assets",
        sa.Column("id", sa.String(32), primary_key=True), sa.Column("sha256", sa.String(64), nullable=False),
        sa.Column("size_bytes", sa.Integer(), nullable=False), sa.Column("suffix", sa.String(20), nullable=False),
        sa.Column("storage_path", sa.Text(), nullable=False), sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("purge_after", sa.DateTime(timezone=True)), sa.UniqueConstraint("sha256"))
    op.create_index("ix_assets_sha256", "assets", ["sha256"], unique=True)
    op.create_table("user_documents",
        sa.Column("id", sa.String(32), primary_key=True), sa.Column("asset_id", sa.String(32), sa.ForeignKey("assets.id"), nullable=False),
        sa.Column("user_id", sa.String(32), sa.ForeignKey("users.id"), nullable=False), sa.Column("filename", sa.String(500), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False), sa.Column("deleted_at", sa.DateTime(timezone=True)),
        sa.Column("access_source", sa.String(30), nullable=False), sa.UniqueConstraint("asset_id", "user_id", name="uq_asset_user"))
    op.create_index("ix_user_documents_asset_id", "user_documents", ["asset_id"])
    op.create_index("ix_user_documents_user_id", "user_documents", ["user_id"])
    op.create_table("document_grants",
        sa.Column("id", sa.String(32), primary_key=True), sa.Column("asset_id", sa.String(32), sa.ForeignKey("assets.id"), nullable=False),
        sa.Column("grantee_id", sa.String(32), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("granted_by_id", sa.String(32), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("asset_id", "grantee_id", name="uq_asset_grantee"))
    op.create_index("ix_document_grants_asset_id", "document_grants", ["asset_id"])
    op.create_index("ix_document_grants_grantee_id", "document_grants", ["grantee_id"])
    op.create_table("translation_versions",
        sa.Column("id", sa.String(32), primary_key=True), sa.Column("asset_id", sa.String(32), sa.ForeignKey("assets.id"), nullable=False),
        sa.Column("created_by_id", sa.String(32), sa.ForeignKey("users.id"), nullable=False), sa.Column("signature", sa.String(64), nullable=False),
        sa.Column("status", sa.String(30), nullable=False), sa.Column("parser_version", sa.String(100), nullable=False),
        sa.Column("model_fingerprint", sa.String(64), nullable=False), sa.Column("glossary_version", sa.String(64), nullable=False),
        sa.Column("ir_path", sa.Text(), nullable=False), sa.Column("translated_ir_path", sa.Text(), nullable=False),
        sa.Column("pdf_path", sa.Text(), nullable=False), sa.Column("stats", sa.JSON(), nullable=False),
        sa.Column("error", sa.Text(), nullable=False), sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("deleted_at", sa.DateTime(timezone=True)), sa.UniqueConstraint("asset_id", "signature", name="uq_asset_signature"))
    op.create_index("ix_translation_versions_asset_id", "translation_versions", ["asset_id"])
    op.create_index("ix_translation_versions_signature", "translation_versions", ["signature"])
    op.create_table("task_records",
        sa.Column("id", sa.String(32), primary_key=True), sa.Column("kind", sa.String(50), nullable=False),
        sa.Column("user_id", sa.String(32), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("document_id", sa.String(32), sa.ForeignKey("user_documents.id")),
        sa.Column("version_id", sa.String(32), sa.ForeignKey("translation_versions.id")),
        sa.Column("status", sa.String(30), nullable=False), sa.Column("stage", sa.String(100), nullable=False),
        sa.Column("done", sa.Integer(), nullable=False), sa.Column("total", sa.Integer(), nullable=False),
        sa.Column("cancel_requested", sa.Boolean(), nullable=False), sa.Column("error", sa.Text(), nullable=False),
        sa.Column("result", sa.JSON(), nullable=False), sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False))
    for name in ("user_id", "document_id", "version_id"):
        op.create_index(f"ix_task_records_{name}", "task_records", [name])
    op.create_table("reading_states",
        sa.Column("id", sa.String(32), primary_key=True), sa.Column("user_id", sa.String(32), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("asset_id", sa.String(32), sa.ForeignKey("assets.id"), nullable=False),
        sa.Column("version_id", sa.String(32), sa.ForeignKey("translation_versions.id")),
        sa.Column("progress", sa.Float(), nullable=False), sa.Column("anchor", sa.String(255), nullable=False),
        sa.Column("bookmarks", sa.JSON(), nullable=False), sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("user_id", "asset_id", name="uq_reading_user_asset"))
    op.create_index("ix_reading_states_user_id", "reading_states", ["user_id"])
    op.create_index("ix_reading_states_asset_id", "reading_states", ["asset_id"])
    op.create_table("audit_events",
        sa.Column("id", sa.String(32), primary_key=True), sa.Column("actor_id", sa.String(32), sa.ForeignKey("users.id")),
        sa.Column("action", sa.String(80), nullable=False), sa.Column("asset_id", sa.String(32), sa.ForeignKey("assets.id")),
        sa.Column("target_user_id", sa.String(32), sa.ForeignKey("users.id")), sa.Column("metadata_json", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False))
    for name in ("actor_id", "action", "asset_id"):
        op.create_index(f"ix_audit_events_{name}", "audit_events", [name])


def downgrade() -> None:
    for table in ("audit_events", "reading_states", "task_records", "translation_versions",
                  "document_grants", "user_documents", "assets", "users"):
        op.drop_table(table)
