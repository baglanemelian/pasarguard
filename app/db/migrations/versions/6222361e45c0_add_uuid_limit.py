"""add_uuid_limit

Revision ID: 6222361e45c0
Revises: 1a2b3c4d5e6f
Create Date: 2026-09-29 20:21:59.806633

"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = '6222361e45c0'
down_revision = '1a2b3c4d5e6f'
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    if inspector.has_table('user_templates'):
        template_cols = {col['name'] for col in inspector.get_columns('user_templates')}
        if 'uuid_limit' not in template_cols:
            with op.batch_alter_table('user_templates', schema=None) as batch_op:
                batch_op.add_column(sa.Column('uuid_limit', sa.BigInteger(), nullable=True))

    if inspector.has_table('users'):
        user_cols = {col['name'] for col in inspector.get_columns('users')}
        if 'uuid_limit' not in user_cols:
            with op.batch_alter_table('users', schema=None) as batch_op:
                batch_op.add_column(sa.Column('uuid_limit', sa.BigInteger(), nullable=True))


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    if inspector.has_table('users'):
        user_cols = {col['name'] for col in inspector.get_columns('users')}
        if 'uuid_limit' in user_cols:
            with op.batch_alter_table('users', schema=None) as batch_op:
                batch_op.drop_column('uuid_limit')

    if inspector.has_table('user_templates'):
        template_cols = {col['name'] for col in inspector.get_columns('user_templates')}
        if 'uuid_limit' in template_cols:
            with op.batch_alter_table('user_templates', schema=None) as batch_op:
                batch_op.drop_column('uuid_limit')
