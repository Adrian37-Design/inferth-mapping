"""Add is_frozen and frozen_since to tenants for billing enforcement

Revision ID: e202611300001
Revises: d202611230001
Create Date: 2026-11-30 16:12:00
"""
from alembic import op
import sqlalchemy as sa

revision = 'e202611300001'
down_revision = 'd202611230001'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        'tenants',
        sa.Column('is_frozen', sa.Boolean(), nullable=False, server_default='false')
    )
    op.add_column(
        'tenants',
        sa.Column('frozen_since', sa.DateTime(timezone=True), nullable=True)
    )


def downgrade():
    op.drop_column('tenants', 'frozen_since')
    op.drop_column('tenants', 'is_frozen')
