"""Where a reprocessor run leaves off, so the next scheduled run continues from there instead of reading the selection again.

A checkpoint is the (received_at, receipt_id) position of the last receipt a
run handled in one selection: one status, one project or every project, one
source or every source, one received_at interval and, for failed and dead
receipts, the allowed error types (sorted, so their order does not matter).
Its checkpoint_id is a digest of that selection (checkpoint_id), so runs that
select something else never share or move it. The minimum age and
max_republishes are not part of it: they never change which receipts
list_receipts returns (the query and its order depend only on status,
project, source and the interval; the minimum age only moves the received
rule's upper cutoff forward in time, which the keyset position stays valid
across) and only decide per receipt whether a listed receipt is skipped, so
including them would orphan checkpoints whenever a setting is tuned.

The reprocessor reads it before the first page, lists after it, writes it after every page and when it stops early, and
clears it once the selection is read to its end, so the next run starts a new
pass from the beginning, where receipts whose cooldown has passed or that
failed again since are waiting.

A store is a CheckpointStore, a frozen container of plain functions built by
an adapter and chosen by RECEIPT_STORE, like the receipt store
(checkpoint_store_from_environment):

- firestore: the map field checkpoints of one document,
  FIRESTORE_CHECKPOINT_DOCUMENT (default
  <FIRESTORE_COLLECTION>-reprocessor/checkpoints), in the receipts' Firestore
  project, one entry per checkpoint_id. infra/gcp creates
  the document, so the reprocessor only reads and updates it and needs no
  permission to create documents; against the emulator a missing document is
  created on the first write.
- dynamodb: one item per checkpoint_id in the table
  DYNAMODB_CHECKPOINT_TABLE (default <DYNAMODB_TABLE>-reprocessor-checkpoints), keyed by
  checkpoint_id, which infra/aws and moto/bootstrap.py create; it is written
  with UpdateItem and cleared with DeleteItem.

read(checkpoint_id) returns the stored position or None, write stores a
position with the readable selection and the UTC time it was written, and
clear removes it. Two runs of one selection at the same time each move the
same checkpoint; the receipt claims (lib.receipts mark_republished) still
publish every receipt once, and the run that writes last decides where the
next one starts. Any backend error propagates.
"""

import hashlib
import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from google.api_core import exceptions
from google.cloud import firestore

from cloud.aws.clients import aws_client, describe, region
from cloud.lazy import lazily
from cloud.selection import DYNAMODB, FIRESTORE, RECEIPT_STORE_SETTING, chosen
from cloud.settings import non_negative_float

CHECKPOINT_SUFFIX = "-reprocessor"
DEFAULT_TIMEOUT_SECONDS = "5"
TIMESTAMP_FORMAT = "%Y-%m-%dT%H:%M:%S.%fZ"
CHECKPOINTS_FIELD = "checkpoints"
KEY = "checkpoint_id"

Position = tuple[datetime, str]


@dataclass(frozen=True)
class CheckpointStore:
    """The functions of one checkpoint backend, and how to name and check it in log lines."""

    read: Callable[[str], Position | None]
    write: Callable[[str, Position, str, datetime], None]
    clear: Callable[[str], None]
    location: str
    check: str


def selection_name(
    status: str,
    project: str | None,
    source: str | None,
    received_from: datetime | None,
    received_to: datetime | None,
    error_types: frozenset[str] = frozenset(),
) -> str:
    """Return the readable name of one selection, with * for every project, source or error type and - for an open bound."""
    return "status=%s project=%s source=%s received_from=%s received_to=%s error_types=%s" % (
        status,
        project or "*",
        source or "*",
        timestamp_text(received_from) if received_from else "-",
        timestamp_text(received_to) if received_to else "-",
        ",".join(sorted(error_types)) or "*",
    )


def checkpoint_id(name: str) -> str:
    """Return the checkpoint_id of a selection name: selection_ and the first 32 hex characters of its sha256, a valid Firestore field name."""
    return "selection_" + hashlib.sha256(name.encode("utf-8")).hexdigest()[:32]


def timestamp_text(moment: datetime) -> str:
    """Return a timezone-aware datetime as UTC ISO 8601 text with microseconds and a Z, which sorts in time order."""
    return moment.astimezone(UTC).strftime(TIMESTAMP_FORMAT)


def parse_timestamp(text: str) -> datetime:
    """Return the UTC datetime of text written by timestamp_text."""
    return datetime.strptime(text, TIMESTAMP_FORMAT).replace(tzinfo=UTC)


def firestore_checkpoint_store(environ: Mapping[str, str], client_factory=firestore.Client) -> CheckpointStore:
    """Return the Firestore checkpoint store configured by environ, raising ValueError when a setting is invalid."""
    project_id = environ.get("FIRESTORE_PROJECT_ID", "demo-edarch")
    default = f"{environ.get('FIRESTORE_COLLECTION', 'receipts')}{CHECKPOINT_SUFFIX}/checkpoints"
    path = environ.get("FIRESTORE_CHECKPOINT_DOCUMENT", default)
    parts = path.split("/")
    if len(parts) != 2 or not all(parts):
        raise ValueError(
            f"FIRESTORE_CHECKPOINT_DOCUMENT={path!r} must be <collection>/<document>, such as {default}"
        )
    timeout = non_negative_float(environ, "FIRESTORE_TIMEOUT_SECONDS", DEFAULT_TIMEOUT_SECONDS)
    document = lazily(lambda: client_factory(project=project_id).collection(parts[0]).document(parts[1]))

    def update(fields: Mapping[str, Any]) -> None:
        """Update fields of the document, creating it when it does not exist (the emulator; infra/gcp creates it in Google Cloud)."""
        try:
            document().update(dict(fields), timeout=timeout)
        except exceptions.NotFound:
            document().create({CHECKPOINTS_FIELD: {}}, timeout=timeout)
            document().update(dict(fields), timeout=timeout)

    def read(identifier: str) -> Position | None:
        """Return the position stored for identifier, or None."""
        snapshot = document().get(field_paths=[f"{CHECKPOINTS_FIELD}.{identifier}"], timeout=timeout)
        if not snapshot.exists:
            return None
        entry = (snapshot.to_dict() or {}).get(CHECKPOINTS_FIELD, {}).get(identifier)
        if entry is None:
            return None
        return parse_timestamp(entry["received_at"]), entry["receipt_id"]

    def write(identifier: str, position: Position, name: str, updated_at: datetime) -> None:
        """Store position for identifier with the selection name and updated_at."""
        update(
            {
                f"{CHECKPOINTS_FIELD}.{identifier}": {
                    "received_at": timestamp_text(position[0]),
                    "receipt_id": position[1],
                    "selection": name,
                    "updated_at": updated_at,
                }
            }
        )

    def clear(identifier: str) -> None:
        """Remove the position of identifier."""
        update({f"{CHECKPOINTS_FIELD}.{identifier}": firestore.DELETE_FIELD})

    return CheckpointStore(
        read=read,
        write=write,
        clear=clear,
        location=f"Firestore document {path} in project {project_id}",
        check=(
            f"Firestore is reachable at FIRESTORE_EMULATOR_HOST={os.environ.get('FIRESTORE_EMULATOR_HOST', '')} "
            f"(empty means Google Cloud), that document {path} exists (infra/gcp/firestore.tf creates it) and "
            f"that it answers within FIRESTORE_TIMEOUT_SECONDS={timeout}"
        ),
    )


def dynamodb_checkpoint_store(environ: Mapping[str, str], client_factory=aws_client) -> CheckpointStore:
    """Return the DynamoDB checkpoint store configured by environ, raising ValueError when a setting is invalid or missing."""
    default = f"{environ.get('DYNAMODB_TABLE', 'receipts')}{CHECKPOINT_SUFFIX}-checkpoints"
    table = environ.get("DYNAMODB_CHECKPOINT_TABLE", default)
    timeout = non_negative_float(environ, "DYNAMODB_TIMEOUT_SECONDS", DEFAULT_TIMEOUT_SECONDS)
    table_region = region(environ)
    client = lazily(lambda: client_factory("dynamodb", environ, timeout))

    def key(identifier: str) -> dict[str, dict[str, str]]:
        """Return the item key of identifier."""
        return {KEY: {"S": identifier}}

    def read(identifier: str) -> Position | None:
        """Return the position stored for identifier with a strongly consistent read, or None."""
        item = client().get_item(TableName=table, Key=key(identifier), ConsistentRead=True).get("Item")
        if item is None:
            return None
        return parse_timestamp(item["received_at"]["S"]), item["receipt_id"]["S"]

    def write(identifier: str, position: Position, name: str, updated_at: datetime) -> None:
        """Store position for identifier with the selection name, updated_at and, on the first write, created_at."""
        client().update_item(
            TableName=table,
            Key=key(identifier),
            UpdateExpression=(
                "SET #received = :received, #receipt = :receipt, #selection = :selection, "
                "#updated = :updated, #created = if_not_exists(#created, :updated)"
            ),
            ExpressionAttributeNames={
                "#received": "received_at",
                "#receipt": "receipt_id",
                "#selection": "selection",
                "#updated": "updated_at",
                "#created": "created_at",
            },
            ExpressionAttributeValues={
                ":received": {"S": timestamp_text(position[0])},
                ":receipt": {"S": position[1]},
                ":selection": {"S": name},
                ":updated": {"S": timestamp_text(updated_at)},
            },
        )

    def clear(identifier: str) -> None:
        """Delete the item of identifier; deleting one that does not exist is not an error."""
        client().delete_item(TableName=table, Key=key(identifier))

    return CheckpointStore(
        read=read,
        write=write,
        clear=clear,
        location=f"DynamoDB table {table} in region {table_region}",
        check=(
            f"{describe(environ, 'dynamodb')}, that table {table} exists and that it answers "
            f"within DYNAMODB_TIMEOUT_SECONDS={timeout}"
        ),
    )


CHECKPOINT_STORES = {FIRESTORE: firestore_checkpoint_store, DYNAMODB: dynamodb_checkpoint_store}


def checkpoint_store_from_environment(environ: Mapping[str, str]) -> CheckpointStore:
    """Return the checkpoint store of the receipt store RECEIPT_STORE selects, configured by environ."""
    return CHECKPOINT_STORES[chosen(environ, RECEIPT_STORE_SETTING, CHECKPOINT_STORES)](environ)
