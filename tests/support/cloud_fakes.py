"""In-memory implementations of the lib.receipts and lib.messaging interfaces, for tests.

memory_checkpoint_store keeps the reprocessor's checkpoints in a dict the test
owns. memory_receipt_store keeps receipts in a dict the test owns, versions them with
a counter and records every write, so a test can inspect the stored fields,
the writes in order and the version each mark was conditioned on. Any
operation can be made to raise. memory_messaging is a broker of named queues:
publish appends to the queue, and a consumer delivers on its own worker
threads with the same bounds and settle semantics as a real backend, except
that a message neither acked nor nacked is never redelivered (there is no
lease to expire). Both pass the contract tests in tests/cloud/, which is what
makes them stand-ins for Firestore and Pub/Sub.
"""

import itertools
import threading
from collections import deque
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from typing import Any

from lib.messaging import Consumer, Consumption, Delivery, Handler, Publisher
from lib.receipts import (
    DEAD_STATUS,
    FAILED_STATUS,
    LISTED_FIELDS,
    PROCESSED_STATUS,
    RECEIVED_STATUS,
    ReceiptExistsError,
    ReceiptNotFoundError,
    ReceiptQuery,
    ReceiptStore,
    StaleReceiptError,
    StoredReceipt,
)
from reprocessor.checkpoints import CheckpointStore, Position

MEMORY_LOCATION = "in-memory receipts"
MEMORY_CHECK = "the in-memory receipt store is reachable"


def memory_receipt_store(
    records: dict[str, dict[str, Any]] | None = None,
    writes: list[tuple] | None = None,
    errors: Mapping[str, Exception] | None = None,
) -> ReceiptStore:
    """Return a receipt store over records (receipt_id to fields), appending every write to writes.

    Receipts already in records start at version 1 and every write adds one.
    errors maps an operation name (create, read, mark_processed, mark_failed,
    list_receipts, mark_republished, mark_publish_failed, mark_dead) to the exception it raises before
    touching anything. Each write is
    recorded as (operation, receipt_id, fields written, version it was
    conditioned on or None).
    """
    records = {} if records is None else records
    writes = [] if writes is None else writes
    errors = {} if errors is None else errors
    versions = {receipt_id: 1 for receipt_id in records}
    lock = threading.Lock()

    def fail_if_configured(operation: str) -> None:
        """Raise the error configured for operation, if any."""
        if operation in errors:
            raise errors[operation]

    def write(operation: str, receipt_id: str, fields: dict[str, Any], version: Any) -> int:
        """Merge fields into the receipt (a None value removes the field), bump its version, record the write and return the new version; the lock is held."""
        writes.append((operation, receipt_id, fields, version))
        merged = {**records[receipt_id], **fields}
        records[receipt_id] = {name: value for name, value in merged.items() if value is not None}
        versions[receipt_id] += 1
        return versions[receipt_id]

    def claim(receipt_id: str, version: Any) -> None:
        """Raise StaleReceiptError unless the receipt exists at version; the lock is held."""
        if versions.get(receipt_id) != version:
            raise StaleReceiptError(f"receipt {receipt_id} changed since it was read")

    async def create(receipt: Mapping[str, Any]) -> None:
        """Store the receipt under its receipt_id, raising ReceiptExistsError when it exists."""
        fail_if_configured("create")
        receipt_id = receipt["receipt_id"]
        with lock:
            if receipt_id in records:
                raise ReceiptExistsError(f"receipt {receipt_id} already exists")
            writes.append(("create", receipt_id, dict(receipt), None))
            records[receipt_id] = dict(receipt)
            versions[receipt_id] = 1

    def read(receipt_id: str) -> StoredReceipt | None:
        """Return a copy of the receipt's fields and its version, or None when it does not exist."""
        fail_if_configured("read")
        with lock:
            if receipt_id not in records:
                return None
            return StoredReceipt(fields=dict(records[receipt_id]), version=versions[receipt_id])

    def mark_processed(receipt_id: str, version: Any, processed_at: datetime) -> None:
        """Mark the receipt processed only at version, raising StaleReceiptError otherwise."""
        fail_if_configured("mark_processed")
        with lock:
            if versions.get(receipt_id) != version:
                raise StaleReceiptError(f"receipt {receipt_id} changed since it was read")
            write(
                "mark_processed",
                receipt_id,
                {"status": PROCESSED_STATUS, "processed_at": processed_at},
                version,
            )

    def mark_failed(receipt_id: str, error_type: str, error_message: str, failed_at: datetime) -> None:
        """Mark the receipt failed, raising ReceiptNotFoundError when it does not exist."""
        fail_if_configured("mark_failed")
        with lock:
            if receipt_id not in records:
                raise ReceiptNotFoundError(f"receipt {receipt_id} does not exist")
            write(
                "mark_failed",
                receipt_id,
                {
                    "status": FAILED_STATUS,
                    "error_type": error_type,
                    "error_message": error_message,
                    "failed_at": failed_at,
                },
                None,
            )

    def list_receipts(query: ReceiptQuery) -> list[StoredReceipt]:
        """Return the LISTED_FIELDS of the receipts query selects, ordered by (received_at, receipt_id), at most query.limit."""
        fail_if_configured("list_receipts")
        with lock:
            selected = sorted(
                (fields["received_at"], receipt_id)
                for receipt_id, fields in records.items()
                if fields.get("status") == query.status
                and fields["received_at"] < query.received_before
                and (query.received_from is None or fields["received_at"] >= query.received_from)
                and query.project in (None, fields.get("project"))
                and query.source in (None, fields.get("source"))
            )
            if query.after is not None:
                selected = [position for position in selected if position > query.after]
            return [
                StoredReceipt(
                    fields={
                        name: value for name, value in records[receipt_id].items() if name in LISTED_FIELDS
                    },
                    version=versions[receipt_id],
                )
                for _, receipt_id in selected[: query.limit]
            ]

    def mark_republished(receipt_id: str, version: Any, republished_at: datetime) -> int:
        """Move the receipt to received and count the republish only at version, raising StaleReceiptError otherwise; return the new version."""
        fail_if_configured("mark_republished")
        with lock:
            claim(receipt_id, version)
            return write(
                "mark_republished",
                receipt_id,
                {
                    "status": RECEIVED_STATUS,
                    "republish_count": records[receipt_id].get("republish_count", 0) + 1,
                    "republished_at": republished_at,
                },
                version,
            )

    def mark_publish_failed(
        receipt_id: str, version: Any, status: str, republished_at: datetime | None, publish_failed_at: datetime
    ) -> None:
        """Give back a claim whose publish failed only at version, raising StaleReceiptError otherwise."""
        fail_if_configured("mark_publish_failed")
        with lock:
            claim(receipt_id, version)
            write(
                "mark_publish_failed",
                receipt_id,
                {
                    "status": status,
                    "republished_at": republished_at,
                    "republish_count": records[receipt_id].get("republish_count", 0) - 1,
                    "publish_failure_count": records[receipt_id].get("publish_failure_count", 0) + 1,
                    "publish_failed_at": publish_failed_at,
                },
                version,
            )

    def mark_dead(receipt_id: str, version: Any, dead_reason: str, dead_at: datetime) -> None:
        """Mark the receipt dead only at version, raising StaleReceiptError otherwise."""
        fail_if_configured("mark_dead")
        with lock:
            claim(receipt_id, version)
            write(
                "mark_dead",
                receipt_id,
                {"status": DEAD_STATUS, "dead_reason": dead_reason, "dead_at": dead_at},
                version,
            )

    return ReceiptStore(
        create=create,
        read=read,
        mark_processed=mark_processed,
        mark_failed=mark_failed,
        list_receipts=list_receipts,
        mark_republished=mark_republished,
        mark_publish_failed=mark_publish_failed,
        mark_dead=mark_dead,
        connect=lambda: None,
        location=MEMORY_LOCATION,
        check=MEMORY_CHECK,
    )


def memory_messaging(queue: str = "receipts", missing: bool = False) -> tuple[Publisher, Any]:
    """Return a publisher to one in-memory queue and the factory of its consumers.

    The factory takes (concurrency, max_outstanding) and returns a Consumer.
    With missing set the queue does not exist: a consumer's wait returns 1.
    """
    pending: deque[tuple[bytes, str]] = deque()
    changed = threading.Condition()
    ids = itertools.count(1)

    async def publish(data: bytes) -> str:
        """Append data to the queue and return its new message id."""
        with changed:
            message_id = f"memory-{next(ids)}"
            pending.append((bytes(data), message_id))
            changed.notify_all()
        return message_id

    def consumer(concurrency: int, max_outstanding: int) -> Consumer:
        """Return a consumer of the queue that runs at most concurrency handlers and holds at most max_outstanding."""

        def start(handle: Handler) -> Consumption:
            """Start the delivery thread and return its stop and wait functions."""
            state = {"stopping": False, "outstanding": 0}
            executor = ThreadPoolExecutor(max_workers=concurrency, thread_name_prefix="memory")

            def settle(item: tuple[bytes, str], redeliver: bool) -> None:
                """Release the item's slot, putting it back on the queue when redeliver is set."""
                with changed:
                    state["outstanding"] -= 1
                    if redeliver:
                        pending.append(item)
                    changed.notify_all()

            def run(item: tuple[bytes, str]) -> None:
                """Hand one item to handle as a Delivery, or put it back when the consumer is stopping."""
                if state["stopping"]:
                    settle(item, redeliver=True)
                    return
                settled = threading.Event()

                def once(redeliver: bool) -> None:
                    """Settle the item the first time ack or nack is called."""
                    if not settled.is_set():
                        settled.set()
                        settle(item, redeliver)

                handle(
                    Delivery(
                        data=item[0],
                        message_id=item[1],
                        ack=lambda: once(False),
                        nack=lambda: once(True),
                    )
                )

            def deliver() -> None:
                """Take items while there is room under max_outstanding, until stopped."""
                while True:
                    with changed:
                        changed.wait_for(
                            lambda: state["stopping"]
                            or (pending and state["outstanding"] < max_outstanding)
                        )
                        if state["stopping"]:
                            return
                        item = pending.popleft()
                        state["outstanding"] += 1
                    executor.submit(run, item)

            def stop() -> None:
                """Stop taking items; running handlers finish, items not started go back."""
                with changed:
                    state["stopping"] = True
                    changed.notify_all()

            if missing:
                return Consumption(stop=stop, wait=lambda: 1)
            thread = threading.Thread(target=deliver, name="memory-deliver", daemon=True)
            thread.start()

            def wait() -> int:
                """Block until stopped and every started handler finished, then return 0."""
                thread.join()
                executor.shutdown(wait=True)
                return 0

            return Consumption(stop=stop, wait=wait)

        return Consumer(start=start, queue=queue)

    publisher = Publisher(publish=publish, topic=queue, check="the in-memory queue is reachable")
    return publisher, consumer


def memory_checkpoint_store(
    entries: dict[str, dict[str, Any]] | None = None, errors: Mapping[str, Exception] | None = None
) -> CheckpointStore:
    """Return a reprocessor checkpoint store over entries (checkpoint_id to position, selection and updated_at).

    errors maps an operation name (read, write, clear) to the exception it
    raises before touching anything.
    """
    entries = {} if entries is None else entries
    errors = {} if errors is None else errors

    def fail_if_configured(operation: str) -> None:
        """Raise the error configured for operation, if any."""
        if operation in errors:
            raise errors[operation]

    def read(identifier: str) -> Position | None:
        """Return the stored position of identifier, or None."""
        fail_if_configured("read")
        entry = entries.get(identifier)
        return None if entry is None else entry["position"]

    def write(identifier: str, position: Position, name: str, updated_at: datetime) -> None:
        """Store position for identifier."""
        fail_if_configured("write")
        entries[identifier] = {"position": position, "selection": name, "updated_at": updated_at}

    def clear(identifier: str) -> None:
        """Remove the position of identifier."""
        fail_if_configured("clear")
        entries.pop(identifier, None)

    return CheckpointStore(
        read=read, write=write, clear=clear, location="in-memory checkpoints", check="the in-memory checkpoints are reachable"
    )
