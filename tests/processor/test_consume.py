"""Tests for the processor in processor/consume.py.

The receipt store and the Postgres store are replaced by in-memory fakes
(tests/support/cloud_fakes.py for the receipt store), the Pub/Sub subscriber
client by a fake that honors flow control, and time by a fake clock, so no
emulator or database is needed and no test sleeps to prove a bound.
tests/db/test_store.py covers the real store, and tests/cloud/ the adapters.
"""

import dataclasses
import json
import logging
import threading
from http.client import HTTPConnection
from collections import deque
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from google.api_core.exceptions import ServiceUnavailable
from sqlalchemy.exc import DataError, OperationalError

from cloud.gcp.messaging import pubsub_consumer
from cloud_fakes import MEMORY_CHECK, memory_receipt_store
from lib import logs
from lib.messages import build_receipt_message
from lib.messaging import Delivery
from lib.receipts import ReceiptNotFoundError, StaleReceiptError, StoredReceipt
from processor import consume, normalize
from processor import serve
from processor.serve import start_health_server
from processor.store import StoreResult, UnknownProjectError
from processor.users import UserRequiredError

RECEIPT_ID = "4f0c2d8e-6f7a-4c1b-9a51-0d7b9c2e1f00"
PROCESSED_AT = datetime(2026, 11, 5, 12, 0, 0, tzinfo=UTC)
RECEIVED_AT = datetime(2026, 11, 5, 11, 59, 0, tzinfo=UTC)
WAIT_SECONDS = 5
PAGE_VIEW_BODY = (
    Path(__file__).resolve().parents[1] / "receiver" / "payloads" / "pixel" / "page_view.json"
).read_text(encoding="utf-8")


def receipt_data(receipt_id=RECEIPT_ID, request_id="req-1"):
    """Return the contract message data for one receipt."""
    return build_receipt_message(
        receipt_id=receipt_id,
        project="acme",
        source="pixel",
        dedup_key="ab" * 32,
        received_at=RECEIVED_AT,
        request_id=request_id,
    )


def fake_message(data, message_id="m-1", settled=None):
    """Return a Delivery whose ack and nack append "ack" and "nack" to settled, and settled."""
    settled = [] if settled is None else settled
    message = Delivery(
        data=data,
        message_id=message_id,
        ack=lambda: settled.append("ack"),
        nack=lambda: settled.append("nack"),
    )
    return message, settled


def fake_pubsub_message(data, message_id):
    """Return a stand-in Pub/Sub message, as the subscriber client hands it to the callback, and its settles."""
    message = SimpleNamespace(data=data, message_id=message_id, settled=[])
    message.ack = lambda: message.settled.append("ack")
    message.nack = lambda: message.settled.append("nack")
    return message


def stored_receipt(status="received"):
    """Return a receipt as the receiver stores it."""
    return {
        "receipt_id": RECEIPT_ID,
        "project": "acme",
        "source": "pixel",
        "received_at": RECEIVED_AT,
        "body": '{"a":1}',
        "dedup_key": "ab" * 32,
        "status": status,
    }


def marks(writes):
    """Return the fields of every mark the receipt store recorded, in order."""
    return [fields for operation, _, fields, _ in writes if operation.startswith("mark_")]


@pytest.fixture
def processor_log(caplog):
    """Capture processor records at INFO, formatted and stamped like the service output."""
    formatter = caplog.handler.formatter
    caplog.handler.setFormatter(logs.log_formatter(consume.SERVICE))
    caplog.handler.addFilter(logs.add_request_id)
    caplog.set_level(logging.INFO, logger=consume.logger.name)
    yield caplog
    caplog.handler.removeFilter(logs.add_request_id)
    caplog.handler.setFormatter(formatter)


def lines(caplog, level):
    """Return the formatted processor lines at the given level."""
    return [
        caplog.handler.format(record)
        for record in caplog.records
        if record.name == consume.logger.name and record.levelno == level
    ]


def fake_store(error=None, log=None):
    """Return a stand-in store that records the receipts it is given, in order with receipt store writes when log is shared.

    It reports every event as inserted, or raises error when one is configured.
    """
    calls = [] if log is None else log

    def store(events):
        """Record the events, then fail or report them stored."""
        calls.append(("store", [item.event.position for item in events]))
        if error is not None:
            raise error
        identifiers = sum(len(item.identifiers) for item in events)
        return StoreResult(events=len(events), duplicates=0, identifier_links=identifiers)

    store.calls = calls
    return store


def handle(message, receipts, store=None):
    """Handle message against receipts with the fixed processed_at and a recording store."""
    consume.handle_message(
        message, receipts, store=store or fake_store(), clock=lambda: PROCESSED_AT
    )


def test_success_marks_receipt_processed_and_acks(processor_log):
    """A valid message sets status processed with a UTC processed_at, writes nothing normalized, and is acked."""
    documents = {RECEIPT_ID: stored_receipt()}
    writes = []
    receipts = memory_receipt_store(documents, writes)
    message, settled = fake_message(receipt_data())
    handle(message, receipts)
    assert settled == ["ack"]
    assert documents[RECEIPT_ID] == {
        **stored_receipt(),
        "status": "processed",
        "processed_at": PROCESSED_AT,
    }
    assert documents[RECEIPT_ID]["processed_at"].tzinfo == UTC
    assert writes == [
        ("mark_processed", RECEIPT_ID, {"status": "processed", "processed_at": PROCESSED_AT}, 1)
    ]
    shape_line, stored_line, line = lines(processor_log, logging.INFO)
    assert "receipt normalized" in shape_line
    assert "events=1 event_names=unmapped" in shape_line
    assert (
        f"receipt stored receipt_id={RECEIPT_ID} project=acme source=pixel events_inserted=1 "
        "events_already_stored=0 identifier_links=0"
    ) in stored_line
    assert "message received and handled successfully" in line
    assert f"receipt_id={RECEIPT_ID}" in line
    assert "message_id=m-1" in line
    assert line.endswith("service=processor request_id=req-1")
    assert '{"a":1}' not in processor_log.text


def test_already_processed_receipt_is_acked_without_write(processor_log):
    """A repeated delivery of a processed receipt is acked and writes nothing to the receipt store or Postgres."""
    documents = {RECEIPT_ID: stored_receipt()}
    writes = []
    receipts = memory_receipt_store(documents, writes)
    store = fake_store()
    handle(fake_message(receipt_data(), "m-1")[0], receipts, store)
    repeat, settled = fake_message(receipt_data(), "m-2")
    handle(repeat, receipts, store)
    assert settled == ["ack"]
    assert len(writes) == 1
    assert len(store.calls) == 1
    assert documents[RECEIPT_ID]["processed_at"] == PROCESSED_AT
    assert "outcome=already_processed" in lines(processor_log, logging.INFO)[-1]
    assert sum("receipt normalized" in line for line in lines(processor_log, logging.INFO)) == 1


@pytest.mark.parametrize(
    "data",
    [b"not json", b'{"schema_version":1}', receipt_data(receipt_id="../other/doc")],
)
def test_invalid_message_is_acked_and_logged(processor_log, data):
    """A message that fails validation is acked, logged as ERROR with its id, and never touches the receipt store."""
    receipts = memory_receipt_store({}, errors={"read": AssertionError("receipt store must not be read")})
    message, settled = fake_message(data, "bad-1")
    handle(message, receipts)
    assert settled == ["ack"]
    [line] = lines(processor_log, logging.ERROR)
    assert "invalid receipt message acked" in line
    assert "message_id=bad-1" in line
    assert f"data_bytes={len(data)}" in line
    assert "../other/doc" not in line


def test_missing_receipt_is_nacked(processor_log):
    """A message whose receipt does not exist is nacked and logged as ERROR naming the store."""
    message, settled = fake_message(receipt_data())
    handle(message, memory_receipt_store({}))
    assert settled == ["nack"]
    [line] = lines(processor_log, logging.ERROR)
    assert "receipt document not found" in line
    assert f"receipt_id={RECEIPT_ID}" in line
    assert "store='in-memory receipts'" in line
    assert "request_id=req-1" in line


def recording_store(documents, log, error=None):
    """Return an in-memory receipt store whose marks are also recorded in log, after any store call, failing with error."""
    receipts = memory_receipt_store(documents)

    def mark_processed(receipt_id, version, processed_at):
        """Record the receipt store write, then fail or apply it."""
        log.append(("receipts", "processed"))
        if error is not None:
            raise error
        receipts.mark_processed(receipt_id, version, processed_at)

    return dataclasses.replace(receipts, mark_processed=mark_processed)


def test_events_are_stored_before_the_receipt_is_marked(processor_log):
    """The store commits before the receipt is marked processed, and the message is acked only after both."""
    log = []
    documents = {RECEIPT_ID: {**stored_receipt(), "body": PAGE_VIEW_BODY}}
    message, _ = fake_message(receipt_data(), settled=log)
    handle(message, recording_store(documents, log), fake_store(log=log))
    assert log == [("store", [0]), ("receipts", "processed"), "ack"]
    assert "events_inserted=1 events_already_stored=0 identifier_links=3" in processor_log.text


def test_store_failure_nacks_and_leaves_receipt_received(processor_log):
    """A Postgres failure nacks the message and never marks the receipt processed, so the redelivery stores it."""
    documents = {RECEIPT_ID: stored_receipt()}
    writes = []
    receipts = memory_receipt_store(documents, writes)
    message, settled = fake_message(receipt_data())
    handle(message, receipts, fake_store(error=ConnectionError("postgres down")))
    assert settled == ["nack"]
    assert writes == []
    assert documents[RECEIPT_ID]["status"] == "received"
    [line] = lines(processor_log, logging.ERROR)
    assert "Postgres is reachable and migrated" in line
    assert f"check that {MEMORY_CHECK} and that Postgres" in line
    assert f"receipt_id={RECEIPT_ID} message_id=m-1 error=ConnectionError" in line
    retry, retry_settled = fake_message(receipt_data(), "m-2")
    store = fake_store()
    handle(retry, receipts, store)
    assert retry_settled == ["ack"]
    assert store.calls == [("store", [0])]
    assert documents[RECEIPT_ID]["status"] == "processed"


def test_mark_failure_after_store_is_nacked_and_redelivery_stores_again(processor_log):
    """When the receipt store fails after the commit, the message is nacked and the redelivery calls the idempotent store again."""
    log = []
    documents = {RECEIPT_ID: stored_receipt()}
    first, first_settled = fake_message(receipt_data(), "m-1")
    handle(first, recording_store(documents, log, error=ServiceUnavailable("down")), fake_store(log=log))
    assert first_settled == ["nack"]
    assert documents[RECEIPT_ID]["status"] == "received"
    second, second_settled = fake_message(receipt_data(), "m-2")
    handle(second, recording_store(documents, log), fake_store(log=log))
    assert second_settled == ["ack"]
    assert log == [("store", [0]), ("receipts", "processed"), ("store", [0]), ("receipts", "processed")]
    assert documents[RECEIPT_ID]["status"] == "processed"


def test_unknown_project_is_nacked_with_what_to_do(processor_log):
    """A receipt whose project is not in Postgres is nacked, not marked, and the log says to create the project."""
    documents = {RECEIPT_ID: stored_receipt()}
    writes = []
    message, settled = fake_message(receipt_data())
    handle(
        message,
        memory_receipt_store(documents, writes),
        fake_store(error=UnknownProjectError("project 'acme' does not exist")),
    )
    assert settled == ["nack"]
    assert writes == []
    [line] = lines(processor_log, logging.ERROR)
    assert "project not found or not active in Postgres" in line
    assert f"receipt_id={RECEIPT_ID} message_id=m-1 project=acme" in line


def test_permanent_data_error_marks_receipt_failed_and_acks(processor_log):
    """A DataError carrying a value is acked after the receipt is set to failed with a fixed, value-free message."""
    documents = {RECEIPT_ID: stored_receipt()}
    message, settled = fake_message(receipt_data())
    error = DataError("INSERT ...", {"value": "secret@example.com"}, Exception("invalid byte sequence"))
    handle(message, memory_receipt_store(documents), fake_store(error=error))
    assert settled == ["ack"]
    document = documents[RECEIPT_ID]
    assert document["status"] == "failed"
    assert document["error_type"] == "DataError"
    assert document["failed_at"] == PROCESSED_AT
    assert "secret@example.com" not in document["error_message"]
    assert "processed_at" not in document
    [line] = lines(processor_log, logging.ERROR)
    assert f"receipt_id={RECEIPT_ID} message_id=m-1 error_type=DataError" in line
    assert "secret@example.com" not in processor_log.text


def test_event_without_required_user_marks_receipt_failed_with_its_reason(processor_log):
    """A UserRequiredError is permanent: the receipt is set to failed with the requires_user reason and acked."""
    documents = {RECEIPT_ID: stored_receipt()}
    message, settled = fake_message(receipt_data())
    handle(message, memory_receipt_store(documents), fake_store(error=UserRequiredError("event at position 0")))
    assert settled == ["ack"]
    document = documents[RECEIPT_ID]
    assert (document["status"], document["error_type"]) == ("failed", "UserRequiredError")
    assert "requires a user has no hard identifier" in document["error_message"]


def test_transient_postgres_error_is_nacked_and_not_marked_failed(processor_log):
    """An OperationalError is transient: the message is nacked and the receipt stays received."""
    documents = {RECEIPT_ID: stored_receipt()}
    message, settled = fake_message(receipt_data())
    error = OperationalError("SELECT 1", {}, Exception("connection refused"))
    handle(message, memory_receipt_store(documents), fake_store(error=error))
    assert settled == ["nack"]
    assert documents[RECEIPT_ID]["status"] == "received"


def test_permanent_error_is_nacked_when_the_receipt_store_cannot_record_it(processor_log):
    """When the failed mark itself cannot be written the message is nacked so the failure is not lost."""
    receipts = memory_receipt_store(
        {RECEIPT_ID: stored_receipt()}, errors={"mark_failed": ServiceUnavailable("down")}
    )
    message, settled = fake_message(receipt_data())
    handle(message, receipts, fake_store(error=ValueError("dedup_key is not a hex sha256 digest")))
    assert settled == ["nack"]
    [line] = lines(processor_log, logging.ERROR)
    assert "the receipt store could not record it" in line
    assert f"check that {MEMORY_CHECK}" in line
    assert "error=ValueError mark_error=ServiceUnavailable" in line


def test_receipt_store_failure_is_nacked(processor_log):
    """A receipt store error nacks the message for redelivery and logs the identifiers and error type."""
    message, settled = fake_message(receipt_data())
    handle(message, memory_receipt_store({}, errors={"read": ServiceUnavailable("down")}))
    assert settled == ["nack"]
    [line] = lines(processor_log, logging.ERROR)
    assert "receipt processing failed, message nacked" in line
    assert f"receipt_id={RECEIPT_ID} message_id=m-1 error=ServiceUnavailable" in line


def test_page_view_receipt_is_normalized_and_logged_by_shape_only(processor_log):
    """The page_view example is normalized and logged by its shape only; only status and processed_at are written."""
    receipt = {**stored_receipt(), "body": PAGE_VIEW_BODY}
    documents = {RECEIPT_ID: receipt}
    writes = []
    handle(fake_message(receipt_data())[0], memory_receipt_store(documents, writes))
    assert documents[RECEIPT_ID] == {**receipt, "status": "processed", "processed_at": PROCESSED_AT}
    assert marks(writes) == [
        {"status": "processed", "processed_at": PROCESSED_AT}
    ]
    shape_line = lines(processor_log, logging.INFO)[0]
    assert (
        f"receipt normalized receipt_id={RECEIPT_ID} events=1 event_names=page_view "
        "event_properties=7 user_properties=1 identifiers=3 identifier_types=anon_id,fbc,fbp"
    ) in shape_line
    [event] = normalize.normalize_receipt(receipt)
    secrets = {
        value
        for value in (
            *(identifier.value for identifier in event.identifiers),
            *event.event_properties.values(),
            *event.user_properties.values(),
        )
        if isinstance(value, str) and value
    }
    assert len(secrets) == 8
    for secret in secrets:
        assert secret not in processor_log.text


def test_unparseable_event_time_logs_warning_with_path_only(processor_log):
    """An unparseable event_time falls back to received_at and logs a WARNING naming the JSON path, never the value."""
    payload = json.loads(PAGE_VIEW_BODY)
    payload["data"]["event_info"]["event_time"] = "yesterday-ish"
    documents = {RECEIPT_ID: {**stored_receipt(), "body": json.dumps(payload)}}
    writes = []
    handle(fake_message(receipt_data())[0], memory_receipt_store(documents, writes))
    [warning] = lines(processor_log, logging.WARNING)
    assert f"receipt_id={RECEIPT_ID} position=0 path=data.event_info.event_time" in warning
    assert "yesterday-ish" not in processor_log.text
    assert marks(writes) == [
        {"status": "processed", "processed_at": PROCESSED_AT}
    ]


def test_unsafe_request_id_is_replaced():
    """A request_id that is not a short token is not copied into the log context."""
    seen = []
    receipts = memory_receipt_store({RECEIPT_ID: stored_receipt()})

    def read(receipt_id):
        """Record the request_id current while the receipt store is called."""
        seen.append(logs.request_id_var.get())
        return receipts.read(receipt_id)

    handle(
        fake_message(receipt_data(request_id="bad id\nforged=1"))[0],
        dataclasses.replace(receipts, read=read),
    )
    assert seen and "\n" not in seen[0] and seen[0] != "bad id\nforged=1"


def test_callback_nacks_on_unexpected_error(processor_log):
    """An exception escaping the handler nacks the message instead of leaving it leased."""

    def explode(message):
        """Raise like an unexpected bug would."""
        raise RuntimeError("boom")

    message, settled = fake_message(b"", "m-9")
    consume.make_callback(explode, lambda: None)(message)
    assert settled == ["nack"]
    assert "message_id=m-9 error=RuntimeError" in lines(processor_log, logging.ERROR)[0]


def fake_time():
    """Return a fake clock and a sleep that records each duration and advances the clock."""
    state = {"now": 100.0, "sleeps": []}

    def sleep(seconds):
        """Advance the fake clock by seconds."""
        state["sleeps"].append(seconds)
        state["now"] += seconds

    return state, (lambda: state["now"]), sleep


def test_pacer_spaces_starts_evenly():
    """Back to back calls start 1 / max_per_second apart, so no second holds more than the limit."""
    state, clock, sleep = fake_time()
    pace = consume.make_pacer(4, clock, sleep)
    starts = []
    for _ in range(9):
        pace()
        starts.append(state["now"])
    assert starts == [100.0 + index * 0.25 for index in range(9)]
    assert sum(1 for start in starts if 100.0 <= start < 101.0) == 4


def test_pacer_does_not_save_idle_time_for_a_burst():
    """After an idle period one call starts at once and the next waits a full interval again."""
    state, clock, sleep = fake_time()
    pace = consume.make_pacer(2, clock, sleep)
    pace()
    state["now"] += 60
    pace()
    pace()
    assert state["sleeps"] == [0.5]


def test_pacer_reserves_distinct_slots_for_concurrent_callers():
    """Callers that arrive together each get their own slot, even before any of them sleeps."""
    sleeps = []
    pace = consume.make_pacer(10, clock=lambda: 50.0, sleep=sleeps.append)
    for _ in range(5):
        pace()
    assert sleeps == pytest.approx([0.1, 0.2, 0.3, 0.4])


def test_pacer_off_never_waits():
    """A max_per_second of 0 turns pacing off."""
    sleeps = []
    pace = consume.make_pacer(0, clock=lambda: 0.0, sleep=sleeps.append)
    for _ in range(100):
        pace()
    assert sleeps == []


def fake_subscriber(messages):
    """Return a stand-in Pub/Sub subscriber client that delivers messages through the given scheduler, honoring flow control.

    Like the real streaming pull, it leases at most flow_control.max_messages
    messages and leases the next one only when an earlier one is acked or nacked.
    The stats dict records the peak number leased; cancelling the returned
    future shuts the scheduler down, and close is recorded.
    """
    stats = {"leased": 0, "peak_leased": 0, "settled": 0, "subscribe": None, "closed": False}
    lock = threading.Condition()
    pending = deque(messages)

    def lease_more(scheduler, callback, limit):
        """Lease and schedule pending messages until the flow control limit is reached."""
        while True:
            with lock:
                if not pending or stats["leased"] >= limit:
                    return
                message = pending.popleft()
                stats["leased"] += 1
                stats["peak_leased"] = max(stats["peak_leased"], stats["leased"])
            scheduler.schedule(callback, message)

    def subscribe(subscription, callback, flow_control, scheduler, await_callbacks_on_shutdown):
        """Record the arguments, wrap ack and nack to release a lease, and start delivering."""
        stats["subscribe"] = {
            "subscription": subscription,
            "max_messages": flow_control.max_messages,
            "await_callbacks_on_shutdown": await_callbacks_on_shutdown,
        }
        limit = flow_control.max_messages
        for message in pending:
            settle_ack, settle_nack = message.ack, message.nack

            def release(settle, message=message):
                """Settle the message, then free its lease and lease the next one."""
                settle()
                with lock:
                    stats["leased"] -= 1
                    stats["settled"] += 1
                    lock.notify_all()
                lease_more(scheduler, callback, limit)

            message.ack = lambda release=release, settle=settle_ack: release(settle)
            message.nack = lambda release=release, settle=settle_nack: release(settle)
        lease_more(scheduler, callback, limit)
        return SimpleNamespace(cancel=scheduler.shutdown, result=lambda: None)

    def close():
        """Record that the client was closed."""
        stats["closed"] = True

    def wait_settled(count):
        """Block until count messages are acked or nacked, failing after WAIT_SECONDS."""
        with lock:
            assert lock.wait_for(lambda: stats["settled"] == count, timeout=WAIT_SECONDS), stats

    return SimpleNamespace(subscribe=subscribe, close=close, stats=stats, wait_settled=wait_settled)


def blocking_store(gate):
    """Return an in-memory receipt store whose reads block on gate and that counts reads in flight."""
    stats = {"running": 0, "peak_running": 0, "started": 0, "done": 0}
    changed = threading.Condition()

    def read(receipt_id):
        """Count this read as running, block until the gate opens, then report a received receipt."""
        with changed:
            stats["running"] += 1
            stats["started"] += 1
            stats["peak_running"] = max(stats["peak_running"], stats["running"])
            changed.notify_all()
        assert gate.acquire(timeout=WAIT_SECONDS)
        with changed:
            stats["running"] -= 1
            stats["done"] += 1
            changed.notify_all()
        return StoredReceipt(fields=stored_receipt(), version=1)

    def wait_for(predicate):
        """Block until predicate(stats) holds, failing after WAIT_SECONDS."""
        with changed:
            assert changed.wait_for(lambda: predicate(stats), timeout=WAIT_SECONDS), stats

    receipts = dataclasses.replace(
        memory_receipt_store({}),
        read=read,
        mark_processed=lambda receipt_id, version, processed_at: None,
    )
    return receipts, stats, wait_for


def settings(**overrides):
    """Return processor settings with test defaults and overrides applied."""
    values = consume.load_settings({})
    values.update(overrides)
    return values


def fake_consumer(subscriber, concurrency, max_outstanding):
    """Return the Pub/Sub consumer of subscription s in project p, built on the fake subscriber client."""
    return pubsub_consumer(
        {"PUBSUB_PROJECT_ID": "p", "PUBSUB_SUBSCRIPTION": "s"},
        concurrency,
        max_outstanding,
        client_factory=lambda: subscriber,
    )


def test_concurrency_and_outstanding_bounds_hold():
    """With 20 messages, at most concurrency run at once and at most max_outstanding are leased."""
    messages = [fake_pubsub_message(receipt_data(), f"m-{index}") for index in range(20)]
    subscriber = fake_subscriber(messages)
    gate = threading.Semaphore(0)
    receipts, stats, wait_for = blocking_store(gate)
    consumption = consume.start_consuming(
        fake_consumer(subscriber, concurrency=3, max_outstanding=5),
        receipts,
        fake_store(),
        max_per_second=0,
    )
    try:
        wait_for(lambda stats: stats["started"] == 3)
        assert subscriber.stats["leased"] == 5
        for released in range(1, 21):
            gate.release()
            wait_for(lambda stats, released=released: stats["done"] == released)
            wait_for(lambda stats, released=released: stats["started"] == min(20, released + 3))
        subscriber.wait_settled(20)
    finally:
        consumption.stop()
    assert consumption.wait() == 0
    assert subscriber.stats["closed"]
    assert stats["peak_running"] == 3
    assert subscriber.stats["peak_leased"] == 5
    assert all(message.settled == ["ack"] for message in messages)
    assert subscriber.stats["subscribe"] == {
        "subscription": "projects/p/subscriptions/s",
        "max_messages": 5,
        "await_callbacks_on_shutdown": True,
    }


def test_start_consuming_paces_message_starts():
    """Every message waits for its own start slot from the pacer before it is handled."""
    messages = [fake_pubsub_message(receipt_data(), f"m-{index}") for index in range(6)]
    subscriber = fake_subscriber(messages)
    sleeps = []
    lock = threading.Lock()

    def sleep(seconds):
        """Record the requested wait."""
        with lock:
            sleeps.append(seconds)

    documents = {RECEIPT_ID: stored_receipt()}
    consumption = consume.start_consuming(
        fake_consumer(subscriber, concurrency=6, max_outstanding=6),
        memory_receipt_store(documents),
        fake_store(),
        max_per_second=5,
        clock=lambda: 10.0,
        sleep=sleep,
    )
    try:
        subscriber.wait_settled(6)
    finally:
        consumption.stop()
    assert sorted(sleeps) == pytest.approx([0.2, 0.4, 0.6, 0.8, 1.0])
    assert all(message.settled == ["ack"] for message in messages)


def test_load_settings_defaults_match_compose():
    """Defaults match docker-compose.yml and .env.example; the backends read their own settings."""
    values = consume.load_settings({})
    assert (values["concurrency"], values["max_outstanding"], values["max_per_second"]) == (4, 16, 10)
    assert not any("backoff" in key or key == "topic" for key in values)
    assert not any(key.startswith(("pubsub", "firestore", "subscription", "collection")) for key in values)


@pytest.mark.parametrize(
    ("environ", "message"),
    [
        ({"PROCESSOR_CONCURRENCY": "0"}, "PROCESSOR_CONCURRENCY='0' must be at least 1"),
        ({"PROCESSOR_CONCURRENCY": "two"}, "is not an integer"),
        ({"PROCESSOR_MAX_PER_SECOND": "-1"}, "at least 0"),
        ({"PROCESSOR_MAX_PER_SECOND": "inf"}, "finite"),
        (
            {"PROCESSOR_CONCURRENCY": "8", "PROCESSOR_MAX_OUTSTANDING": "4"},
            "PROCESSOR_MAX_OUTSTANDING=4 is below PROCESSOR_CONCURRENCY=8",
        ),
    ],
)
def test_load_settings_rejects_invalid_values(environ, message):
    """Invalid bounds are refused at startup with a message naming the variable."""
    with pytest.raises(ValueError, match=message):
        consume.load_settings(environ)


@pytest.fixture
def serve_log(caplog):
    """Capture the processor entrypoint records at INFO."""
    caplog.set_level(logging.INFO, logger=serve.logger.name)
    return caplog


@pytest.mark.parametrize(
    ("environ", "message"),
    [
        ({"RECEIPT_STORE": "mongodb"}, "RECEIPT_STORE must be one of firestore, dynamodb, got 'mongodb'"),
        ({"RECEIPT_STORE": ""}, "RECEIPT_STORE must be one of firestore, dynamodb, got ''"),
        ({"MESSAGING": "kafka"}, "MESSAGING must be one of pubsub, aws, got 'kafka'"),
        ({"MESSAGING": "aws", "AWS_REGION": "test-region-1", "SNS_TOPIC_ARN": "", "SQS_QUEUE_URL": ""}, "is not set"),
        ({"FIRESTORE_TIMEOUT_SECONDS": "soon"}, "FIRESTORE_TIMEOUT_SECONDS='soon' is not a number"),
    ],
)
def test_serve_stops_when_a_backend_is_not_configured(monkeypatch, serve_log, environ, message):
    """serve.run logs a CRITICAL line naming the setting and exits 1 before serving or touching Postgres."""
    for name in ("RECEIPT_STORE", "MESSAGING", "FIRESTORE_TIMEOUT_SECONDS"):
        monkeypatch.delenv(name, raising=False)
    for name, value in environ.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(serve, "configure_logging", lambda service: None)
    monkeypatch.setattr(serve, "start_health_server", lambda port: pytest.fail("health served"))
    monkeypatch.setattr(serve, "make_engine", lambda **kwargs: pytest.fail("postgres opened"))
    assert serve.run() == 1
    [record] = [record for record in serve_log.records if record.levelno == logging.CRITICAL]
    assert "processor not started" in record.getMessage()
    assert message in record.getMessage()


def test_health_server_answers_without_backends():
    """GET /health answers 200 with no Pub/Sub or Firestore, and other paths 404."""
    server = start_health_server(0)
    try:
        port = server.server_address[1]
        answers = []
        for path in ("/health", "/other"):
            connection = HTTPConnection("127.0.0.1", port, timeout=WAIT_SECONDS)
            connection.request("GET", path)
            response = connection.getresponse()
            answers.append((response.status, response.read() if response.status == 200 else b""))
            connection.close()
        assert answers == [(200, b'{"status":"ok"}'), (404, b"")]
    finally:
        server.shutdown()
        server.server_close()
