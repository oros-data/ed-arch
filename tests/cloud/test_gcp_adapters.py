"""Tests for the Google Cloud adapters in cloud/gcp/ with fake clients, so no emulator is needed.

They check what the contract tests cannot force on an emulator: the timeouts
passed to every call, the translation of Firestore errors to the lib.receipts
errors, and the Pub/Sub consumer's exit codes and logs when the streaming pull
ends. tests/cloud/test_*_contract.py run the same adapters against the
emulators.
"""

import asyncio
import logging
from concurrent.futures import Future
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from google.api_core import exceptions

from cloud.gcp import messaging, receipts
from lib.messaging import Delivery
from lib.receipts import (
    LISTED_FIELDS,
    ReceiptExistsError,
    ReceiptNotFoundError,
    ReceiptQuery,
    StaleReceiptError,
)

MOMENT = datetime(2026, 11, 5, 12, 0, 0, tzinfo=UTC)
LATER = datetime(2026, 11, 5, 12, 0, 1, tzinfo=UTC)
ENVIRON = {"FIRESTORE_PROJECT_ID": "p", "FIRESTORE_COLLECTION": "c", "FIRESTORE_TIMEOUT_SECONDS": "3"}


def fake_firestore(calls, error=None, snapshot=None):
    """Return a fake Firestore client factory recording (method, document id, arguments) and raising error."""

    def factory(project):
        """Return a client of project whose collection returns recording documents."""
        calls.append(("client", project))

        def collection(name):
            """Return the named collection."""
            calls.append(("collection", name))

            def document(document_id):
                """Return a document whose calls are recorded."""

                async def create(data):
                    """Record the create, then raise error when configured."""
                    calls.append(("create", document_id, data))
                    if error is not None:
                        raise error

                def get(timeout):
                    """Record the read and return snapshot."""
                    calls.append(("get", document_id, timeout))
                    if error is not None:
                        raise error
                    return snapshot

                def update(fields, timeout, option=None):
                    """Record the update, then raise error when configured, else return a write result at LATER."""
                    calls.append(("update", document_id, fields, timeout, option))
                    if error is not None:
                        raise error
                    return SimpleNamespace(update_time=LATER)

                return SimpleNamespace(create=create, get=get, update=update)

            return SimpleNamespace(document=document)

        return SimpleNamespace(collection=collection)

    return factory


def firestore_store(calls, error=None, snapshot=None):
    """Return the Firestore receipt store of ENVIRON over the fake clients."""
    factory = fake_firestore(calls, error, snapshot)
    return receipts.firestore_receipt_store(ENVIRON, async_client_factory=factory, client_factory=factory)


def test_create_writes_the_receipt_as_a_document_keyed_by_receipt_id():
    """create creates one document named after the receipt_id in the configured collection."""
    calls = []
    asyncio.run(firestore_store(calls).create({"receipt_id": "r-1", "status": "received"}))
    assert calls == [
        ("client", "p"),
        ("collection", "c"),
        ("create", "r-1", {"receipt_id": "r-1", "status": "received"}),
    ]


def test_create_of_an_existing_document_raises_receipt_exists():
    """Firestore's AlreadyExists becomes ReceiptExistsError, chained to it."""
    with pytest.raises(ReceiptExistsError) as raised:
        asyncio.run(firestore_store([], error=exceptions.AlreadyExists("exists")).create({"receipt_id": "r-1"}))
    assert isinstance(raised.value.__cause__, exceptions.AlreadyExists)


def test_create_times_out_after_the_configured_seconds():
    """A create that does not finish within FIRESTORE_TIMEOUT_SECONDS raises TimeoutError."""

    def factory(project):
        """Return a client whose create never finishes."""
        return SimpleNamespace(
            collection=lambda name: SimpleNamespace(
                document=lambda document_id: SimpleNamespace(create=lambda data: asyncio.sleep(60))
            )
        )

    store = receipts.firestore_receipt_store(
        {"FIRESTORE_TIMEOUT_SECONDS": "0.01"}, async_client_factory=factory, client_factory=factory
    )
    with pytest.raises(TimeoutError):
        asyncio.run(store.create({"receipt_id": "r-1"}))


@pytest.mark.parametrize(
    "error", [exceptions.ServiceUnavailable("down"), exceptions.PermissionDenied("no")]
)
def test_other_errors_propagate_unchanged(error):
    """Errors other than the translated ones reach the caller as they are, so they stay transient."""
    calls = []
    store = firestore_store(calls, error=error)
    with pytest.raises(type(error)):
        asyncio.run(store.create({"receipt_id": "r-1"}))
    with pytest.raises(type(error)):
        store.read("r-1")
    with pytest.raises(type(error)):
        store.mark_processed("r-1", MOMENT, MOMENT)
    with pytest.raises(type(error)):
        store.mark_failed("r-1", "ValueError", "reason", MOMENT)
    with pytest.raises(type(error)):
        store.mark_republished("r-1", MOMENT, MOMENT)


def test_read_returns_fields_and_update_time_as_version():
    """read gets the document with the timeout and returns its dict and update_time."""
    calls = []
    snapshot = SimpleNamespace(exists=True, to_dict=lambda: {"status": "received"}, update_time=MOMENT)
    stored = firestore_store(calls, snapshot=snapshot).read("r-1")
    assert (stored.fields, stored.version) == ({"status": "received"}, MOMENT)
    assert ("get", "r-1", 3.0) in calls


def test_read_of_a_missing_document_returns_none():
    """A snapshot that does not exist reads as None."""
    assert firestore_store([], snapshot=SimpleNamespace(exists=False)).read("r-1") is None


def test_mark_processed_is_conditioned_on_the_version():
    """mark_processed writes only status and processed_at with a last_update_time precondition."""
    calls = []
    firestore_store(calls).mark_processed("r-1", MOMENT, MOMENT)
    [(_, document_id, fields, timeout, option)] = [call for call in calls if call[0] == "update"]
    assert (document_id, fields, timeout) == ("r-1", {"status": "processed", "processed_at": MOMENT}, 3.0)
    assert option._last_update_time == MOMENT


@pytest.mark.parametrize("error", [exceptions.FailedPrecondition("stale"), exceptions.NotFound("gone")])
def test_failed_condition_raises_stale_receipt(error):
    """A failed precondition or a vanished document becomes StaleReceiptError."""
    with pytest.raises(StaleReceiptError):
        firestore_store([], error=error).mark_processed("r-1", MOMENT, MOMENT)


def test_mark_failed_writes_the_failure_fields_unconditionally():
    """mark_failed writes status, error_type, error_message and failed_at without a precondition."""
    calls = []
    firestore_store(calls).mark_failed("r-1", "DataError", "fixed reason", MOMENT)
    [(_, document_id, fields, timeout, option)] = [call for call in calls if call[0] == "update"]
    assert fields == {
        "status": "failed",
        "error_type": "DataError",
        "error_message": "fixed reason",
        "failed_at": MOMENT,
    }
    assert (document_id, timeout, option) == ("r-1", 3.0, None)


def test_mark_failed_on_a_missing_document_raises_not_found():
    """Firestore's NotFound on mark_failed becomes ReceiptNotFoundError."""
    with pytest.raises(ReceiptNotFoundError):
        firestore_store([], error=exceptions.NotFound("gone")).mark_failed("r-1", "E", "r", MOMENT)


def test_mark_republished_is_conditioned_on_the_version_and_increments_the_count():
    """mark_republished sets status received, increments republish_count server side and sets republished_at, with a last_update_time precondition."""
    calls = []
    assert firestore_store(calls).mark_republished("r-1", MOMENT, MOMENT) == LATER
    [(_, document_id, fields, timeout, option)] = [call for call in calls if call[0] == "update"]
    assert (document_id, timeout) == ("r-1", 3.0)
    assert (fields["status"], fields["republished_at"]) == ("received", MOMENT)
    assert fields["republish_count"] == receipts.firestore.Increment(1)
    assert option._last_update_time == MOMENT


@pytest.mark.parametrize(
    "republished_at, written", [(MOMENT, MOMENT), (None, receipts.firestore.DELETE_FIELD)]
)
def test_mark_publish_failed_restores_the_claim_and_counts_the_failure(republished_at, written):
    """mark_publish_failed restores status and republished_at (deleting it when it was absent), takes the republish back and counts the failure server side, conditioned on the claim's version."""
    calls = []
    firestore_store(calls).mark_publish_failed("r-1", LATER, "failed", republished_at, MOMENT)
    [(_, document_id, fields, timeout, option)] = [call for call in calls if call[0] == "update"]
    assert (document_id, timeout) == ("r-1", 3.0)
    assert fields == {
        "status": "failed",
        "republished_at": written,
        "republish_count": receipts.firestore.Increment(-1),
        "publish_failure_count": receipts.firestore.Increment(1),
        "publish_failed_at": MOMENT,
    }
    assert option._last_update_time == LATER


def test_mark_dead_sets_the_dead_fields_conditioned_on_the_version():
    """mark_dead sets status dead, dead_reason and dead_at with a last_update_time precondition."""
    calls = []
    firestore_store(calls).mark_dead("r-1", MOMENT, "exhausted", LATER)
    [(_, _, fields, _, option)] = [call for call in calls if call[0] == "update"]
    assert fields == {"status": "dead", "dead_reason": "exhausted", "dead_at": LATER}
    assert option._last_update_time == MOMENT


@pytest.mark.parametrize("operation", ["mark_publish_failed", "mark_dead"])
@pytest.mark.parametrize("error", [exceptions.FailedPrecondition("stale"), exceptions.NotFound("gone")])
def test_conditioned_marks_raise_stale_receipt(operation, error):
    """A failed precondition or a vanished document on mark_publish_failed and mark_dead becomes StaleReceiptError."""
    arguments = {"mark_publish_failed": ("r-1", MOMENT, "failed", None, MOMENT), "mark_dead": ("r-1", MOMENT, "invalid", MOMENT)}
    with pytest.raises(StaleReceiptError):
        getattr(firestore_store([], error=error), operation)(*arguments[operation])


@pytest.mark.parametrize("error", [exceptions.FailedPrecondition("stale"), exceptions.NotFound("gone")])
def test_mark_republished_failed_condition_raises_stale_receipt(error):
    """A failed precondition or a vanished document on mark_republished becomes StaleReceiptError."""
    with pytest.raises(StaleReceiptError):
        firestore_store([], error=error).mark_republished("r-1", MOMENT, MOMENT)


def fake_query_client(calls, snapshots=(), error=None):
    """Return a fake Firestore client factory whose collection is a query recording every call made on it."""

    def query_call(name):
        """Return a query method that records its arguments and returns the query again."""

        def call(*args, **kwargs):
            """Record the call."""
            calls.append((name, args, kwargs))
            return query

        return call

    def stream(timeout):
        """Record the run of the query, then raise error or return the snapshots."""
        calls.append(("stream", (), {"timeout": timeout}))
        if error is not None:
            raise error
        return iter(snapshots)

    query = SimpleNamespace(
        where=query_call("where"),
        order_by=query_call("order_by"),
        start_after=query_call("start_after"),
        select=query_call("select"),
        limit=query_call("limit"),
        stream=stream,
        document=lambda document_id: ("document", document_id),
    )
    return lambda project: SimpleNamespace(collection=lambda name: query)


def query_store(calls, snapshots=(), error=None):
    """Return the Firestore receipt store of ENVIRON over the fake query client."""
    factory = fake_query_client(calls, snapshots, error)
    return receipts.firestore_receipt_store(ENVIRON, async_client_factory=factory, client_factory=factory)


def filters(calls):
    """Return the (field, operator, value) of every where call recorded, in order."""
    return [
        (kwargs["filter"].field_path, kwargs["filter"].op_string, kwargs["filter"].value)
        for name, _, kwargs in calls
        if name == "where"
    ]


def test_list_receipts_filters_orders_limits_and_returns_versions():
    """list_receipts filters on status, project, source and received_at, orders by received_at then id, limits and uses the timeout."""
    calls = []
    snapshot = SimpleNamespace(to_dict=lambda: {"receipt_id": "r-1"}, update_time=MOMENT)
    query = ReceiptQuery(status="failed", received_before=MOMENT, limit=7, project="acme", source="pixel")
    [stored] = query_store(calls, snapshots=[snapshot]).list_receipts(query)
    assert (stored.fields, stored.version) == ({"receipt_id": "r-1"}, MOMENT)
    assert filters(calls) == [
        ("status", "==", "failed"),
        ("project", "==", "acme"),
        ("source", "==", "pixel"),
        ("received_at", "<", MOMENT),
    ]
    assert [args for name, args, _ in calls if name == "order_by"] == [("received_at",), ("__name__",)]
    assert [args for name, args, _ in calls if name == "limit"] == [(7,)]
    assert [args for name, args, _ in calls if name == "select"] == [(LISTED_FIELDS,)]
    assert ("stream", (), {"timeout": 3.0}) in calls
    assert not [call for call in calls if call[0] == "start_after"]


def test_list_receipts_without_project_and_source_starts_after_the_position():
    """Without project and source only status and received_at are filtered, and after becomes a cursor on both order fields."""
    calls = []
    query = ReceiptQuery(status="received", received_before=MOMENT, limit=2, after=(MOMENT, "r-9"))
    assert query_store(calls).list_receipts(query) == []
    assert filters(calls) == [("status", "==", "received"), ("received_at", "<", MOMENT)]
    [(_, (cursor,), _)] = [call for call in calls if call[0] == "start_after"]
    assert cursor == {"received_at": MOMENT, "__name__": ("document", "r-9")}


def test_list_receipts_received_from_is_an_inclusive_lower_bound():
    """received_from adds received_at >= received_from before the strict upper bound."""
    calls = []
    query = ReceiptQuery(status="dead", received_before=LATER, limit=2, received_from=MOMENT)
    query_store(calls).list_receipts(query)
    assert filters(calls) == [("status", "==", "dead"), ("received_at", ">=", MOMENT), ("received_at", "<", LATER)]


def test_list_receipts_missing_index_propagates():
    """A query Firestore cannot serve without its composite index fails with FailedPrecondition, not a store error."""
    query = ReceiptQuery(status="received", received_before=MOMENT, limit=1)
    with pytest.raises(exceptions.FailedPrecondition):
        query_store([], error=exceptions.FailedPrecondition("index")).list_receipts(query)


def fake_publisher_client(calls, result="id-1", error=None):
    """Return a fake publisher client factory whose publish records its arguments and resolves a future."""

    def publish(topic, data, timeout):
        """Record the call and return a future resolved with result or error."""
        calls.append((topic, data, timeout))
        future = Future()
        if error is not None:
            future.set_exception(error)
        else:
            future.set_result(result)
        return future

    return lambda: SimpleNamespace(publish=publish)


def test_publish_sends_data_to_the_topic_and_returns_the_message_id():
    """publish passes the topic path, the data and the timeout, and resolves to Pub/Sub's message id."""
    calls = []
    publisher = messaging.pubsub_publisher(
        {"PUBSUB_PROJECT_ID": "p", "PUBSUB_TOPIC": "t", "PUBSUB_PUBLISH_TIMEOUT_SECONDS": "2"},
        client_factory=fake_publisher_client(calls),
    )
    assert asyncio.run(publisher.publish(b"data")) == "id-1"
    assert calls == [("projects/p/topics/t", b"data", 2.0)]


def test_publish_failure_is_raised():
    """A publish the future reports as failed raises its error."""
    publisher = messaging.pubsub_publisher(
        {}, client_factory=fake_publisher_client([], error=exceptions.ServiceUnavailable("down"))
    )
    with pytest.raises(exceptions.ServiceUnavailable):
        asyncio.run(publisher.publish(b"data"))


def test_pubsub_message_becomes_a_delivery_settled_by_the_message():
    """The callback hands handle a Delivery whose ack and nack are the Pub/Sub message's own."""
    settled = []
    message = SimpleNamespace(
        data=b"d", message_id="m-1", ack=lambda: settled.append("ack"), nack=lambda: settled.append("nack")
    )
    delivery = messaging.as_delivery(message)
    assert isinstance(delivery, Delivery)
    assert (delivery.data, delivery.message_id) == (b"d", "m-1")
    delivery.ack()
    delivery.nack()
    assert settled == ["ack", "nack"]


@pytest.fixture
def messaging_log(caplog):
    """Capture the Pub/Sub adapter records at INFO."""
    caplog.set_level(logging.INFO, logger=messaging.logger.name)
    return caplog


def failing_future(error):
    """Return a stand-in streaming pull future whose result raises error, or returns when error is None."""

    def result():
        """Raise error like a failed streaming pull, or return like a cancelled one."""
        if error is not None:
            raise error

    return SimpleNamespace(result=result, cancel=lambda: None)


def test_missing_subscription_exits_with_clear_error(messaging_log):
    """A missing subscription stops the consumer with an error naming it and where it is created."""
    path = "projects/local-project/subscriptions/processer"
    code = messaging.wait_for_pull(failing_future(exceptions.NotFound("Subscription does not exist")), path)
    assert code == 1
    [record] = [record for record in messaging_log.records if record.levelno == logging.ERROR]
    line = record.getMessage()
    assert "subscription not found" in line
    assert "the processor does not create it" in line
    assert "pubsub/entrypoint.sh" in line and "infrastructure as code" in line
    assert f"subscription={path}" in line


def test_other_pull_error_exits_non_zero(messaging_log):
    """Any other streaming pull error is logged and exits 1; a clean stop exits 0."""
    assert messaging.wait_for_pull(failing_future(exceptions.ServiceUnavailable("down")), "s") == 1
    assert "streaming pull stopped with an error" in messaging_log.text
    assert messaging.wait_for_pull(failing_future(None), "s") == 0


def test_consumer_wait_returns_the_pull_exit_code_and_closes_the_client(messaging_log):
    """start subscribes on a new client; wait returns wait_for_pull's code and closes the client either way."""
    closed = []
    future = failing_future(exceptions.NotFound("missing"))
    client = SimpleNamespace(
        subscribe=lambda *args, **kwargs: future,
        close=lambda: closed.append(True),
    )
    consumption = messaging.pubsub_consumer({}, 1, 1, client_factory=lambda: client).start(lambda delivery: None)
    assert consumption.wait() == 1
    assert closed == [True]


def test_consumer_closes_the_client_when_subscribe_fails():
    """A subscribe call that raises closes the client before the error propagates."""
    closed = []

    def subscribe(*args, **kwargs):
        """Fail like a client that cannot open the stream."""
        raise exceptions.ServiceUnavailable("down")

    client = SimpleNamespace(subscribe=subscribe, close=lambda: closed.append(True))
    with pytest.raises(exceptions.ServiceUnavailable):
        messaging.pubsub_consumer({}, 1, 1, client_factory=lambda: client).start(lambda delivery: None)
    assert closed == [True]


def test_connect_creates_the_synchronous_client_before_any_call_and_only_once():
    calls = []
    store = firestore_store(calls, snapshot=SimpleNamespace(exists=False))
    assert calls == []
    store.connect()
    assert calls == [("client", "p"), ("collection", "c")]
    store.read("r1")
    assert [call for call in calls if call[0] == "client"] == [("client", "p")]


def test_connect_raises_the_client_setup_failure_and_retries_on_the_next_call():
    attempts = []

    def failing(project):
        """Fail the first creation like missing credentials, then succeed."""
        attempts.append(project)
        if len(attempts) == 1:
            raise RuntimeError("no credentials")
        return SimpleNamespace(collection=lambda name: SimpleNamespace())

    store = receipts.firestore_receipt_store(ENVIRON, client_factory=failing)
    with pytest.raises(RuntimeError):
        store.connect()
    store.connect()
    assert attempts == ["p", "p"]


def test_concurrent_first_calls_share_one_client():
    from concurrent.futures import ThreadPoolExecutor
    import threading
    import time

    created = []
    gate = threading.Barrier(8)

    def slow(project):
        """Create a client slowly so unlocked callers would overlap."""
        created.append(project)
        time.sleep(0.05)
        return SimpleNamespace(collection=lambda name: SimpleNamespace())

    store = receipts.firestore_receipt_store(ENVIRON, client_factory=slow)

    def first_call(_):
        """Wait for every worker, then connect."""
        gate.wait()
        store.connect()

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(first_call, range(8)))
    assert created == ["p"]
