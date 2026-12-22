"""Receiver entrypoint: configure logging once, then serve main.app with uvicorn.

uvicorn gets log_config=None so it keeps the handlers set by configure_logging
instead of installing its own; its access lines then share the service format.
The secret store, the receipt store and the messaging backend are configured
before serving, so a missing or wrong SECRET_STORE, RECEIPT_STORE or MESSAGING
setting (or a setting of the chosen backend) stops the service at startup with
a CRITICAL line naming it, instead of failing requests.
"""

import logging

import uvicorn

from auth import token_reader
from lib.logs import configure_logging
from main import SERVICE, app, receipt_publisher, receipt_store

HOST = "0.0.0.0"
PORT = 8000

logger = logging.getLogger(__name__)


def run() -> None:
    """Configure logging, the secret store, the receipt store and messaging, then serve the receiver until stopped."""
    configure_logging(SERVICE)
    try:
        token_reader()
    except ValueError as error:
        logger.critical("secret store is not configured, receiver not started: %s", error)
        raise SystemExit(1) from error
    try:
        receipt_store()
        receipt_publisher()
    except ValueError as error:
        logger.critical("receipt store or messaging is not configured, receiver not started: %s", error)
        raise SystemExit(1) from error
    uvicorn.run(app, host=HOST, port=PORT, log_config=None)


if __name__ == "__main__":
    run()
