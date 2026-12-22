"""create event tables

Revision ID: 0004
Revises: 0003
Create Date: 2026-11-12 20:46:31.737811
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = '0004'
down_revision = '0003'
branch_labels = None
depends_on = None


def upgrade():
    """Apply this migration."""
    op.create_table('event_types',
    sa.Column('id', sa.UUID(), server_default=sa.text('gen_random_uuid()'), nullable=False),
    sa.Column('name', sa.String(length=255), nullable=False),
    sa.Column('requires_user', sa.Boolean(), server_default=sa.text('false'), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.PrimaryKeyConstraint('id', name=op.f('event_types_pkey')),
    sa.UniqueConstraint('name', name=op.f('event_types_name_key')),
    info={'updated_at_trigger': True}
    )
    op.create_table('events',
    sa.Column('id', sa.UUID(), server_default=sa.text('gen_random_uuid()'), nullable=False),
    sa.Column('project_id', sa.UUID(), nullable=False),
    sa.Column('source_id', sa.UUID(), nullable=False),
    sa.Column('dedup_key', sa.LargeBinary(), nullable=False),
    sa.Column('position', sa.Integer(), nullable=False),
    sa.Column('receipt_id', sa.UUID(), nullable=False),
    sa.Column('event_type_id', sa.UUID(), nullable=False),
    sa.Column('event_time', sa.DateTime(timezone=True), nullable=False),
    sa.Column('received_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('event_properties', postgresql.JSONB(astext_type=sa.Text()), server_default=sa.text("'{}'::jsonb"), nullable=False),
    sa.Column('user_properties', postgresql.JSONB(astext_type=sa.Text()), server_default=sa.text("'{}'::jsonb"), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint('octet_length(dedup_key) = 32', name=op.f('events_dedup_key_length_check')),
    sa.CheckConstraint('position >= 0', name=op.f('events_position_check')),
    sa.ForeignKeyConstraint(['event_type_id'], ['event_types.id'], name=op.f('events_event_type_id_fkey')),
    sa.ForeignKeyConstraint(['project_id'], ['projects.id'], name=op.f('events_project_id_fkey')),
    sa.ForeignKeyConstraint(['source_id'], ['sources.id'], name=op.f('events_source_id_fkey')),
    sa.PrimaryKeyConstraint('id', name=op.f('events_pkey')),
    sa.UniqueConstraint('project_id', 'source_id', 'dedup_key', 'position', name=op.f('events_project_id_source_id_dedup_key_position_key')),
    info={'updated_at_trigger': True}
    )
    op.create_index(op.f('events_project_id_event_time_idx'), 'events', ['project_id', 'event_time'], unique=False)
    op.create_table('event_identifiers',
    sa.Column('id', sa.UUID(), server_default=sa.text('gen_random_uuid()'), nullable=False),
    sa.Column('event_id', sa.UUID(), nullable=False),
    sa.Column('identifier_id', sa.UUID(), nullable=False),
    sa.Column('identifier_type_id', sa.UUID(), nullable=False),
    sa.Column('event_time', sa.DateTime(timezone=True), nullable=False),
    sa.Column('user_id', sa.UUID(), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.ForeignKeyConstraint(['event_id'], ['events.id'], name=op.f('event_identifiers_event_id_fkey')),
    sa.ForeignKeyConstraint(['identifier_id'], ['identifiers.id'], name=op.f('event_identifiers_identifier_id_fkey')),
    sa.ForeignKeyConstraint(['identifier_type_id'], ['identifier_types.id'], name=op.f('event_identifiers_identifier_type_id_fkey')),
    sa.ForeignKeyConstraint(['user_id'], ['users.id'], name=op.f('event_identifiers_user_id_fkey')),
    sa.PrimaryKeyConstraint('id', name=op.f('event_identifiers_pkey')),
    sa.UniqueConstraint('event_id', 'identifier_id', name=op.f('event_identifiers_event_id_identifier_id_key')),
    info={'updated_at_trigger': True}
    )
    op.create_index(op.f('event_identifiers_identifier_id_event_time_idx'), 'event_identifiers', ['identifier_id', 'event_time'], unique=False)
    op.create_index(op.f('event_identifiers_user_id_identifier_type_id_event_time_idx'), 'event_identifiers', ['user_id', 'identifier_type_id', 'event_time'], unique=False, postgresql_where=sa.text('user_id IS NOT NULL'))
    op.create_updated_at_trigger('event_identifiers')
    op.create_updated_at_trigger('event_types')
    op.create_updated_at_trigger('events')


def downgrade():
    """Revert this migration."""
    op.drop_updated_at_trigger('events')
    op.drop_updated_at_trigger('event_types')
    op.drop_updated_at_trigger('event_identifiers')
    op.drop_index(op.f('event_identifiers_user_id_identifier_type_id_event_time_idx'), table_name='event_identifiers', postgresql_where=sa.text('user_id IS NOT NULL'))
    op.drop_index(op.f('event_identifiers_identifier_id_event_time_idx'), table_name='event_identifiers')
    op.drop_table('event_identifiers')
    op.drop_index(op.f('events_project_id_event_time_idx'), table_name='events')
    op.drop_table('events')
    op.drop_table('event_types')
