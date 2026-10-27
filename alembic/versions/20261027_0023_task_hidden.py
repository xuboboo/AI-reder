"""Allow finished task records to be hidden without losing deduplication.

Revision ID: 20261027_0023
Revises: 20261026_0022
"""
from alembic import op
import sqlalchemy as sa

revision = "20261027_0023"
down_revision = "20261026_0022"
branch_labels = None
depends_on = None


def upgrade():
    for table in ("task_records", "import_batches", "email_report_logs", "update_review_cases", "artifact_verifications"):
        if "hidden_at" not in {col["name"] for col in sa.inspect(op.get_bind()).get_columns(table)}:
            op.add_column(table, sa.Column("hidden_at", sa.DateTime(timezone=True), nullable=True))
    if not sa.inspect(op.get_bind()).has_table("notification_hidden_records"):
        op.create_table(
            "notification_hidden_records",
            sa.Column("workspace_id", sa.String(36), sa.ForeignKey("workspaces.id", ondelete="CASCADE"), primary_key=True),
            sa.Column("notification_id", sa.String(36), sa.ForeignKey("notification_outbox.id", ondelete="CASCADE"), primary_key=True),
            sa.Column("hidden_at", sa.DateTime(timezone=True), nullable=False),
        )


def downgrade():
    if sa.inspect(op.get_bind()).has_table("notification_hidden_records"):
        op.drop_table("notification_hidden_records")
    for table in ("artifact_verifications", "update_review_cases", "email_report_logs", "import_batches", "task_records"):
        if "hidden_at" in {col["name"] for col in sa.inspect(op.get_bind()).get_columns(table)}:
            op.drop_column(table, "hidden_at")
