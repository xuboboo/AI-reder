"""Frozen per-row page types, correction ordering and reused event references."""
from alembic import op
import sqlalchemy as sa

revision = "20261102_0026"
down_revision = "20261030_0025"
branch_labels = None
depends_on = None


def upgrade():
    inspector=sa.inspect(op.get_bind())
    if 'sequence_at' not in {c['name'] for c in inspector.get_columns('yingyongbao_imports')}:
        op.add_column('yingyongbao_imports',sa.Column('sequence_at',sa.DateTime(timezone=True),nullable=True))
    if 'page_type' not in {c['name'] for c in inspector.get_columns('yingyongbao_checks')}:
        op.add_column('yingyongbao_checks',sa.Column('page_type',sa.String(32),nullable=True))
    if not inspector.has_table('yingyongbao_import_events'):
        op.create_table('yingyongbao_import_events',
            sa.Column('import_id',sa.String(36),sa.ForeignKey('yingyongbao_imports.id',ondelete='CASCADE'),primary_key=True),
            sa.Column('event_id',sa.String(36),sa.ForeignKey('discovery_events.id',ondelete='CASCADE'),primary_key=True))
        op.create_index('ix_yingyongbao_import_events_event_id','yingyongbao_import_events',['event_id'])


def downgrade():
    op.drop_table('yingyongbao_import_events')
    with op.batch_alter_table('yingyongbao_checks') as batch:batch.drop_column('page_type')
    with op.batch_alter_table('yingyongbao_imports') as batch:batch.drop_column('sequence_at')
