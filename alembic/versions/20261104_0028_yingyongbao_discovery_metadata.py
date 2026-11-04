"""Preserve operator report classifications independently from catalog mappings."""
from alembic import op
import sqlalchemy as sa

revision = '20261104_0028'
down_revision = '20261104_0027'
branch_labels = None
depends_on = None


def upgrade():
    # Initial installs already have current metadata from 0001.
    if 'source_metadata' not in {c['name'] for c in sa.inspect(op.get_bind()).get_columns('yingyongbao_discoveries')}:
        op.add_column('yingyongbao_discoveries', sa.Column('source_metadata', sa.JSON(), nullable=False, server_default='{}'))


def downgrade():
    with op.batch_alter_table('yingyongbao_discoveries') as batch:
        batch.drop_column('source_metadata')
