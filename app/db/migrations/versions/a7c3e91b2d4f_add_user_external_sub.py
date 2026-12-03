"""add_user_external_sub

Revision ID: a7c3e91b2d4f
Revises: 6222361e45c0
Create Date: 2026-12-03 14:35:00.000000

"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = "a7c3e91b2d4f"
down_revision = "6222361e45c0"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if not inspector.has_table("users"):
        return
    existing_cols = {col["name"] for col in inspector.get_columns("users")}

    with op.batch_alter_table("users", schema=None) as batch_op:
        if "external_sub_url" not in existing_cols:
            batch_op.add_column(sa.Column("external_sub_url", sa.String(length=2048), nullable=True))
        if "external_sub_hwid" not in existing_cols:
            batch_op.add_column(sa.Column("external_sub_hwid", sa.String(length=256), nullable=True))


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if not inspector.has_table("users"):
        return
    existing_cols = {col["name"] for col in inspector.get_columns("users")}

    with op.batch_alter_table("users", schema=None) as batch_op:
        if "external_sub_hwid" in existing_cols:
            batch_op.drop_column("external_sub_hwid")
        if "external_sub_url" in existing_cols:
            batch_op.drop_column("external_sub_url")
