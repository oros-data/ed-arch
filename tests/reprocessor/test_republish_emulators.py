"""The reprocessor against the emulators of both clouds, through the real adapters.

The gcp backend runs only when FIRESTORE_EMULATOR_HOST and PUBSUB_EMULATOR_HOST
are both set: each test writes to a fresh Firestore collection, keeps its
checkpoints in a fresh document and publishes to a fresh topic with its own
subscription. The aws backend runs only when MOTO_ENDPOINT_URL is set: each
test creates a receipts table with the index of infra/aws/dynamodb.tf, a
checkpoint table, a topic and a queue subscribed to it in moto. That setup
is test-only (the reprocessor creates none of it) and is deleted afterwards,
so a test never sees another run's receipts or messages.
"""

import asyncio
import dataclasses
import json
import os
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from google.cloud import firestore, pubsub_v1

from aws_emulators import adapter_environ, admin_client, emulator_endpoint, use_local_credentials
from cloud.aws.messaging import sns_publisher
from cloud.aws.receipts import dynamodb_receipt_store
from cloud.gcp.messaging import pubsub_publisher
from cloud.gcp.receipts import firestore_receipt_store
from lib.messages import parse_receipt_message
from receipt_index import INDEX_ATTRIBUTES
from reprocessor import republish
from reprocessor.checkpoints import dynamodb_checkpoint_store, firestore_checkpoint_store

PULL_TIMEOUT_SECONDS = 10


def gcp_backend():
    """Yield the Firestore receipt and checkpoint stores, a Pub/Sub publisher and a function that pulls its messages, on fresh resources."""
    if not (os.environ.get("FIRESTORE_EMULATOR_HOST") and os.environ.get("PUBSUB_EMULATOR_HOST")):
        pytest.skip("FIRESTORE_EMULATOR_HOST and PUBSUB_EMULATOR_HOST are not both set")
    project = os.environ.get("PUBSUB_PROJECT_ID", "local-project")
    name = f"reprocessor-{uuid.uuid4().hex}"
    admin_publisher = pubsub_v1.PublisherClient()
    subscriber = pubsub_v1.SubscriberClient()
    topic = admin_publisher.topic_path(project, name)
    subscription = subscriber.subscription_path(project, name)
    admin_publisher.create_topic(name=topic)
    subscriber.create_subscription(name=subscription, topic=topic)
    environ = {**os.environ, "FIRESTORE_COLLECTION": name, "FIRESTORE_CHECKPOINT_DOCUMENT": f"{name}-checkpoints/checkpoints"}

    def pull(expected):
        """Pull and ack until expected messages arrived or the timeout passed, and return them parsed."""
        messages = []
        deadline = datetime.now(UTC) + timedelta(seconds=PULL_TIMEOUT_SECONDS)
        while len(messages) < expected and datetime.now(UTC) < deadline:
            response = subscriber.pull(subscription=subscription, max_messages=10, timeout=PULL_TIMEOUT_SECONDS)
            if response.received_messages:
                subscriber.acknowledge(
                    subscription=subscription, ack_ids=[message.ack_id for message in response.received_messages]
                )
            messages.extend(parse_receipt_message(message.message.data) for message in response.received_messages)
        return messages

    try:
        yield (
            firestore_receipt_store(environ),
            pubsub_publisher({"PUBSUB_PROJECT_ID": project, "PUBSUB_TOPIC": name}),
            firestore_checkpoint_store(environ),
            pull,
        )
    finally:
        firestore.Client(project=environ.get("FIRESTORE_PROJECT_ID", "demo-edarch")).collection(
            f"{name}-checkpoints"
        ).document("checkpoints").delete()
        subscriber.delete_subscription(subscription=subscription)
        admin_publisher.delete_topic(topic=topic)
        subscriber.close()


def aws_backend(monkeypatch):
    """Yield the DynamoDB receipt and checkpoint stores, an SNS publisher and a function that receives from a subscribed SQS queue, on fresh resources in moto."""
    endpoint = emulator_endpoint("MOTO_ENDPOINT_URL")
    use_local_credentials(monkeypatch)
    name = f"reprocessor-{uuid.uuid4().hex}"
    dynamodb, sns, sqs = (admin_client(service, endpoint) for service in ("dynamodb", "sns", "sqs"))
    dynamodb.create_table(
        TableName=name,
        KeySchema=[{"AttributeName": "receipt_id", "KeyType": "HASH"}],
        AttributeDefinitions=[
            {"AttributeName": field, "AttributeType": "S"} for field in ("receipt_id", "status", "received_at")
        ],
        GlobalSecondaryIndexes=[
            {
                "IndexName": "status-received_at",
                "KeySchema": [
                    {"AttributeName": "status", "KeyType": "HASH"},
                    {"AttributeName": "received_at", "KeyType": "RANGE"},
                ],
                "Projection": {"ProjectionType": "INCLUDE", "NonKeyAttributes": INDEX_ATTRIBUTES},
            }
        ],
        BillingMode="PAY_PER_REQUEST",
    )
    dynamodb.create_table(
        TableName=f"{name}-checkpoints",
        KeySchema=[{"AttributeName": "checkpoint_id", "KeyType": "HASH"}],
        AttributeDefinitions=[{"AttributeName": "checkpoint_id", "AttributeType": "S"}],
        BillingMode="PAY_PER_REQUEST",
    )
    topic_arn = sns.create_topic(Name=name)["TopicArn"]
    queue_url = sqs.create_queue(QueueName=name)["QueueUrl"]
    queue_arn = sqs.get_queue_attributes(QueueUrl=queue_url, AttributeNames=["QueueArn"])["Attributes"]["QueueArn"]
    sns.subscribe(TopicArn=topic_arn, Protocol="sqs", Endpoint=queue_arn, Attributes={"RawMessageDelivery": "true"})
    environ = adapter_environ(
        endpoint, DYNAMODB_TABLE=name, DYNAMODB_CHECKPOINT_TABLE=f"{name}-checkpoints", SNS_TOPIC_ARN=topic_arn
    )

    def pull(expected):
        """Receive and delete until expected messages arrived or the timeout passed, and return them parsed."""
        messages = []
        deadline = datetime.now(UTC) + timedelta(seconds=PULL_TIMEOUT_SECONDS)
        while len(messages) < expected and datetime.now(UTC) < deadline:
            response = sqs.receive_message(QueueUrl=queue_url, MaxNumberOfMessages=10, WaitTimeSeconds=1)
            for message in response.get("Messages", []):
                sqs.delete_message(QueueUrl=queue_url, ReceiptHandle=message["ReceiptHandle"])
                messages.append(parse_receipt_message(message["Body"].encode("utf-8")))
        return messages

    try:
        yield dynamodb_receipt_store(environ), sns_publisher(environ), dynamodb_checkpoint_store(environ), pull
    finally:
        dynamodb.delete_table(TableName=name)
        dynamodb.delete_table(TableName=f"{name}-checkpoints")
        sqs.delete_queue(QueueUrl=queue_url)
        sns.delete_topic(TopicArn=topic_arn)


@pytest.fixture(params=["gcp", "aws"])
def backends(request, monkeypatch):
    """Yield the receipt store, publisher, checkpoint store, a function that pulls the published messages and one that creates receipts, on one cloud's emulators."""
    backend = gcp_backend() if request.param == "gcp" else aws_backend(monkeypatch)
    receipts, publisher, checkpoints, pull = next(backend)
    loop = asyncio.new_event_loop()

    def create(**fields):
        """Create one receipt as the receiver does, on the test's event loop, with fields over the defaults, and return it."""
        receipt = {
            "receipt_id": str(uuid.uuid4()),
            "project": "acme",
            "source": "pixel",
            "received_at": datetime.now(UTC) - timedelta(hours=1),
            "body": '{"a":1}',
            "dedup_key": "ab" * 32,
            "status": "received",
            **fields,
        }
        loop.run_until_complete(receipts.create(receipt))
        return receipt

    try:
        yield receipts, publisher, checkpoints, pull, create
    finally:
        loop.close()
        backend.close()


def run(receipts, publisher, checkpoints, **overrides):
    """Run one reprocessing pass with the default settings and overrides, pacing off, and return its Summary."""
    settings = dataclasses.replace(republish.load_settings({"REPROCESSOR_MAX_PER_SECOND": "0"}), **overrides)
    publish, close = republish.run_publishes()
    try:
        return republish.reprocess(receipts, publisher, checkpoints, settings, "emulator-run", publish)
    finally:
        close()


def test_republishes_stuck_and_failed_receipts_and_leaves_the_others(backends):
    """Old received and failed receipts are published to the topic and moved to received; recent and processed ones are not."""
    receipts, publisher, checkpoints, pull, create = backends
    stuck = create()
    broken = create(received_at=datetime.now(UTC) - timedelta(hours=2))
    receipts.mark_failed(broken["receipt_id"], "DataError", "fixed reason", datetime.now(UTC))
    recent = create(received_at=datetime.now(UTC))
    done = create()
    receipts.mark_processed(done["receipt_id"], receipts.read(done["receipt_id"]).version, datetime.now(UTC))
    other_project = create(project="other")

    summary = run(receipts, publisher, checkpoints, projects=("acme",))

    assert summary.selected == {"received": 1, "failed": 1}
    assert (summary.outcomes["republished"], summary.stopped, summary.exit_code) == (2, "done", 0)
    messages = pull(2)
    assert sorted(message["receipt_id"] for message in messages) == sorted(
        [stuck["receipt_id"], broken["receipt_id"]]
    )
    assert all(message["request_id"] == "emulator-run" for message in messages)
    for item in (stuck, broken):
        fields = receipts.read(item["receipt_id"]).fields
        assert (fields["status"], fields["republish_count"]) == ("received", 1)
        assert fields["republished_at"].utcoffset() == timedelta(0)
    assert receipts.read(broken["receipt_id"]).fields["error_type"] == "DataError"
    for item in (recent, other_project):
        assert "republish_count" not in receipts.read(item["receipt_id"]).fields
    assert receipts.read(done["receipt_id"]).fields["status"] == "processed"


def test_dry_run_writes_and_publishes_nothing(backends):
    """A dry run on the emulators counts the receipts and changes no document and publishes no message."""
    receipts, publisher, checkpoints, pull, create = backends
    item = create()
    before = receipts.read(item["receipt_id"])
    summary = run(receipts, publisher, checkpoints, dry_run=True)
    assert summary.outcomes["would_republish"] == 1
    assert receipts.read(item["receipt_id"]) == before
    assert pull(1) == []


def test_pages_through_more_receipts_than_a_page(backends):
    """With a page smaller than the selection every receipt is published exactly once."""
    receipts, publisher, checkpoints, pull, create = backends
    created = [create() for _ in range(5)]
    summary = run(receipts, publisher, checkpoints, page_size=2, statuses=("received",))
    assert summary.outcomes["republished"] == 5
    assert sorted(message["receipt_id"] for message in pull(5)) == sorted(item["receipt_id"] for item in created)


def test_a_run_stopped_by_max_count_is_continued_by_the_next_from_its_checkpoint(backends):
    """Runs that each stop after two receipts publish every receipt once over the runs, and the last clears the checkpoint."""
    receipts, publisher, checkpoints, pull, create = backends
    moment = datetime.now(UTC) - timedelta(hours=1)
    created = [create(received_at=moment) for _ in range(3)] + [create(received_at=moment + timedelta(seconds=1)) for _ in range(2)]
    stops = [run(receipts, publisher, checkpoints, statuses=("received",), max_count=2, page_size=2).stopped for _ in range(3)]
    assert stops == ["max_count", "max_count", "done"]
    messages = pull(5)
    assert sorted(message["receipt_id"] for message in messages) == sorted(item["receipt_id"] for item in created)
    assert all(receipts.read(item["receipt_id"]).fields["republish_count"] == 1 for item in created)
    [selection] = republish.selections(dataclasses.replace(republish.load_settings({}), statuses=("received",)))
    assert checkpoints.read(selection.checkpoint_id) is None


def test_exhausted_receipts_are_marked_dead_and_republished_only_when_asked(backends):
    """A failed receipt past its attempts is marked dead, left out of the default run, and republished by a run that asks for dead receipts."""
    receipts, publisher, checkpoints, pull, create = backends
    item = create()
    receipts.mark_failed(item["receipt_id"], "DataError", "fixed reason", datetime.now(UTC))
    summary = run(receipts, publisher, checkpoints, max_republishes=1, min_age_seconds=0)
    assert summary.outcomes["republished"] == 1
    receipts.mark_failed(item["receipt_id"], "DataError", "fixed reason", datetime.now(UTC))
    summary = run(receipts, publisher, checkpoints, max_republishes=1, min_age_seconds=0)
    assert summary.outcomes["dead_exhausted"] == 1
    assert receipts.read(item["receipt_id"]).fields["status"] == "dead"
    assert run(receipts, publisher, checkpoints, min_age_seconds=0).selected == {"received": 0, "failed": 0}
    summary = run(receipts, publisher, checkpoints, statuses=("dead",), min_age_seconds=0)
    assert summary.outcomes["republished"] == 1
    fields = receipts.read(item["receipt_id"]).fields
    assert (fields["status"], fields["republish_count"], fields["dead_reason"]) == ("received", 2, "exhausted")
    assert len(pull(2)) == 2
