"""Print the normalized structure of a payload file as JSON, for a developer inspecting a platform module.

    python -m processor.inspect <source> <payload.json> [--project P] [--received-at ISO]

The payload file is read as the receiver would store the request body, wrapped
in a receipt for source and project, and passed to the same normalize_receipt
the processor runs; the resulting list of normalized events is written to
stdout as JSON, with every value. Nothing touches Firestore, Pub/Sub or the
network, and nothing is logged. A receipt from the receiver has a receipt_id
and dedup_key; here receipt_id is the nil UUID and dedup_key is empty, so
event_key reads <nil uuid>:<position>. received_at defaults to now in UTC; pass
--received-at with an offset for a reproducible output such as a golden file.
A source without a platform module, or a body that is not valid JSON, still
prints its unmapped event, with a note on stderr saying why.
"""

import argparse
import dataclasses
import json
import sys
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, TextIO

from lib.domain.normalized import NormalizedEvent
from processor.normalize import normalize_receipt
from processor.payload import parse_body
from processor.sources import SOURCES, normalizer_for

INSPECT_RECEIPT_ID = "00000000-0000-0000-0000-000000000000"
DEFAULT_PROJECT = "local"


def utc_datetime(text: str) -> datetime:
    """Return an ISO 8601 text with an offset as a UTC datetime, raising ArgumentTypeError otherwise."""
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{text!r} is not an ISO 8601 date and time") from None
    if moment.utcoffset() is None:
        raise argparse.ArgumentTypeError(f"{text!r} has no offset; add Z or +00:00")
    return moment.astimezone(UTC)


def build_parser() -> argparse.ArgumentParser:
    """Return the command line parser of the inspect command."""
    parser = argparse.ArgumentParser(
        prog="python -m processor.inspect",
        description="Print the normalized events of a payload file as JSON.",
    )
    parser.add_argument("source", help=f"source slug, the platform module to run ({', '.join(SOURCES)})")
    parser.add_argument("payload", type=Path, help="JSON file holding the request body")
    parser.add_argument("--project", default=DEFAULT_PROJECT, help=f"project slug (default {DEFAULT_PROJECT})")
    parser.add_argument(
        "--received-at",
        type=utc_datetime,
        help="receipt time, ISO 8601 with an offset (default now, UTC)",
    )
    return parser


def receipt_for(source: str, project: str, body: str, received_at: datetime) -> dict[str, Any]:
    """Return a receipt document shaped as the receiver stores it, for a body that was never received."""
    return {
        "receipt_id": INSPECT_RECEIPT_ID,
        "project": project,
        "source": source,
        "received_at": received_at,
        "body": body,
        "dedup_key": "",
        "status": "received",
    }


def json_value(value: Any) -> Any:
    """Return value with every datetime written as ISO 8601 text, for json.dumps."""
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, Mapping):
        return {key: json_value(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [json_value(item) for item in value]
    return value


def events_as_json(events: Sequence[NormalizedEvent]) -> str:
    """Return the normalized events as indented JSON text, ending with a newline."""
    data = [json_value(dataclasses.asdict(item)) for item in events]
    return json.dumps(data, indent=2, ensure_ascii=False) + "\n"


def inspect_payload(source: str, project: str, body: str, received_at: datetime) -> str:
    """Return the normalized events of body, received for source and project at received_at, as JSON text."""
    return events_as_json(normalize_receipt(receipt_for(source, project, body, received_at)))


def main(argv: Sequence[str] | None = None, stdout: TextIO = sys.stdout, stderr: TextIO = sys.stderr) -> int:
    """Run the inspect command and return its exit status."""
    parser = build_parser()
    arguments = parser.parse_args(argv)
    try:
        body = arguments.payload.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as error:
        parser.error(f"cannot read {arguments.payload}: {error}")
    if normalizer_for(arguments.source) is None:
        stderr.write(
            f"note: no platform module for source {arguments.source!r}, so the receipt is one "
            f"unmapped event; available sources: {', '.join(SOURCES) or '-'}\n"
        )
    elif parse_body(body) is None:
        stderr.write(f"note: {arguments.payload} is not valid JSON, so the platform module reads nothing\n")
    received_at = arguments.received_at or datetime.now(UTC)
    stdout.write(inspect_payload(arguments.source, arguments.project, body, received_at))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
