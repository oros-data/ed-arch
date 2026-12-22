"""Receipt store interface shared by the receiver, which creates receipts, the processor, which marks them, and the reprocessor, which republishes them.

A receipt is the record the receiver writes for every accepted request: a
mapping with receipt_id (a UUID, also the record's key), project, source,
received_at (a timezone-aware UTC datetime), body (the raw request body as
text), dedup_key and status. Its status starts as RECEIVED_STATUS and the
processor moves it to PROCESSED_STATUS or FAILED_STATUS; the reprocessor moves
a failed one back to RECEIVED_STATUS when it republishes it, and moves one it
gave up on to DEAD_STATUS, the end state of a receipt republished as many
times as allowed without being processed, or whose stored fields cannot make
a receipt message. A dead receipt is selected again only when a reprocessor
run asks for that status explicitly. These four are the only statuses: there
is no partially processed one.

A store is a ReceiptStore: a frozen container of plain functions, built by an
adapter for one backend (cloud.gcp.receipts for Firestore) and chosen at
startup by the RECEIPT_STORE setting (cloud.selection). Every adapter must
keep these semantics, which tests/cloud/test_receipt_store_contract.py checks:

- create(receipt) is a coroutine function, since the receiver serves requests
  on an event loop. It writes the receipt only if no receipt with its
  receipt_id exists, raising ReceiptExistsError otherwise and leaving the
  stored one unchanged. It returns once the backend confirmed the write and
  raises on any failure, including the adapter's own timeout.
- read(receipt_id) returns a StoredReceipt, or None when there is no such
  receipt. Its fields hold every stored field, with received_at back as a
  timezone-aware UTC datetime, and its version is an opaque token that
  changes whenever the receipt is written.
- mark_processed(receipt_id, version, processed_at) sets status to
  PROCESSED_STATUS and adds processed_at, only if the receipt is still at the
  version read; otherwise, or when the receipt no longer exists, it raises
  StaleReceiptError and writes nothing. Two deliveries of one receipt that
  race therefore never both mark it.
- mark_failed(receipt_id, error_type, error_message, failed_at) sets status to
  FAILED_STATUS with the three fields, whatever the current version, raising
  ReceiptNotFoundError when the receipt does not exist.
- list_receipts(query) returns, as StoredReceipts with their versions, the
  receipts whose status is query.status and whose received_at is strictly
  before query.received_before and, when query.received_from is set, at or
  after it, restricted to query.project and query.source when they are set.
  They come in a stable order, ascending by received_at and then by
  receipt_id, at most query.limit of them, starting strictly after the
  (received_at, receipt_id) position query.after when it is set, so a caller
  pages through a large selection by passing the position of the last
  receipt it got: no receipt is returned twice and none is skipped, ties on
  received_at included. Each listed receipt carries only the LISTED_FIELDS it
  has, never the body: the reprocessor builds a receipt message from them,
  and leaving the body (up to the receiver's size limit) out keeps a page
  small on every backend. The reprocessor uses it to find the receipts to
  republish.
- mark_republished(receipt_id, version, republished_at) sets status to
  RECEIVED_STATUS, adds one to republish_count (absent counts as 0) and sets
  republished_at, only if the receipt is still at the version read; otherwise,
  or when the receipt no longer exists, it raises StaleReceiptError and writes
  nothing. It returns the receipt's new version. It moves a failed or dead
  receipt back to received, so the receipt shows as pending again until the
  processor marks it, and it claims the receipt for one republish, so two
  reprocessor runs that race never both publish it and a receipt marked
  processed since it was read is never touched.
- mark_publish_failed(receipt_id, version, status, republished_at,
  publish_failed_at) gives back a claim whose publish failed: only if the
  receipt is still at the version mark_republished returned, it sets status
  and republished_at back to the values they had before the claim
  (republished_at None removes the field), subtracts the republish from
  republish_count, adds one to publish_failure_count (absent counts as 0) and
  sets publish_failed_at. A failed publish is therefore recorded apart from
  the processing attempts, never spends one, and leaves the receipt selectable
  by the next run as it was. Otherwise, or when the receipt no longer exists,
  it raises StaleReceiptError and writes nothing.
- mark_dead(receipt_id, version, dead_reason, dead_at) sets status to
  DEAD_STATUS with dead_reason and dead_at, only if the receipt is still at
  the version read; otherwise, or when the receipt no longer exists, it
  raises StaleReceiptError and writes nothing.

No other field ever changes after create; the failure fields of a receipt
moved back to received are kept, describing its last failure, and so are the
dead fields of a dead receipt republished again. Any other backend error (unavailable,
permission denied, timeout) propagates unchanged, so a caller treats it as
transient. The errors below are deliberately not ValueError or LookupError:
the processor classifies those as permanent data errors.
"""

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any

RECEIVED_STATUS = "received"
PROCESSED_STATUS = "processed"
FAILED_STATUS = "failed"
DEAD_STATUS = "dead"
LISTED_FIELDS = (
    "receipt_id",
    "project",
    "source",
    "received_at",
    "dedup_key",
    "status",
    "error_type",
    "republish_count",
    "republished_at",
    "publish_failure_count",
    "dead_reason",
)


class ReceiptStoreError(Exception):
    """Base of the errors a receipt store raises for a receipt in the wrong state."""


class ReceiptExistsError(ReceiptStoreError):
    """Raised by create when a receipt with the same receipt_id already exists."""


class StaleReceiptError(ReceiptStoreError):
    """Raised by a mark conditioned on a version when the receipt changed or disappeared since it was read."""


class ReceiptNotFoundError(ReceiptStoreError):
    """Raised by mark_failed when the receipt does not exist."""


@dataclass(frozen=True)
class ReceiptQuery:
    """Which receipts list_receipts returns: one status, received strictly before a UTC moment and at or after another, optionally one project and source, at most limit, after a (received_at, receipt_id) position."""

    status: str
    received_before: datetime
    limit: int
    project: str | None = None
    source: str | None = None
    after: tuple[datetime, str] | None = None
    received_from: datetime | None = None


@dataclass(frozen=True)
class StoredReceipt:
    """A receipt as read back (all its fields) or listed (its LISTED_FIELDS), and the opaque version the marks are conditioned on."""

    fields: Mapping[str, Any]
    version: Any


@dataclass(frozen=True)
class ReceiptStore:
    """The functions of one receipt store backend, and how to name and check it in log lines.

    location names where receipts live (for example the Firestore project and
    collection), and check says what to verify when the backend fails, naming
    its settings; both are written into error lines and never hold secrets.
    connect opens the clients that read, list and the marks use, raising when
    the backend cannot be set up, so the processor and the reprocessor fail at
    startup, not on a receipt.
    """

    create: Callable[[Mapping[str, Any]], Awaitable[None]]
    read: Callable[[str], StoredReceipt | None]
    mark_processed: Callable[[str, Any, datetime], None]
    mark_failed: Callable[[str, str, str, datetime], None]
    list_receipts: Callable[[ReceiptQuery], list[StoredReceipt]]
    mark_republished: Callable[[str, Any, datetime], Any]
    mark_publish_failed: Callable[[str, Any, str, datetime | None, datetime], None]
    mark_dead: Callable[[str, Any, str, datetime], None]
    connect: Callable[[], None]
    location: str
    check: str
