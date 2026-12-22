"""Consume receipt messages, store each receipt's events in Postgres and mark it processed.

The messaging backend is chosen by MESSAGING and the receipt store by
RECEIPT_STORE (cloud.selection; Pub/Sub and Firestore by default), behind the
lib.messaging and lib.receipts interfaces, so nothing here depends on a cloud.
The consumer pulls, so the pace is set here and not by the publisher. Three
settings bound the work, all read from the environment by load_settings:

- PROCESSOR_CONCURRENCY: messages handled at once (the worker thread pool size).
- PROCESSOR_MAX_OUTSTANDING: messages received and not yet acked or nacked
  (the consumer's flow control). Must be at least the concurrency.
- PROCESSOR_MAX_PER_SECOND: messages started per second, spaced evenly by
  make_pacer; 0 turns pacing off.

The processor only consumes from an existing queue (a Pub/Sub subscription);
it never creates or changes one. The queue and its exponential retry policy,
which spaces the redeliveries of a nacked message, are created by
pubsub/entrypoint.sh locally and by infrastructure as code in production.

Each message is parsed with lib.messages.parse_receipt_message. For a valid
one the receipt is read from the receipt store and, unless it is already
processed, normalized by processor.normalize (the module of its source in
processor.sources) into a list of events, which the store function writes to
Postgres in one committed transaction (processor.store.store_receipt); only
then is the receipt marked processed with a UTC processed_at, conditioned on
the version read, and only then is the message acked. Storing is idempotent,
so a crash or a failed receipt store write after the commit is repaired by the
redelivery, which stores nothing new and marks the receipt. Only the shape of
the events (counts, event names, identifier types) and the stored counts are
logged, never values.

A message that fails validation can never succeed, so it is logged and acked.
A permanent data error can never succeed on redelivery: an event whose type
requires a user but that has no hard identifier (processor.users.UserRequiredError,
the requires_user rule of processor.users.user_required), a dedup_key that is
not a hex sha256 digest or another invalid value (ValueError), an event or
identifier type missing from the catalog (LookupError) or a value Postgres
rejects (sqlalchemy DataError). permanent_reason classifies them in one place;
the receipt is marked failed with error_type, a fixed error_message (never the
exception text, which can carry values) and a UTC failed_at, and the message
is acked. A missing receipt, a project that does not exist in Postgres, or any
other receipt store, Postgres or normalization error (unavailable, timeout,
deadlock, a receipt changed since it was read) is transient: it is logged and
nacked so the queue redelivers it after its backoff. Every message is handled
on its own, so one that fails never stops the others. Message bodies are never
logged, only their size.
"""

import logging
import threading
import time
import uuid
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from typing import Any

from sqlalchemy.exc import DataError

from cloud.settings import non_negative_float
from lib.logs import request_id_context, request_id_from
from lib.messages import parse_receipt_message
from lib.messaging import Consumer, Consumption, Delivery
from lib.receipts import PROCESSED_STATUS, ReceiptStore
from processor.normalize import NormalizedEvent, normalize_receipt, shape
from processor.store import StoreResult, UnknownProjectError
from processor.users import UserRequiredError

SERVICE = "processor"
PERMANENT_ERRORS = (
    (
        UserRequiredError,
        "an event of a type that requires a user has no hard identifier; check the source module or the "
        "event type's requires_user",
    ),
    (DataError, "Postgres rejected a value of the receipt; check the payload for characters or sizes it cannot store"),
    (ValueError, "the receipt has an invalid value, such as a dedup_key that is not a hex sha256 digest"),
    (LookupError, "the receipt uses an event or identifier type missing from the database catalog"),
)
MARKED = "marked"
ALREADY_PROCESSED = "already_processed"
MISSING = "missing"

DEFAULTS = {
    "PROCESSOR_CONCURRENCY": "4",
    "PROCESSOR_MAX_OUTSTANDING": "16",
    "PROCESSOR_MAX_PER_SECOND": "10",
    "PROCESSOR_HEALTH_PORT": "8000",
}

logger = logging.getLogger(__name__)


def positive_int(environ: Mapping[str, str], name: str) -> int:
    """Return the environment variable name as an integer of at least 1, raising ValueError otherwise."""
    text = environ.get(name, DEFAULTS[name])
    try:
        value = int(text)
    except ValueError as error:
        raise ValueError(f"{name}={text!r} is not an integer; set a whole number of at least 1") from error
    if value < 1:
        raise ValueError(f"{name}={text!r} must be at least 1")
    return value


def load_settings(environ: Mapping[str, str]) -> dict[str, Any]:
    """Return the processor's own settings from environ, applying DEFAULTS and raising ValueError when one is invalid.

    The receipt store and messaging backends read their own settings (see
    cloud.selection).
    """
    settings = {
        "concurrency": positive_int(environ, "PROCESSOR_CONCURRENCY"),
        "max_outstanding": positive_int(environ, "PROCESSOR_MAX_OUTSTANDING"),
        "max_per_second": non_negative_float(
            environ, "PROCESSOR_MAX_PER_SECOND", DEFAULTS["PROCESSOR_MAX_PER_SECOND"]
        ),
        "health_port": positive_int(environ, "PROCESSOR_HEALTH_PORT"),
    }
    if settings["max_outstanding"] < settings["concurrency"]:
        raise ValueError(
            f"PROCESSOR_MAX_OUTSTANDING={settings['max_outstanding']} is below "
            f"PROCESSOR_CONCURRENCY={settings['concurrency']}; raise it so every worker can get a message"
        )
    return settings


def make_pacer(
    max_per_second: float,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> Callable[[], None]:
    """Return a function that blocks until the next start slot, so at most max_per_second calls start per second.

    Slots are spaced 1 / max_per_second apart and reserved under a lock, so
    concurrent callers each get their own slot. After an idle period the next
    call starts at once; idle time is never saved up for a burst. A
    max_per_second of 0 returns a function that never waits.
    """
    if max_per_second == 0:
        return lambda: None
    interval = 1.0 / max_per_second
    lock = threading.Lock()
    state = {"next_slot": float("-inf")}

    def pace() -> None:
        """Reserve the next free start slot and sleep until it comes."""
        with lock:
            now = clock()
            slot = max(now, state["next_slot"])
            state["next_slot"] = slot + interval
        if slot > now:
            sleep(slot - now)

    return pace


def utc_now() -> datetime:
    """Return the current time as a timezone-aware UTC datetime."""
    return datetime.now(UTC)


def is_document_id(receipt_id: str) -> bool:
    """Return whether receipt_id is a UUID, the only receipt id the receiver creates."""
    try:
        uuid.UUID(receipt_id)
    except ValueError:
        return False
    return True


StoreReceipt = Callable[[list[NormalizedEvent]], StoreResult]


def process_receipt(
    receipts: ReceiptStore,
    receipt_id: str,
    store: StoreReceipt,
    clock: Callable[[], datetime] = utc_now,
    normalize: Callable[[Mapping[str, Any]], list[NormalizedEvent]] = normalize_receipt,
) -> tuple[str, list[NormalizedEvent], StoreResult | None]:
    """Normalize the receipt, store its events, mark it processed, and return (MARKED, events, stored).

    store commits the events to Postgres before the receipt store write, so a
    receipt is never marked processed with its events missing. Returns
    (ALREADY_PROCESSED, [], None) without writing when the receipt is already
    processed, and (MISSING, [], None) when it does not exist. Only status and
    processed_at change in the receipt store; mark_processed is conditioned on
    the version read, so two deliveries racing never both write. Receipt store
    and store errors, including a StaleReceiptError, propagate.
    """
    stored_receipt = receipts.read(receipt_id)
    if stored_receipt is None:
        return MISSING, [], None
    if stored_receipt.fields.get("status") == PROCESSED_STATUS:
        return ALREADY_PROCESSED, [], None
    events = normalize(stored_receipt.fields)
    stored = store(events)
    receipts.mark_processed(receipt_id, stored_receipt.version, clock())
    return MARKED, events, stored


def permanent_reason(error: Exception) -> str | None:
    """Return the fixed, value-free reason when error can never succeed on redelivery, or None when it is transient.

    UnknownProjectError is a LookupError but is fixed by creating the project,
    so it is never permanent.
    """
    if isinstance(error, UnknownProjectError):
        return None
    for error_class, reason in PERMANENT_ERRORS:
        if isinstance(error, error_class):
            return reason
    return None


def reject_invalid(message: Delivery, reason: str) -> None:
    """Log a message that can never succeed by its id, size and reason, then ack it."""
    logger.error(
        "invalid receipt message acked without processing, it can never succeed: "
        "check that the publisher builds it with lib.messages.build_receipt_message "
        "message_id=%s data_bytes=%d reason=%s",
        message.message_id,
        len(message.data),
        reason,
    )
    message.ack()


def handle_message(
    message: Delivery,
    receipts: ReceiptStore,
    store: StoreReceipt,
    clock: Callable[[], datetime] = utc_now,
) -> None:
    """Validate one delivered message, normalize and store its receipt and mark it processed, and ack or nack it.

    Never raises: an exception escaping a consumer callback would leave the
    message leased until its lease expires, so every failure ends in ack or nack.
    """
    try:
        receipt = parse_receipt_message(message.data)
    except ValueError as error:
        reject_invalid(message, str(error))
        return
    if not is_document_id(receipt["receipt_id"]):
        reject_invalid(message, "receipt_id is not a UUID")
        return
    receipt_id = receipt["receipt_id"]
    worker = threading.current_thread().name
    with request_id_context(request_id_from(receipt["request_id"])):
        logger.debug(
            "message started receipt_id=%s message_id=%s worker=%s",
            receipt_id,
            message.message_id,
            worker,
        )
        try:
            outcome, events, stored = process_receipt(receipts, receipt_id, store, clock)
        except UnknownProjectError:
            logger.error(
                "receipt project not found or not active in Postgres, nothing stored, message nacked "
                "for redelivery: insert the project into the projects table (or set is_active) and "
                "the next delivery stores it receipt_id=%s message_id=%s project=%s",
                receipt_id,
                message.message_id,
                receipt["project"],
            )
            message.nack()
            return
        except Exception as error:
            reason = permanent_reason(error)
            if reason is not None:
                try:
                    receipts.mark_failed(receipt_id, type(error).__name__, reason, clock())
                except Exception as mark_error:
                    logger.error(
                        "receipt failed permanently but the receipt store could not record it, "
                        "message nacked for redelivery: check that %s "
                        "receipt_id=%s message_id=%s error=%s mark_error=%s",
                        receipts.check,
                        receipt_id,
                        message.message_id,
                        type(error).__name__,
                        type(mark_error).__name__,
                    )
                    message.nack()
                    return
                logger.error(
                    "receipt failed permanently, marked failed and message acked, it can never "
                    "succeed: fix the receipt data receipt_id=%s message_id=%s error_type=%s",
                    receipt_id,
                    message.message_id,
                    type(error).__name__,
                )
                message.ack()
                return
            logger.error(
                "receipt processing failed, message nacked for redelivery: check that %s and "
                "that Postgres is reachable and migrated (alembic upgrade head), or the traceback "
                "for a normalization or storage error "
                "receipt_id=%s message_id=%s error=%s",
                receipts.check,
                receipt_id,
                message.message_id,
                type(error).__name__,
                exc_info=error,
            )
            message.nack()
            return
        if outcome == MISSING:
            logger.error(
                "receipt document not found, message nacked for redelivery: check that the "
                "receiver stored the receipt before publishing and that both services use the "
                "same receipt store receipt_id=%s message_id=%s store=%r",
                receipt_id,
                message.message_id,
                receipts.location,
            )
            message.nack()
            return
        if outcome == MARKED:
            logger.info(
                "receipt normalized receipt_id=%s events=%d event_names=%s event_properties=%d "
                "user_properties=%d identifiers=%d identifier_types=%s",
                receipt_id,
                *shape(events).values(),
            )
            logger.info(
                "receipt stored receipt_id=%s project=%s source=%s events_inserted=%d "
                "events_already_stored=%d identifier_links=%d users_created=%d user_conflicts=%d "
                "users_filled=%d",
                receipt_id,
                receipt["project"],
                receipt["source"],
                stored.events,
                stored.duplicates,
                stored.identifier_links,
                stored.users_created,
                stored.conflicts,
                stored.users_filled,
            )
            for item in events:
                if item.event_time_issue:
                    logger.warning(
                        "event_time could not be parsed, received_at used: check that the source "
                        "sends a timezone-aware ISO 8601 value at that path "
                        "receipt_id=%s position=%d path=%s",
                        receipt_id,
                        item.event.position,
                        item.event_time_issue,
                    )
        logger.info(
            "message received and handled successfully receipt_id=%s message_id=%s outcome=%s "
            "worker=%s",
            receipt_id,
            message.message_id,
            outcome,
            worker,
        )
        message.ack()


def make_callback(
    handle: Callable[[Delivery], None], pace: Callable[[], None]
) -> Callable[[Delivery], None]:
    """Return the consumer callback: wait for a start slot from pace, then handle the message."""

    def callback(message: Delivery) -> None:
        """Pace, then handle one message; any unexpected error nacks it."""
        try:
            pace()
            handle(message)
        except Exception as error:
            logger.error(
                "unexpected error handling message, nacked for redelivery message_id=%s error=%s",
                message.message_id,
                type(error).__name__,
                exc_info=error,
            )
            message.nack()

    return callback


def start_consuming(
    consumer: Consumer,
    receipts: ReceiptStore,
    store: StoreReceipt,
    max_per_second: float,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> Consumption:
    """Start the consumer's pull loop with every message paced, then handled against receipts and store."""
    return consumer.start(
        make_callback(
            lambda message: handle_message(message, receipts, store),
            make_pacer(max_per_second, clock, sleep),
        )
    )
