"""Logging setup shared by every service.

A service entrypoint calls configure_logging(service) once; library modules only
declare ``logger = logging.getLogger(__name__)`` and never configure logging.
Every line goes to stderr as a UTC timestamp, level, logger name and message,
followed by ``service=<name> request_id=<id>`` so lines are greppable.

The request_id lives in a context variable: an entrypoint that serves requests
picks it with request_id_from (a safe incoming X-Request-ID or a new one) and
runs the request inside request_id_context, so every line logged meanwhile
carries it; outside a request it prints as ``-``. configure_logging also drops
uvicorn's GET /health access lines so healthchecks do not flood the output.
"""

import logging
import os
import re
import sys
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

REQUEST_ID_HEADER = "X-Request-ID"
REQUEST_ID_PATTERN = re.compile(r"[A-Za-z0-9._-]{1,128}")
NO_REQUEST_ID = "-"
LOG_FORMAT = (
    "%(asctime)s.%(msecs)03dZ %(levelname)s %(name)s %(message)s "
    "service=%(service)s request_id=%(request_id)s"
)
LOG_DATE_FORMAT = "%Y-%m-%dT%H:%M:%S"
LOG_LEVEL_ENV_VAR = "LOG_LEVEL"
DEFAULT_LOG_LEVEL = "INFO"
ACCESS_LOGGER = "uvicorn.access"
QUIET_LOGGERS = ("botocore", "boto3", "s3transfer", "urllib3")
HEALTH_PATH = "/health"

request_id_var: ContextVar[str] = ContextVar("request_id", default=NO_REQUEST_ID)


def request_id_from(header: str | None) -> str:
    """Return the incoming request id when it is a short token, otherwise a new one."""
    if header is not None and REQUEST_ID_PATTERN.fullmatch(header):
        return header
    return uuid.uuid4().hex


@contextmanager
def request_id_context(request_id: str) -> Iterator[str]:
    """Make request_id the current one for the enclosed block, restoring the previous after."""
    token = request_id_var.set(request_id)
    try:
        yield request_id
    finally:
        request_id_var.reset(token)


def add_request_id(record: logging.LogRecord) -> bool:
    """Stamp the record with the current request_id so the formatter can print it."""
    record.request_id = request_id_var.get()
    return True


def is_health_access(record: logging.LogRecord) -> bool:
    """Return whether a uvicorn access record is a GET /health line."""
    args = record.args
    return (
        isinstance(args, tuple)
        and len(args) >= 3
        and args[1] == "GET"
        and str(args[2]).split("?", 1)[0] == HEALTH_PATH
    )


def skip_health_access(record: logging.LogRecord) -> bool:
    """Drop GET /health access lines so healthchecks do not flood the output."""
    return not is_health_access(record)


def log_formatter(service: str) -> logging.Formatter:
    """Return the service line formatter: UTC timestamp, level, logger, message, service, request_id."""
    formatter = logging.Formatter(
        LOG_FORMAT,
        datefmt=LOG_DATE_FORMAT,
        defaults={"service": service, "request_id": NO_REQUEST_ID},
    )
    formatter.converter = time.gmtime
    return formatter


def log_level(name: str | None) -> str:
    """Return the upper-cased level name, raising ValueError when it is not a logging level."""
    level = (name or DEFAULT_LOG_LEVEL).strip().upper()
    if level not in logging.getLevelNamesMapping():
        raise ValueError(
            f"{LOG_LEVEL_ENV_VAR}={name!r} is not a logging level; "
            "use DEBUG, INFO, WARNING, ERROR or CRITICAL"
        )
    return level


def configure_logging(service: str, level: str | None = None) -> None:
    """Send every log line to stderr in the shared format, at level or LOG_LEVEL (default INFO).

    Call once from the service entrypoint with the service name. Replaces the
    root handlers, stamps each line with the current request_id and silences
    the GET /health access lines. The QUIET_LOGGERS (the AWS SDK and
    its HTTP client) log at WARNING and above only, whatever the level: their
    INFO lines, such as where credentials were found, carry no identifier of
    the request they serve, and their DEBUG lines carry request payloads.
    """
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(log_formatter(service))
    handler.addFilter(add_request_id)
    logging.basicConfig(
        level=log_level(level or os.environ.get(LOG_LEVEL_ENV_VAR)),
        handlers=[handler],
        force=True,
    )
    logging.getLogger(ACCESS_LOGGER).addFilter(skip_health_access)
    for name in QUIET_LOGGERS:
        logging.getLogger(name).setLevel(logging.WARNING)
