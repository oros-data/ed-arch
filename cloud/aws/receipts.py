"""DynamoDB adapter of the lib.receipts interface: one item per receipt in a table keyed by receipt_id.

dynamodb_receipt_store(environ) reads DYNAMODB_TABLE (default receipts),
DYNAMODB_TIMEOUT_SECONDS (default 5) and the region and endpoint settings of
cloud.aws.clients (AWS_REGION is required, AWS_ENDPOINT_URL_DYNAMODB or
AWS_ENDPOINT_URL target an emulator). The client is created on first use,
under a lock, or earlier by connect, which the processor and the
reprocessor call before their first receipt.

Every receipt field is a string but republish_count and publish_failure_count,
numbers: received_at, processed_at, failed_at, republished_at,
publish_failed_at and dead_at are stored as UTC ISO 8601 text with microseconds and a Z, so they sort in time
order, and read back as timezone-aware UTC datetimes. The item also holds
store_version, a number the adapter owns and never returns among the fields:
create writes 1 and every update adds 1. It is the version of a stored
receipt, so mark_processed, mark_republished, mark_publish_failed and
mark_dead, conditioned on store_version still being the one read, keep Firestore's last_update_time guard: any write in between, a mark
or a future one, fails it; an item without store_version, not written by
this adapter, reads as version 0 and is marked only while it still has none.
create is conditioned on attribute_not_exists and
mark_failed on attribute_exists, since IAM cannot restrict PutItem to new items
or UpdateItem to existing ones (docs/deploy.md "AWS"). A failed condition is
translated to the lib.receipts errors; every other error propagates. Reads
are strongly consistent, so a version read is never older than the last
acknowledged write.

list_receipts queries the global secondary index status-received_at (hash key
status, range key received_at), declared in infra/aws/dynamodb.tf. The index
projects only the LISTED_FIELDS of lib.receipts and store_version (an INCLUDE
projection), never the body, and the query asks for exactly those
attributes, so a page reads a few hundred bytes per receipt. The key
condition selects the status and the received_at range, made exact by moving
each strict bound one microsecond, the resolution received_at is stored
with; a filter expression selects the project and source when set. Each
query call reads at most query.limit + 1 index items (Limit), and the
adapter follows LastEvaluatedKey only while it still needs receipts or the
items it read may still tie on received_at with the last one it returns.

The index orders by received_at only, and DynamoDB gives no order to items
tied on it, so paging is keyset paging on (received_at, receipt_id) rather
than on DynamoDB's own cursor: after query.after = (t, id), one query reads
the receipts received exactly at t with a receipt_id after id (a filter on
receipt_id), and the next reads from t plus one microsecond onwards. Every
call orders what it returns by (received_at, receipt_id), so a caller that
passes the position of the last receipt it got never sees one twice and never
skips one, whatever the ties, which gives Firestore's order and paging. A
group of receipts tied on one received_at is read whole each time a page
boundary falls inside it; ties are rare at microsecond resolution. Index
reads are eventually consistent: a receipt written a moment ago can be
missing or show its previous version, which the marks, conditioned on the
version listed, turn into StaleReceiptError instead of a lost write.
"""

import asyncio
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

from botocore.exceptions import ClientError

from cloud.aws.clients import aws_client, describe, region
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

DEFAULT_TABLE = "receipts"
DEFAULT_TIMEOUT_SECONDS = "5"
KEY = "receipt_id"
VERSION = "store_version"
TIMESTAMP_FIELDS = frozenset(
    {"received_at", "processed_at", "failed_at", "republished_at", "publish_failed_at", "dead_at"}
)
STATUS_INDEX = "status-received_at"
TIMESTAMP_FORMAT = "%Y-%m-%dT%H:%M:%S.%fZ"
CONDITION_FAILED = "ConditionalCheckFailedException"
RESOLUTION = timedelta(microseconds=1)


def encode_value(name: str, value: Any) -> dict[str, str]:
    """Return the DynamoDB string attribute of one receipt field, a datetime as UTC ISO 8601 text."""
    if isinstance(value, datetime):
        if value.utcoffset() is None:
            raise ValueError(f"receipt field {name} must be a timezone-aware datetime")
        return {"S": value.astimezone(UTC).strftime(TIMESTAMP_FORMAT)}
    if isinstance(value, str):
        return {"S": value}
    raise TypeError(f"receipt field {name} must be text or a datetime, got {type(value).__name__}")


def encode(fields: Mapping[str, Any]) -> dict[str, dict[str, str]]:
    """Return the DynamoDB attributes of receipt fields."""
    return {name: encode_value(name, value) for name, value in fields.items()}


def decode_value(name: str, value: Mapping[str, str]) -> Any:
    """Return one receipt field of an item: a timestamp as a UTC datetime, a number as an int, else the text."""
    if "N" in value:
        return int(value["N"])
    if name in TIMESTAMP_FIELDS:
        return datetime.strptime(value["S"], TIMESTAMP_FORMAT).replace(tzinfo=UTC)
    return value["S"]


def decode(item: Mapping[str, Mapping[str, str]]) -> dict[str, Any]:
    """Return the receipt fields of an item, without store_version, with the timestamps as UTC datetimes."""
    return {name: decode_value(name, value) for name, value in item.items() if name != VERSION}


def stored(item: Mapping[str, Mapping[str, str]]) -> StoredReceipt:
    """Return an item as a StoredReceipt, its store_version (0 when absent) as the version."""
    return StoredReceipt(fields=decode(item), version=int(item.get(VERSION, {"N": "0"})["N"]))


def position(receipt: StoredReceipt) -> tuple[datetime, str]:
    """Return the (received_at, receipt_id) position of a receipt in the list_receipts order."""
    return receipt.fields["received_at"], receipt.fields[KEY]


def condition_failed(error: ClientError) -> bool:
    """Return whether a DynamoDB error is a failed condition expression."""
    return error.response.get("Error", {}).get("Code") == CONDITION_FAILED


def version_condition(arguments: dict[str, Any], version: Any) -> str:
    """Return the condition that the item's store_version is still version, adding its names and values to arguments."""
    if version == 0:
        arguments["ExpressionAttributeNames"]["#key"] = KEY
        return "attribute_exists(#key) AND attribute_not_exists(#version)"
    arguments["ExpressionAttributeValues"][":read"] = {"N": str(version)}
    return "#version = :read"


def query_arguments(
    query: ReceiptQuery, low: datetime | None, high: datetime, tied_after: str | None = None
) -> dict[str, Any]:
    """Return the status-received_at index query of the receipts of query.status with low <= received_at <= high.

    low None leaves the range open below. tied_after, set when low is high,
    keeps only the receipts whose receipt_id comes after it. The project and
    source of query, when set, are filters, and the query reads only
    LISTED_FIELDS and store_version, at most query.limit + 1 items per call.
    """
    names = {"#status": "status", "#received": "received_at"}
    values = {":status": {"S": query.status}, ":high": encode_value("received_at", high)}
    if low is None:
        key_condition = "#status = :status AND #received <= :high"
    elif low == high:
        key_condition = "#status = :status AND #received = :high"
    else:
        values[":low"] = encode_value("received_at", low)
        key_condition = "#status = :status AND #received BETWEEN :low AND :high"
    filters = []
    for name in ("project", "source"):
        value = getattr(query, name)
        if value is not None:
            names[f"#{name}"] = name
            values[f":{name}"] = {"S": value}
            filters.append(f"#{name} = :{name}")
    if tied_after is not None:
        names["#key"] = KEY
        values[":tied_after"] = {"S": tied_after}
        filters.append("#key > :tied_after")
    projected = (*LISTED_FIELDS, VERSION)
    names.update({f"#p{index}": name for index, name in enumerate(projected)})
    arguments = {
        "IndexName": STATUS_INDEX,
        "KeyConditionExpression": key_condition,
        "ExpressionAttributeNames": names,
        "ExpressionAttributeValues": values,
        "ProjectionExpression": ", ".join(f"#p{index}" for index in range(len(projected))),
        "Limit": query.limit + 1,
    }
    if filters:
        arguments["FilterExpression"] = " AND ".join(filters)
    return arguments


def query_range(query: ReceiptQuery) -> tuple[datetime | None, datetime] | None:
    """Return the inclusive (low, high) received_at range of query after the received_at its position query.after holds, or None when it is empty."""
    high = query.received_before - RESOLUTION
    low = query.received_from
    if query.after is not None:
        after = query.after[0] + RESOLUTION
        low = after if low is None else max(low, after)
    if low is not None and low > high:
        return None
    return low, high


def ties_wanted(query: ReceiptQuery) -> bool:
    """Return whether the receipts tied with query.after on received_at can belong to the selection."""
    if query.after is None:
        return False
    received_at = query.after[0]
    return received_at < query.received_before and (
        query.received_from is None or received_at >= query.received_from
    )


def update_arguments(fields: Mapping[str, Any]) -> dict[str, Any]:
    """Return the UpdateExpression and its names and values that set fields and add 1 to store_version."""
    names = {f"#f{index}": name for index, name in enumerate(fields)}
    values = {f":f{index}": encode_value(name, value) for index, (name, value) in enumerate(fields.items())}
    assignments = [f"#f{index} = :f{index}" for index in range(len(fields))]
    return {
        "UpdateExpression": "SET "
        + ", ".join([*assignments, "#version = if_not_exists(#version, :zero) + :one"]),
        "ExpressionAttributeNames": {**names, "#version": VERSION},
        "ExpressionAttributeValues": {**values, ":zero": {"N": "0"}, ":one": {"N": "1"}},
    }


def dynamodb_receipt_store(environ: Mapping[str, str], client_factory=aws_client) -> ReceiptStore:
    """Return the DynamoDB receipt store configured by environ, raising ValueError when a setting is invalid or missing."""
    table = environ.get("DYNAMODB_TABLE", DEFAULT_TABLE)
    timeout = non_negative_float(environ, "DYNAMODB_TIMEOUT_SECONDS", DEFAULT_TIMEOUT_SECONDS)
    table_region = region(environ)
    client = lazily(lambda: client_factory("dynamodb", environ, timeout))

    def key(receipt_id: str) -> dict[str, dict[str, str]]:
        """Return the item key of receipt_id."""
        return {KEY: {"S": receipt_id}}

    def connect() -> None:
        """Create the client now, so missing credentials or a setup failure surface at startup."""
        client()

    def put(receipt: Mapping[str, Any]) -> None:
        """Put the receipt's item at version 1 only if no item has its receipt_id."""
        try:
            client().put_item(
                TableName=table,
                Item={**encode(receipt), VERSION: {"N": "1"}},
                ConditionExpression="attribute_not_exists(#key)",
                ExpressionAttributeNames={"#key": KEY},
            )
        except ClientError as error:
            if condition_failed(error):
                raise ReceiptExistsError(f"receipt {receipt[KEY]} already exists") from error
            raise

    async def create(receipt: Mapping[str, Any]) -> None:
        """Put the receipt's item off the event loop, raising ReceiptExistsError when it exists and on any failure or timeout."""
        await asyncio.wait_for(asyncio.to_thread(put, receipt), timeout=timeout)

    def read(receipt_id: str) -> StoredReceipt | None:
        """Return the item's fields and store_version with a strongly consistent read, or None when it does not exist."""
        item = client().get_item(TableName=table, Key=key(receipt_id), ConsistentRead=True).get("Item")
        if item is None:
            return None
        return stored(item)

    def mark_processed(receipt_id: str, version: Any, processed_at: datetime) -> None:
        """Set status processed and processed_at, only if the item's store_version is still version."""
        arguments = update_arguments({"status": PROCESSED_STATUS, "processed_at": processed_at})
        condition = version_condition(arguments, version)
        try:
            client().update_item(
                TableName=table, Key=key(receipt_id), ConditionExpression=condition, **arguments
            )
        except ClientError as error:
            if condition_failed(error):
                raise StaleReceiptError(f"receipt {receipt_id} changed since it was read") from error
            raise

    def mark_failed(receipt_id: str, error_type: str, error_message: str, failed_at: datetime) -> None:
        """Set status failed with error_type, error_message and failed_at, raising ReceiptNotFoundError when it does not exist."""
        arguments = update_arguments(
            {
                "status": FAILED_STATUS,
                "error_type": error_type,
                "error_message": error_message,
                "failed_at": failed_at,
            }
        )
        arguments["ExpressionAttributeNames"]["#key"] = KEY
        try:
            client().update_item(
                TableName=table,
                Key=key(receipt_id),
                ConditionExpression="attribute_exists(#key)",
                **arguments,
            )
        except ClientError as error:
            if condition_failed(error):
                raise ReceiptNotFoundError(f"receipt {receipt_id} does not exist") from error
            raise

    def query_items(arguments: dict[str, Any], enough: Any) -> list[StoredReceipt]:
        """Run an index query, following LastEvaluatedKey until enough(found, last_received) says so or the range ends, and return what it read."""
        found: list[StoredReceipt] = []
        while True:
            response = client().query(TableName=table, **arguments)
            found.extend(stored(item) for item in response.get("Items", []))
            last_key = response.get("LastEvaluatedKey")
            if last_key is None:
                return found
            last_received = decode_value("received_at", last_key["received_at"])
            if enough(found, last_received):
                return found
            arguments = {**arguments, "ExclusiveStartKey": last_key}

    def list_receipts(query: ReceiptQuery) -> list[StoredReceipt]:
        """Return the receipts query selects from the status-received_at index, ordered by received_at then receipt_id, keyset-paged after query.after."""
        found: list[StoredReceipt] = []
        if ties_wanted(query):
            received_at, receipt_id = query.after
            tied = query_items(
                query_arguments(query, received_at, received_at, tied_after=receipt_id),
                lambda found, last_received: False,
            )
            found = sorted(tied, key=position)[: query.limit]
            if len(found) == query.limit:
                return found
        bounds = query_range(query)
        if bounds is None:
            return found
        wanted = query.limit - len(found)

        def enough(read: list[StoredReceipt], last_received: datetime) -> bool:
            """Return whether read holds wanted receipts and nothing still unread can tie with the last one wanted."""
            if len(read) < wanted:
                return False
            return last_received > sorted(read, key=position)[wanted - 1].fields["received_at"]

        later = query_items(query_arguments(query, *bounds), enough)
        return found + sorted(later, key=position)[:wanted]

    def conditioned_update(receipt_id: str, version: Any, fields: Mapping[str, Any], extra: str = "", names=None, values=None) -> Any:
        """Set fields (a None value removes the field) and apply extra SET assignments, only if the item's store_version is still version; return the new store_version."""
        kept = {name: value for name, value in fields.items() if value is not None}
        removed = [name for name, value in fields.items() if value is None]
        arguments = update_arguments(kept)
        if extra:
            arguments["UpdateExpression"] += ", " + extra
        arguments["ExpressionAttributeNames"].update(names or {})
        arguments["ExpressionAttributeValues"].update(values or {})
        if removed:
            arguments["ExpressionAttributeNames"].update({f"#r{index}": name for index, name in enumerate(removed)})
            arguments["UpdateExpression"] += " REMOVE " + ", ".join(f"#r{index}" for index in range(len(removed)))
        condition = version_condition(arguments, version)
        try:
            response = client().update_item(
                TableName=table,
                Key=key(receipt_id),
                ConditionExpression=condition,
                ReturnValues="UPDATED_NEW",
                **arguments,
            )
        except ClientError as error:
            if condition_failed(error):
                raise StaleReceiptError(f"receipt {receipt_id} changed since it was read") from error
            raise
        return int(response["Attributes"][VERSION]["N"])

    def mark_republished(receipt_id: str, version: Any, republished_at: datetime) -> Any:
        """Set status received, add one to republish_count and set republished_at, only if the item's store_version is still version; return the new one."""
        return conditioned_update(
            receipt_id,
            version,
            {"status": RECEIVED_STATUS, "republished_at": republished_at},
            "#count = if_not_exists(#count, :zero) + :one",
            {"#count": "republish_count"},
        )

    def mark_publish_failed(
        receipt_id: str, version: Any, status: str, republished_at: datetime | None, publish_failed_at: datetime
    ) -> None:
        """Give back the claim of a failed publish, only if the item's store_version is still the one mark_republished returned."""
        conditioned_update(
            receipt_id,
            version,
            {"status": status, "republished_at": republished_at, "publish_failed_at": publish_failed_at},
            "#count = if_not_exists(#count, :one) - :one, "
            "#failures = if_not_exists(#failures, :zero) + :one",
            {"#count": "republish_count", "#failures": "publish_failure_count"},
        )

    def mark_dead(receipt_id: str, version: Any, dead_reason: str, dead_at: datetime) -> None:
        """Set status dead with dead_reason and dead_at, only if the item's store_version is still version."""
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
        location=f"DynamoDB table {table} in region {table_region}",
        check=(
            f"{describe(environ, 'dynamodb')}, that table {table} exists and that it answers "
            f"within DYNAMODB_TIMEOUT_SECONDS={timeout}"
        ),
    )
