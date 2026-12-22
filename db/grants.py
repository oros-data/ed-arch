"""Grant the processor's Postgres user only the table privileges its code uses, run by the migration identity.

The tables belong to the identity that ran ``alembic upgrade head`` (in
production the ed-arch-migrator service account, see infra/gcp/postgres.tf),
so only it can grant on them. The processor's own Postgres user is not a
superuser, owns nothing and gets exactly PROCESSOR_PRIVILEGES, read from what
processor/store.py does:

- projects: SELECT, to find the receipt's active project;
- sources: SELECT and INSERT, to find the source or create it on its first receipt;
- event_types: SELECT and INSERT, the catalog sync at startup
  (INSERT ... ON CONFLICT DO NOTHING) and the id lookups;
- identifier_types: SELECT, INSERT and UPDATE, the same plus the row lock
  SELECT ... FOR SHARE of processor/users.py, which Postgres only allows to a
  role holding UPDATE; the processor's code never updates the rows;
- events, identifiers: SELECT and INSERT, the idempotent inserts with
  ON CONFLICT DO NOTHING and RETURNING, and the identifier id lookups;
- event_identifiers: SELECT, INSERT and UPDATE, the links are read back and
  their user_id filled by user resolution;
- users, user_identifiers, user_merge_conflicts: SELECT and INSERT, user
  resolution (processor/users.py) reads them and appends rows, never updating them.

No table gets DELETE or TRUNCATE, and UPDATE is limited to the two tables above. Every
table of db/models.py must be listed, with an empty tuple when the processor
has no access, so a new table forces a decision (tests/db/test_grants.py).

grant_statements returns the SQL; it first revokes every table privilege the
role holds in the public schema, so running it again after a migration leaves
exactly this list. Run it as the migration identity after every
``alembic upgrade head``:

    DATABASE_URL=... python -m db.grants --role "ed-arch-processor@<project-id>.iam"
"""

import argparse
import logging
import sys
from collections.abc import Mapping, Sequence
from types import MappingProxyType

from sqlalchemy import pool
from sqlalchemy.engine import Connection
from sqlalchemy.exc import SQLAlchemyError

from db.engine import database_engine
from lib.logs import configure_logging

SCHEMA = "public"
ALLOWED_PRIVILEGES = frozenset({"SELECT", "INSERT", "UPDATE"})
PROCESSOR_PRIVILEGES: Mapping[str, tuple[str, ...]] = MappingProxyType(
    {
        "projects": ("SELECT",),
        "sources": ("SELECT", "INSERT"),
        "event_types": ("SELECT", "INSERT"),
        "identifier_types": ("SELECT", "INSERT", "UPDATE"),
        "events": ("SELECT", "INSERT"),
        "identifiers": ("SELECT", "INSERT"),
        "event_identifiers": ("SELECT", "INSERT", "UPDATE"),
        "users": ("SELECT", "INSERT"),
        "user_identifiers": ("SELECT", "INSERT"),
        "user_merge_conflicts": ("SELECT", "INSERT"),
    }
)

logger = logging.getLogger(__name__)


def quote_identifier(name: str) -> str:
    """Return name as a Postgres quoted identifier, doubling any double quote inside it."""
    return '"%s"' % name.replace('"', '""')


def grant_statements(role: str, privileges: Mapping[str, Sequence[str]] = PROCESSOR_PRIVILEGES) -> list[str]:
    """Return the statements that leave role with exactly privileges on the tables of the public schema."""
    if not role:
        raise ValueError("the role to grant to is empty")
    unknown = {item for granted in privileges.values() for item in granted} - ALLOWED_PRIVILEGES
    if unknown:
        raise ValueError("privileges %s are not allowed; the processor only reads, appends and locks" % sorted(unknown))
    grantee = quote_identifier(role)
    statements = [
        "REVOKE ALL ON ALL TABLES IN SCHEMA %s FROM %s" % (SCHEMA, grantee),
        "GRANT USAGE ON SCHEMA %s TO %s" % (SCHEMA, grantee),
    ]
    for table, granted in sorted(privileges.items()):
        if granted:
            statements.append(
                "GRANT %s ON TABLE %s.%s TO %s"
                % (", ".join(granted), SCHEMA, quote_identifier(table), grantee)
            )
    return statements


def apply_grants(connection: Connection, role: str, privileges: Mapping[str, Sequence[str]] = PROCESSOR_PRIVILEGES) -> None:
    """Run the grant statements for role on connection, inside the caller's transaction."""
    for statement in grant_statements(role, privileges):
        connection.exec_driver_sql(statement)
        logger.info("granted statement=%r", statement)


def main(argv: Sequence[str] | None = None) -> int:
    """Grant PROCESSOR_PRIVILEGES to --role on DATABASE_URL in one transaction and return the exit code."""
    parser = argparse.ArgumentParser(prog="python -m db.grants", description=__doc__.splitlines()[0])
    parser.add_argument("--role", required=True, help="Postgres user of the processor, for example ed-arch-processor@<project-id>.iam")
    args = parser.parse_args(argv)
    configure_logging("db-grants")
    try:
        engine = database_engine(poolclass=pool.NullPool)
    except (ValueError, RuntimeError) as error:
        logger.error("grants not applied, database login is not configured: %s role=%s", error, args.role)
        return 1
    try:
        with engine.begin() as connection:
            apply_grants(connection, args.role)
    except SQLAlchemyError as error:
        logger.error(
            "grants failed, nothing changed: check that DATABASE_URL connects as the identity that ran the "
            "migrations and that the role exists (google_sql_user in infra/gcp/postgres.tf, the ed-arch-db-users task on AWS) role=%s host=%s error=%s",
            args.role,
            engine.url.host,
            type(error).__name__,
            exc_info=error,
        )
        return 1
    finally:
        engine.dispose()
    logger.info("processor grants applied role=%s host=%s database=%s", args.role, engine.url.host, engine.url.database)
    return 0


if __name__ == "__main__":
    sys.exit(main())
