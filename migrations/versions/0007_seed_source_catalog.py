"""seed source catalog

Revision ID: 0007
Revises: 0006
Create Date: 2026-11-26 19:54:05.555322

Data only: inserts the sources the code supports, so they are versioned with
the schema instead of created by hand. Today that is the pixel, the one
source with a normalizer in processor/sources (slug pixel, type pixel), which
the receiver examples and the deploy smoke test send to. The insert skips a
row that already exists (a processor creates an unknown source on its first
receipt, with name and type unknown), leaving it as it is, and the downgrade
deletes only rows equal to the ones inserted here, so a row this migration
did not create is never removed. Generated with alembic revision
--autogenerate (empty) and filled in by hand, as the repository owner
required for configuration rows; the values are literals, frozen with this
revision, not read from code that may change later.
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert


revision = '0007'
down_revision = '0006'
branch_labels = None
depends_on = None

SOURCES = sa.table(
    'sources',
    sa.column('slug', sa.String),
    sa.column('name', sa.String),
    sa.column('type', sa.Text),
)
CATALOG = (
    {'slug': 'pixel', 'name': 'Pixel', 'type': 'pixel'},
)


def upgrade():
    """Apply this migration."""
    op.execute(insert(SOURCES).values(list(CATALOG)).on_conflict_do_nothing())


def downgrade():
    """Revert this migration."""
    for row in CATALOG:
        op.execute(
            SOURCES.delete().where(
                SOURCES.c.slug == row['slug'],
                SOURCES.c.name == row['name'],
                SOURCES.c.type == row['type'],
            )
        )
