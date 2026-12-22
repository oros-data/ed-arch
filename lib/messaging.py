"""Messaging interface shared by the receiver, which publishes receipt messages, and the processor, which consumes them.

The message data is opaque bytes here; lib.messages defines what a receipt
message holds. A backend is built by an adapter (cloud.gcp.messaging for
Pub/Sub) and chosen at startup by the MESSAGING setting (cloud.selection). Every
adapter must keep these semantics, which tests/cloud/test_messaging_contract.py
checks:

- Publisher.publish(data) is a coroutine function that resolves to the
  message id once the backend accepted the message, and raises on any
  failure, including the adapter's own timeout.
- Consumer.start(handle) starts a pull loop on an existing queue (the
  processor never creates or changes one) and returns a Consumption. Each
  message reaches handle as a Delivery on a worker thread, with at most the
  adapter's concurrency handled at once and at most its max_outstanding
  received and not yet settled. Delivery is at least once: message_id is the
  id publish returned, ack settles the message so it is not delivered again,
  and nack asks for a redelivery after the queue's retry backoff; a message
  neither acked nor nacked comes back once its lease expires.
- Consumption.stop() may be called from a signal handler. It stops receiving;
  handlers already running finish, and messages received but not started go
  back to the queue.
- Consumption.wait() blocks until the loop ends and returns the exit code: 0
  after stop, 1 when the backend failed (the queue does not exist, or cannot
  be reached), which it logs naming what to check. It releases the backend's
  clients before returning.
"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass


@dataclass(frozen=True)
class Delivery:
    """One received message: its data, its backend message id, and the functions that settle it."""

    data: bytes
    message_id: str
    ack: Callable[[], None]
    nack: Callable[[], None]


Handler = Callable[[Delivery], None]


@dataclass(frozen=True)
class Publisher:
    """The publish function of one messaging backend, the topic it publishes to, and what to check when it fails."""

    publish: Callable[[bytes], Awaitable[str]]
    topic: str
    check: str


@dataclass(frozen=True)
class Consumption:
    """A running pull loop: stop ends it, wait blocks until it ended and returns the exit code."""

    stop: Callable[[], None]
    wait: Callable[[], int]


@dataclass(frozen=True)
class Consumer:
    """The start function of one messaging backend's pull loop and the queue it pulls from."""

    start: Callable[[Handler], Consumption]
    queue: str
