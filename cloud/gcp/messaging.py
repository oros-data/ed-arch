"""Pub/Sub adapter of the lib.messaging interface: a topic for publishing and a streaming pull subscription for consuming.

pubsub_publisher(environ) reads PUBSUB_PROJECT_ID (default local-project),
PUBSUB_TOPIC (default events) and PUBSUB_PUBLISH_TIMEOUT_SECONDS (default 5).
pubsub_consumer(environ, concurrency, max_outstanding) reads PUBSUB_PROJECT_ID
and PUBSUB_SUBSCRIPTION (default processer). Both clients read
PUBSUB_EMULATOR_HOST themselves to target the local emulator, and are created
on first use.

The consumer uses a streaming pull so the pace is set by the consumer and not
by the publisher: a thread pool of concurrency workers runs the handler, and
the subscriber flow control caps the leased, unsettled messages at
max_outstanding. It only subscribes to an existing subscription; it never
creates or changes one. The subscription and its exponential retry policy,
which spaces the redeliveries of a nacked message, are created by
pubsub/entrypoint.sh locally and by infrastructure as code in production.
Stopping cancels the streaming pull: callbacks already running finish first,
and leased messages not yet started are released for redelivery.
"""

import asyncio
import logging
import os
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from google.api_core.exceptions import NotFound
from google.cloud import pubsub_v1
from google.cloud.pubsub_v1 import types
from google.cloud.pubsub_v1.subscriber.scheduler import ThreadScheduler

from cloud.lazy import lazily
from cloud.settings import non_negative_float
from lib.messaging import Consumer, Consumption, Delivery, Handler, Publisher

DEFAULT_PROJECT_ID = "local-project"
DEFAULT_TOPIC = "events"
DEFAULT_SUBSCRIPTION = "processer"
DEFAULT_PUBLISH_TIMEOUT_SECONDS = "5"
WORKER_THREAD_PREFIX = "processor"

logger = logging.getLogger(__name__)


def pubsub_publisher(
    environ: Mapping[str, str], client_factory=pubsub_v1.PublisherClient
) -> Publisher:
    """Return the publisher to the configured topic, raising ValueError when a setting is invalid."""
    project_id = environ.get("PUBSUB_PROJECT_ID", DEFAULT_PROJECT_ID)
    topic = environ.get("PUBSUB_TOPIC", DEFAULT_TOPIC)
    timeout = non_negative_float(
        environ, "PUBSUB_PUBLISH_TIMEOUT_SECONDS", DEFAULT_PUBLISH_TIMEOUT_SECONDS
    )
    topic_path = pubsub_v1.PublisherClient.topic_path(project_id, topic)

    client = lazily(client_factory)

    async def publish(data: bytes) -> str:
        """Publish data to the topic and return the message id once Pub/Sub accepted it."""
        future = client().publish(topic_path, data, timeout=timeout)
        return await asyncio.wait_for(asyncio.wrap_future(future), timeout=timeout)

    return Publisher(
        publish=publish,
        topic=topic_path,
        check=(
            f"Pub/Sub is reachable at PUBSUB_EMULATOR_HOST="
            f"{os.environ.get('PUBSUB_EMULATOR_HOST', '')} (empty means Google Cloud), that "
            f"topic {topic} exists in project {project_id} and that it answers within "
            f"PUBSUB_PUBLISH_TIMEOUT_SECONDS={timeout}"
        ),
    )


def make_scheduler(concurrency: int) -> ThreadScheduler:
    """Return a subscriber scheduler that runs at most concurrency callbacks at once."""
    return ThreadScheduler(
        executor=ThreadPoolExecutor(max_workers=concurrency, thread_name_prefix=WORKER_THREAD_PREFIX)
    )


def make_flow_control(max_outstanding: int) -> types.FlowControl:
    """Return the flow control that caps leased, unsettled messages at max_outstanding."""
    return types.FlowControl(max_messages=max_outstanding)


def as_delivery(message: Any) -> Delivery:
    """Return the Delivery of one Pub/Sub message, settled by the message's own ack and nack."""
    return Delivery(
        data=message.data, message_id=message.message_id, ack=message.ack, nack=message.nack
    )


def subscribe(
    subscriber: Any,
    subscription: str,
    handle: Handler,
    concurrency: int,
    max_outstanding: int,
) -> Any:
    """Start the streaming pull on subscription with the given bounds, handing each message to handle, and return its future."""
    return subscriber.subscribe(
        subscription,
        lambda message: handle(as_delivery(message)),
        flow_control=make_flow_control(max_outstanding),
        scheduler=make_scheduler(concurrency),
        await_callbacks_on_shutdown=True,
    )


def wait_for_pull(future: Any, subscription: str) -> int:
    """Block until the streaming pull future ends and return the exit code, 0 after a stop.

    A missing subscription is logged as such, naming it and where it is
    created, since the processor never creates it; any other error is logged
    with its traceback. Both return 1.
    """
    try:
        future.result()
    except NotFound as error:
        logger.error(
            "subscription not found, exiting: the processor does not create it; check that "
            "pubsub/entrypoint.sh (locally) or the infrastructure as code (in production) created "
            "it on the topic and that PUBSUB_PROJECT_ID and PUBSUB_SUBSCRIPTION match "
            "subscription=%s error=%s",
            subscription,
            type(error).__name__,
        )
        return 1
    except Exception as error:
        logger.error(
            "streaming pull stopped with an error, exiting: check that Pub/Sub is reachable at "
            "PUBSUB_EMULATOR_HOST=%s and the subscription exists subscription=%s error=%s",
            os.environ.get("PUBSUB_EMULATOR_HOST", ""),
            subscription,
            type(error).__name__,
            exc_info=error,
        )
        return 1
    logger.info("stopped pulling messages subscription=%s", subscription)
    return 0


def pubsub_consumer(
    environ: Mapping[str, str],
    concurrency: int,
    max_outstanding: int,
    client_factory=pubsub_v1.SubscriberClient,
) -> Consumer:
    """Return the consumer of the configured subscription with the given bounds; it is never created or changed here."""
    subscription = pubsub_v1.SubscriberClient.subscription_path(
        environ.get("PUBSUB_PROJECT_ID", DEFAULT_PROJECT_ID),
        environ.get("PUBSUB_SUBSCRIPTION", DEFAULT_SUBSCRIPTION),
    )

    def start(handle: Handler) -> Consumption:
        """Open a subscriber client and start the streaming pull, returning its stop and wait functions."""
        subscriber = client_factory()
        try:
            future = subscribe(subscriber, subscription, handle, concurrency, max_outstanding)
        except Exception:
            subscriber.close()
            raise

        def wait() -> int:
            """Wait for the streaming pull to end, then close the subscriber client."""
            try:
                return wait_for_pull(future, subscription)
            finally:
                subscriber.close()

        return Consumption(stop=future.cancel, wait=wait)

    return Consumer(start=start, queue=subscription)
