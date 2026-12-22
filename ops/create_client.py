"""Register a client: create its project, check its source exists and issue its sender token, or only check the database connection.

Run from the repository root, against DATABASE_URL (the migration identity,
which may insert into projects):

    python -m ops.create_client --check
    python -m ops.create_client --project acme --source pixel \\
        --secret-store gcp-secret-manager --gcp-project <project-id> --gcp-location <region> [--dry-run]

The database is reached with db.engine.make_engine, so every login mode the
services support works here too: the compose password locally, the Cloud SQL
Auth Proxy's IAM login on Google Cloud (infra/gcp/deploy/with_migrator_proxy.sh)
and DATABASE_AUTH=aws-iam on RDS (a fresh IAM token per connection, TLS
verified against the bundled RDS certificate authorities). Every session runs
in UTC.

--check opens a read-only transaction and prints who it connected as, the
server time zone, the Alembic revision, the number of projects and the source
slugs, then exits: it proves the database is reachable and readable and
writes nothing.

Without --check, in one database transaction:

1. the source is looked up by slug; sources are created by migrations (the
   catalog of migrations/versions/0007_seed_source_catalog.py), never here, so
   a missing source fails, listing the slugs that exist;
2. the project is inserted by slug (name defaults to the slug) unless it
   exists; an existing project is reused, and an inactive one is refused;
3. unless the token secret webhook-token--<project>--<source> already has a
   value in the secret store, a new token (secrets.token_urlsafe, 256 bits) is
   written there; an existing token is never read, replaced or printed;
4. the transaction commits.

The database holds no token, only the project row: the receiver reads the
accepted tokens from the secret store (receiver/auth.py), so the token's only
copy is the secret. Writing the secret inside the transaction means a store
that refuses the write rolls the project back. A failed commit after the
secret was written leaves a token with no project; running the command again
finds the token and creates the project. Everything is idempotent, so a
second run changes nothing and says so.

--dry-run runs the same lookups in a read-only transaction and prints what it
would create, writing nothing to the database or the store.

The new token is printed once to standard output, between marker lines, and
never logged; --no-print-token skips that (for automation, which then reads
the secret itself). Logs go to standard error and carry the project, source
and secret id only.

Exit codes: 0 done, 1 failed (nothing committed), 2 bad arguments.
"""

import argparse
import logging
import os
import re
import secrets
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from sqlalchemy import func, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.exc import SQLAlchemyError

from db.engine import make_engine
from db.models import projects, sources
from lib.logs import configure_logging
from lib.sender_tokens import token_secret_id
from ops.token_stores import TokenStore, aws_token_store, file_token_store, gcp_token_store

SERVICE = "ops-create-client"
SLUG_PATTERN = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
SLUG_MAX_LENGTH = 63
NAME_MAX_LENGTH = 255
TOKEN_BYTES = 32
DEFAULT_TIMEOUT_SECONDS = 10.0
FILE_STORE = "file"
GCP_STORE = "gcp-secret-manager"
AWS_STORE = "aws-secrets-manager"
STORES = (FILE_STORE, GCP_STORE, AWS_STORE)
CREATED = "created"
EXISTS = "exists"
WOULD_CREATE = "would-create"
TOKEN_BEGIN = "----- BEGIN SENDER TOKEN -----"
TOKEN_END = "----- END SENDER TOKEN -----"

logger = logging.getLogger(__name__)


class RegistrationError(Exception):
    """The client cannot be registered as asked; the message says what to fix."""


@dataclass(frozen=True)
class Registration:
    """What a run found or did for the project, the source and the token."""

    project: str
    source: str
    source_type: str
    secret_id: str
    project_outcome: str
    token_outcome: str
    token: str | None


def slug(value: str) -> str:
    """Return value when it is a slug (lowercase letters, digits, single hyphens, at most 63), raising argparse.ArgumentTypeError otherwise."""
    if len(value) > SLUG_MAX_LENGTH or not SLUG_PATTERN.fullmatch(value):
        raise argparse.ArgumentTypeError(
            f"{value!r} is not a slug: use lowercase letters, digits and single hyphens, at most {SLUG_MAX_LENGTH} characters"
        )
    return value


def project_name(value: str) -> str:
    """Return value when it is a non-blank name of at most 255 characters, raising argparse.ArgumentTypeError otherwise."""
    if not value.strip() or len(value) > NAME_MAX_LENGTH:
        raise argparse.ArgumentTypeError(f"the project name must be 1 to {NAME_MAX_LENGTH} characters and not blank")
    return value


def positive_seconds(value: str) -> float:
    """Return value as a positive number of seconds, raising argparse.ArgumentTypeError otherwise."""
    try:
        seconds = float(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError(f"{value!r} is not a number of seconds") from error
    if not 0 < seconds < float("inf"):
        raise argparse.ArgumentTypeError(f"{value!r} must be a positive number of seconds")
    return seconds


def parser() -> argparse.ArgumentParser:
    """Return the command line parser."""
    commands = argparse.ArgumentParser(
        prog="python -m ops.create_client",
        description=__doc__.splitlines()[0],
        epilog="The database is DATABASE_URL (see docs/clients.md).",
    )
    commands.add_argument("--check", action="store_true", help="only prove the database can be reached and read, then exit")
    commands.add_argument("--project", type=slug, help="slug of the project to create or reuse, for example acme")
    commands.add_argument("--project-name", type=project_name, help="display name of a new project (default: the slug)")
    commands.add_argument("--source", type=slug, help="slug of an existing source, for example pixel")
    commands.add_argument("--secret-store", choices=STORES, help="where the receiver reads sender tokens (its SECRET_STORE)")
    commands.add_argument("--secrets-dir", help="--secret-store file: the directory with one file per secret, for example secrets/local")
    commands.add_argument("--gcp-project", help="--secret-store gcp-secret-manager: the Google Cloud project holding the secrets")
    commands.add_argument("--gcp-location", help="--secret-store gcp-secret-manager: the replica location of a new secret, the deployment's region")
    commands.add_argument("--aws-region", help="--secret-store aws-secrets-manager: the AWS region holding the secrets (default: AWS_REGION)")
    commands.add_argument("--timeout", type=positive_seconds, default=DEFAULT_TIMEOUT_SECONDS, help="seconds each secret store call may take (default: %(default)s)")
    commands.add_argument("--dry-run", action="store_true", help="look everything up and print what would be created, writing nothing")
    commands.add_argument("--no-print-token", action="store_true", help="do not print a new token; read it from the secret store instead")
    return commands


def checked_arguments(arguments: argparse.Namespace, commands: argparse.ArgumentParser) -> argparse.Namespace:
    """Return arguments, exiting through commands.error when a needed flag is missing or a flag does not apply."""
    if arguments.check:
        extra = [flag for flag in ("project", "source", "secret_store") if getattr(arguments, flag)]
        if extra or arguments.dry_run:
            commands.error("--check takes no other flag; it only reads the database")
        return arguments
    missing = [f"--{flag.replace('_', '-')}" for flag in ("project", "source", "secret_store") if not getattr(arguments, flag)]
    if missing:
        commands.error(f"{', '.join(missing)} required (or --check)")
    needed = {
        FILE_STORE: ("secrets_dir",),
        GCP_STORE: ("gcp_project", "gcp_location"),
        AWS_STORE: (),
    }[arguments.secret_store]
    missing = [f"--{flag.replace('_', '-')}" for flag in needed if not getattr(arguments, flag)]
    if missing:
        commands.error(f"--secret-store {arguments.secret_store} needs {', '.join(missing)}")
    if arguments.secret_store == AWS_STORE and not (arguments.aws_region or os.environ.get("AWS_REGION")):
        commands.error("--secret-store aws-secrets-manager needs --aws-region (or AWS_REGION)")
    return arguments


def token_store(arguments: argparse.Namespace, environ: Mapping[str, str]) -> TokenStore:
    """Return the secret store the arguments name."""
    if arguments.secret_store == FILE_STORE:
        return file_token_store(arguments.secrets_dir)
    if arguments.secret_store == GCP_STORE:
        return gcp_token_store(arguments.gcp_project, arguments.gcp_location, arguments.timeout)
    aws_environ = dict(environ)
    if arguments.aws_region:
        aws_environ["AWS_REGION"] = arguments.aws_region
    return aws_token_store(aws_environ, arguments.timeout)


def read_only(connection: Connection) -> None:
    """Make the connection's current transaction read-only, so the database refuses any write in it."""
    connection.exec_driver_sql("SET TRANSACTION READ ONLY")


def alembic_revision(connection: Connection) -> str:
    """Return the database's Alembic revision, or "none" when no migration has run."""
    if connection.execute(text("SELECT to_regclass('alembic_version')")).scalar() is None:
        return "none"
    return connection.execute(text("SELECT string_agg(version_num, ',') FROM alembic_version")).scalar() or "none"


def check(connection: Connection) -> dict[str, str]:
    """Return what a read-only transaction on connection sees: identity, time zone, revision, projects and sources."""
    read_only(connection)
    user, database, timezone = connection.execute(
        text("SELECT current_user, current_database(), current_setting('TimeZone')")
    ).one()
    source_slugs = connection.execute(select(sources.c.slug).order_by(sources.c.slug)).scalars().all()
    return {
        "user": user,
        "database": database,
        "timezone": timezone,
        "revision": alembic_revision(connection),
        "projects": str(connection.execute(select(func.count()).select_from(projects)).scalar_one()),
        "sources": ",".join(source_slugs) or "-",
    }


def find_source(connection: Connection, source: str) -> str:
    """Return the type of the source with this slug, raising RegistrationError listing the existing slugs when there is none."""
    found = connection.execute(select(sources.c.type).where(sources.c.slug == source)).scalar_one_or_none()
    if found is None:
        existing = connection.execute(select(sources.c.slug).order_by(sources.c.slug)).scalars().all()
        raise RegistrationError(
            f"source {source!r} does not exist; sources are created by migrations, not by this command. "
            f"Existing sources: {', '.join(existing) or 'none (run alembic upgrade head)'}"
        )
    return found


def ensure_project(connection: Connection, project: str, name: str | None, write: bool) -> str:
    """Insert the project (named name, else its slug) unless it exists and return created, exists or would-create; an inactive project raises RegistrationError."""
    row = connection.execute(
        select(projects.c.name, projects.c.is_active).where(projects.c.slug == project)
    ).one_or_none()
    if row is not None:
        if not row.is_active:
            raise RegistrationError(
                f"project {project!r} exists but is inactive; reactivate it by hand "
                "(UPDATE projects SET is_active = true) if it should receive events again"
            )
        if name is not None and row.name != name:
            logger.warning(
                "project exists with another name, keeping it project=%s existing_name=%r asked_name=%r",
                project,
                row.name,
                name,
            )
        return EXISTS
    if not write:
        return WOULD_CREATE
    inserted = connection.execute(
        insert(projects).values(slug=project, name=name or project).on_conflict_do_nothing(index_elements=["slug"]).returning(projects.c.id)
    ).scalar_one_or_none()
    return CREATED if inserted is not None else EXISTS


def ensure_token(store: TokenStore, secret_id: str, write: bool) -> tuple[str, str | None]:
    """Write a new token to the store unless the secret has one, returning the outcome and the new token (None when none was made)."""
    if store.has_value(secret_id):
        return EXISTS, None
    if not write:
        return WOULD_CREATE, None
    token = secrets.token_urlsafe(TOKEN_BYTES)
    store.write(secret_id, token.encode("ascii"))
    return CREATED, token


def register(connection: Connection, store: TokenStore, project: str, name: str | None, source: str, write: bool) -> Registration:
    """Register project and source on connection's open transaction, writing nothing when write is false."""
    if not write:
        read_only(connection)
    source_type = find_source(connection, source)
    project_outcome = ensure_project(connection, project, name, write)
    secret_id = token_secret_id(project, source)
    token_outcome, token = ensure_token(store, secret_id, write)
    return Registration(project, source, source_type, secret_id, project_outcome, token_outcome, token)


def summary(registration: Registration, store: TokenStore, dry_run: bool, token_shown: bool) -> list[str]:
    """Return the lines that tell the operator what happened and what to do next, without the token."""
    lines = [
        f"{'dry run, nothing written: ' if dry_run else ''}project={registration.project} {registration.project_outcome}; "
        f"source={registration.source} (type {registration.source_type}) exists; "
        f"token secret={registration.secret_id} in {store.name} {registration.token_outcome}",
    ]
    if registration.token_outcome == EXISTS:
        lines.append(
            "The secret already holds a token, left unchanged. Read it with: "
            f"{store.read_hint(registration.secret_id)}"
        )
    if registration.token_outcome == CREATED:
        where = "the token below" if token_shown else "the new token, which is not printed (--no-print-token),"
        lines.append(
            f"Give the sender {where} to send in the X-Webhook-Token header of "
            f"POST <receiver_url>/{registration.project}/{registration.source}. The receiver accepts it within "
            "SECRET_CACHE_SECONDS. This command never shows it again; it is stored only in the secret above, "
            f"read it with: {store.read_hint(registration.secret_id)}"
        )
    return lines


def database_engine() -> Engine | None:
    """Return a one-connection engine on DATABASE_URL, or None after logging why the database settings are wrong."""
    try:
        return make_engine(pool_size=1)
    except (SQLAlchemyError, ValueError, RuntimeError) as error:
        logger.error(
            "database settings are wrong, nothing done: check DATABASE_URL (postgresql+psycopg://...) and DATABASE_AUTH error=%s detail=%s",
            type(error).__name__,
            error,
        )
        return None


def run_check() -> int:
    """Connect to DATABASE_URL, print what a read-only transaction sees and return the exit code."""
    engine = database_engine()
    if engine is None:
        return 1
    try:
        with engine.connect() as connection, connection.begin():
            seen = check(connection)
    except SQLAlchemyError as error:
        logger.error(
            "database check failed: check DATABASE_URL (and DATABASE_AUTH), that the database is reachable from here "
            "(proxy or network) and that the user may read projects and sources host=%s database=%s error=%s",
            engine.url.host,
            engine.url.database,
            type(error).__name__,
            exc_info=error,
        )
        return 1
    finally:
        engine.dispose()
    print(" ".join(f"{key}={value}" for key, value in seen.items()))
    logger.info("database check passed host=%s database=%s user=%s revision=%s", engine.url.host, engine.url.database, seen["user"], seen["revision"])
    return 0


def print_outcome(registration: Registration, store: TokenStore, arguments: argparse.Namespace) -> None:
    """Print the summary lines and, unless --no-print-token, the new token between its marker lines."""
    shown = registration.token is not None and not arguments.no_print_token
    for line in summary(registration, store, arguments.dry_run, shown):
        print(line)
    if shown:
        print(TOKEN_BEGIN)
        print(registration.token)
        print(TOKEN_END)


def run_register(arguments: argparse.Namespace, environ: Mapping[str, str]) -> int:
    """Register the client the arguments name, print the outcome and return the exit code."""
    write = not arguments.dry_run
    try:
        store = token_store(arguments, environ)
    except ValueError as error:
        logger.error("client not registered, nothing written: the secret store settings are wrong store=%s error=%s", arguments.secret_store, error)
        return 1
    engine = database_engine()
    if engine is None:
        return 1
    made: list[Registration] = []
    try:
        with engine.connect() as connection, connection.begin():
            made.append(
                register(connection, store, arguments.project, arguments.project_name, arguments.source, write)
            )
    except RegistrationError as error:
        logger.error("client not registered, nothing written project=%s source=%s reason=%s", arguments.project, arguments.source, error)
        return 1
    except SQLAlchemyError as error:
        token_written = bool(made) and made[0].token is not None
        if token_written:
            print_outcome(made[0], store, arguments)
        logger.error(
            "client not registered: the database transaction failed%s. Check DATABASE_URL (and DATABASE_AUTH), that the "
            "database is reachable and that it connects as the migration identity, which may insert into projects, then "
            "run the command again project=%s source=%s host=%s error=%s",
            " after the token above was written; running again keeps that token and creates the project" if token_written else ", nothing written",
            arguments.project,
            arguments.source,
            engine.url.host,
            type(error).__name__,
            exc_info=error,
        )
        return 1
    except Exception as error:
        logger.error(
            "client not registered, database rolled back: the secret store call failed. Check the store flags, the "
            "credentials and that this identity may describe, create and add values to the secret secret_id=%s "
            "project=%s source=%s store=%s error=%s detail=%.500s",
            token_secret_id(arguments.project, arguments.source),
            arguments.project,
            arguments.source,
            store.name,
            type(error).__name__,
            error,
        )
        return 1
    finally:
        engine.dispose()
    registration = made[0]
    print_outcome(registration, store, arguments)
    logger.info(
        "client registered dry_run=%s project=%s project_outcome=%s source=%s secret_id=%s token_outcome=%s",
        arguments.dry_run,
        registration.project,
        registration.project_outcome,
        registration.source,
        registration.secret_id,
        registration.token_outcome,
    )
    return 0


def main(argv: Sequence[str] | None = None, environ: Mapping[str, str] = os.environ) -> int:
    """Parse argv, run the check or the registration and return the exit code."""
    commands = parser()
    arguments = checked_arguments(commands.parse_args(argv), commands)
    configure_logging(SERVICE)
    if arguments.check:
        return run_check()
    return run_register(arguments, environ)


if __name__ == "__main__":
    sys.exit(main())
