"""create projects and add sources slug

Revision ID: 0002
Revises: 0001
Create Date: 2026-10-29 19:18:32.067458
"""

from alembic import op
import sqlalchemy as sa


revision = '0002'
down_revision = '0001'
branch_labels = None
depends_on = None


def upgrade():
    """Apply this migration."""
    op.create_table('projects',
    sa.Column('id', sa.UUID(), server_default=sa.text('gen_random_uuid()'), nullable=False),
    sa.Column('slug', sa.String(length=63), nullable=False),
    sa.Column('name', sa.String(length=255), nullable=False),
    sa.Column('is_active', sa.Boolean(), server_default=sa.text('true'), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.PrimaryKeyConstraint('id', name=op.f('projects_pkey')),
    sa.UniqueConstraint('slug', name=op.f('projects_slug_key')),
    info={'updated_at_trigger': True}
    )
    op.add_column('sources', sa.Column('slug', sa.String(length=63), nullable=False))
    op.create_unique_constraint(op.f('sources_slug_key'), 'sources', ['slug'])
    op.create_updated_at_trigger('projects')


def downgrade():
    """Revert this migration."""
    op.drop_updated_at_trigger('projects')
    op.drop_constraint(op.f('sources_slug_key'), 'sources', type_='unique')
    op.drop_column('sources', 'slug')
    op.drop_table('projects')
