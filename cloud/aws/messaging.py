"""SNS and SQS adapter of the lib.messaging interface: an SNS topic for publishing and an SQS queue subscribed to it for consuming.

sns_publisher(environ) reads SNS_TOPIC_ARN (required) and
SNS_PUBLISH_TIMEOUT_SECONDS (default 5). sqs_consumer(environ, concurrency,
max_outstanding) reads SQS_QUEUE_URL (required), SQS_WAIT_TIME_SECONDS
(long poll, default 10, 0 to 20), SQS_LEASE_SECONDS (default 60),
SQS_RETRY_MIN_BACKOFF_SECONDS (default 10), SQS_RETRY_MAX_BACKOFF_SECONDS
(default 600) and SQS_TIMEOUT_SECONDS (default 5). Both read the region and
endpoint settings of cloud.aws.clients and create their clients on first use.

The queue is subscribed to the topic with raw message delivery, so a message
body is the published data as is. SNS and SQS each give a message their own
id and raw delivery drops SNS's, so publish gives every message an id of its
own (a UUID) in the message_id message attribute, returns it, and the consumer
hands it on as Delivery.message_id: the receiver's and the processor's log
lines name the same id. A message without that attribute (sent to the queue
by hand) is delivered with its SQS MessageId.

The consumer long polls the queue on one thread, receiving at most 10
messages per call and never more than leave max_outstanding received and not
yet settled, and runs the handler on a pool of concurrency worker threads.
Every message is received with a visibility timeout of SQS_LEASE_SECONDS, its
lease, and a lease thread extends the lease of every unsettled message every
third of it, so a message waiting for a worker or for the processor's pacing
is not delivered twice; after MAX_LEASE_SECONDS a message is no longer
extended, as the Pub/Sub client's maximum lease. ack deletes the message.
nack sets its visibility timeout to the retry backoff, which reproduces the
exponential retry policy of the Pub/Sub subscription (docs/local-stack.md "Pub/Sub (message queue)"):
SQS_RETRY_MIN_BACKOFF_SECONDS doubled for every earlier receive of the message
(its ApproximateReceiveCount), at most SQS_RETRY_MAX_BACKOFF_SECONDS. A
failed ack or nack is logged and not raised: the message comes back when its
lease ends and is handled again, which processing tolerates. A handler that
returns without settling leaves the message to come back when its lease ends.

The consumer only receives from an existing queue; it never creates or
changes one. Stopping ends the long poll loop once its current call returns
(at most SQS_WAIT_TIME_SECONDS): handlers already running finish, and messages
received but not started are made visible again at once.
"""

import asyncio
import logging
import threading
import time
import uuid
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from botocore.exceptions import ClientError

from cloud.aws.clients import aws_client, describe, region
from cloud.lazy import lazily
from cloud.settings import non_negative_float, required, whole_number
from lib.messaging import Consumer, Consumption, Delivery, Handler, Publisher

DEFAULT_PUBLISH_TIMEOUT_SECONDS = "5"
DEFAULT_TIMEOUT_SECONDS = "5"
DEFAULT_WAIT_TIME_SECONDS = "10"
DEFAULT_LEASE_SECONDS = "60"
DEFAULT_RETRY_MIN_BACKOFF_SECONDS = "10"
DEFAULT_RETRY_MAX_BACKOFF_SECONDS = "600"
MAX_WAIT_TIME_SECONDS = 20
MAX_VISIBILITY_SECONDS = 43200
MAX_BACKOFF_SECONDS = 600
MAX_LEASE_SECONDS = 3600
MAX_MESSAGES_PER_CALL = 10
MESSAGE_ID_ATTRIBUTE = "message_id"
RECEIVE_COUNT = "ApproximateReceiveCount"
MISSING_QUEUE_CODES = frozenset({"AWS.SimpleQueueService.NonExistentQueue", "QueueDoesNotExist"})
WORKER_THREAD_PREFIX = "processor"

logger = logging.getLogger(__name__)


def sns_publisher(environ: Mapping[str, str], client_factory=aws_client) -> Publisher:
    """Return the publisher to the configured SNS topic, raising ValueError when a setting is invalid or missing."""
    topic_arn = required(environ, "SNS_TOPIC_ARN", "the ARN of the topic receipt messages are published to")
    timeout = non_negative_float(environ, "SNS_PUBLISH_TIMEOUT_SECONDS", DEFAULT_PUBLISH_TIMEOUT_SECONDS)
    region(environ)
    client = lazily(lambda: client_factory("sns", environ, timeout))

    def send(message: str, message_id: str) -> None:
        """Publish message to the topic with message_id as its message_id attribute."""
        client().publish(
            TopicArn=topic_arn,
            Message=message,
            MessageAttributes={
                MESSAGE_ID_ATTRIBUTE: {"DataType": "String", "StringValue": message_id}
            },
        )

    async def publish(data: bytes) -> str:
        """Publish data as UTF-8 text with a new message id and return that id once SNS accepted it."""
        message = data.decode("utf-8")
        message_id = str(uuid.uuid4())
        await asyncio.wait_for(asyncio.to_thread(send, message, message_id), timeout=timeout)
        return message_id

    return Publisher(
        publish=publish,
        topic=topic_arn,
        check=(
            f"{describe(environ, 'sns')}, that topic {topic_arn} exists and that it answers "
            f"within SNS_PUBLISH_TIMEOUT_SECONDS={timeout}"
        ),
    )


def retry_backoff_seconds(receive_count: int, minimum: int, maximum: int) -> int:
    """Return the visibility timeout of a nacked message: minimum doubled for each earlier receive, at most maximum."""
    return min(minimum * 2 ** min(max(receive_count - 1, 0), 32), maximum)


def message_id_of(message: Mapping[str, Any]) -> str:
    """Return the message_id attribute publish set, or the SQS MessageId when the message has none."""
    attribute = message.get("MessageAttributes", {}).get(MESSAGE_ID_ATTRIBUTE, {})
    return attribute.get("StringValue") or message["MessageId"]


def receive_count_of(message: Mapping[str, Any]) -> int:
    """Return how many times SQS has delivered the message, this delivery included."""
    try:
        return max(int(message.get("Attributes", {}).get(RECEIVE_COUNT, "1")), 1)
    except ValueError:
        return 1


def missing_queue(error: Exception) -> bool:
    """Return whether an SQS error says the queue does not exist."""
    return isinstance(error, ClientError) and (
        error.response.get("Error", {}).get("Code") in MISSING_QUEUE_CODES
        or error.response.get("Error", {}).get("QueryErrorCode") in MISSING_QUEUE_CODES
    )


def sqs_consumer(
    environ: Mapping[str, str],
    concurrency: int,
    max_outstanding: int,
    client_factory=aws_client,
) -> Consumer:
    """Return the consumer of the configured queue with the given bounds; the queue is never created or changed here."""
    queue_url = required(
        environ, "SQS_QUEUE_URL", "the URL of the queue subscribed to the receipts topic"
    )
    wait_seconds = whole_number(
        environ, "SQS_WAIT_TIME_SECONDS", DEFAULT_WAIT_TIME_SECONDS, 0, MAX_WAIT_TIME_SECONDS
    )
    lease_seconds = whole_number(
        environ, "SQS_LEASE_SECONDS", DEFAULT_LEASE_SECONDS, 3, MAX_VISIBILITY_SECONDS
    )
    min_backoff = whole_number(
        environ,
        "SQS_RETRY_MIN_BACKOFF_SECONDS",
        DEFAULT_RETRY_MIN_BACKOFF_SECONDS,
        0,
        MAX_BACKOFF_SECONDS,
    )
    max_backoff = whole_number(
        environ,
        "SQS_RETRY_MAX_BACKOFF_SECONDS",
        DEFAULT_RETRY_MAX_BACKOFF_SECONDS,
        0,
        MAX_BACKOFF_SECONDS,
    )
    if max_backoff < min_backoff:
        raise ValueError(
            f"SQS_RETRY_MAX_BACKOFF_SECONDS={max_backoff} is below "
            f"SQS_RETRY_MIN_BACKOFF_SECONDS={min_backoff}; raise the maximum"
        )
    timeout = non_negative_float(environ, "SQS_TIMEOUT_SECONDS", DEFAULT_TIMEOUT_SECONDS)
    check = describe(environ, "sqs")

    def start(handle: Handler) -> Consumption:
        """Open the clients and start the long poll, lease and worker threads, returning their stop and wait functions."""
        receiver = client_factory("sqs", environ, wait_seconds + timeout, 1)
        settler = client_factory("sqs", environ, timeout, concurrency + 2)
        executor = ThreadPoolExecutor(max_workers=concurrency, thread_name_prefix=WORKER_THREAD_PREFIX)
        changed = threading.Condition()
        held: dict[str, float] = {}
        extending: set[str] = set()
        state = {"stopping": False, "exit_code": 0}
        lease_stop = threading.Event()

        def settle(handle_id: str, message_id: str, action: str, call) -> None:
            """Stop leasing the message, wait for a lease extension of it in flight, then make the settling call, logging a failure."""
            with changed:
                held.pop(handle_id, None)
                changed.notify_all()
                changed.wait_for(lambda: handle_id not in extending)
            try:
                call()
            except Exception as error:
                logger.warning(
                    "message %s failed, it comes back when its lease ends and is handled again: "
                    "check that %s and that queue %s exists message_id=%s error=%s",
                    action,
                    check,
                    queue_url,
                    message_id,
                    type(error).__name__,
                )

        def as_delivery(message: Mapping[str, Any]) -> Delivery:
            """Return the Delivery of one SQS message: ack deletes it, nack makes it visible after the retry backoff."""
            handle_id = message["ReceiptHandle"]
            message_id = message_id_of(message)
            backoff = retry_backoff_seconds(receive_count_of(message), min_backoff, max_backoff)
            lock = threading.Lock()
            settled = []

            def once(action: str, call) -> None:
                """Settle the message the first time ack or nack is called."""
                with lock:
                    if settled:
                        return
                    settled.append(action)
                settle(handle_id, message_id, action, call)

            def ack() -> None:
                """Delete the message from the queue."""
                once(
                    "delete",
                    lambda: settler.delete_message(QueueUrl=queue_url, ReceiptHandle=handle_id),
                )

            def nack() -> None:
                """Make the message visible again after the retry backoff."""
                once(
                    "visibility change",
                    lambda: settler.change_message_visibility(
                        QueueUrl=queue_url, ReceiptHandle=handle_id, VisibilityTimeout=backoff
                    ),
                )

            return Delivery(
                data=message["Body"].encode("utf-8"), message_id=message_id, ack=ack, nack=nack
            )

        def release(message: Mapping[str, Any]) -> None:
            """Make a received message that was not started visible again at once."""
            handle_id = message["ReceiptHandle"]
            settle(
                handle_id,
                message_id_of(message),
                "release",
                lambda: settler.change_message_visibility(
                    QueueUrl=queue_url, ReceiptHandle=handle_id, VisibilityTimeout=0
                ),
            )

        def run(message: Mapping[str, Any]) -> None:
            """Hand one message to handle as a Delivery, or release it when the consumer is stopping."""
            if state["stopping"]:
                release(message)
                return
            try:
                handle(as_delivery(message))
            except Exception as error:
                logger.error(
                    "message handler raised, message left to come back when its lease ends "
                    "message_id=%s error=%s",
                    message_id_of(message),
                    type(error).__name__,
                    exc_info=error,
                )
            finally:
                with changed:
                    held.pop(message["ReceiptHandle"], None)
                    changed.notify_all()

        def extend_leases() -> None:
            """Every third of the lease, extend the lease of every unsettled message held for less than MAX_LEASE_SECONDS."""
            while not lease_stop.wait(lease_seconds / 3):
                now = time.monotonic()
                with changed:
                    due = [
                        handle_id
                        for handle_id, received in held.items()
                        if now - received < MAX_LEASE_SECONDS
                    ]
                    extending.update(due)
                try:
                    for first in range(0, len(due), MAX_MESSAGES_PER_CALL):
                        batch = due[first : first + MAX_MESSAGES_PER_CALL]
                        result = settler.change_message_visibility_batch(
                            QueueUrl=queue_url,
                            Entries=[
                                {
                                    "Id": str(index),
                                    "ReceiptHandle": handle_id,
                                    "VisibilityTimeout": lease_seconds,
                                }
                                for index, handle_id in enumerate(batch)
                            ],
                        )
                        if result.get("Failed"):
                            logger.warning(
                                "lease extension refused for some messages, they may be delivered "
                                "again while still handled queue=%s refused=%d codes=%s",
                                queue_url,
                                len(result["Failed"]),
                                ",".join(sorted({entry.get("Code", "") for entry in result["Failed"]})),
                            )
                except Exception as error:
                    logger.warning(
                        "lease extension failed, held messages may be delivered again while still "
                        "handled: check that %s queue=%s held=%d error=%s",
                        check,
                        queue_url,
                        len(due),
                        type(error).__name__,
                    )
                finally:
                    with changed:
                        extending.clear()
                        changed.notify_all()

        def poll() -> None:
            """Long poll the queue while there is room under max_outstanding, until stopped or the queue fails."""
            try:
                while True:
                    with changed:
                        changed.wait_for(
                            lambda: state["stopping"] or len(held) < max_outstanding
                        )
                        if state["stopping"]:
                            return
                        room = min(MAX_MESSAGES_PER_CALL, max_outstanding - len(held))
                    messages = receiver.receive_message(
                        QueueUrl=queue_url,
                        MaxNumberOfMessages=room,
                        WaitTimeSeconds=wait_seconds,
                        VisibilityTimeout=lease_seconds,
                        MessageSystemAttributeNames=[RECEIVE_COUNT],
                        MessageAttributeNames=[MESSAGE_ID_ATTRIBUTE],
                    ).get("Messages", [])
                    received = time.monotonic()
                    with changed:
                        for message in messages:
                            held[message["ReceiptHandle"]] = received
                    for message in messages:
                        executor.submit(run, message)
            except Exception as error:
                state["exit_code"] = 1
                if missing_queue(error):
                    logger.error(
                        "queue not found, exiting: the processor does not create it; check that "
                        "moto/bootstrap.py (locally) or the infrastructure as code (in production) "
                        "created it and that SQS_QUEUE_URL names it queue=%s error=%s",
                        queue_url,
                        type(error).__name__,
                    )
                else:
                    logger.error(
                        "long poll stopped with an error, exiting: check that %s and that the "
                        "queue exists queue=%s error=%s",
                        check,
                        queue_url,
                        type(error).__name__,
                        exc_info=error,
                    )
                stop()

        def stop() -> None:
            """Stop receiving; running handlers finish and messages not started are released."""
            with changed:
                state["stopping"] = True
                changed.notify_all()

        poller = threading.Thread(target=poll, name="sqs-poll", daemon=True)
        leaser = threading.Thread(target=extend_leases, name="sqs-lease", daemon=True)
        poller.start()
        leaser.start()

        def wait() -> int:
            """Wait for the long poll to end and the started handlers to finish, then close the clients and return the exit code."""
            poller.join()
            executor.shutdown(wait=True)
            lease_stop.set()
            leaser.join()
            receiver.close()
            settler.close()
            if state["exit_code"] == 0:
                logger.info("stopped pulling messages queue=%s", queue_url)
            return state["exit_code"]

        return Consumption(stop=stop, wait=wait)

    return Consumer(start=start, queue=queue_url)
