"""store_listings: pending_version_bump null hygiene (jsonb 'null' -> SQL NULL).

Revision ID: 20260926_0015
Revises: 20260920_0014
Create Date: 2026-09-26
"""
import sqlalchemy as sa
from alembic import op

revision = "20260926_0015"
down_revision = "20260920_0014"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # The model bound JSON None as jsonb 'null' (SQLAlchemy none_as_null=False
    # default), so every bump rollback/consume left a SQL-non-null ghost row and
    # IS NOT NULL stats overcounted pending bumps (2026-09-26 audit: 274 rows on
    # lenovo, 1459 on microsoft — all empty jsonb null). The model now binds
    # none_as_null=True; this one-off sweep removes the residue (idempotent).
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        bind.execute(
            sa.text(
                "UPDATE store_listings SET pending_version_bump = NULL "
                "WHERE pending_version_bump::text = 'null'"
            )
        )
    else:
        bind.execute(
            sa.text(
                "UPDATE store_listings SET pending_version_bump = NULL "
                "WHERE pending_version_bump IS NOT NULL "
                "AND CAST(pending_version_bump AS TEXT) = 'null'"
            )
        )


def downgrade() -> None:
    # Data hygiene only; nothing to restore.
    pass
