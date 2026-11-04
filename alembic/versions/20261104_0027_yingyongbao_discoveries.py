"""Independent operator-confirmed Yingyongbao new-software imports."""
from alembic import op
import sqlalchemy as sa

revision='20261104_0027'
down_revision='20261102_0026'
branch_labels=None
depends_on=None


def upgrade():
    # 0001 creates current metadata on fresh installs; upgrades from 0026
    # still need the additive schema. Handle both paths without duplicate DDL.
    inspector = sa.inspect(op.get_bind())
    if 'kind' not in {c['name'] for c in inspector.get_columns('yingyongbao_imports')}:
        op.add_column('yingyongbao_imports',sa.Column('kind',sa.String(16),nullable=False,server_default='updates'))
    if 'ix_yingyongbao_imports_kind' not in {i['name'] for i in inspector.get_indexes('yingyongbao_imports')}:
        op.create_index('ix_yingyongbao_imports_kind','yingyongbao_imports',['kind'])
    if not inspector.has_table('yingyongbao_discoveries'):
        op.create_table('yingyongbao_discoveries',
            sa.Column('id',sa.String(36),primary_key=True),
            sa.Column('import_id',sa.String(36),sa.ForeignKey('yingyongbao_imports.id'),nullable=False),
            sa.Column('package_name',sa.String(300),nullable=False),
            sa.Column('listing_id',sa.String(36),sa.ForeignKey('store_listings.id'),nullable=False),
            sa.Column('event_id',sa.String(36),sa.ForeignKey('discovery_events.id'),nullable=True,unique=True),
            sa.Column('app_name',sa.String(500),nullable=False),sa.Column('version',sa.String(200)),
            sa.Column('detail_url',sa.String(2000),nullable=False),sa.Column('upstream_updated_on',sa.String(100)),
            sa.Column('status',sa.String(32),nullable=False),
            sa.UniqueConstraint('import_id','package_name',name='uq_yyb_discovery_import_package'))
        op.create_index('ix_yingyongbao_discoveries_import_id','yingyongbao_discoveries',['import_id'])
        op.create_index('ix_yingyongbao_discoveries_package_name','yingyongbao_discoveries',['package_name'])
    if not inspector.has_table('yingyongbao_discovery_mappings'):
        op.create_table('yingyongbao_discovery_mappings',
            sa.Column('id',sa.String(36),primary_key=True),
            sa.Column('discovery_id',sa.String(36),sa.ForeignKey('yingyongbao_discoveries.id',ondelete='CASCADE'),nullable=False),
            sa.Column('huajun_id',sa.String(100),nullable=False),sa.Column('huajun_name',sa.String(500),nullable=False),
            sa.Column('page_type',sa.String(32),nullable=False),
            sa.UniqueConstraint('discovery_id','huajun_id',name='uq_yyb_discovery_mapping'))
        op.create_index('ix_yingyongbao_discovery_mappings_discovery_id','yingyongbao_discovery_mappings',['discovery_id'])
        op.create_index('ix_yingyongbao_discovery_mappings_huajun_id','yingyongbao_discovery_mappings',['huajun_id'])



def downgrade():
    op.drop_table('yingyongbao_discovery_mappings')
    op.drop_table('yingyongbao_discoveries')
    op.drop_index('ix_yingyongbao_imports_kind',table_name='yingyongbao_imports')
    with op.batch_alter_table('yingyongbao_imports') as batch:batch.drop_column('kind')
