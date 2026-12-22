"""Tests for the receipt message contract in lib/messages.py."""

import json
from datetime import UTC, datetime, timedelta, timezone

import pytest

from lib.messages import (
    RECEIPT_MESSAGE_FIELDS,
    SCHEMA_VERSION,
    build_receipt_message,
    parse_receipt_message,
)

RECEIVED_AT = datetime(2026, 10, 29, 12, 30, 1, 250000, tzinfo=UTC)
IDS = {
    "receipt_id": "4f0c2d8e-6f7a-4c1b-9a51-0d7b9c2e1f00",
    "project": "acme",
    "source": "pixel",
    "dedup_key": "ab" * 32,
    "request_id": "req-1",
}


def message_data(**overrides):
    """Return valid message data as a dict, with overrides applied and None meaning removed."""
    message = json.loads(build_receipt_message(received_at=RECEIVED_AT, **IDS))
    message.update(overrides)
    return {name: value for name, value in message.items() if value is not None}


def encode(message):
    """Return message as JSON bytes."""
    return json.dumps(message).encode("utf-8")


def test_build_carries_ids_version_and_utc_timestamp():
    """The built message is compact JSON with every id, the version and received_at in UTC."""
    data = build_receipt_message(received_at=RECEIVED_AT, **IDS)
    message = json.loads(data)
    assert set(message) == {"schema_version", *RECEIPT_MESSAGE_FIELDS}
    assert message["schema_version"] == SCHEMA_VERSION
    assert message["received_at"] == "2026-10-29T12:30:01.250000+00:00"
    assert {name: message[name] for name in IDS} == IDS
    assert b" " not in data


def test_build_converts_other_offsets_to_utc():
    """A timezone-aware received_at in another offset is written in UTC."""
    local = RECEIVED_AT.astimezone(timezone(timedelta(hours=-3)))
    message = json.loads(build_receipt_message(received_at=local, **IDS))
    assert message["received_at"] == "2026-10-29T12:30:01.250000+00:00"


def test_build_rejects_naive_timestamp():
    """A naive received_at is refused instead of being guessed as UTC."""
    with pytest.raises(ValueError, match="timezone-aware"):
        build_receipt_message(received_at=datetime(2026, 10, 29, 12, 30), **IDS)


def test_parse_round_trips_build():
    """Parsing a built message returns the same ids, version and received_at."""
    parsed = parse_receipt_message(build_receipt_message(received_at=RECEIVED_AT, **IDS))
    assert parsed == {**IDS, "schema_version": SCHEMA_VERSION, "received_at": RECEIVED_AT}
    assert parsed["received_at"].tzinfo == UTC


def test_parse_ignores_unknown_fields():
    """Fields outside the contract are dropped, so adding one needs no new version."""
    parsed = parse_receipt_message(encode(message_data(extra="value")))
    assert "extra" not in parsed


@pytest.mark.parametrize("version", [2, 0, "1", True, None])
def test_parse_rejects_wrong_version(version):
    """Any schema_version other than the integer SCHEMA_VERSION is refused."""
    with pytest.raises(ValueError, match="schema_version"):
        parse_receipt_message(encode(message_data(schema_version=version)))


@pytest.mark.parametrize("field", RECEIPT_MESSAGE_FIELDS)
def test_parse_rejects_missing_field(field):
    """A message missing any contract field is refused, naming the field."""
    message = message_data()
    del message[field]
    with pytest.raises(ValueError, match=f"missing fields: {field}"):
        parse_receipt_message(encode(message))


@pytest.mark.parametrize("value", ["", 1, [], {}])
def test_parse_rejects_non_string_field(value):
    """A contract field that is empty or not a string is refused, naming the field."""
    with pytest.raises(ValueError, match="non-empty strings: receipt_id"):
        parse_receipt_message(encode(message_data(receipt_id=value)))


@pytest.mark.parametrize(
    ("received_at", "reason"),
    [
        ("yesterday", "not an ISO 8601"),
        ("2026-10-29T12:30:01", "must be in UTC"),
        ("2026-10-29T09:30:01-03:00", "must be in UTC"),
    ],
)
def test_parse_rejects_bad_timestamp(received_at, reason):
    """received_at must be an ISO 8601 timestamp with a zero UTC offset."""
    with pytest.raises(ValueError, match=reason):
        parse_receipt_message(encode(message_data(received_at=received_at)))


@pytest.mark.parametrize("data", [b"not json", b"\xff\xfe", b"[1,2]", b'"text"'])
def test_parse_rejects_data_that_is_not_a_json_object(data):
    """Data that is not a UTF-8 JSON object is refused."""
    with pytest.raises(ValueError, match="receipt message is not"):
        parse_receipt_message(data)
