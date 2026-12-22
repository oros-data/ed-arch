"""create identity tables

Revision ID: 0003
Revises: 0002
Create Date: 2026-11-12 20:46:26.037327
"""

from alembic import op
import sqlalchemy as sa


revision = '0003'
down_revision = '0002'
branch_labels = None
depends_on = None


def upgrade():
    """Apply this migration."""
    op.create_table('identifier_types',
    sa.Column('id', sa.UUID(), server_default=sa.text('gen_random_uuid()'), nullable=False),
    sa.Column('name', sa.String(length=255), nullable=False),
    sa.Column('is_hard', sa.Boolean(), server_default=sa.text('false'), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.PrimaryKeyConstraint('id', name=op.f('identifier_types_pkey')),
    sa.UniqueConstraint('name', name=op.f('identifier_types_name_key')),
    info={'updated_at_trigger': True}
    )
    op.create_table('identifiers',
    sa.Column('id', sa.UUID(), server_default=sa.text('gen_random_uuid()'), nullable=False),
    sa.Column('project_id', sa.UUID(), nullable=False),
    sa.Column('identifier_type_id', sa.UUID(), nullable=False),
    sa.Column('value_bidx', sa.LargeBinary(), nullable=False),
    sa.Column('bidx_key_version', sa.SmallInteger(), nullable=False),
    sa.Column('value_enc', sa.LargeBinary(), nullable=False),
    sa.Column('enc_key_version', sa.SmallInteger(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint('octet_length(value_bidx) = 32', name=op.f('identifiers_value_bidx_length_check')),
    sa.ForeignKeyConstraint(['identifier_type_id'], ['identifier_types.id'], name=op.f('identifiers_identifier_type_id_fkey')),
    sa.ForeignKeyConstraint(['project_id'], ['projects.id'], name=op.f('identifiers_project_id_fkey')),
    sa.PrimaryKeyConstraint('id', name=op.f('identifiers_pkey')),
    sa.UniqueConstraint('project_id', 'identifier_type_id', 'value_bidx', name=op.f('identifiers_project_id_identifier_type_id_value_bidx_key')),
    info={'updated_at_trigger': True}
    )
    op.create_table('users',
    sa.Column('id', sa.UUID(), server_default=sa.text('gen_random_uuid()'), nullable=False),
    sa.Column('project_id', sa.UUID(), nullable=False),
    sa.Column('root_user_id', sa.UUID(), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint('root_user_id <> id', name=op.f('users_root_user_id_check')),
    sa.ForeignKeyConstraint(['project_id'], ['projects.id'], name=op.f('users_project_id_fkey')),
    sa.ForeignKeyConstraint(['root_user_id'], ['users.id'], name=op.f('users_root_user_id_fkey')),
    sa.PrimaryKeyConstraint('id', name=op.f('users_pkey')),
    info={'updated_at_trigger': True}
    )
    op.create_index(op.f('users_project_id_idx'), 'users', ['project_id'], unique=False)
    op.create_index(op.f('users_root_user_id_idx'), 'users', ['root_user_id'], unique=False)
    op.create_table('user_identifiers',
    sa.Column('id', sa.UUID(), server_default=sa.text('gen_random_uuid()'), nullable=False),
    sa.Column('user_id', sa.UUID(), nullable=False),
    sa.Column('identifier_id', sa.UUID(), nullable=False),
    sa.Column('is_hard', sa.Boolean(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.ForeignKeyConstraint(['identifier_id'], ['identifiers.id'], name=op.f('user_identifiers_identifier_id_fkey')),
    sa.ForeignKeyConstraint(['user_id'], ['users.id'], name=op.f('user_identifiers_user_id_fkey')),
    sa.PrimaryKeyConstraint('id', name=op.f('user_identifiers_pkey')),
    sa.UniqueConstraint('user_id', 'identifier_id', name=op.f('user_identifiers_user_id_identifier_id_key')),
    info={'updated_at_trigger': True}
    )
    op.create_index('user_identifiers_hard_identifier_id_key', 'user_identifiers', ['identifier_id'], unique=True, postgresql_where=sa.text('is_hard'))
    op.create_index(op.f('user_identifiers_identifier_id_idx'), 'user_identifiers', ['identifier_id'], unique=False)
    op.create_updated_at_trigger('identifier_types')
    op.create_updated_at_trigger('identifiers')
    op.create_updated_at_trigger('user_identifiers')
    op.create_updated_at_trigger('users')


def downgrade():
    """Revert this migration."""
    op.drop_updated_at_trigger('users')
    op.drop_updated_at_trigger('user_identifiers')
    op.drop_updated_at_trigger('identifiers')
    op.drop_updated_at_trigger('identifier_types')
    op.drop_index(op.f('user_identifiers_identifier_id_idx'), table_name='user_identifiers')
    op.drop_index('user_identifiers_hard_identifier_id_key', table_name='user_identifiers', postgresql_where=sa.text('is_hard'))
    op.drop_table('user_identifiers')
    op.drop_index(op.f('users_root_user_id_idx'), table_name='users')
    op.drop_index(op.f('users_project_id_idx'), table_name='users')
    op.drop_table('users')
    op.drop_table('identifiers')
    op.drop_table('identifier_types')
