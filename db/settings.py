"""Database connection settings shared by Alembic and the tests.

The URL comes from DATABASE_URL when set; otherwise it is built from the same
POSTGRES_* variables and defaults that docker-compose.yml uses for the local
postgres service, so a fresh checkout reaches the compose database unchanged.
DATABASE_AUTH chooses how connections log in (database_auth).
"""

import os

DEFAULTS = {
    "POSTGRES_USER": "edarch",
    "POSTGRES_PASSWORD": "edarch",
    "POSTGRES_DB": "edarch",
    "POSTGRES_HOST": "127.0.0.1",
    "POSTGRES_PORT": "5432",
}


def setting(name):
    """Return a POSTGRES_* value from the environment or its local default."""
    return os.environ.get(name) or DEFAULTS[name]


def database_url():
    """Return the SQLAlchemy URL for the database, using the psycopg 3 driver."""
    return os.environ.get("DATABASE_URL") or (
        f"postgresql+psycopg://{setting('POSTGRES_USER')}:{setting('POSTGRES_PASSWORD')}"
        f"@{setting('POSTGRES_HOST')}:{setting('POSTGRES_PORT')}/{setting('POSTGRES_DB')}"
    )


AUTH_SETTING = "DATABASE_AUTH"
URL_AUTH = "url"
AWS_IAM_AUTH = "aws-iam"
AUTH_MODES = (URL_AUTH, AWS_IAM_AUTH)


def database_auth(environ=None):
    """Return how connections authenticate, from DATABASE_AUTH (default url), raising ValueError on any other value.

    url logs in with whatever the URL carries: the compose password locally,
    or no password behind the Cloud SQL Auth Proxy on Google Cloud. aws-iam
    logs in to RDS with an IAM auth token generated for every new connection
    (see db/engine.py).
    """
    value = (os.environ if environ is None else environ).get(AUTH_SETTING) or URL_AUTH
    if value not in AUTH_MODES:
        raise ValueError(f"{AUTH_SETTING} must be one of {', '.join(AUTH_MODES)}, got {value!r}")
    return value
