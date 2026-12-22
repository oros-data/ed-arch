"""Receipt message contract shared by the receiver, which publishes it, and its consumers.

After a receipt is stored in Firestore the receiver publishes one Pub/Sub
message whose data is the UTF-8 JSON object built by build_receipt_message. It
carries only identifiers, never the request body: a consumer reads the body
from the Firestore receipt named by receipt_id. parse_receipt_message turns the
data back into a dict and raises ValueError, saying what is wrong, when the
schema_version is not SCHEMA_VERSION or a field is missing or malformed.
Fields not listed in RECEIPT_MESSAGE_FIELDS are ignored, so a field can be
added without a new version; removing or changing one needs a new version.
"""

import json
from datetime import UTC, datetime, timedelta
from typing import Any

SCHEMA_VERSION = 1
RECEIPT_MESSAGE_FIELDS = (
    "receipt_id",
    "project",
    "source",
    "dedup_key",
    "received_at",
    "request_id",
)


def utc_iso(moment: datetime) -> str:
    """Return a timezone-aware datetime as an ISO 8601 string in UTC, raising ValueError when naive."""
    if moment.tzinfo is None or moment.utcoffset() is None:
        raise ValueError("received_at must be a timezone-aware datetime")
    return moment.astimezone(UTC).isoformat()


def build_receipt_message(
    receipt_id: str,
    project: str,
    source: str,
    dedup_key: str,
    received_at: datetime,
    request_id: str,
) -> bytes:
    """Return the message data for one stored receipt: compact UTF-8 JSON with sorted keys."""
    message = {
        "schema_version": SCHEMA_VERSION,
        "receipt_id": receipt_id,
        "project": project,
        "source": source,
        "dedup_key": dedup_key,
        "received_at": utc_iso(received_at),
        "request_id": request_id,
    }
    return json.dumps(message, sort_keys=True, separators=(",", ":")).encode("utf-8")


def parse_utc(name: str, text: str) -> datetime:
    """Parse an ISO 8601 UTC timestamp, raising ValueError when it is malformed or not UTC."""
    try:
        moment = datetime.fromisoformat(text)
    except ValueError as error:
        raise ValueError(f"receipt message field {name} is not an ISO 8601 timestamp") from error
    if moment.utcoffset() != timedelta(0):
        raise ValueError(f"receipt message field {name} must be in UTC")
    return moment.astimezone(UTC)


def parse_receipt_message(data: bytes) -> dict[str, Any]:
    """Return the validated message as a dict, with received_at as a UTC datetime.

    Raises ValueError when data is not a UTF-8 JSON object, its schema_version
    is not SCHEMA_VERSION, or a field of RECEIPT_MESSAGE_FIELDS is missing or
    not a non-empty string. The error names the field, never its value.
    """
    try:
        message = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError) as error:
        raise ValueError("receipt message is not UTF-8 JSON") from error
    if not isinstance(message, dict):
        raise ValueError("receipt message is not a JSON object")
    version = message.get("schema_version")
    if type(version) is not int or version != SCHEMA_VERSION:
        raise ValueError(
            f"receipt message schema_version is {version!r}, expected {SCHEMA_VERSION}"
        )
    missing = [name for name in RECEIPT_MESSAGE_FIELDS if name not in message]
    if missing:
        raise ValueError(f"receipt message is missing fields: {', '.join(missing)}")
    invalid = [
        name
        for name in RECEIPT_MESSAGE_FIELDS
        if not isinstance(message[name], str) or not message[name]
    ]
    if invalid:
        raise ValueError(f"receipt message fields must be non-empty strings: {', '.join(invalid)}")
    parsed = {name: message[name] for name in RECEIPT_MESSAGE_FIELDS}
    parsed["schema_version"] = version
    parsed["received_at"] = parse_utc("received_at", message["received_at"])
    return parsed
