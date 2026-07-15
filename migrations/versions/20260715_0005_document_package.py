"""Persist verified document package manifests."""
from alembic import op
import sqlalchemy as sa


revision = "20260715_0005"
down_revision = "20260715_0004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("translation_versions") as batch:
        batch.add_column(sa.Column(
            "package_manifest_path", sa.Text(), nullable=False, server_default="",
        ))
        batch.create_index(
            "ix_translation_versions_package_manifest_path",
            ["package_manifest_path"], unique=False,
        )


def downgrade() -> None:
    with op.batch_alter_table("translation_versions") as batch:
        batch.drop_index("ix_translation_versions_package_manifest_path")
        batch.drop_column("package_manifest_path")
