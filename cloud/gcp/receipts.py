"""Firestore adapter of the lib.receipts interface: one document per receipt, keyed by its receipt_id.

firestore_receipt_store(environ) reads FIRESTORE_PROJECT_ID (default
demo-edarch), FIRESTORE_COLLECTION (default receipts) and
FIRESTORE_TIMEOUT_SECONDS (default 5); the clients read
FIRESTORE_EMULATOR_HOST themselves to target the local emulator. The clients
are created on first use, under a lock: the async client by create, on the
receiver's event loop, and the synchronous one by read, list_receipts and the marks, or
earlier by connect, which the processor calls before pulling so a credentials
or setup failure exits at startup.

The version of a stored receipt is the document's update_time, and
mark_processed, mark_republished, mark_publish_failed and mark_dead write with
a last_update_time precondition on it, so a document changed since it was read fails the write instead of
being overwritten. Firestore's AlreadyExists, FailedPrecondition and NotFound
are translated to the lib.receipts errors; every other error propagates.

list_receipts runs one query: equality on status (and on project and source
when set), received_at strictly before the cutoff and at or after
received_from when set, ordered by received_at and then by document id, with
a cursor after the given position, so pages never repeat or skip a receipt,
ties included. It selects only the LISTED_FIELDS of lib.receipts (a
projection), so a page never carries the receipt bodies. Outside the
emulator Firestore serves it only from a composite index on (status,
received_at), (project, status, received_at), (source, status, received_at)
or (project, source, status, received_at), whichever filters are set; the four
are declared in infra/gcp/firestore.tf. A missing index fails the query with
FailedPrecondition, which propagates like any other backend error.
"""

import asyncio
import os
from collections.abc import Mapping
from datetime import datetime
from typing import Any

from google.api_core import exceptions
from google.cloud import firestore
from google.cloud.firestore_v1.base_query import FieldFilter
from google.cloud.firestore_v1.field_path import FieldPath

from cloud.lazy import lazily
from cloud.settings import non_negative_float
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

DEFAULT_PROJECT_ID = "demo-edarch"
DEFAULT_COLLECTION = "receipts"
DEFAULT_TIMEOUT_SECONDS = "5"


def firestore_receipt_store(
    environ: Mapping[str, str],
    async_client_factory=firestore.AsyncClient,
    client_factory=firestore.Client,
) -> ReceiptStore:
    """Return the Firestore receipt store configured by environ, raising ValueError when a setting is invalid."""
    project_id = environ.get("FIRESTORE_PROJECT_ID", DEFAULT_PROJECT_ID)
    collection_name = environ.get("FIRESTORE_COLLECTION", DEFAULT_COLLECTION)
    timeout = non_negative_float(environ, "FIRESTORE_TIMEOUT_SECONDS", DEFAULT_TIMEOUT_SECONDS)

    async_collection = lazily(
        lambda: async_client_factory(project=project_id).collection(collection_name)
    )
    collection = lazily(lambda: client_factory(project=project_id).collection(collection_name))

    def connect() -> None:
        """Create the synchronous client now, so a credentials or setup failure surfaces at startup."""
        collection()

    async def create(receipt: Mapping[str, Any]) -> None:
        """Create the receipt document, raising ReceiptExistsError when it exists and on any failure or timeout."""
        try:
            await asyncio.wait_for(
                async_collection().document(receipt["receipt_id"]).create(dict(receipt)),
                timeout=timeout,
            )
        except exceptions.AlreadyExists as error:
            raise ReceiptExistsError(f"receipt {receipt['receipt_id']} already exists") from error

    def read(receipt_id: str) -> StoredReceipt | None:
        """Return the receipt document's fields and update_time, or None when it does not exist."""
        snapshot = collection().document(receipt_id).get(timeout=timeout)
        if not snapshot.exists:
            return None
        return StoredReceipt(fields=snapshot.to_dict(), version=snapshot.update_time)

    def mark_processed(receipt_id: str, version: Any, processed_at: datetime) -> None:
        """Set status processed and processed_at, only if the document's update_time is still version."""
        try:
            collection().document(receipt_id).update(
                {"status": PROCESSED_STATUS, "processed_at": processed_at},
                option=firestore.Client.write_option(last_update_time=version),
                timeout=timeout,
            )
        except (exceptions.FailedPrecondition, exceptions.NotFound) as error:
            raise StaleReceiptError(f"receipt {receipt_id} changed since it was read") from error

    def mark_failed(receipt_id: str, error_type: str, error_message: str, failed_at: datetime) -> None:
        """Set status failed with error_type, error_message and failed_at, raising ReceiptNotFoundError when it does not exist."""
        try:
            collection().document(receipt_id).update(
                {
                    "status": FAILED_STATUS,
                    "error_type": error_type,
                    "error_message": error_message,
                    "failed_at": failed_at,
                },
                timeout=timeout,
            )
        except exceptions.NotFound as error:
            raise ReceiptNotFoundError(f"receipt {receipt_id} does not exist") from error

    def list_receipts(query: ReceiptQuery) -> list[StoredReceipt]:
        """Return the documents query selects, ordered by received_at then document id, with their update_time."""
        selection = collection().where(filter=FieldFilter("status", "==", query.status))
        if query.project is not None:
            selection = selection.where(filter=FieldFilter("project", "==", query.project))
        if query.source is not None:
            selection = selection.where(filter=FieldFilter("source", "==", query.source))
        if query.received_from is not None:
            selection = selection.where(filter=FieldFilter("received_at", ">=", query.received_from))
        selection = (
            selection.where(filter=FieldFilter("received_at", "<", query.received_before))
            .select(LISTED_FIELDS)
            .order_by("received_at")
            .order_by(FieldPath.document_id())
        )
        if query.after is not None:
            received_at, receipt_id = query.after
            selection = selection.start_after(
                {"received_at": received_at, FieldPath.document_id(): collection().document(receipt_id)}
            )
        return [
            StoredReceipt(fields=snapshot.to_dict(), version=snapshot.update_time)
            for snapshot in selection.limit(query.limit).stream(timeout=timeout)
        ]

    def conditioned_update(receipt_id: str, version: Any, fields: Mapping[str, Any]) -> Any:
        """Update fields only if the document's update_time is still version, raising StaleReceiptError otherwise; return the new update_time."""
        try:
            result = collection().document(receipt_id).update(
                dict(fields),
                option=firestore.Client.write_option(last_update_time=version),
                timeout=timeout,
            )
        except (exceptions.FailedPrecondition, exceptions.NotFound) as error:
            raise StaleReceiptError(f"receipt {receipt_id} changed since it was read") from error
        return result.update_time

    def mark_republished(receipt_id: str, version: Any, republished_at: datetime) -> Any:
        """Set status received, add one to republish_count and set republished_at, only if the document's update_time is still version; return the new one."""
        return conditioned_update(
            receipt_id,
            version,
            {
                "status": RECEIVED_STATUS,
                "republish_count": firestore.Increment(1),
                "republished_at": republished_at,
            },
        )

    def mark_publish_failed(
        receipt_id: str, version: Any, status: str, republished_at: datetime | None, publish_failed_at: datetime
    ) -> None:
        """Give back the claim of a failed publish, only if the document's update_time is still the one mark_republished returned."""
        conditioned_update(
            receipt_id,
            version,
            {
                "status": status,
                "republished_at": firestore.DELETE_FIELD if republished_at is None else republished_at,
                "republish_count": firestore.Increment(-1),
                "publish_failure_count": firestore.Increment(1),
                "publish_failed_at": publish_failed_at,
            },
        )

    def mark_dead(receipt_id: str, version: Any, dead_reason: str, dead_at: datetime) -> None:
        """Set status dead with dead_reason and dead_at, only if the document's update_time is still version."""
        conditioned_update(
            receipt_id, version, {"status": DEAD_STATUS, "dead_reason": dead_reason, "dead_at": dead_at}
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
        connect=connect,
        location=f"Firestore collection {collection_name} in project {project_id}",
        check=(
            f"Firestore is reachable at FIRESTORE_EMULATOR_HOST="
            f"{os.environ.get('FIRESTORE_EMULATOR_HOST', '')} (empty means Google Cloud) for "
            f"project {project_id} and answers within FIRESTORE_TIMEOUT_SECONDS={timeout}"
        ),
    )
