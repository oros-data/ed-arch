"""Tests for db/grants.py: the processor's table privileges are complete, minimal and enough for processor/store.py.

The static tests need no database. The others run on the throwaway database
of tests/db/conftest.py: they create a NOLOGIN role standing in for the
processor's Postgres user, grant it db.grants.PROCESSOR_PRIVILEGES, then run
the processor's catalog sync and store as that role (SET ROLE), and check that
everything else the role might try is refused. Values are synthetic.
"""

import pytest
from sqlalchemy import insert, text
from sqlalchemy.exc import ProgrammingError

from db.grants import PROCESSOR_PRIVILEGES, apply_grants, grant_statements, quote_identifier
from db.models import metadata, projects
from processor.store import store_events, sync_catalogs
from tests.db.test_store import KEYS, normalized

ROLE = "edarch_grants_test"
INSUFFICIENT_PRIVILEGE = "42501"


def test_every_table_has_a_decision():
    """Each table of db/models.py is listed, so a new table cannot be added without deciding the processor's access."""
    assert set(PROCESSOR_PRIVILEGES) == set(metadata.tables)


def test_statements_revoke_first_and_never_grant_delete_or_truncate():
    """The statements start from nothing and grant only the listed tables, quoting the role."""
    statements = grant_statements('ed-arch-processor@demo.iam')
    assert statements[0] == 'REVOKE ALL ON ALL TABLES IN SCHEMA public FROM "ed-arch-processor@demo.iam"'
    assert 'GRANT SELECT, INSERT, UPDATE ON TABLE public."event_identifiers" TO "ed-arch-processor@demo.iam"' in statements
    assert not any(word in " ".join(statements) for word in ("DELETE", "TRUNCATE"))


def test_rejects_a_privilege_beyond_select_insert_and_update():
    """A privilege list asking for DELETE is refused before any SQL is produced."""
    with pytest.raises(ValueError, match="DELETE"):
        grant_statements("someone", {"events": ("DELETE",)})


def test_quote_identifier_doubles_quotes():
    """A double quote in a role name cannot end the identifier."""
    assert quote_identifier('a"b') == '"a""b"'


@pytest.fixture
def processor_role(engine):
    """Create the stand-in role with the processor grants and drop it afterwards."""
    quoted = quote_identifier(ROLE)
    with engine.begin() as connection:
        connection.exec_driver_sql("DROP ROLE IF EXISTS %s" % quoted)
        connection.exec_driver_sql("CREATE ROLE %s NOLOGIN" % quoted)
        connection.execute(insert(projects).values(slug="acme", name="Acme"))
        apply_grants(connection, ROLE)
    yield ROLE
    with engine.begin() as connection:
        connection.exec_driver_sql("DROP OWNED BY %s" % quoted)
        connection.exec_driver_sql("DROP ROLE %s" % quoted)


def as_processor(connection):
    """Switch the current transaction to the stand-in processor role; the pooled connection gets its own role back after it."""
    connection.exec_driver_sql("SET LOCAL ROLE %s" % quote_identifier(ROLE))


def test_processor_role_can_sync_catalogs_and_store_events(engine, processor_role):
    """With only the granted privileges the processor syncs its catalogs and stores a receipt, twice idempotently."""
    with engine.begin() as connection:
        as_processor(connection)
        catalog = sync_catalogs(connection)
        first = store_events(connection, [normalized()], KEYS, catalog)
        again = store_events(connection, [normalized()], KEYS, catalog)
    assert (first.events, first.identifier_links) == (1, 3)
    assert (again.events, again.duplicates) == (0, 1)


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE projects SET is_active = false",
        "DELETE FROM events",
        "TRUNCATE events",
        "UPDATE users SET root_user_id = id",
        "DELETE FROM user_identifiers",
        "UPDATE events SET event_type_id = event_type_id",
        "INSERT INTO projects (slug, name) VALUES ('other', 'Other')",
        "CREATE TABLE intruder (id uuid)",
        "SELECT count(*) FROM alembic_version",
    ],
)
def test_processor_role_is_refused_everything_else(engine, processor_role, statement):
    """Updates, deletes, reads of tables it does not use and DDL fail with insufficient_privilege."""
    with engine.connect() as connection:
        as_processor(connection)
        with pytest.raises(ProgrammingError) as error:
            connection.execute(text(statement))
        assert error.value.orig.sqlstate == INSUFFICIENT_PRIVILEGE
