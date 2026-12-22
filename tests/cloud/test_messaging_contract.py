"""Contract of the lib.messaging interface: every messaging adapter must pass these tests.

They run against the in-memory broker of tests/support/cloud_fakes.py and
against the Pub/Sub adapter when PUBSUB_EMULATOR_HOST points at a running
Pub/Sub emulator. For Pub/Sub each test creates its own topic and subscription
(ack deadline 10 seconds, no retry policy, so a nack comes back at once) and
deletes them afterwards; that setup is test-only, the adapter never creates
either. The ack test waits longer than the ack deadline on Pub/Sub, so the
emulator run takes about half a minute. They also run against the SNS and
SQS adapter on moto when MOTO_ENDPOINT_URL is set (tests/support/
aws_emulators.py): each test creates its own topic and queue, subscribed with
raw message delivery as infra/aws/messaging.tf does, and deletes them
afterwards. The consumer gets a 4 second lease, a 1 second long poll and no
retry backoff, so a nack comes back at once and the ack test waits past the
lease; its queue has a dead-letter queue and a redrive policy of
SQS_TEST_MAX_RECEIVES receives, as infra/aws/messaging.tf declares with a
higher count, so the redrive test checks that a message nacked that many times
leaves the queue for the dead-letter queue. A backend without a dead-letter
queue in its test setup (the in-memory broker, the Pub/Sub emulator run)
skips that test. A new adapter joins by adding its backend to the messaging
fixture.
"""

import asyncio
import json
import os
import queue
import threading
import uuid
from types import SimpleNamespace

import pytest
from google.cloud import pubsub_v1

from aws_emulators import (
    adapter_environ,
    admin_client,
    emulator_endpoint,
    use_local_credentials,
)
from cloud.aws.messaging import sns_publisher, sqs_consumer
from cloud.gcp.messaging import pubsub_consumer, pubsub_publisher
from cloud_fakes import memory_messaging
from lib.messaging import Delivery

WAIT_SECONDS = 30
PUBSUB_ACK_DEADLINE_SECONDS = 10
SQS_LEASE_SECONDS = 4
SQS_TEST_MAX_RECEIVES = 3


def memory_backend(monkeypatch):
    """Yield the in-memory broker: a publisher, a consumer factory and a consumer of a missing queue."""
    publisher, consumer = memory_messaging()
    yield SimpleNamespace(
        publisher=publisher,
        consumer=consumer,
        missing=memory_messaging(missing=True)[1](1, 1),
        redelivery_window=0.5,
        dead_letter=None,
    )


def pubsub_backend(monkeypatch):
    """Yield the Pub/Sub adapter on a fresh topic and subscription of the emulator, skipping without one."""
    if not os.environ.get("PUBSUB_EMULATOR_HOST"):
        pytest.skip("PUBSUB_EMULATOR_HOST is not set")
    project = os.environ.get("PUBSUB_PROJECT_ID", "local-project")
    name = f"contract-{uuid.uuid4().hex}"
    admin_publisher = pubsub_v1.PublisherClient()
    admin_subscriber = pubsub_v1.SubscriberClient()
    topic = admin_publisher.topic_path(project, name)
    subscription = admin_subscriber.subscription_path(project, name)
    admin_publisher.create_topic(name=topic)
    admin_subscriber.create_subscription(
        name=subscription, topic=topic, ack_deadline_seconds=PUBSUB_ACK_DEADLINE_SECONDS
    )
    environ = {"PUBSUB_PROJECT_ID": project, "PUBSUB_TOPIC": name, "PUBSUB_SUBSCRIPTION": name}
    try:
        yield SimpleNamespace(
            publisher=pubsub_publisher(environ),
            consumer=lambda concurrency, max_outstanding: pubsub_consumer(
                environ, concurrency, max_outstanding
            ),
            missing=pubsub_consumer({**environ, "PUBSUB_SUBSCRIPTION": f"{name}-missing"}, 1, 1),
            redelivery_window=PUBSUB_ACK_DEADLINE_SECONDS + 5,
            dead_letter=None,
        )
    finally:
        admin_subscriber.delete_subscription(subscription=subscription)
        admin_publisher.delete_topic(topic=topic)
        admin_subscriber.close()


def sqs_backend(monkeypatch):
    """Yield the SNS and SQS adapter on a fresh topic and queue of moto, skipping without it."""
    endpoint = emulator_endpoint("MOTO_ENDPOINT_URL")
    use_local_credentials(monkeypatch)
    name = f"contract-{uuid.uuid4().hex}"
    sns = admin_client("sns", endpoint)
    sqs = admin_client("sqs", endpoint)
    topic_arn = sns.create_topic(Name=name)["TopicArn"]
    dead_letter_url = sqs.create_queue(QueueName=f"{name}-dead-letter")["QueueUrl"]
    dead_letter_arn = sqs.get_queue_attributes(
        QueueUrl=dead_letter_url, AttributeNames=["QueueArn"]
    )["Attributes"]["QueueArn"]
    queue_url = sqs.create_queue(
        QueueName=name,
        Attributes={
            "RedrivePolicy": json.dumps(
                {"deadLetterTargetArn": dead_letter_arn, "maxReceiveCount": SQS_TEST_MAX_RECEIVES}
            )
        },
    )["QueueUrl"]
    queue_arn = sqs.get_queue_attributes(QueueUrl=queue_url, AttributeNames=["QueueArn"])[
        "Attributes"
    ]["QueueArn"]

    def dead_lettered():
        """Return the bodies of the messages in the dead-letter queue, as bytes."""
        messages = sqs.receive_message(
            QueueUrl=dead_letter_url, MaxNumberOfMessages=10, WaitTimeSeconds=1
        ).get("Messages", [])
        return [message["Body"].encode("utf-8") for message in messages]

    sns.subscribe(
        TopicArn=topic_arn,
        Protocol="sqs",
        Endpoint=queue_arn,
        Attributes={"RawMessageDelivery": "true"},
    )
    environ = adapter_environ(
        endpoint,
        SNS_TOPIC_ARN=topic_arn,
        SQS_QUEUE_URL=queue_url,
        SQS_WAIT_TIME_SECONDS="1",
        SQS_LEASE_SECONDS=str(SQS_LEASE_SECONDS),
        SQS_RETRY_MIN_BACKOFF_SECONDS="0",
        SQS_RETRY_MAX_BACKOFF_SECONDS="0",
    )
    try:
        yield SimpleNamespace(
            publisher=sns_publisher(environ),
            consumer=lambda concurrency, max_outstanding: sqs_consumer(
                environ, concurrency, max_outstanding
            ),
            missing=sqs_consumer({**environ, "SQS_QUEUE_URL": f"{queue_url}-missing"}, 1, 1),
            redelivery_window=SQS_LEASE_SECONDS + 3,
            dead_letter=SimpleNamespace(max_receives=SQS_TEST_MAX_RECEIVES, data=dead_lettered),
        )
    finally:
        sqs.delete_queue(QueueUrl=queue_url)
        sqs.delete_queue(QueueUrl=dead_letter_url)
        sns.delete_topic(TopicArn=topic_arn)


BACKENDS = {"memory": memory_backend, "pubsub": pubsub_backend, "sqs": sqs_backend}


@pytest.fixture(params=sorted(BACKENDS))
def backend(request, monkeypatch):
    """Yield one messaging backend per adapter."""
    yield from BACKENDS[request.param](monkeypatch)


def publish(backend, data):
    """Publish data and return the message id."""
    return asyncio.run(backend.publisher.publish(data))


def start(consumer, settle):
    """Start consumer with a handler that queues every Delivery and then settles it with settle(delivery)."""
    received = queue.Queue()

    def handle(delivery):
        """Record the delivery, then settle it."""
        received.put(delivery)
        settle(delivery)

    return consumer.start(handle), received


def finish(consumption):
    """Stop the consumption and assert it ends with exit code 0."""
    consumption.stop()
    assert consumption.wait() == 0


def test_published_message_is_delivered_with_its_data_and_id(backend):
    """publish returns the message id, and the consumer delivers a Delivery with that id and the data."""
    message_id = publish(backend, b"payload-1")
    assert isinstance(message_id, str) and message_id
    consumption, received = start(backend.consumer(2, 4), lambda delivery: delivery.ack())
    try:
        delivery = received.get(timeout=WAIT_SECONDS)
    finally:
        finish(consumption)
    assert isinstance(delivery, Delivery)
    assert (delivery.data, delivery.message_id) == (b"payload-1", message_id)


def test_nacked_message_is_delivered_again(backend):
    """A nacked message comes back with the same data and id; once acked it stops."""
    message_id = publish(backend, b"payload-nack")
    seen = []

    def settle(delivery):
        """Nack the first delivery, ack the next."""
        seen.append(delivery.message_id)
        (delivery.nack if len(seen) == 1 else delivery.ack)()

    consumption, received = start(backend.consumer(1, 1), settle)
    try:
        first = received.get(timeout=WAIT_SECONDS)
        second = received.get(timeout=WAIT_SECONDS)
    finally:
        finish(consumption)
    assert (first.message_id, second.message_id) == (message_id, message_id)
    assert first.data == second.data == b"payload-nack"


def test_acked_message_is_not_delivered_again(backend):
    """After an ack the message never comes back, even to a new consumer past the redelivery window."""
    message_id = publish(backend, b"payload-ack")
    consumption, received = start(backend.consumer(1, 1), lambda delivery: delivery.ack())
    try:
        assert received.get(timeout=WAIT_SECONDS).message_id == message_id
    finally:
        finish(consumption)
    consumption, received = start(backend.consumer(1, 1), lambda delivery: delivery.ack())
    try:
        with pytest.raises(queue.Empty):
            received.get(timeout=backend.redelivery_window)
    finally:
        finish(consumption)


def test_at_most_concurrency_handlers_run_at_once(backend):
    """With more messages than workers, at most concurrency handlers run together, and every message is handled."""
    ids = {publish(backend, f"payload-{index}".encode()) for index in range(6)}
    gate = threading.Semaphore(0)
    changed = threading.Condition()
    state = {"running": 0, "peak": 0, "done": set()}

    def settle(delivery):
        """Count this handler as running, wait for the gate, then ack."""
        with changed:
            state["running"] += 1
            state["peak"] = max(state["peak"], state["running"])
            changed.notify_all()
        assert gate.acquire(timeout=WAIT_SECONDS)
        with changed:
            state["running"] -= 1
            state["done"].add(delivery.message_id)
            changed.notify_all()
        delivery.ack()

    consumption, _ = start(backend.consumer(2, 4), settle)
    try:
        with changed:
            assert changed.wait_for(lambda: state["running"] == 2, timeout=WAIT_SECONDS), state
        for _ in range(6):
            gate.release()
        with changed:
            assert changed.wait_for(lambda: state["done"] == ids, timeout=WAIT_SECONDS), state
    finally:
        for _ in range(6):
            gate.release()
        finish(consumption)
    assert state["peak"] == 2


def test_stop_lets_a_running_handler_finish_before_wait_returns(backend):
    """stop ends the loop, but a handler already running completes and settles before wait returns 0."""
    publish(backend, b"payload-stop")
    started = threading.Event()
    release = threading.Event()
    finished = []

    def settle(delivery):
        """Signal the start, wait to be released, then ack."""
        started.set()
        assert release.wait(timeout=WAIT_SECONDS)
        delivery.ack()
        finished.append(delivery.message_id)

    consumption, _ = start(backend.consumer(1, 1), settle)
    assert started.wait(timeout=WAIT_SECONDS)
    stopper = threading.Thread(target=consumption.stop)
    stopper.start()
    release.set()
    stopper.join(timeout=WAIT_SECONDS)
    assert consumption.wait() == 0
    assert len(finished) == 1


def test_missing_queue_ends_wait_with_one(backend):
    """A consumer of a queue that does not exist ends with exit code 1 instead of creating it."""
    consumption = backend.missing.start(lambda delivery: delivery.ack())
    assert consumption.wait() == 1


def test_message_nacked_past_the_max_receives_moves_to_the_dead_letter_queue(backend):
    """A message nacked on every delivery is delivered max_receives times, then leaves the queue for the dead-letter queue."""
    if backend.dead_letter is None:
        pytest.skip("this backend's test setup has no dead-letter queue")
    message_id = publish(backend, b"payload-poison")
    consumption, received = start(backend.consumer(1, 1), lambda delivery: delivery.nack())
    try:
        deliveries = [received.get(timeout=WAIT_SECONDS) for _ in range(backend.dead_letter.max_receives)]
        with pytest.raises(queue.Empty):
            received.get(timeout=backend.redelivery_window)
    finally:
        finish(consumption)
    assert {delivery.message_id for delivery in deliveries} == {message_id}
    assert backend.dead_letter.data() == [b"payload-poison"]
