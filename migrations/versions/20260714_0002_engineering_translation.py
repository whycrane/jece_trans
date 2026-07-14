"""Add automatic engineering terminology memory and output artifacts."""
from alembic import op
import sqlalchemy as sa


revision = "20260714_0002"
down_revision = "20260714_0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "term_memories",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("source", sa.String(500), nullable=False),
        sa.Column("source_key", sa.String(500), nullable=False),
        sa.Column("target", sa.String(1000), nullable=False),
        sa.Column("discipline", sa.String(100), nullable=False),
        sa.Column("category", sa.String(100), nullable=False),
        sa.Column("confidence", sa.Float(), nullable=False),
        sa.Column("usage_count", sa.Integer(), nullable=False),
        sa.Column("conflict_count", sa.Integer(), nullable=False),
        sa.Column("locked", sa.Boolean(), nullable=False),
        sa.Column("created_by_id", sa.String(32), sa.ForeignKey("users.id")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("confidence >= 0 AND confidence <= 1", name="ck_term_memory_confidence"),
        sa.CheckConstraint("usage_count >= 0", name="ck_term_memory_usage_count"),
        sa.CheckConstraint("conflict_count >= 0", name="ck_term_memory_conflict_count"),
        sa.UniqueConstraint(
            "source_key", "target", "discipline",
            name="uq_term_source_target_discipline",
        ),
    )
    op.create_index("ix_term_memories_source_key", "term_memories", ["source_key"])
    op.create_index("ix_term_memories_discipline", "term_memories", ["discipline"])
    with op.batch_alter_table("translation_versions") as batch_op:
        batch_op.add_column(sa.Column("output_path", sa.Text(), nullable=False, server_default=""))


def downgrade() -> None:
    with op.batch_alter_table("translation_versions") as batch_op:
        batch_op.drop_column("output_path")
    op.drop_index("ix_term_memories_discipline", table_name="term_memories")
    op.drop_index("ix_term_memories_source_key", table_name="term_memories")
    op.drop_table("term_memories")
