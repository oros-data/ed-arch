"""Tests for the receiver endpoint POST /{project}/{source}.

Most tests replace the receipt store, the publisher and the secret store with
in-memory fakes (tests/support/cloud_fakes.py) and need no emulator; the
client sends the sender token of TOKENS by default.
test_writes_to_firestore_emulator runs only when FIRESTORE_EMULATOR_HOST points
at a running Firestore emulator, and test_publishes_to_pubsub_emulator only
when PUBSUB_EMULATOR_HOST points at a running Pub/Sub emulator, where it
publishes to a topic of its own.
"""

import asyncio
import hashlib
import json
import logging
import os
import uuid
from datetime import UTC
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from google.cloud import firestore, pubsub_v1

import main
from cloud.aws.receipts import VERSION, encode
from cloud.gcp.messaging import pubsub_publisher
from cloud.gcp.receipts import firestore_receipt_store
from cloud_fakes import memory_receipt_store
from lib import logs
from lib.messages import parse_receipt_message
from lib.messaging import Publisher

PULL_TIMEOUT_SECONDS = 10
BODY = {"b": 1, "a": {"y": [1, 2], "x": None}}
TOKEN = "test-token-acme"
ROTATED_TOKEN = "test-token-acme-next"
TOKENS = {
    "webhook-token--acme--pixel": f"{TOKEN}\r\n  {ROTATED_TOKEN}  \n\n".encode(),
    "webhook-token--other--pixel": TOKEN.encode(),
    "webhook-token--acme--crm": TOKEN.encode(),
    "webhook-token--acme--empty": b" \n",
}


FAKE_TOPIC = "fake-topic"
FAKE_PUBLISHER_CHECK = "the fake publisher is reachable"


def failing_store(error):
    """Return an in-memory receipt store whose create raises error."""
    return memory_receipt_store({}, errors={"create": error})


def fake_publisher(sent, error=None):
    """Return a stand-in publisher that records message data and returns a message id."""

    async def publish(data):
        """Record data and return its message id, or raise error when one is configured."""
        if error is not None:
            raise error
        sent.append(data)
        return f"message-{len(sent)}"

    return Publisher(publish=publish, topic=FAKE_TOPIC, check=FAKE_PUBLISHER_CHECK)


@pytest.fixture
def published():
    """Yield the list that receives every published message data, with the fake publisher wired in."""
    messages = []
    main.app.dependency_overrides[main.receipt_publisher] = lambda: fake_publisher(messages)
    yield messages
    main.app.dependency_overrides.clear()


@pytest.fixture
def store(published):
    """Yield the dict that receives every created receipt, with the in-memory receipt store wired in."""
    documents = {}
    receipts = memory_receipt_store(documents)
    main.app.dependency_overrides[main.receipt_store] = lambda: receipts
    yield documents
    main.app.dependency_overrides.clear()


def fake_reader(secrets, error=None, calls=None):
    """Return a stand-in secret reader over a dict, recording each requested id in calls."""

    def read(secret_id):
        """Return secrets[secret_id] or None, or raise error when one is configured."""
        if calls is not None:
            calls.append(secret_id)
        if error is not None:
            raise error
        return secrets.get(secret_id)

    return read


@pytest.fixture
def client():
    """Return a test client for the receiver app that sends TOKEN, with the fake secret store wired in."""
    main.app.dependency_overrides[main.token_reader] = lambda: fake_reader(TOKENS)
    yield TestClient(main.app, headers={main.TOKEN_HEADER: TOKEN})
    main.app.dependency_overrides.clear()


@pytest.fixture
def anonymous(client):
    """Return a test client for the same app that sends no token."""
    return TestClient(main.app)


@pytest.fixture
def receiver_log(caplog):
    """Capture receiver records at INFO, formatted and stamped like the service output."""
    formatter = caplog.handler.formatter
    caplog.handler.setFormatter(logs.log_formatter(main.SERVICE))
    caplog.handler.addFilter(logs.add_request_id)
    caplog.set_level(logging.INFO, logger=main.logger.name)
    yield caplog
    caplog.handler.removeFilter(logs.add_request_id)
    caplog.handler.setFormatter(formatter)


def receiver_lines(caplog, level):
    """Return the formatted receiver lines at the given level."""
    return [
        caplog.handler.format(record)
        for record in caplog.records
        if record.name == main.logger.name and record.levelno == level
    ]


def post(client, path, body):
    """POST body to path as raw bytes, serializing it to JSON unless it already is bytes."""
    content = body if isinstance(body, bytes) else json.dumps(body).encode("utf-8")
    return client.post(path, content=content, headers={"Content-Type": "application/json"})


def test_stores_one_receipt_per_request(client, store):
    """A valid request answers 200 and writes a document keyed by its receipt_id."""
    raw = json.dumps(BODY).encode("utf-8")
    response = post(client, "/acme/pixel", raw)
    assert response.status_code == 200
    receipt_id = response.json()["receipt_id"]
    document = store[receipt_id]
    assert document["receipt_id"] == receipt_id
    assert document["project"] == "acme"
    assert document["source"] == "pixel"
    assert document["body"] == raw.decode("utf-8")
    assert document["status"] == "received"
    assert document["received_at"].tzinfo == UTC
    assert document["dedup_key"] == response.json()["dedup_key"]


def test_dedup_key_is_sha256_of_project_source_and_canonical_body(client, store):
    """The dedup_key hashes project, source and the sorted-key JSON body."""
    response = post(client, "/acme/pixel", BODY)
    canonical = json.dumps(BODY, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    expected = hashlib.sha256(f"acme\npixel\n{canonical}".encode("utf-8")).hexdigest()
    assert response.json()["dedup_key"] == expected


def test_same_body_gives_same_dedup_key_and_new_receipt(client, store):
    """Identical bodies, even with keys in another order, share a dedup_key but get two receipts."""
    first = post(client, "/acme/pixel", BODY).json()
    second = post(client, "/acme/pixel", b'{"a":{"x":null,"y":[1,2]},  "b":1}').json()
    assert first["dedup_key"] == second["dedup_key"]
    assert first["receipt_id"] != second["receipt_id"]
    assert len(store) == 2


def test_dedup_key_changes_with_body_project_or_source(client, store):
    """A different body, project or source gives a different dedup_key."""
    keys = {
        post(client, path, body).json()["dedup_key"]
        for path, body in (
            ("/acme/pixel", BODY),
            ("/acme/pixel", {**BODY, "b": 2}),
            ("/other/pixel", BODY),
            ("/acme/crm", BODY),
        )
    }
    assert len(keys) == 4


@pytest.mark.parametrize(
    "path",
    ["/Acme/pixel", "/acme/pi xel", "/acme/-pixel", "/acme/pixel_", "/" + "a" * 65 + "/pixel"],
)
def test_rejects_invalid_slugs(client, store, path):
    """Path parts that are not lowercase slugs answer 422 and store nothing."""
    assert post(client, path, BODY).status_code == 422
    assert store == {}


@pytest.mark.parametrize("path", ["/acme", "/acme/pixel/extra"])
def test_requires_exactly_project_and_source(client, store, path):
    """Paths without exactly two parts are not routed and store nothing."""
    assert post(client, path, BODY).status_code in (404, 405)
    assert store == {}


@pytest.mark.parametrize("raw", [b"not json", b"\xff\xfe", b""])
def test_rejects_body_that_is_not_utf8_json(client, store, raw):
    """A body that is not UTF-8 JSON answers 400 and stores nothing."""
    assert post(client, "/acme/pixel", raw).status_code == 400
    assert store == {}


@pytest.mark.parametrize(
    "raw", [b'"\\ud800"', b'{"a":"\\udc00"}', b"[" * 100000 + b"]" * 100000, b"1" * 5000, b'{"a":' + b"1" * 5000 + b"}"]
)
def test_rejects_body_that_cannot_be_hashed(client, store, raw):
    """Lone surrogates and too-deep nesting answer 400 and store nothing."""
    assert post(client, "/acme/pixel", raw).status_code == 400
    assert store == {}


def test_failed_write_answers_503(client, published):
    """A receipt store error during the write answers 503 and publishes nothing."""
    main.app.dependency_overrides[main.receipt_store] = lambda: failing_store(
        RuntimeError("firestore unavailable")
    )
    try:
        assert post(client, "/acme/pixel", BODY).status_code == 503
    finally:
        main.app.dependency_overrides.clear()
    assert published == []


def test_stored_receipt_logs_info_lines_with_ids(client, store, receiver_log):
    """A stored receipt logs a stored and a published INFO line with its ids, never the body."""
    response = client.post(
        "/acme/pixel",
        content=json.dumps({"email": "person@example.com"}).encode("utf-8"),
        headers={"X-Request-ID": "req-123"},
    )
    line, published_line = receiver_lines(receiver_log, logging.INFO)
    assert "receipt stored" in line
    assert f"receipt_id={response.json()['receipt_id']}" in line
    assert "project=acme" in line
    assert "source=pixel" in line
    assert f"dedup_key={response.json()['dedup_key']}" in line
    assert "service=receiver request_id=req-123" in line
    assert line.split(" ", 1)[0].endswith("Z")
    assert "receipt published" in published_line
    assert f"receipt_id={response.json()['receipt_id']}" in published_line
    assert "message_id=message-1" in published_line
    assert "service=receiver request_id=req-123" in published_line
    assert "person@example.com" not in receiver_log.text


@pytest.mark.parametrize(
    ("raw", "reason"),
    [
        (b"not json", "invalid_json"),
        (b"\xff\xfe", "invalid_json"),
        (b'"\\ud800"', "not_canonicalizable"),
    ],
)
def test_rejected_body_logs_warning_with_reason(client, store, receiver_log, raw, reason):
    """A 400 logs a WARNING naming the reason, project, source and size, without the body."""
    response = post(client, "/acme/pixel", raw)
    assert response.status_code == 400
    [line] = receiver_lines(receiver_log, logging.WARNING)
    assert f"reason={reason}" in line
    assert "project=acme source=pixel" in line
    assert f"body_bytes={len(raw)}" in line
    assert f"request_id={response.headers['X-Request-ID']}" in line
    assert "not json" not in receiver_log.text


DYNAMODB_ITEM_LIMIT_BYTES = 400 * 1024
SIZED_BODY_FILL = "~"


def json_body_of_size(size):
    """Return a JSON string literal of exactly size bytes, filled with SIZED_BODY_FILL.

    The fill is neither a hex digit nor allowed by lib.logs.REQUEST_ID_PATTERN,
    so no request id the receiver generates or accepts can contain it, and a
    log that does contain it holds part of the body.
    """
    return b'"' + SIZED_BODY_FILL.encode() * (size - 2) + b'"'


def test_body_at_the_limit_is_stored(client, store, published):
    """A body of exactly MAX_BODY_BYTES is accepted, stored and announced."""
    response = post(client, "/acme/pixel", json_body_of_size(main.MAX_BODY_BYTES))
    assert response.status_code == 200
    assert len(store[response.json()["receipt_id"]]["body"]) == main.MAX_BODY_BYTES
    assert len(published) == 1


def test_body_over_the_limit_answers_413_and_stores_nothing(client, store, published, receiver_log):
    """One byte over MAX_BODY_BYTES answers 413, stores and publishes nothing and logs the size, not the body."""
    response = post(client, "/acme/pixel", json_body_of_size(main.MAX_BODY_BYTES + 1))
    assert response.status_code == 413
    assert response.json() == {"detail": f"body must be at most {main.MAX_BODY_BYTES} bytes"}
    assert store == {}
    assert published == []
    [line] = receiver_lines(receiver_log, logging.WARNING)
    assert "status=413 reason=body_too_large project=acme source=pixel" in line
    assert f"body_bytes={main.MAX_BODY_BYTES + 1} max_body_bytes={main.MAX_BODY_BYTES}" in line
    assert SIZED_BODY_FILL not in receiver_log.text


def test_chunked_body_over_the_limit_is_refused_without_reading_it_all(client, store):
    """A body sent without Content-Length answers 413, and read_body stops at the first chunk past the limit."""
    chunk = b"a" * 65536
    total = 10 * main.MAX_BODY_BYTES // len(chunk)
    response = client.post(
        "/acme/pixel",
        content=iter([chunk] * total),
        headers={"Content-Type": "application/json"},
    )
    assert response.status_code == 413
    assert store == {}
    read = []

    async def stream():
        """Yield the chunks, counting each one read."""
        for _ in range(total):
            read.append(1)
            yield chunk

    request = SimpleNamespace(headers={}, stream=stream)
    with pytest.raises(HTTPException) as refused:
        asyncio.run(main.read_body("acme", "pixel", request))
    assert refused.value.status_code == 413
    assert len(read) == main.MAX_BODY_BYTES // len(chunk) + 1


def test_size_is_checked_after_authentication(anonymous, store):
    """An unauthenticated sender gets 401 for an oversized body too: the token is checked before the body."""
    response = post(anonymous, "/acme/pixel", json_body_of_size(main.MAX_BODY_BYTES + 1))
    assert response.status_code == 401


def test_largest_receipt_fits_in_one_dynamodb_item():
    """A receipt with a body of MAX_BODY_BYTES and every field a mark can add stays under DynamoDB's 400 KB item.

    DynamoDB counts an item as the UTF-8 length of every attribute name plus
    its value (a number at most 21 bytes), the smallest record any receipt
    store accepts (Firestore allows 1 MiB), so the limit holds on both clouds.
    """
    longest_slug = "a" * main.SLUG_MAX_LENGTH
    receipt = main.build_receipt(longest_slug, longest_slug, "a" * main.MAX_BODY_BYTES, "a")
    receipt.update(
        processed_at=receipt["received_at"],
        failed_at=receipt["received_at"],
        error_type="E" * 64,
        error_message="m" * 256,
    )
    item = encode(receipt)
    size = sum(len(name.encode()) + len(value["S"].encode()) for name, value in item.items())
    size += len(VERSION) + 21
    assert size < DYNAMODB_ITEM_LIMIT_BYTES


def test_invalid_slug_logs_warning_with_reason(client, store, receiver_log):
    """A 422 for a bad slug logs a WARNING naming the invalid path part."""
    response = post(client, "/Acme/pixel", BODY)
    assert response.status_code == 422
    [line] = receiver_lines(receiver_log, logging.WARNING)
    assert "not a valid slug" in line
    assert "status=422 reason=invalid_slug" in line
    assert "path='/Acme/pixel'" in line
    assert "path.project" in line
    assert f"request_id={response.headers['X-Request-ID']}" in line


def test_invalid_slug_log_escapes_newline_in_path(client, store, receiver_log):
    """A percent-encoded newline in the path never produces a raw newline in the log."""
    response = post(client, "/Acme%0Aforged-line/pixel", BODY)
    assert response.status_code == 422
    [line] = receiver_lines(receiver_log, logging.WARNING)
    assert "\n" not in line
    assert "path='/Acme" in line


def test_publishes_one_message_with_ids_and_no_body(client, store, published):
    """A stored receipt is announced with one message carrying its ids and never the body."""
    response = client.post(
        "/acme/pixel",
        content=json.dumps({"email": "person@example.com"}).encode("utf-8"),
        headers={"X-Request-ID": "req-pub"},
    )
    assert response.status_code == 200
    [data] = published
    assert b"person@example.com" not in data
    message = parse_receipt_message(data)
    document = store[response.json()["receipt_id"]]
    assert message["schema_version"] == 1
    assert message["receipt_id"] == document["receipt_id"]
    assert message["project"] == "acme"
    assert message["source"] == "pixel"
    assert message["dedup_key"] == document["dedup_key"]
    assert message["received_at"] == document["received_at"]
    assert message["request_id"] == "req-pub"


def test_failed_publish_keeps_200_and_receipt(client, store, receiver_log):
    """A failed publish still answers 200, keeps the receipt received and logs an ERROR with ids."""
    main.app.dependency_overrides[main.receipt_publisher] = lambda: fake_publisher(
        [], error=TimeoutError("pubsub unreachable")
    )
    response = client.post(
        "/acme/pixel",
        content=json.dumps({"email": "person@example.com"}).encode("utf-8"),
        headers={"X-Request-ID": "req-nopub"},
    )
    assert response.status_code == 200
    receipt_id = response.json()["receipt_id"]
    assert store[receipt_id]["status"] == "received"
    [record] = [
        record for record in receiver_log.records if record.levelno == logging.ERROR
    ]
    line = receiver_log.handler.format(record)
    assert record.exc_info[0] is TimeoutError
    assert "receipt publish failed" in line
    assert f"check that {FAKE_PUBLISHER_CHECK}" in line
    assert f"topic={FAKE_TOPIC}" in line
    assert f"receipt_id={receipt_id}" in line
    assert "project=acme source=pixel" in line
    assert f"dedup_key={response.json()['dedup_key']}" in line
    assert "error=TimeoutError" in line
    assert "request_id=req-nopub" in line
    assert "person@example.com" not in receiver_log.text
    assert not [line for line in receiver_lines(receiver_log, logging.INFO) if "published" in line]


def test_health_does_not_publish(client, published):
    """GET /health answers 200 without touching Pub/Sub."""
    assert client.get("/health").status_code == 200
    assert published == []


def test_failed_write_logs_error_with_ids(client, receiver_log):
    """A failed receipt store write logs an ERROR with the exception, the ids and what to check."""
    main.app.dependency_overrides[main.receipt_store] = lambda: failing_store(
        RuntimeError("firestore unavailable")
    )
    try:
        response = client.post(
            "/acme/pixel", content=b"{}", headers={"X-Request-ID": "req-503"}
        )
    finally:
        main.app.dependency_overrides.clear()
    assert response.status_code == 503
    [record] = [
        record for record in receiver_log.records if record.levelno == logging.ERROR
    ]
    line = receiver_log.handler.format(record)
    assert record.exc_info[0] is RuntimeError
    assert "receipt store write failed" in line
    assert "check that the in-memory receipt store is reachable" in line
    assert "store='in-memory receipts'" in line
    assert "receipt_id=" in line
    assert "project=acme source=pixel" in line
    assert "error=RuntimeError" in line
    assert "request_id=req-503" in line
    assert "firestore unavailable" in line


def test_response_carries_generated_request_id(client, store):
    """Without an incoming X-Request-ID the response carries a fresh one."""
    first = post(client, "/acme/pixel", BODY).headers["X-Request-ID"]
    second = client.get("/health").headers["X-Request-ID"]
    assert first and second and first != second


@pytest.mark.parametrize("incoming", ["", "has space", "a" * 129, "a/b;c"])
def test_unsafe_incoming_request_id_is_replaced(client, store, incoming):
    """An empty, too long or unsafe X-Request-ID is replaced by a generated one."""
    response = client.get("/health", headers={"X-Request-ID": incoming})
    assert response.headers["X-Request-ID"] != incoming
    assert logs.REQUEST_ID_PATTERN.fullmatch(response.headers["X-Request-ID"])


def test_incoming_request_id_is_echoed(client):
    """A safe incoming X-Request-ID is kept and echoed back."""
    response = client.get("/health", headers={"X-Request-ID": "abc.DEF-1_2"})
    assert response.headers["X-Request-ID"] == "abc.DEF-1_2"


@pytest.mark.skipif(
    not os.environ.get("FIRESTORE_EMULATOR_HOST"), reason="FIRESTORE_EMULATOR_HOST is not set"
)
def test_writes_to_firestore_emulator(client, published):
    """A request through the Firestore adapter lands in the emulator as a received receipt, in a fresh collection deleted afterwards so no reprocessor run of the dev stack ever finds it."""
    collection_name = f"receiver-test-{uuid.uuid4().hex}"
    environ = {**os.environ, "FIRESTORE_COLLECTION": collection_name}
    main.app.dependency_overrides[main.receipt_store] = lambda: firestore_receipt_store(environ)
    response = post(client, "/acme/pixel", BODY)
    assert response.status_code == 200
    receipt_id = response.json()["receipt_id"]
    document = (
        firestore.Client(project=os.environ.get("FIRESTORE_PROJECT_ID", "demo-edarch"))
        .collection(collection_name)
        .document(receipt_id)
    )
    snapshot = document.get()
    document.delete()
    assert snapshot.exists
    assert snapshot.get("dedup_key") == response.json()["dedup_key"]
    assert snapshot.get("status") == "received"
    assert json.loads(snapshot.get("body")) == BODY


@pytest.fixture
def pubsub_topic():
    """Yield the environment of a fresh emulator topic with its own subscription, and a function that pulls its messages.

    The topic is the test's own, so a running processor, which consumes the
    compose subscription, cannot take the message before the test pulls it.
    """
    if not os.environ.get("PUBSUB_EMULATOR_HOST"):
        pytest.skip("PUBSUB_EMULATOR_HOST is not set")
    project = os.environ.get("PUBSUB_PROJECT_ID", "local-project")
    name = f"receiver-test-{uuid.uuid4().hex}"
    publisher = pubsub_v1.PublisherClient()
    subscriber = pubsub_v1.SubscriberClient()
    topic = publisher.topic_path(project, name)
    subscription = subscriber.subscription_path(project, name)
    publisher.create_topic(name=topic)
    subscriber.create_subscription(name=subscription, topic=topic)

    def pull():
        """Pull and acknowledge up to ten messages, waiting at most PULL_TIMEOUT_SECONDS, and return their data."""
        response = subscriber.pull(subscription=subscription, max_messages=10, timeout=PULL_TIMEOUT_SECONDS)
        if response.received_messages:
            subscriber.acknowledge(
                subscription=subscription, ack_ids=[message.ack_id for message in response.received_messages]
            )
        return [message.message.data for message in response.received_messages]

    try:
        yield {"PUBSUB_PROJECT_ID": project, "PUBSUB_TOPIC": name}, pull
    finally:
        subscriber.delete_subscription(subscription=subscription)
        publisher.delete_topic(topic=topic)
        subscriber.close()


def test_publishes_to_pubsub_emulator(client, store, pubsub_topic):
    """A stored receipt reaches the emulator subscription through the Pub/Sub adapter as a receipt message."""
    environ, pull = pubsub_topic
    main.app.dependency_overrides[main.receipt_publisher] = lambda: pubsub_publisher(environ)
    response = post(client, "/acme/pixel", BODY)
    assert response.status_code == 200
    receipt_id = response.json()["receipt_id"]
    [data] = pull()
    message = parse_receipt_message(data)
    assert message["receipt_id"] == receipt_id
    assert message["request_id"] == response.headers["X-Request-ID"]


def test_accepts_each_token_of_a_rotated_secret(client, store):
    """Every non-empty line of the secret is an accepted token, so a token can be rotated."""
    for token in (TOKEN, ROTATED_TOKEN):
        response = client.post(
            "/acme/pixel", content=b"{}", headers={main.TOKEN_HEADER: token}
        )
        assert response.status_code == 200
    assert len(store) == 2


@pytest.mark.parametrize(
    ("path", "token", "reason"),
    [
        ("/acme/pixel", None, "missing_token"),
        ("/acme/pixel", "", "missing_token"),
        ("/acme/pixel", "wrong-token", "invalid_token"),
        ("/acme/pixel", TOKEN + "x", "invalid_token"),
        ("/acme/pixel", TOKEN[:-1], "invalid_token"),
        ("/other/pixel", ROTATED_TOKEN, "invalid_token"),
        ("/unknown/pixel", TOKEN, "unknown_sender"),
        ("/acme/unknown", TOKEN, "unknown_sender"),
        ("/acme/empty", TOKEN, "unknown_sender"),
    ],
)
def test_rejects_unauthenticated_sender_with_401(
    anonymous, store, published, receiver_log, path, token, reason
):
    """A missing or wrong token, or a project and source without a secret, answers 401 and stores nothing."""
    headers = {} if token is None else {main.TOKEN_HEADER: token}
    response = anonymous.post(
        path,
        content=json.dumps({"email": "person@example.com"}).encode("utf-8"),
        headers={**headers, "X-Request-ID": "req-401"},
    )
    assert response.status_code == 401
    assert response.json() == {"detail": "sender not authenticated"}
    assert store == {}
    assert published == []
    [line] = receiver_lines(receiver_log, logging.WARNING)
    project, source = path.strip("/").split("/")
    assert f"status=401 reason={reason} project={project} source={source}" in line
    assert "request_id=req-401" in line
    assert "person@example.com" not in receiver_log.text
    assert "test-token" not in receiver_log.text
    if token:
        assert token not in receiver_log.text


def test_authenticates_before_reading_the_body(anonymous, store):
    """An unauthenticated request with a body that is not JSON answers 401, not 400."""
    response = anonymous.post("/acme/pixel", content=b"not json")
    assert response.status_code == 401
    assert store == {}


def test_invalid_slug_is_rejected_before_reading_the_secret(client, store):
    """A path part that is not a slug answers 422 without asking the secret store."""
    calls = []
    main.app.dependency_overrides[main.token_reader] = lambda: fake_reader(TOKENS, calls=calls)
    assert post(client, "/Acme/pixel", BODY).status_code == 422
    assert calls == []


def test_reads_the_secret_of_the_request_project_and_source(client, store):
    """The token is checked against the secret webhook-token--<project>--<source>."""
    calls = []
    main.app.dependency_overrides[main.token_reader] = lambda: fake_reader(TOKENS, calls=calls)
    assert post(client, "/acme/crm", BODY).status_code == 200
    assert calls == ["webhook-token--acme--crm"]


def test_failed_secret_read_answers_503_and_logs_error(client, store, published, receiver_log):
    """A secret store that cannot be read answers 503, stores nothing and logs an ERROR without the token."""
    main.app.dependency_overrides[main.token_reader] = lambda: fake_reader(
        TOKENS, error=PermissionError("denied")
    )
    response = client.post(
        "/acme/pixel", content=b"{}", headers={"X-Request-ID": "req-store"}
    )
    assert response.status_code == 503
    assert store == {}
    assert published == []
    [record] = [record for record in receiver_log.records if record.levelno == logging.ERROR]
    line = receiver_log.handler.format(record)
    assert record.exc_info[0] is PermissionError
    assert "secret store read failed" in line
    assert "secret_id=webhook-token--acme--pixel project=acme source=pixel" in line
    assert "error=PermissionError" in line
    assert "request_id=req-store" in line
    assert TOKEN not in receiver_log.text


def test_health_needs_no_token(anonymous):
    """GET /health answers 200 without a token."""
    assert anonymous.get("/health").status_code == 200
