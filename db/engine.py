"""The SQLAlchemy engines services, Alembic and the grants use to reach Postgres.

make_engine returns an engine with a bounded connection pool whose every
session runs in the UTC time zone, so timestamps read back are UTC whatever the
server default. The pool is sized by the caller (the processor uses one
connection per worker thread, so workers never wait on each other for a
connection) and never overflows; pool_pre_ping replaces a connection the
server closed while it sat idle. Alembic (migrations/env.py) and db/grants.py
build their own unpooled engines with database_engine.

database_engine applies DATABASE_AUTH (db.settings.database_auth). With url,
the default, the URL is used as it is: the compose password locally, no
password behind the Cloud SQL Auth Proxy on Google Cloud. With aws-iam the URL
names the RDS host, port, database and Postgres user and carries no password:
every new connection gets a fresh RDS IAM auth token (boto3
generate_db_auth_token, signed locally with the task role's credentials, valid
15 minutes) as its password, so no token is ever kept in the URL or reused
after it expires. A token only matters when a connection opens, but the pool
recycles connections after IAM_POOL_RECYCLE_SECONDS anyway, so a connection
never outlives a token by long. TLS is required: sslmode defaults to
verify-full against the RDS certificate authorities in RDS_CA_BUNDLE (the
global bundle AWS publishes at
https://truststore.pki.rds.amazonaws.com/global/global-bundle.pem), unless the
URL sets sslmode or sslrootcert itself; a mode that allows plain text is
refused, since the token would travel in clear.
"""

import logging
import os
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from sqlalchemy import create_engine, event
from sqlalchemy.engine import URL, Engine, make_url

from db.settings import AWS_IAM_AUTH, database_auth, database_url

CONNECT_TIMEOUT_SECONDS = 5
UTC_OPTIONS = "-c timezone=UTC"
RDS_CA_BUNDLE = Path(__file__).with_name("rds-global-bundle.pem")
IAM_POOL_RECYCLE_SECONDS = 600
DEFAULT_PORT = 5432
DEFAULT_IAM_SSLMODE = "verify-full"
ENCRYPTED_SSLMODES = frozenset({"require", "verify-ca", "verify-full"})

logger = logging.getLogger(__name__)


def aws_region(environ: Mapping[str, str]) -> str:
    """Return AWS_REGION, else AWS_DEFAULT_REGION, raising ValueError when neither is set."""
    region = environ.get("AWS_REGION") or environ.get("AWS_DEFAULT_REGION")
    if not region:
        raise ValueError(
            "DATABASE_AUTH=aws-iam needs AWS_REGION (or AWS_DEFAULT_REGION) set to the region of the RDS instance"
        )
    return region


def iam_ssl_args(url: URL) -> dict[str, str]:
    """Return the TLS connect arguments of an IAM login on url, raising ValueError when its sslmode allows plain text."""
    sslmode = url.query.get("sslmode", DEFAULT_IAM_SSLMODE)
    if sslmode not in ENCRYPTED_SSLMODES:
        raise ValueError(
            f"DATABASE_AUTH=aws-iam sends the IAM token as the password, so DATABASE_URL must use sslmode "
            f"{', '.join(sorted(ENCRYPTED_SSLMODES))} (or leave it unset for {DEFAULT_IAM_SSLMODE}), got {sslmode!r}"
        )
    args = {"sslmode": sslmode}
    if "sslrootcert" not in url.query:
        args["sslrootcert"] = str(RDS_CA_BUNDLE)
    return args


def rds_token_source(url: URL, environ: Mapping[str, str]) -> Callable[[], str]:
    """Return a function that generates a new RDS IAM auth token for url's host, port and user on every call.

    boto3 is imported here, so the url mode (compose, Google Cloud) never
    needs it. Raises ValueError when url names no user or host, and
    RuntimeError when the default chain finds no AWS credentials, so a missing
    role fails when the engine is made rather than on its first connection.
    """
    import boto3

    if not url.username or not url.host:
        raise ValueError(
            "DATABASE_AUTH=aws-iam needs DATABASE_URL to name the Postgres user and the RDS host, "
            "as postgresql+psycopg://USER@HOST:PORT/DATABASE"
        )
    region = aws_region(environ)
    session = boto3.session.Session()
    if session.get_credentials() is None:
        raise RuntimeError(
            "DATABASE_AUTH=aws-iam found no AWS credentials to sign the RDS auth token: check the task role, "
            "or AWS_ACCESS_KEY_ID and AWS_SECRET_ACCESS_KEY"
        )
    client = session.client("rds", region_name=region)
    host, port, user = url.host, url.port or DEFAULT_PORT, url.username

    def token() -> str:
        """Return a new auth token, logging what to check when it cannot be generated."""
        try:
            return client.generate_db_auth_token(DBHostname=host, Port=port, DBUsername=user, Region=region)
        except Exception as error:
            logger.error(
                "RDS IAM auth token could not be generated: check the task role's credentials and its "
                "rds-db:connect grant for the user host=%s port=%s user=%s region=%s error=%s",
                host,
                port,
                user,
                region,
                type(error).__name__,
            )
            raise

    return token


def database_engine(
    url: str | None = None,
    connect_args: Mapping[str, Any] | None = None,
    environ: Mapping[str, str] | None = None,
    **options: Any,
) -> Engine:
    """Return an engine on url (DATABASE_URL or the compose defaults) whose sessions run in UTC, logging in as DATABASE_AUTH says.

    options go to create_engine; connect_args are added to the UTC session
    option. Raises ValueError on a DATABASE_AUTH or URL that cannot log in.
    """
    environ = os.environ if environ is None else environ
    target = make_url(url or database_url())
    arguments = {"options": UTC_OPTIONS, **(connect_args or {})}
    if database_auth(environ) != AWS_IAM_AUTH:
        return create_engine(target, connect_args=arguments, **options)
    if target.password:
        raise ValueError(
            "DATABASE_AUTH=aws-iam logs in with an IAM token, so DATABASE_URL must carry no password; "
            "set DATABASE_URL to postgresql+psycopg://USER@HOST:PORT/DATABASE"
        )
    arguments.update(iam_ssl_args(target))
    token = rds_token_source(target, environ)
    options.setdefault("pool_recycle", IAM_POOL_RECYCLE_SECONDS)
    engine = create_engine(target, connect_args=arguments, **options)

    def use_token(dialect, connection_record, cargs, cparams):
        """Set a new IAM token as the password of the connection about to open."""
        cparams["password"] = token()

    event.listen(engine, "do_connect", use_token)
    logger.info(
        "database login by RDS IAM token host=%s port=%s user=%s database=%s sslmode=%s",
        target.host,
        target.port or DEFAULT_PORT,
        target.username,
        target.database,
        arguments["sslmode"],
    )
    return engine


def make_engine(pool_size: int, url: str | None = None, pool_timeout: float = 30) -> Engine:
    """Return a UTC engine on url (DATABASE_URL or the compose defaults) with pool_size connections and no overflow."""
    return database_engine(
        url,
        connect_args={"connect_timeout": CONNECT_TIMEOUT_SECONDS},
        pool_size=pool_size,
        max_overflow=0,
        pool_timeout=pool_timeout,
        pool_pre_ping=True,
    )
