"""Alembic environment: connects via db.engine (DATABASE_AUTH included), targets db.models metadata, registers the db.triggers comparator, orders table drops (db.autogen) and numbers new revisions sequentially."""

from alembic import context
from sqlalchemy import pool

import db.triggers
from db.engine import database_engine
from db.autogen import order_table_drops
from db.models import metadata
from db.revisions import next_revision_id
from db.settings import database_url


def get_url():
    """Return the database URL from DATABASE_URL or the local compose defaults."""
    return database_url()


def number_revision(migration_context, revision, directives):
    """Order the table drops of a newly generated revision and give it the next sequential id unless --rev-id was passed."""
    for script in directives:
        order_table_drops(script)
    if getattr(context.config.cmd_opts, "rev_id", None):
        return
    for script in directives:
        heads = [head.revision for head in context.script.get_revisions(script.head or "head") if head is not None]
        script.rev_id = next_revision_id(heads[0] if heads else None)


def run_migrations_offline():
    """Emit migration SQL without connecting to the database."""
    context.configure(
        url=get_url(),
        target_metadata=metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        process_revision_directives=number_revision,
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online():
    """Run migrations against a live database connection."""
    engine = database_engine(get_url(), poolclass=pool.NullPool)
    with engine.connect() as connection:
        context.configure(
            connection=connection,
            target_metadata=metadata,
            process_revision_directives=number_revision,
        )
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
