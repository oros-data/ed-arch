"""Shared fixtures for the database tests against the compose postgres service.

Each test runs on a throwaway database created next to the configured one
(see db/settings.py), so the development data is never touched.
"""

from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import OperationalError

from db.settings import database_url

ROOT = Path(__file__).resolve().parents[2]
TEST_DATABASE = "edarch_migrations_test"


def run_admin(admin_url, statements):
    """Run statements in autocommit mode on the configured database, which hosts the test one."""
    engine = create_engine(
        admin_url,
        isolation_level="AUTOCOMMIT",
        connect_args={"options": "-c timezone=UTC", "connect_timeout": 5},
    )
    with engine.connect() as connection:
        for statement in statements:
            connection.execute(text(statement))
    engine.dispose()


@pytest.fixture
def test_url(monkeypatch):
    """Point DATABASE_URL at a fresh empty database for the duration of a test."""
    admin_url = database_url()
    url = make_url(admin_url).set(database=TEST_DATABASE).render_as_string(hide_password=False)
    drop = f'DROP DATABASE IF EXISTS "{TEST_DATABASE}" WITH (FORCE)'
    try:
        run_admin(admin_url, [drop, f'CREATE DATABASE "{TEST_DATABASE}"'])
    except OperationalError as error:
        if error.orig.sqlstate is not None:
            raise
        pytest.skip(f"postgres unreachable: {error}; run `docker compose up -d --wait postgres`")
    monkeypatch.setenv("DATABASE_URL", url)
    yield url
    run_admin(admin_url, [drop])


@pytest.fixture
def alembic_config(test_url):
    """Return the project Alembic config, resolved from the repository root."""
    config = Config(str(ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(ROOT / "migrations"))
    return config


@pytest.fixture
def engine(alembic_config, test_url):
    """Upgrade the test database to head and return a UTC engine bound to it."""
    command.upgrade(alembic_config, "head")
    engine = create_engine(test_url, connect_args={"options": "-c timezone=UTC"})
    yield engine
    engine.dispose()
