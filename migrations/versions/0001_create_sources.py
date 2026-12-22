"""create sources

Revision ID: 0001
Revises: 
Create Date: 2026-10-22 20:38:16.857346
"""

from alembic import op
import sqlalchemy as sa


revision = '0001'
down_revision = None
branch_labels = None
depends_on = None


def upgrade():
    """Apply this migration."""
    op.create_table('sources',
    sa.Column('id', sa.UUID(), server_default=sa.text('gen_random_uuid()'), nullable=False),
    sa.Column('name', sa.String(length=255), nullable=False),
    sa.Column('type', sa.Text(), nullable=False),
    sa.Column('is_active', sa.Boolean(), server_default=sa.text('true'), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('name'),
    info={'updated_at_trigger': True}
    )
    op.create_updated_at_function()
    op.create_updated_at_trigger('sources')


def downgrade():
    """Revert this migration."""
    op.drop_updated_at_trigger('sources')
    op.drop_updated_at_function()
    op.drop_table('sources')
