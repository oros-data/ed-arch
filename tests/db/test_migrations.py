"""Migration tests against the compose postgres service.

Each test runs on a throwaway database (see tests/db/conftest.py), so the
development data is never touched.
"""

import time

import pytest
from alembic import command
from sqlalchemy import create_engine, text

TABLES = [
    "sources",
    "projects",
    "identifier_types",
    "identifiers",
    "users",
    "user_identifiers",
    "event_types",
    "events",
    "event_identifiers",
    "user_merge_conflicts",
]


def query(url, sql, params=None):
    """Run a statement in its own UTC session and return all rows."""
    engine = create_engine(url, connect_args={"options": "-c timezone=UTC"})
    with engine.begin() as connection:
        rows = connection.execute(text(sql), params or {}).all()
    engine.dispose()
    return rows


@pytest.mark.parametrize("table", TABLES)
def test_upgrade_creates_tables_and_triggers(alembic_config, test_url, table):
    """upgrade head creates each table with its updated_at trigger and leaves no drift for alembic check."""
    command.upgrade(alembic_config, "head")
    command.check(alembic_config)
    assert query(test_url, "SELECT to_regclass(:name) IS NOT NULL", {"name": f"public.{table}"}) == [(True,)]
    assert query(
        test_url,
        "SELECT tgname FROM pg_trigger WHERE tgrelid = CAST(:name AS regclass) AND NOT tgisinternal",
        {"name": f"public.{table}"},
    ) == [(f"{table}_set_updated_at",)]


def test_updated_at_trigger_fires_on_update(alembic_config, test_url):
    """An UPDATE that does not set updated_at still advances it."""
    command.upgrade(alembic_config, "head")
    created = query(
        test_url,
        "INSERT INTO sources (slug, name, type) VALUES ('made-up', 'made-up', 'made-up') RETURNING created_at, updated_at",
    )[0]
    time.sleep(0.01)
    updated = query(
        test_url, "UPDATE sources SET type = 'crm' WHERE name = 'made-up' RETURNING updated_at"
    )[0]
    assert created.created_at == created.updated_at
    assert updated.updated_at > created.updated_at
    assert updated.updated_at.utcoffset().total_seconds() == 0


def test_downgrade_base_round_trips(alembic_config, test_url):
    """downgrade base removes everything and upgrade head restores it cleanly."""
    command.upgrade(alembic_config, "head")
    command.downgrade(alembic_config, "base")
    assert query(
        test_url,
        "SELECT count(*) FROM unnest(CAST(:tables AS text[])) AS name WHERE to_regclass('public.' || name) IS NOT NULL",
        {"tables": TABLES},
    ) == [(0,)]
    assert query(test_url, "SELECT count(*) FROM pg_proc WHERE proname = 'set_updated_at'") == [(0,)]
    command.upgrade(alembic_config, "head")
    command.check(alembic_config)
