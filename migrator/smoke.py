"""The Postgres half of the AWS deploy smoke test, run inside the VPC as the migration identity.

On AWS Postgres has no public address, so the smoke test of
.github/workflows/deploy-aws.yml (tests/deploy/test_smoke_aws.py) cannot reach
it from the runner as the Google Cloud one does through the Cloud SQL Auth
Proxy. It runs these two commands instead as one-off ECS tasks of the
ed-arch-migrator task definition, whose user owns the tables:

    python -m migrator.smoke project SLUG
    python -m migrator.smoke wait-event RECEIPT_ID [--timeout-seconds N]

project makes sure the active project SLUG exists (the processor keeps a
receipt of an unknown project in the queue), creating it as "Smoke test"
when it is missing and changing nothing when it exists. wait-event waits until
the events table holds exactly one row for the receipt, which the processor
writes in the transaction that settles the receipt, and exits 0; it exits 1
when the time runs out or more than one row is found, and 2 on a usage or
connection error. Both log one line naming what they did, never a payload.
"""

import argparse
import logging
import sys
import time
import uuid
from collections.abc import Sequence

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.engine import Engine
from sqlalchemy.exc import SQLAlchemyError

from db.engine import make_engine
from db.models import events, projects
from lib.logs import configure_logging

logger = logging.getLogger(__name__)

SMOKE_PROJECT_NAME = "Smoke test"
POLL_SECONDS = 3
DEFAULT_TIMEOUT_SECONDS = 180


def ensure_project(engine: Engine, slug: str) -> bool:
    """Create the project slug when it does not exist and return whether it was created."""
    with engine.begin() as connection:
        created = connection.execute(
            insert(projects)
            .values(slug=slug, name=SMOKE_PROJECT_NAME)
            .on_conflict_do_nothing(index_elements=[projects.c.slug])
            .returning(projects.c.id)
        ).first()
    return created is not None


def count_events(engine: Engine, receipt_id: uuid.UUID) -> int:
    """Return the number of events rows written for the receipt."""
    with engine.connect() as connection:
        return connection.execute(
            select(func.count()).select_from(events).where(events.c.receipt_id == receipt_id)
        ).scalar_one()


def wait_for_event(engine: Engine, receipt_id: uuid.UUID, timeout_seconds: float) -> int:
    """Return the events row count of the receipt once it is not zero, or zero when timeout_seconds pass first."""
    deadline = time.monotonic() + timeout_seconds
    while True:
        stored = count_events(engine, receipt_id)
        if stored or time.monotonic() >= deadline:
            return stored
        time.sleep(POLL_SECONDS)


def parse_arguments(argv: Sequence[str] | None) -> argparse.Namespace:
    """Return the parsed command line of the two smoke commands."""
    parser = argparse.ArgumentParser(prog="python -m migrator.smoke", description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    project = commands.add_parser("project", help="create the smoke project when it is missing")
    project.add_argument("slug")
    wait = commands.add_parser("wait-event", help="wait until the receipt has its events row")
    wait.add_argument("receipt_id", type=uuid.UUID)
    wait.add_argument("--timeout-seconds", type=float, default=DEFAULT_TIMEOUT_SECONDS)
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    """Run one smoke command and return the process exit code."""
    arguments = parse_arguments(argv)
    configure_logging("migrator-smoke")
    try:
        engine = make_engine(pool_size=1)
    except (ValueError, RuntimeError) as error:
        logger.error("smoke command not run, database login is not configured: %s command=%s", error, arguments.command)
        return 2
    try:
        if arguments.command == "project":
            created = ensure_project(engine, arguments.slug)
            logger.info("smoke project ready project=%s created=%s", arguments.slug, created)
            return 0
        stored = wait_for_event(engine, arguments.receipt_id, arguments.timeout_seconds)
    except SQLAlchemyError as error:
        logger.error(
            "smoke command failed: check that DATABASE_URL reaches Postgres as the migration user and that the "
            "migrations ran command=%s host=%s error=%s",
            arguments.command,
            engine.url.host,
            type(error).__name__,
        )
        return 2
    finally:
        engine.dispose()
    if stored == 1:
        logger.info("smoke event stored receipt_id=%s events=%d", arguments.receipt_id, stored)
        return 0
    logger.error(
        "smoke event not stored as one row receipt_id=%s events=%d timeout_seconds=%s: check the processor's log "
        "group for receipt_id=%s",
        arguments.receipt_id,
        stored,
        arguments.timeout_seconds,
        arguments.receipt_id,
    )
    return 1


if __name__ == "__main__":
    sys.exit(main())
