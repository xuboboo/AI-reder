"""email_report_settings: next_retry_at exponential-backoff gate

Revision ID: 20260920_0012
Revises: be6f5ccf4395
Create Date: 2026-09-20
"""
import sqlalchemy as sa
from alembic import op

revision = "20260920_0012"
down_revision = "be6f5ccf4395"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Existence guard (see 0011): create_all already made this column on
    # databases built from the current models.
    bind = op.get_bind()
    columns = {col["name"] for col in sa.inspect(bind).get_columns("email_report_settings")}
    if "next_retry_at" in columns:
        return
    op.add_column(
        "email_report_settings",
        sa.Column("next_retry_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("email_report_settings", "next_retry_at")
