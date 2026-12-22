"""add event user to user merge conflicts

Revision ID: 0006
Revises: 0005
Create Date: 2026-11-19 19:40:16.761366
"""

from alembic import op
import sqlalchemy as sa


revision = '0006'
down_revision = '0005'
branch_labels = None
depends_on = None


def upgrade():
    """Apply this migration."""
    op.add_column('user_merge_conflicts', sa.Column('event_user_id', sa.UUID(), nullable=True))
    op.create_index(op.f('user_merge_conflicts_event_user_id_idx'), 'user_merge_conflicts', ['event_user_id'], unique=False)
    op.create_foreign_key(op.f('user_merge_conflicts_event_user_id_fkey'), 'user_merge_conflicts', 'users', ['event_user_id'], ['id'])


def downgrade():
    """Revert this migration."""
    op.drop_constraint(op.f('user_merge_conflicts_event_user_id_fkey'), 'user_merge_conflicts', type_='foreignkey')
    op.drop_index(op.f('user_merge_conflicts_event_user_id_idx'), table_name='user_merge_conflicts')
    op.drop_column('user_merge_conflicts', 'event_user_id')
