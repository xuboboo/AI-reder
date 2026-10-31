"""Daily operator snapshots and attributed version events."""
from alembic import op
import sqlalchemy as sa

revision = "20261030_0025"
down_revision = "20261028_0024"
branch_labels = None
depends_on = None


def upgrade():
    if not sa.inspect(op.get_bind()).has_table("yingyongbao_imports"):
        op.create_table("yingyongbao_imports",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("sha256", sa.String(64), nullable=False, unique=True),
            sa.Column("filename", sa.String(500), nullable=False),
            sa.Column("checked_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("imported_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("summary", sa.JSON(), nullable=False))
        op.create_index("ix_yingyongbao_imports_checked_at", "yingyongbao_imports", ["checked_at"])
    if not sa.inspect(op.get_bind()).has_table("yingyongbao_checks"):
        op.create_table("yingyongbao_checks",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("import_id", sa.String(36), sa.ForeignKey("yingyongbao_imports.id"), nullable=False),
            sa.Column("listing_id", sa.String(36), sa.ForeignKey("store_listings.id")),
            sa.Column("huajun_id", sa.String(100), nullable=False),
            sa.Column("huajun_name", sa.String(500), nullable=False),
            sa.Column("package_name", sa.String(300), nullable=False),
            sa.Column("detail_url", sa.Text()),
            sa.Column("app_name", sa.String(500)),
            sa.Column("version", sa.String(200)),
            sa.Column("baseline_version", sa.String(200)),
            sa.Column("upstream_updated_on", sa.String(100)),
            sa.Column("status", sa.String(32), nullable=False),
            sa.Column("status_text", sa.String(100), nullable=False),
            sa.Column("package_valid", sa.Boolean(), nullable=False),
            sa.UniqueConstraint("import_id", "huajun_id", "package_name", name="uq_yyb_check_import_item"))
        for column in ("import_id", "huajun_id", "package_name"):
            op.create_index(f"ix_yingyongbao_checks_{column}", "yingyongbao_checks", [column])
        op.create_index("ix_yyb_check_import_status", "yingyongbao_checks", ["import_id", "status"])
    if "manual_import_id" not in {c["name"] for c in sa.inspect(op.get_bind()).get_columns("discovery_events")}:
        with op.batch_alter_table("discovery_events") as batch:
            batch.add_column(sa.Column("manual_import_id", sa.String(36), nullable=True))
            batch.create_foreign_key("fk_discovery_event_manual_import", "yingyongbao_imports", ["manual_import_id"], ["id"])


def downgrade():
    foreign_key = next((fk for fk in sa.inspect(op.get_bind()).get_foreign_keys("discovery_events")
                        if fk["constrained_columns"] == ["manual_import_id"]), None)
    # Fresh installs use current Base.metadata in 0001, whose FK can be
    # unnamed on SQLite or server-named on PG rather than our upgrade name.
    convention = {"fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s"}
    with op.batch_alter_table("discovery_events", naming_convention=convention) as batch:
        if foreign_key:
            batch.drop_constraint(foreign_key["name"] or "fk_discovery_events_manual_import_id_yingyongbao_imports", type_="foreignkey")
        batch.drop_column("manual_import_id")
    op.drop_table("yingyongbao_checks")
    op.drop_table("yingyongbao_imports")
