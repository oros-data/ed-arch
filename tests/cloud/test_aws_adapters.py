"""Tests for the AWS adapters in cloud/aws/ with fake clients, and against moto where only a real queue shows it.

They check what the contract tests cannot force on an emulator: the required
settings and their errors, the endpoint precedence, the timeouts and
expressions sent with each call, the translation of DynamoDB and Secrets
Manager errors, the retry backoff, settlement failures, and the exit codes and
logs of the SQS consumer. The tests marked as needing moto run when
MOTO_ENDPOINT_URL is set (tests/support/aws_emulators.py) and check the lease
extension and the backoff against a real queue.
"""

import asyncio
import logging
import queue
import threading
import time
import uuid
from datetime import UTC, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from botocore.exceptions import ClientError

from aws_emulators import adapter_environ, admin_client, emulator_endpoint, use_local_credentials
from cloud.aws import clients, messaging, receipts, secrets_manager
from lib.receipts import (
    LISTED_FIELDS,
    ReceiptExistsError,
    ReceiptNotFoundError,
    ReceiptQuery,
    StaleReceiptError,
)

MOMENT = datetime(2026, 11, 5, 12, 0, 0, 5, tzinfo=UTC)
REGION_ENVIRON = {"AWS_REGION": "test-region-1"}


def client_error(code, message="", operation="Call"):
    """Return a botocore ClientError with code and message."""
    return ClientError({"Error": {"Code": code, "Message": message}}, operation)


def recording_client(calls, errors=None, results=None):
    """Return a fake client whose every method records (name, arguments) and raises or returns as configured."""
    errors = errors or {}
    results = results or {}

    def method(name):
        """Return the recording method name."""

        def call(**arguments):
            """Record the call, then raise or return as configured."""
            calls.append((name, arguments))
            if name in errors:
                raise errors[name]
            result = results.get(name, {})
            return result(arguments) if callable(result) else result

        return call

    return SimpleNamespace(
        **{
            name: method(name)
            for name in (
                "put_item",
                "get_item",
                "update_item",
                "query",
                "publish",
                "get_secret_value",
                "receive_message",
                "delete_message",
                "change_message_visibility",
                "change_message_visibility_batch",
                "close",
            )
        }
    )


def factory_of(client, made=None):
    """Return a client factory that records (service, read timeout, connections) and returns client."""
    made = [] if made is None else made

    def factory(service, environ, read_timeout, connections=10):
        """Record the client made and return client."""
        made.append((service, read_timeout, connections))
        return client

    return factory


def test_region_is_required_and_never_assumed():
    """No adapter is built without AWS_REGION or AWS_DEFAULT_REGION; nothing defaults to a region."""
    message = "AWS_REGION is not set"
    with pytest.raises(ValueError, match=message):
        receipts.dynamodb_receipt_store({})
    with pytest.raises(ValueError, match=message):
        messaging.sns_publisher({"SNS_TOPIC_ARN": "arn"})
    with pytest.raises(ValueError, match=message):
        messaging.sqs_consumer({"SQS_QUEUE_URL": "url"}, 1, 1)
    with pytest.raises(ValueError, match=message):
        secrets_manager.secrets_manager_reader({}, 5)
    assert clients.region({"AWS_DEFAULT_REGION": "other-1"}) == "other-1"
    assert clients.region({"AWS_REGION": "first-1", "AWS_DEFAULT_REGION": "other-1"}) == "first-1"


def test_service_endpoint_overrides_the_general_one():
    """AWS_ENDPOINT_URL_<SERVICE> wins over AWS_ENDPOINT_URL, and neither means AWS itself."""
    environ = {"AWS_ENDPOINT_URL": "http://moto:5000", "AWS_ENDPOINT_URL_DYNAMODB": "http://ddb:8000"}
    assert clients.endpoint_url(environ, "dynamodb") == "http://ddb:8000"
    assert clients.endpoint_url(environ, "sqs") == "http://moto:5000"
    assert clients.endpoint_url({}, "sns") is None


def test_client_is_built_for_the_region_endpoint_and_timeouts(monkeypatch):
    """aws_client passes the region, the endpoint, both timeouts, standard retries and the pool size."""
    use_local_credentials(monkeypatch)
    client = clients.aws_client(
        "sqs", {"AWS_REGION": "test-region-1", "AWS_ENDPOINT_URL": "http://moto:5000"}, 7, 3
    )
    config = client.meta.config
    assert client.meta.region_name == "test-region-1"
    assert client.meta.endpoint_url == "http://moto:5000"
    assert (config.connect_timeout, config.read_timeout, config.max_pool_connections) == (7, 7, 3)
    assert config.retries["mode"] == "standard"


def test_client_without_credentials_names_what_to_check(monkeypatch, tmp_path):
    """With no credentials anywhere the client is refused when made, naming the role and the variables."""
    for name in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN", "AWS_PROFILE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(tmp_path / "none"))
    monkeypatch.setenv("AWS_CONFIG_FILE", str(tmp_path / "none"))
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")
    monkeypatch.delenv("AWS_CONTAINER_CREDENTIALS_RELATIVE_URI", raising=False)
    monkeypatch.delenv("AWS_CONTAINER_CREDENTIALS_FULL_URI", raising=False)
    monkeypatch.delenv("AWS_WEB_IDENTITY_TOKEN_FILE", raising=False)
    with pytest.raises(RuntimeError, match="no AWS credentials found for dynamodb"):
        clients.aws_client("dynamodb", REGION_ENVIRON, 5)


def test_building_creates_no_client():
    """Choosing the AWS backends at startup only reads settings; clients are created on first use."""

    def refuse(*arguments, **keywords):
        """Fail the test if a client is created."""
        raise AssertionError("client created at build time")

    environ = {**REGION_ENVIRON, "SNS_TOPIC_ARN": "arn", "SQS_QUEUE_URL": "url"}
    receipts.dynamodb_receipt_store(environ, client_factory=refuse)
    messaging.sns_publisher(environ, client_factory=refuse)
    messaging.sqs_consumer(environ, 1, 1, client_factory=refuse)
    secrets_manager.secrets_manager_reader(environ, 5, client_factory=refuse)


def dynamodb_store(calls, errors=None, results=None):
    """Return the DynamoDB store of a table t over a recording client."""
    return receipts.dynamodb_receipt_store(
        {**REGION_ENVIRON, "DYNAMODB_TABLE": "t", "DYNAMODB_TIMEOUT_SECONDS": "3"},
        client_factory=factory_of(recording_client(calls, errors, results)),
    )


def test_create_puts_every_field_as_text_at_version_one_only_if_absent():
    """create puts the receipt with UTC ISO 8601 timestamps and store_version 1, conditioned on attribute_not_exists."""
    calls = []
    asyncio.run(
        dynamodb_store(calls).create(
            {"receipt_id": "r-1", "status": "received", "received_at": MOMENT}
        )
    )
    assert calls == [
        (
            "put_item",
            {
                "TableName": "t",
                "Item": {
                    "receipt_id": {"S": "r-1"},
                    "status": {"S": "received"},
                    "received_at": {"S": "2026-11-05T12:00:00.000005Z"},
                    "store_version": {"N": "1"},
                },
                "ConditionExpression": "attribute_not_exists(#key)",
                "ExpressionAttributeNames": {"#key": "receipt_id"},
            },
        )
    ]


def test_timestamps_are_stored_in_utc_and_read_back_as_utc():
    """A timestamp in another zone is stored as its UTC instant and read back timezone-aware in UTC."""
    local = MOMENT.astimezone(timezone(timedelta(hours=-3)))
    item = receipts.encode({"received_at": local})
    assert item == {"received_at": {"S": "2026-11-05T12:00:00.000005Z"}}
    assert receipts.decode(item)["received_at"] == MOMENT
    assert receipts.decode(item)["received_at"].utcoffset() == timedelta(0)


def test_naive_timestamps_and_other_types_are_refused():
    """A naive datetime or a value that is neither text nor a datetime is not stored."""
    with pytest.raises(ValueError, match="received_at must be a timezone-aware datetime"):
        receipts.encode({"received_at": datetime(2026, 11, 5)})
    with pytest.raises(TypeError, match="count must be text or a datetime"):
        receipts.encode({"count": 3})


def test_existing_receipt_raises_exists():
    """A failed attribute_not_exists condition on put becomes ReceiptExistsError."""
    store = dynamodb_store([], errors={"put_item": client_error("ConditionalCheckFailedException")})
    with pytest.raises(ReceiptExistsError):
        asyncio.run(store.create({"receipt_id": "r-1"}))


def test_create_times_out_after_the_configured_seconds():
    """create gives up after DYNAMODB_TIMEOUT_SECONDS even if the call has not returned."""
    release = threading.Event()

    def slow(arguments):
        """Block until the test ends."""
        release.wait(5)
        return {}

    store = receipts.dynamodb_receipt_store(
        {**REGION_ENVIRON, "DYNAMODB_TIMEOUT_SECONDS": "0.05"},
        client_factory=factory_of(recording_client([], results={"put_item": slow})),
    )
    try:
        with pytest.raises(TimeoutError):
            asyncio.run(store.create({"receipt_id": "r-1"}))
    finally:
        release.set()


@pytest.mark.parametrize(
    "error", [client_error("ProvisionedThroughputExceededException"), client_error("AccessDeniedException")]
)
def test_other_errors_propagate_unchanged(error):
    """Errors other than a failed condition reach the caller as they are, so they are transient."""
    store = dynamodb_store(
        [], errors={name: error for name in ("put_item", "get_item", "update_item")}
    )
    with pytest.raises(ClientError) as raised:
        asyncio.run(store.create({"receipt_id": "r-1"}))
    assert raised.value is error
    for call in (
        lambda: store.read("r-1"),
        lambda: store.mark_processed("r-1", 1, MOMENT),
        lambda: store.mark_failed("r-1", "E", "m", MOMENT),
    ):
        with pytest.raises(ClientError):
            call()


def test_read_is_strongly_consistent_and_hides_store_version():
    """read gets the item with ConsistentRead, returns the fields without store_version and that number as the version."""
    calls = []
    item = {
        "receipt_id": {"S": "r-1"},
        "received_at": {"S": "2026-11-05T12:00:00.000005Z"},
        "store_version": {"N": "3"},
    }
    stored = dynamodb_store(calls, results={"get_item": {"Item": item}}).read("r-1")
    assert calls == [
        ("get_item", {"TableName": "t", "Key": {"receipt_id": {"S": "r-1"}}, "ConsistentRead": True})
    ]
    assert stored.fields == {"receipt_id": "r-1", "received_at": MOMENT}
    assert stored.version == 3


def test_read_of_a_missing_item_returns_none():
    """read returns None when GetItem has no Item."""
    assert dynamodb_store([], results={"get_item": {}}).read("r-1") is None


def test_mark_processed_is_conditioned_on_the_version_and_bumps_it():
    """mark_processed sets status and processed_at and adds 1 to store_version, only at the version read."""
    calls = []
    dynamodb_store(calls).mark_processed("r-1", 4, MOMENT)
    [(name, arguments)] = calls
    assert name == "update_item"
    assert arguments["ConditionExpression"] == "#version = :read"
    assert arguments["ExpressionAttributeValues"][":read"] == {"N": "4"}
    assert arguments["UpdateExpression"] == (
        "SET #f0 = :f0, #f1 = :f1, #version = if_not_exists(#version, :zero) + :one"
    )
    assert arguments["ExpressionAttributeNames"] == {
        "#f0": "status",
        "#f1": "processed_at",
        "#version": "store_version",
    }
    assert arguments["ExpressionAttributeValues"][":f1"] == {"S": "2026-11-05T12:00:00.000005Z"}


def test_mark_processed_of_an_item_without_version_requires_it_still_has_none():
    """An item read without store_version (version 0) is marked only while it exists and still has none."""
    calls = []
    dynamodb_store(calls).mark_processed("r-1", 0, MOMENT)
    arguments = calls[0][1]
    assert arguments["ConditionExpression"] == "attribute_exists(#key) AND attribute_not_exists(#version)"
    assert arguments["ExpressionAttributeNames"]["#key"] == "receipt_id"
    assert ":read" not in arguments["ExpressionAttributeValues"]


def test_failed_condition_on_mark_processed_raises_stale():
    """A failed version condition becomes StaleReceiptError."""
    store = dynamodb_store([], errors={"update_item": client_error("ConditionalCheckFailedException")})
    with pytest.raises(StaleReceiptError):
        store.mark_processed("r-1", 1, MOMENT)


def index_item(receipt_id, received_at, version=1):
    """Return an index item of the status-received_at index as the query returns it."""
    return {
        "receipt_id": {"S": receipt_id},
        "status": {"S": "failed"},
        "received_at": {"S": received_at.strftime(receipts.TIMESTAMP_FORMAT)},
        "store_version": {"N": str(version)},
    }


def scripted_queries(responses):
    """Return a query result function answering each call with the next response."""
    remaining = list(responses)
    return lambda arguments: remaining.pop(0)


def test_list_queries_the_index_for_one_more_than_the_limit_with_exact_bounds_and_only_the_listed_fields():
    """The first page reads at most limit + 1 index items received up to one microsecond before received_before, filtered by project and source, asking only for LISTED_FIELDS and store_version."""
    calls = []
    store = dynamodb_store(calls, results={"query": {"Items": [index_item("r-1", MOMENT)]}})
    query = ReceiptQuery(status="failed", received_before=MOMENT + timedelta(seconds=1), limit=5, project="acme", source="pixel")
    [listed] = store.list_receipts(query)
    assert (listed.fields["receipt_id"], listed.version) == ("r-1", 1)
    [(name, arguments)] = calls
    assert name == "query"
    assert (arguments["TableName"], arguments["IndexName"], arguments["Limit"]) == ("t", "status-received_at", 6)
    assert arguments["KeyConditionExpression"] == "#status = :status AND #received <= :high"
    assert arguments["ExpressionAttributeValues"][":high"] == {"S": "2026-11-05T12:00:01.000004Z"}
    assert arguments["FilterExpression"] == "#project = :project AND #source = :source"
    projected = [arguments["ExpressionAttributeNames"][name] for name in arguments["ProjectionExpression"].split(", ")]
    assert projected == [*LISTED_FIELDS, "store_version"]


def test_list_after_a_position_reads_its_ties_then_the_later_receipts():
    """After (t, id) one query reads the receipts at t with a later receipt_id, and the next starts one microsecond after t."""
    calls = []
    later = MOMENT + timedelta(seconds=1)
    store = dynamodb_store(
        calls,
        results={"query": scripted_queries([{"Items": [index_item("r-3", MOMENT)]}, {"Items": [index_item("r-0", later)]}])},
    )
    query = ReceiptQuery(status="failed", received_before=later + timedelta(seconds=1), limit=5, after=(MOMENT, "r-2"))
    assert [stored.fields["receipt_id"] for stored in store.list_receipts(query)] == ["r-3", "r-0"]
    (_, tied), (_, rest) = calls
    assert tied["KeyConditionExpression"] == "#status = :status AND #received = :high"
    assert tied["FilterExpression"] == "#key > :tied_after"
    assert tied["ExpressionAttributeValues"][":tied_after"] == {"S": "r-2"}
    assert rest["KeyConditionExpression"] == "#status = :status AND #received BETWEEN :low AND :high"
    assert rest["ExpressionAttributeValues"][":low"] == {"S": "2026-11-05T12:00:00.000006Z"}


def test_list_stops_following_the_index_once_it_has_the_page_and_no_tie_can_follow():
    """A full page whose last evaluated key is past the last receipt returned needs no further query call."""
    calls = []
    items = [index_item(f"r-{index}", MOMENT + timedelta(seconds=index)) for index in range(3)]
    store = dynamodb_store(
        calls,
        results={"query": scripted_queries([{"Items": items, "LastEvaluatedKey": items[-1]}])},
    )
    query = ReceiptQuery(status="failed", received_before=MOMENT + timedelta(minutes=1), limit=2)
    assert [stored.fields["receipt_id"] for stored in store.list_receipts(query)] == ["r-0", "r-1"]
    assert len(calls) == 1


def test_list_follows_the_index_while_the_last_receipt_may_still_have_ties():
    """When the last evaluated key ties with the last receipt of the page, the next call reads on, and the tied receipts are ordered by receipt_id."""
    calls = []
    first = [index_item("r-0", MOMENT), index_item("r-9", MOMENT + timedelta(seconds=1))]
    second = [index_item("r-5", MOMENT + timedelta(seconds=1)), index_item("r-7", MOMENT + timedelta(seconds=2))]
    store = dynamodb_store(
        calls,
        results={"query": scripted_queries([{"Items": first, "LastEvaluatedKey": first[-1]}, {"Items": second}])},
    )
    query = ReceiptQuery(status="failed", received_before=MOMENT + timedelta(minutes=1), limit=2)
    assert [stored.fields["receipt_id"] for stored in store.list_receipts(query)] == ["r-0", "r-5"]
    assert calls[1][1]["ExclusiveStartKey"] == first[-1]


def test_list_with_an_interval_after_its_end_queries_nothing():
    """A position past the end of the interval and a received_from at the cutoff read nothing."""
    calls = []
    store = dynamodb_store(calls)
    assert store.list_receipts(ReceiptQuery(status="failed", received_before=MOMENT, limit=2, received_from=MOMENT)) == []
    assert calls == []


def test_mark_republished_returns_the_new_store_version():
    """mark_republished asks for the updated attributes and returns the store_version it wrote."""
    calls = []
    store = dynamodb_store(calls, results={"update_item": {"Attributes": {"store_version": {"N": "5"}}}})
    assert store.mark_republished("r-1", 4, MOMENT) == 5
    arguments = calls[0][1]
    assert arguments["ReturnValues"] == "UPDATED_NEW"
    assert arguments["UpdateExpression"].endswith(", #count = if_not_exists(#count, :zero) + :one")


def test_mark_publish_failed_restores_the_claim_removes_an_absent_republished_at_and_counts_the_failure():
    """mark_publish_failed sets the status back, removes republished_at when it was absent, takes the republish back and counts the failure, at the claim's version."""
    calls = []
    store = dynamodb_store(calls, results={"update_item": {"Attributes": {"store_version": {"N": "6"}}}})
    store.mark_publish_failed("r-1", 5, "received", None, MOMENT)
    arguments = calls[0][1]
    assert arguments["UpdateExpression"] == (
        "SET #f0 = :f0, #f1 = :f1, #version = if_not_exists(#version, :zero) + :one, "
        "#count = if_not_exists(#count, :one) - :one, #failures = if_not_exists(#failures, :zero) + :one "
        "REMOVE #r0"
    )
    names = arguments["ExpressionAttributeNames"]
    assert (names["#f0"], names["#f1"], names["#r0"]) == ("status", "publish_failed_at", "republished_at")
    assert (names["#count"], names["#failures"]) == ("republish_count", "publish_failure_count")
    assert arguments["ConditionExpression"] == "#version = :read"
    assert arguments["ExpressionAttributeValues"][":read"] == {"N": "5"}


def test_mark_dead_sets_the_dead_fields_at_the_version_read():
    """mark_dead sets status dead, dead_reason and dead_at, conditioned on the version read."""
    calls = []
    store = dynamodb_store(calls, results={"update_item": {"Attributes": {"store_version": {"N": "2"}}}})
    store.mark_dead("r-1", 1, "invalid", MOMENT)
    arguments = calls[0][1]
    assert [arguments["ExpressionAttributeNames"][f"#f{index}"] for index in range(3)] == ["status", "dead_reason", "dead_at"]
    assert arguments["ExpressionAttributeValues"][":f0"] == {"S": "dead"}


@pytest.mark.parametrize("operation, arguments", [("mark_dead", ("r-1", 1, "invalid", MOMENT)), ("mark_publish_failed", ("r-1", 1, "failed", MOMENT, MOMENT))])
def test_failed_condition_on_the_new_marks_raises_stale(operation, arguments):
    """A failed version condition on mark_dead and mark_publish_failed becomes StaleReceiptError."""
    store = dynamodb_store([], errors={"update_item": client_error("ConditionalCheckFailedException")})
    with pytest.raises(StaleReceiptError):
        getattr(store, operation)(*arguments)


def test_mark_failed_writes_the_failure_fields_only_if_the_item_exists():
    """mark_failed sets the four fields and bumps the version, conditioned only on attribute_exists."""
    calls = []
    dynamodb_store(calls).mark_failed("r-1", "DataError", "fixed", MOMENT)
    arguments = calls[0][1]
    assert arguments["ConditionExpression"] == "attribute_exists(#key)"
    assert set(arguments["ExpressionAttributeNames"].values()) == {
        "status",
        "error_type",
        "error_message",
        "failed_at",
        "store_version",
        "receipt_id",
    }
    store = dynamodb_store([], errors={"update_item": client_error("ConditionalCheckFailedException")})
    with pytest.raises(ReceiptNotFoundError):
        store.mark_failed("r-1", "DataError", "fixed", MOMENT)


def test_store_names_the_table_region_endpoint_and_timeout():
    """location names the table and region; check names the endpoint settings and the timeout."""
    store = receipts.dynamodb_receipt_store(
        {**REGION_ENVIRON, "DYNAMODB_TABLE": "inbox", "AWS_ENDPOINT_URL": "http://moto:5000"},
        client_factory=factory_of(None),
    )
    assert store.location == "DynamoDB table inbox in region test-region-1"
    assert "AWS_ENDPOINT_URL_DYNAMODB or AWS_ENDPOINT_URL=http://moto:5000" in store.check
    assert "DYNAMODB_TIMEOUT_SECONDS=5.0" in store.check


def test_connect_creates_the_client_once():
    """connect creates the client before any call, and later calls reuse it."""
    made = []
    store = receipts.dynamodb_receipt_store(
        REGION_ENVIRON, client_factory=factory_of(recording_client([]), made)
    )
    store.connect()
    store.read("r-1")
    assert made == [("dynamodb", 5.0, 10)]


def test_publish_sends_text_with_its_own_message_id_and_returns_it():
    """publish sends the data as UTF-8 text with a new UUID in the message_id attribute and returns that UUID."""
    calls = []
    made = []
    publisher = messaging.sns_publisher(
        {**REGION_ENVIRON, "SNS_TOPIC_ARN": "arn:t", "SNS_PUBLISH_TIMEOUT_SECONDS": "2"},
        client_factory=factory_of(recording_client(calls), made),
    )
    message_id = asyncio.run(publisher.publish(b'{"a":1}'))
    assert uuid.UUID(message_id)
    assert calls == [
        (
            "publish",
            {
                "TopicArn": "arn:t",
                "Message": '{"a":1}',
                "MessageAttributes": {
                    "message_id": {"DataType": "String", "StringValue": message_id}
                },
            },
        )
    ]
    assert made == [("sns", 2.0, 10)]
    assert publisher.topic == "arn:t"


def test_publish_failure_is_raised():
    """A failed publish raises, so the receiver logs it and keeps the receipt."""
    publisher = messaging.sns_publisher(
        {**REGION_ENVIRON, "SNS_TOPIC_ARN": "arn:t"},
        client_factory=factory_of(recording_client([], errors={"publish": client_error("NotFound")})),
    )
    with pytest.raises(ClientError):
        asyncio.run(publisher.publish(b"{}"))


@pytest.mark.parametrize(
    ("build", "environ", "message"),
    [
        (messaging.sns_publisher, {}, "SNS_TOPIC_ARN is not set"),
        (lambda environ: messaging.sqs_consumer(environ, 1, 1), {}, "SQS_QUEUE_URL is not set"),
        (
            lambda environ: messaging.sqs_consumer(environ, 1, 1),
            {"SQS_QUEUE_URL": "u", "SQS_WAIT_TIME_SECONDS": "21"},
            "SQS_WAIT_TIME_SECONDS='21' must be from 0 to 20",
        ),
        (
            lambda environ: messaging.sqs_consumer(environ, 1, 1),
            {"SQS_QUEUE_URL": "u", "SQS_LEASE_SECONDS": "soon"},
            "SQS_LEASE_SECONDS='soon' is not a whole number",
        ),
        (
            lambda environ: messaging.sqs_consumer(environ, 1, 1),
            {"SQS_QUEUE_URL": "u", "SQS_RETRY_MIN_BACKOFF_SECONDS": "20", "SQS_RETRY_MAX_BACKOFF_SECONDS": "10"},
            "SQS_RETRY_MAX_BACKOFF_SECONDS=10 is below SQS_RETRY_MIN_BACKOFF_SECONDS=20",
        ),
        (
            lambda environ: messaging.sqs_consumer(environ, 1, 1),
            {"SQS_QUEUE_URL": "u", "SQS_RETRY_MAX_BACKOFF_SECONDS": "601"},
            "SQS_RETRY_MAX_BACKOFF_SECONDS='601' must be from 0 to 600",
        ),
    ],
)
def test_invalid_messaging_setting_is_refused_naming_it(build, environ, message):
    """A missing or invalid SNS or SQS setting raises ValueError naming the variable."""
    with pytest.raises(ValueError, match=message):
        build({**REGION_ENVIRON, **environ})


@pytest.mark.parametrize(
    ("count", "seconds"), [(1, 10), (2, 20), (3, 40), (6, 320), (7, 600), (10_000, 600), (0, 10)]
)
def test_retry_backoff_doubles_per_receive_up_to_the_maximum(count, seconds):
    """The nth receive of a message waits the minimum doubled n - 1 times, never more than the maximum."""
    assert messaging.retry_backoff_seconds(count, 10, 600) == seconds


def test_zero_minimum_backoff_redelivers_at_once():
    """A minimum of 0, as the contract tests use, means no wait whatever the receive count."""
    assert messaging.retry_backoff_seconds(5, 0, 600) == 0


def sqs_message(handle, receive_count="1", message_id="m-1", body='{"a":1}', attribute=True):
    """Return a received SQS message as receive_message returns it."""
    message = {
        "ReceiptHandle": handle,
        "MessageId": f"sqs-{handle}",
        "Body": body,
        "Attributes": {"ApproximateReceiveCount": receive_count},
    }
    if attribute:
        message["MessageAttributes"] = {
            "message_id": {"DataType": "String", "StringValue": message_id}
        }
    return message


def scripted_receives(batches, calls):
    """Return a receive_message result function that hands out batches, then blocks briefly and returns nothing."""
    remaining = list(batches)

    def receive(arguments):
        """Return the next batch, or wait a little and return no message."""
        if remaining:
            return {"Messages": remaining.pop(0)}
        time.sleep(0.01)
        return {}

    return receive


def consume(environ, batches, settle, calls=None, errors=None, concurrency=1, max_outstanding=1):
    """Run the SQS consumer over a fake client until every scripted message was handled; return the deliveries."""
    calls = [] if calls is None else calls
    client = recording_client(
        calls, errors, results={"receive_message": scripted_receives(batches, calls)}
    )
    consumer = messaging.sqs_consumer(
        {**REGION_ENVIRON, "SQS_QUEUE_URL": "url", **environ},
        concurrency,
        max_outstanding,
        client_factory=factory_of(client),
    )
    delivered = queue.Queue()

    def handle(delivery):
        """Record the delivery, then settle it."""
        delivered.put(delivery)
        settle(delivery)

    consumption = consumer.start(handle)
    deliveries = [delivered.get(timeout=5) for batch in batches for _ in batch]
    consumption.stop()
    assert consumption.wait() == 0
    return deliveries, calls


def test_delivery_carries_the_published_message_id_and_ack_deletes():
    """The message_id attribute becomes Delivery.message_id, the body its data, and ack deletes the message."""
    deliveries, calls = consume({}, [[sqs_message("h-1", message_id="pub-1")]], lambda d: d.ack())
    assert (deliveries[0].message_id, deliveries[0].data) == ("pub-1", b'{"a":1}')
    assert ("delete_message", {"QueueUrl": "url", "ReceiptHandle": "h-1"}) in calls


def test_message_without_the_attribute_uses_the_sqs_message_id():
    """A message sent to the queue by hand, without message_id, is delivered with its SQS MessageId."""
    deliveries, _ = consume({}, [[sqs_message("h-1", attribute=False)]], lambda d: d.ack())
    assert deliveries[0].message_id == "sqs-h-1"


def test_receive_asks_for_the_lease_long_poll_count_and_attribute():
    """receive_message asks for the lease as visibility, the long poll, the receive count and message_id."""
    _, calls = consume(
        {"SQS_WAIT_TIME_SECONDS": "7", "SQS_LEASE_SECONDS": "90"},
        [[sqs_message("h-1")]],
        lambda d: d.ack(),
        concurrency=2,
        max_outstanding=3,
    )
    first = next(arguments for name, arguments in calls if name == "receive_message")
    assert first == {
        "QueueUrl": "url",
        "MaxNumberOfMessages": 3,
        "WaitTimeSeconds": 7,
        "VisibilityTimeout": 90,
        "MessageSystemAttributeNames": ["ApproximateReceiveCount"],
        "MessageAttributeNames": ["message_id"],
    }


def test_receive_never_asks_for_more_than_ten_messages():
    """SQS returns at most 10 messages a call, so a larger max_outstanding is asked for in calls of 10."""
    _, calls = consume({}, [[sqs_message("h-1")]], lambda d: d.ack(), concurrency=1, max_outstanding=50)
    first = next(arguments for name, arguments in calls if name == "receive_message")
    assert first["MaxNumberOfMessages"] == 10


def test_nack_sets_the_visibility_to_the_backoff_of_its_receive_count():
    """nack of the third receive with backoffs 10 to 600 makes the message visible after 40 seconds."""
    _, calls = consume({}, [[sqs_message("h-1", receive_count="3")]], lambda d: d.nack())
    assert (
        "change_message_visibility",
        {"QueueUrl": "url", "ReceiptHandle": "h-1", "VisibilityTimeout": 40},
    ) in calls


def test_only_the_first_settlement_counts():
    """A second ack or a nack after an ack makes no call."""

    def settle(delivery):
        """Ack, then ack and nack again."""
        delivery.ack()
        delivery.ack()
        delivery.nack()

    _, calls = consume({}, [[sqs_message("h-1")]], settle)
    assert [name for name, _ in calls if name in ("delete_message", "change_message_visibility")] == [
        "delete_message"
    ]


@pytest.fixture
def messaging_log(caplog):
    """Capture the AWS messaging adapter's log lines."""
    caplog.set_level(logging.INFO, logger="cloud.aws.messaging")
    return caplog


def test_failed_ack_is_logged_and_not_raised(messaging_log):
    """A delete that fails is logged as a warning naming the message, and the handler goes on."""
    consume(
        {},
        [[sqs_message("h-1", message_id="pub-1")]],
        lambda d: d.ack(),
        errors={"delete_message": client_error("InternalError")},
    )
    [line] = [r.getMessage() for r in messaging_log.records if "message delete failed" in r.getMessage()]
    assert "message_id=pub-1 error=ClientError" in line


def test_messages_not_started_at_stop_are_released_at_once():
    """Messages received but waiting for a worker when the consumer stops are made visible with timeout 0."""
    calls = []
    client = recording_client(
        calls,
        results={
            "receive_message": scripted_receives(
                [[sqs_message("h-1"), sqs_message("h-2"), sqs_message("h-3")]], calls
            )
        },
    )
    consumer = messaging.sqs_consumer(
        {**REGION_ENVIRON, "SQS_QUEUE_URL": "url"}, 1, 3, client_factory=factory_of(client)
    )
    started = threading.Event()
    release = threading.Event()

    def handle(delivery):
        """Block the only worker until the consumer is stopped, then ack."""
        started.set()
        assert release.wait(5)
        delivery.ack()

    consumption = consumer.start(handle)
    assert started.wait(5)
    consumption.stop()
    release.set()
    assert consumption.wait() == 0
    released = [
        arguments["ReceiptHandle"]
        for name, arguments in calls
        if name == "change_message_visibility" and arguments["VisibilityTimeout"] == 0
    ]
    assert sorted(released) == ["h-2", "h-3"]
    assert [name for name, _ in calls].count("delete_message") == 1
    assert [name for name, _ in calls].count("close") == 2


def test_leases_of_held_messages_are_extended_until_settled():
    """While a handler runs past a third of the lease, the message's lease is extended to the full lease."""
    calls = []
    client = recording_client(
        calls, results={"receive_message": scripted_receives([[sqs_message("h-1")]], calls)}
    )
    consumer = messaging.sqs_consumer(
        {**REGION_ENVIRON, "SQS_QUEUE_URL": "url", "SQS_LEASE_SECONDS": "3"},
        1,
        1,
        client_factory=factory_of(client),
    )

    def handle(delivery):
        """Hold the message for more than one extension interval, then ack it."""
        time.sleep(1.5)
        delivery.ack()

    consumption = consumer.start(handle)
    time.sleep(2.5)
    consumption.stop()
    assert consumption.wait() == 0
    extensions = [arguments for name, arguments in calls if name == "change_message_visibility_batch"]
    assert extensions
    assert extensions[0]["Entries"] == [{"Id": "0", "ReceiptHandle": "h-1", "VisibilityTimeout": 3}]
    deleted_at = [name for name, _ in calls].index("delete_message")
    assert all(name != "change_message_visibility_batch" for name, _ in calls[deleted_at:])


def test_missing_queue_exits_with_clear_error(messaging_log):
    """A receive on a queue that does not exist ends wait with 1 and a line naming the queue and where it is created."""
    client = recording_client(
        [],
        errors={
            "receive_message": client_error(
                "AWS.SimpleQueueService.NonExistentQueue", "The specified queue does not exist."
            )
        },
    )
    consumer = messaging.sqs_consumer(
        {**REGION_ENVIRON, "SQS_QUEUE_URL": "url"}, 1, 1, client_factory=factory_of(client)
    )
    assert consumer.start(lambda delivery: delivery.ack()).wait() == 1
    [line] = [r.getMessage() for r in messaging_log.records if r.levelno == logging.ERROR]
    assert line.startswith("queue not found, exiting: the processor does not create it")
    assert "queue=url" in line


def test_other_receive_error_exits_non_zero(messaging_log):
    """Any other receive error ends wait with 1 and logs what to check with the traceback."""
    client = recording_client([], errors={"receive_message": client_error("AccessDenied")})
    consumer = messaging.sqs_consumer(
        {**REGION_ENVIRON, "SQS_QUEUE_URL": "url"}, 1, 1, client_factory=factory_of(client)
    )
    assert consumer.start(lambda delivery: delivery.ack()).wait() == 1
    [record] = [r for r in messaging_log.records if r.levelno == logging.ERROR]
    assert record.getMessage().startswith("long poll stopped with an error, exiting")
    assert record.exc_info is not None


def test_consumer_uses_a_long_poll_client_and_a_settling_client():
    """The long poll client waits longer than the poll; the settling one serves the workers and the lease thread."""
    made = []
    consumer = messaging.sqs_consumer(
        {**REGION_ENVIRON, "SQS_QUEUE_URL": "url", "SQS_WAIT_TIME_SECONDS": "10", "SQS_TIMEOUT_SECONDS": "4"},
        3,
        6,
        client_factory=factory_of(recording_client([]), made),
    )
    consumption = consumer.start(lambda delivery: delivery.ack())
    consumption.stop()
    consumption.wait()
    assert made == [("sqs", 14.0, 1), ("sqs", 4.0, 5)]


def secrets_reader(calls, errors=None, results=None, stage="AWSCURRENT"):
    """Return the Secrets Manager reader over a recording client."""
    return secrets_manager.secrets_manager_reader(
        REGION_ENVIRON,
        5,
        stage,
        client_factory=factory_of(recording_client(calls, errors, results)),
    )


def test_secret_string_and_binary_are_read_as_bytes():
    """A text secret is its UTF-8 bytes and a binary one its bytes, read in the configured stage."""
    calls = []
    assert secrets_reader(calls, results={"get_secret_value": {"SecretString": "tok"}})("a") == b"tok"
    assert calls == [("get_secret_value", {"SecretId": "a", "VersionStage": "AWSCURRENT"})]
    assert secrets_reader([], results={"get_secret_value": {"SecretBinary": b"\x00"}})("a") == b"\x00"


@pytest.mark.parametrize(
    "error",
    [
        client_error("ResourceNotFoundException", "Secrets Manager can't find the specified secret."),
        client_error(
            "InvalidRequestException",
            "You can't perform this operation on the secret because it was marked for deletion.",
        ),
    ],
)
def test_missing_or_deleted_secret_reads_as_none(error):
    """A secret that does not exist, has no value or is pending deletion reads as None."""
    assert secrets_reader([], errors={"get_secret_value": error})("a") is None


@pytest.mark.parametrize(
    "error",
    [
        client_error("AccessDeniedException"),
        client_error("InvalidRequestException", "some other invalid request"),
        client_error("ThrottlingException"),
    ],
)
def test_other_secret_errors_are_raised(error):
    """Access denied, throttling or any other invalid request is a store error, never a missing secret."""
    with pytest.raises(ClientError):
        secrets_reader([], errors={"get_secret_value": error})("a")


def test_secret_id_is_checked_before_any_call():
    """An id that is not a secret id raises ValueError without calling Secrets Manager."""
    calls = []
    with pytest.raises(ValueError):
        secrets_reader(calls)("../a")
    assert calls == []


@pytest.fixture
def moto_queue(monkeypatch):
    """Yield (environ, sqs admin client, queue URL) for a fresh queue on moto, skipping without it."""
    endpoint = emulator_endpoint("MOTO_ENDPOINT_URL")
    use_local_credentials(monkeypatch)
    sqs = admin_client("sqs", endpoint)
    queue_url = sqs.create_queue(QueueName=f"adapter-{uuid.uuid4().hex}")["QueueUrl"]
    try:
        yield adapter_environ(endpoint, SQS_QUEUE_URL=queue_url, SQS_WAIT_TIME_SECONDS="1"), sqs, queue_url
    finally:
        sqs.delete_queue(QueueUrl=queue_url)


def test_a_message_held_past_its_lease_is_not_delivered_twice(moto_queue):
    """With a 3 second lease, a handler that holds its message for 5 seconds sees it once: the lease is extended."""
    environ, sqs, queue_url = moto_queue
    sqs.send_message(QueueUrl=queue_url, MessageBody="held")
    consumer = messaging.sqs_consumer({**environ, "SQS_LEASE_SECONDS": "3"}, 2, 2)
    seen = queue.Queue()

    def handle(delivery):
        """Record the delivery and hold it for longer than the lease before acking."""
        seen.put(delivery.message_id)
        time.sleep(5)
        delivery.ack()

    consumption = consumer.start(handle)
    first = seen.get(timeout=10)
    time.sleep(6)
    consumption.stop()
    assert consumption.wait() == 0
    assert seen.empty(), f"{first} was delivered again while still held"


def test_nack_backoff_hides_the_message_for_its_seconds(moto_queue):
    """A nack with a 3 second minimum backoff keeps the message hidden for about 3 seconds, then it comes back."""
    environ, sqs, queue_url = moto_queue
    sqs.send_message(QueueUrl=queue_url, MessageBody="retry")
    consumer = messaging.sqs_consumer(
        {**environ, "SQS_RETRY_MIN_BACKOFF_SECONDS": "3", "SQS_RETRY_MAX_BACKOFF_SECONDS": "600"}, 1, 1
    )
    times = queue.Queue()

    def handle(delivery):
        """Nack the first delivery and ack the second, recording when each came."""
        times.put(time.monotonic())
        (delivery.nack if times.qsize() == 1 else delivery.ack)()

    consumption = consumer.start(handle)
    try:
        first = times.get(timeout=10)
        second = times.get(timeout=15)
    finally:
        consumption.stop()
        consumption.wait()
    assert 2.5 <= second - first < 8


def test_secrets_manager_reader_on_moto(monkeypatch):
    """On moto a secret's value is read, and a missing secret or one with no value yet reads as None."""
    endpoint = emulator_endpoint("MOTO_ENDPOINT_URL")
    use_local_credentials(monkeypatch)
    admin = admin_client("secretsmanager", endpoint)
    name = f"adapter-{uuid.uuid4().hex}"
    admin.create_secret(Name=name, SecretString="token-a\ntoken-b\n")
    admin.create_secret(Name=f"{name}-empty")
    try:
        read = secrets_manager.secrets_manager_reader(adapter_environ(endpoint), 5)
        assert read(name) == b"token-a\ntoken-b\n"
        assert read(f"{name}-missing") is None
        assert read(f"{name}-empty") is None
    finally:
        for secret in (name, f"{name}-empty"):
            admin.delete_secret(SecretId=secret, ForceDeleteWithoutRecovery=True)
