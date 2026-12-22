"""create user merge conflicts

Revision ID: 0005
Revises: 0004
Create Date: 2026-11-12 20:46:32.707067
"""

from alembic import op
import sqlalchemy as sa


revision = '0005'
down_revision = '0004'
branch_labels = None
depends_on = None


def upgrade():
    """Apply this migration."""
    op.create_table('user_merge_conflicts',
    sa.Column('id', sa.UUID(), server_default=sa.text('gen_random_uuid()'), nullable=False),
    sa.Column('project_id', sa.UUID(), nullable=False),
    sa.Column('event_id', sa.UUID(), nullable=False),
    sa.Column('matched_user_id', sa.UUID(), nullable=False),
    sa.Column('conflicting_user_id', sa.UUID(), nullable=False),
    sa.Column('matched_identifier_id', sa.UUID(), nullable=False),
    sa.Column('conflicting_identifier_id', sa.UUID(), nullable=False),
    sa.Column('reason', sa.Text(), nullable=False),
    sa.Column('status', sa.Text(), server_default=sa.text("'open'"), nullable=False),
    sa.Column('resolved_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint("status IN ('open', 'resolved', 'dismissed')", name=op.f('user_merge_conflicts_status_check')),
    sa.CheckConstraint('matched_user_id <> conflicting_user_id', name=op.f('user_merge_conflicts_distinct_users_check')),
    sa.ForeignKeyConstraint(['conflicting_identifier_id'], ['identifiers.id'], name=op.f('user_merge_conflicts_conflicting_identifier_id_fkey')),
    sa.ForeignKeyConstraint(['conflicting_user_id'], ['users.id'], name=op.f('user_merge_conflicts_conflicting_user_id_fkey')),
    sa.ForeignKeyConstraint(['event_id'], ['events.id'], name=op.f('user_merge_conflicts_event_id_fkey')),
    sa.ForeignKeyConstraint(['matched_identifier_id'], ['identifiers.id'], name=op.f('user_merge_conflicts_matched_identifier_id_fkey')),
    sa.ForeignKeyConstraint(['matched_user_id'], ['users.id'], name=op.f('user_merge_conflicts_matched_user_id_fkey')),
    sa.ForeignKeyConstraint(['project_id'], ['projects.id'], name=op.f('user_merge_conflicts_project_id_fkey')),
    sa.PrimaryKeyConstraint('id', name=op.f('user_merge_conflicts_pkey')),
    info={'updated_at_trigger': True}
    )
    op.create_index(op.f('user_merge_conflicts_conflicting_user_id_idx'), 'user_merge_conflicts', ['conflicting_user_id'], unique=False)
    op.create_index(op.f('user_merge_conflicts_event_id_idx'), 'user_merge_conflicts', ['event_id'], unique=False)
    op.create_index(op.f('user_merge_conflicts_matched_user_id_idx'), 'user_merge_conflicts', ['matched_user_id'], unique=False)
    op.create_index('user_merge_conflicts_open_identifiers_key', 'user_merge_conflicts', ['matched_identifier_id', 'conflicting_identifier_id'], unique=True, postgresql_where=sa.text("status = 'open'"))
    op.create_index(op.f('user_merge_conflicts_project_id_idx'), 'user_merge_conflicts', ['project_id'], unique=False)
    op.create_updated_at_trigger('user_merge_conflicts')


def downgrade():
    """Revert this migration."""
    op.drop_updated_at_trigger('user_merge_conflicts')
    op.drop_index(op.f('user_merge_conflicts_project_id_idx'), table_name='user_merge_conflicts')
    op.drop_index('user_merge_conflicts_open_identifiers_key', table_name='user_merge_conflicts', postgresql_where=sa.text("status = 'open'"))
    op.drop_index(op.f('user_merge_conflicts_matched_user_id_idx'), table_name='user_merge_conflicts')
    op.drop_index(op.f('user_merge_conflicts_event_id_idx'), table_name='user_merge_conflicts')
    op.drop_index(op.f('user_merge_conflicts_conflicting_user_id_idx'), table_name='user_merge_conflicts')
    op.drop_table('user_merge_conflicts')
