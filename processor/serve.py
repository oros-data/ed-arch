"""Processor entrypoint: configure logging once, serve GET /health, prepare Postgres, then pull messages until stopped.

First the receipt store and the messaging backend are built from RECEIPT_STORE
and MESSAGING (cloud.selection); a missing or wrong setting, or an invalid
setting of the chosen backend, is logged as a CRITICAL line naming it and the
process exits non-zero. Before pulling, the processor loads the identifier key
rings from the configured secret store (processor/keys.py), opens a connection pool with one
connection per worker (db/engine.py) and syncs the event and identifier type
catalogs (processor/store.py). If any of these fails, the error is logged
naming what to check, without key material, and the process exits non-zero
without pulling a message, so no receipt is marked processed unstored.

The health server answers 200 on GET /health from its own thread and touches
neither the messaging backend nor the receipt store, so the compose healthcheck
only says the process is up. SIGTERM and SIGINT stop the pull loop; callbacks
already running finish first, and messages received but not yet started go
back to the queue. If the pull loop fails, the consumer logs why and the
process exits non-zero so compose restarts it. The processor never creates the
queue: when it does not exist the error names it and where it is created
(pubsub/entrypoint.sh locally, infrastructure as code in production).
"""

import logging
import os
import signal
import sys
import threading
from http.server import BaseHTTPRequestHandler
from socketserver import ThreadingTCPServer

from sqlalchemy.engine import Engine
from sqlalchemy.exc import SQLAlchemyError

from cloud.selection import consumer_from_environment, receipt_store_from_environment
from db.engine import make_engine
from lib.logs import configure_logging
from processor.consume import SERVICE, StoreReceipt, load_settings, start_consuming
from processor.keys import load_identifier_keys
from processor.store import store_receipt, sync_catalogs

HOST = "0.0.0.0"
HEALTH_PATH = "/health"
HEALTH_BODY = b'{"status":"ok"}'

logger = logging.getLogger(__name__)


class HealthHandler(BaseHTTPRequestHandler):
    """Answer GET /health with 200 and anything else with 404; http.server requires a handler class."""

    def do_GET(self) -> None:
        """Send the fixed health body for /health, 404 otherwise."""
        if self.path.split("?", 1)[0] != HEALTH_PATH:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(HEALTH_BODY)))
        self.end_headers()
        self.wfile.write(HEALTH_BODY)

    def log_message(self, format: str, *args: object) -> None:
        """Drop access lines so the healthcheck does not flood the output."""


def start_health_server(port: int) -> ThreadingTCPServer:
    """Serve GET /health on port from a daemon thread and return the server.

    A plain ThreadingTCPServer is used because HTTPServer looks up the host's
    fully qualified name on bind, which can stall on a slow resolver.
    """
    server = ThreadingTCPServer((HOST, port), HealthHandler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, name="health", daemon=True).start()
    return server


def prepare_store(engine: Engine) -> StoreReceipt | None:
    """Load the identifier keys and sync the catalogs, returning the store function, or None after logging why not."""
    try:
        keys = load_identifier_keys(os.environ)
    except (LookupError, ValueError) as error:
        logger.error(
            "identifier keys could not be loaded, exiting: check IDENTIFIER_KEYS_SOURCE and the key ring "
            "secrets (see processor/keys.py) source=%s error=%s detail=%s",
            os.environ.get("IDENTIFIER_KEYS_SOURCE", "file"),
            type(error).__name__,
            error,
        )
        return None
    try:
        with engine.begin() as connection:
            catalog = sync_catalogs(connection)
    except SQLAlchemyError as error:
        logger.error(
            "postgres is not ready, exiting: check that it is reachable with DATABASE_URL or the POSTGRES_* "
            "settings and that alembic upgrade head was run host=%s error=%s",
            engine.url.host,
            type(error).__name__,
            exc_info=error,
        )
        return None
    logger.info(
        "postgres ready host=%s database=%s pool_size=%d encryption_key_version=%d blind_index_key_version=%d",
        engine.url.host,
        engine.url.database,
        engine.pool.size(),
        keys.encryption.active,
        keys.blind_index.active,
    )
    return lambda events: store_receipt(engine, events, keys, catalog)


def run() -> int:
    """Configure logging, build the backends, start the health server, prepare Postgres and pull messages until a stop signal; return the exit code."""
    configure_logging(SERVICE)
    settings = load_settings(os.environ)
    try:
        receipts = receipt_store_from_environment(os.environ)
        consumer = consumer_from_environment(
            os.environ, settings["concurrency"], settings["max_outstanding"]
        )
    except ValueError as error:
        logger.critical("receipt store or messaging is not configured, processor not started: %s", error)
        return 1
    try:
        receipts.connect()
    except Exception as error:
        logger.critical(
            "receipt store could not be set up, processor not started: check that %s store=%r error=%s",
            receipts.check,
            receipts.location,
            type(error).__name__,
            exc_info=error,
        )
        return 1
    start_health_server(settings["health_port"])
    try:
        engine = make_engine(pool_size=settings["concurrency"])
    except (ValueError, RuntimeError) as error:
        logger.critical("database login is not configured, processor not started: %s", error)
        return 1
    store = prepare_store(engine)
    if store is None:
        engine.dispose()
        return 1
    try:
        consumption = start_consuming(consumer, receipts, store, settings["max_per_second"])
        for signum in (signal.SIGTERM, signal.SIGINT):
            signal.signal(signum, lambda received, frame: consumption.stop())
        logger.info(
            "pulling messages queue=%s concurrency=%d max_outstanding=%d max_per_second=%s "
            "store=%r",
            consumer.queue,
            settings["concurrency"],
            settings["max_outstanding"],
            settings["max_per_second"],
            receipts.location,
        )
        return consumption.wait()
    finally:
        engine.dispose()

if __name__ == "__main__":
    sys.exit(run())
