"""Persistent request budgets for curated version monitoring."""
from alembic import op
import sqlalchemy as sa
revision = "20261028_0024"
down_revision = "20261027_0023"
branch_labels = None
depends_on = None


def upgrade():
    if sa.inspect(op.get_bind()).has_table("source_request_budgets"):
        return
    op.create_table("source_request_budgets",
        sa.Column("source", sa.String(64), primary_key=True),
        sa.Column("day_key", sa.String(10), nullable=False),
        sa.Column("used", sa.Integer, nullable=False),
        sa.Column("next_request_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("cooldown_until", sa.DateTime(timezone=True), nullable=True))


def downgrade():
    op.drop_table("source_request_budgets")
