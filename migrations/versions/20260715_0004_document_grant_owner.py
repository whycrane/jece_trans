"""Scope deduplicated-asset shares to their granting owner."""
from alembic import op
import sqlalchemy as sa

revision = "20260715_0004"
down_revision = "20260715_0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Existing rows already record their grantor.  Replacing the old two-column
    # uniqueness constraint preserves every cross-owner authorization.
    with op.batch_alter_table("document_grants") as batch:
        batch.drop_constraint("uq_asset_grantee", type_="unique")
        batch.create_unique_constraint(
            "uq_asset_grantee_grantor", ["asset_id", "grantee_id", "granted_by_id"]
        )


def downgrade() -> None:
    # Downgrade cannot represent independent owner grants. Keep the newest row
    # per old key rather than failing the schema operation.
    connection = op.get_bind()
    grants = sa.table("document_grants", sa.column("id"), sa.column("asset_id"),
                      sa.column("grantee_id"), sa.column("created_at"))
    ranked = sa.select(grants.c.id).where(sa.text(
        "id NOT IN (SELECT id FROM (SELECT id, row_number() OVER "
        "(PARTITION BY asset_id, grantee_id ORDER BY created_at DESC, id DESC) AS rn "
        "FROM document_grants) ranked WHERE rn = 1)"
    ))
    connection.execute(grants.delete().where(grants.c.id.in_(ranked)))
    with op.batch_alter_table("document_grants") as batch:
        batch.drop_constraint("uq_asset_grantee_grantor", type_="unique")
        batch.create_unique_constraint("uq_asset_grantee", ["asset_id", "grantee_id"])
