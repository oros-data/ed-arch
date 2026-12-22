"""Tests for the helpers platform modules share, in processor/payload.py.

The made-up deal changes fixture stands for a webhook that carries several
changes in one receipt: it drives fan_out and build_event directly, with no
platform module, to prove one receipt can yield one event per element.
"""

from datetime import UTC, datetime
from pathlib import Path

import pytest

from lib.domain.events import RAW_EVENT_NAME, UNMAPPED
from lib.domain.normalized import Identifier
from processor import payload

DEAL_CHANGES_PATH = Path(__file__).resolve().parent / "payloads" / "made_up_deal_changes.json"
RECEIVED_AT = datetime(2026, 10, 22, 22, 42, 20, tzinfo=UTC)


def deal_change_events(receipt):
    """Return the events of the made-up deal changes receipt, one per element of changes."""
    body = payload.parse_body(receipt["body"])
    return [
        payload.build_event(
            receipt,
            position,
            raw_name=payload.lookup(change, "type"),
            event_time=payload.lookup(change, "at"),
            event_time_path=f"changes.{position}.at",
            event_properties={"stage": payload.lookup(change, "deal.stage")},
            identifiers=[
                ("email", payload.lookup(change, "contact.email")),
                ("phone", payload.lookup(change, "contact.phone")),
            ],
        )
        for position, change in enumerate(payload.fan_out(body, "changes"))
    ]


def test_fan_out_gives_one_event_per_element(make_receipt):
    """Each element is one event with its own position, event_key, time and normalized identifiers."""
    receipt = make_receipt(DEAL_CHANGES_PATH.read_text(encoding="utf-8"), source="made-up-crm")
    first, second = deal_change_events(receipt)
    receipt_id = receipt["receipt_id"]
    assert [first.event.position, second.event.position] == [0, 1]
    assert [first.event.event_key, second.event.event_key] == [f"{receipt_id}:0", f"{receipt_id}:1"]
    assert first.event.event_time == datetime(2026, 10, 1, 10, 0, tzinfo=UTC)
    assert second.event.event_time == RECEIVED_AT
    assert first.identifiers == (
        Identifier("email", "ana@example.com", first.event.event_time),
        Identifier("phone", "+5511987654321", first.event.event_time),
    )
    assert second.identifiers == ()
    assert first.event_properties == {"stage": "won", RAW_EVENT_NAME: "deal_updated"}
    assert second.event_properties == {"stage": "lost", RAW_EVENT_NAME: "deal_deleted"}
    assert {first.event.name, second.event.name} == {UNMAPPED}


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ({"changes": [1, 2]}, [1, 2]),
        ({"changes": []}, []),
        ({"changes": "x"}, [{"changes": "x"}]),
        ({"other": 1}, [{"other": 1}]),
        (None, [None]),
    ],
)
def test_fan_out_keeps_the_whole_body_without_a_list(body, expected):
    """A list gives its elements; a missing or non-list value gives the whole body as one payload."""
    assert payload.fan_out(body, "changes") == expected


@pytest.mark.parametrize(
    ("path", "expected"),
    [("a.b", 1), ("a.c", None), ("a.b.c", None), ("x", None)],
)
def test_lookup_follows_dotted_paths(path, expected):
    """lookup returns the nested value or None when any step is missing or not an object."""
    assert payload.lookup({"a": {"b": 1}}, path) == expected


@pytest.mark.parametrize("text", ["not json", None, "[" * 100000])
def test_parse_body_returns_none_for_invalid_json(text):
    """A body that is not valid JSON, or too deeply nested to parse, gives None."""
    assert payload.parse_body(text) is None


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("2026-10-22T19:00:00-03:00", datetime(2026, 10, 22, 22, 0, tzinfo=UTC)),
        ("2026-10-22T22:42:19.148Z", datetime(2026, 10, 22, 22, 42, 19, 148000, tzinfo=UTC)),
        ("2026-10-22T22:42:19", None),
        ("not a time", None),
        (1700000000, None),
        (None, None),
    ],
)
def test_parse_event_time_accepts_only_timezone_aware_values(value, expected):
    """Only a timezone-aware ISO 8601 value is an event time, converted to UTC."""
    assert payload.parse_event_time(value) == expected


def test_build_event_drops_none_properties_and_repeated_identifiers(make_receipt):
    """None properties are left out and a (type, value) pair found twice is one identifier."""
    event = payload.build_event(
        make_receipt({}),
        0,
        event_properties={"a": None, "b": 0},
        user_properties={"c": None},
        identifiers=[("email", "A@example.com"), ("email", " a@example.com"), ("phone", None)],
    )
    assert (event.event_properties, event.user_properties) == ({"b": 0}, {})
    assert event.identifiers == (Identifier("email", "a@example.com", RECEIVED_AT),)


def test_build_event_reports_unparseable_time_by_path(make_receipt):
    """A found but unusable event time falls back to received_at and names its path, never the value."""
    event = payload.build_event(
        make_receipt({}), 0, event_time="yesterday", event_time_path="data.when"
    )
    assert (event.event.event_time, event.event_time_issue) == (RECEIVED_AT, "data.when")


def test_build_event_keeps_a_non_string_raw_name(make_receipt):
    """A raw name that is not a string is unmapped and kept as it was sent."""
    event = payload.build_event(make_receipt({}), 0, raw_name=7, names={"7": "page_view"})
    assert (event.event.name, event.event_properties) == (UNMAPPED, {RAW_EVENT_NAME: 7})


def test_build_event_refuses_an_unknown_identifier_type(make_receipt):
    """An identifier type outside lib.domain.identifiers is a programming error."""
    with pytest.raises(ValueError, match="unknown identifier type 'cookie'"):
        payload.build_event(make_receipt({}), 0, identifiers=[("cookie", "x")])


def test_canonical_names_refuses_names_outside_the_catalog():
    """A platform cannot map a raw name to a name missing from lib.domain.events."""
    assert payload.canonical_names({"pv": "page_view", "x": UNMAPPED}) == {"pv": "page_view", "x": UNMAPPED}
    with pytest.raises(ValueError, match="event names deal_updated are not in"):
        payload.canonical_names({"deal_updated": "deal_updated"})
    with pytest.raises(ValueError, match="event name deal_updated is not in"):
        payload.build_event(
            {"received_at": RECEIVED_AT}, 0, raw_name="d", names={"d": "deal_updated"}
        )


def test_unmapped_events_is_one_empty_event(make_receipt):
    """A receipt with no platform module yields exactly one unmapped event with empty layers."""
    [event] = payload.unmapped_events(make_receipt({"a": 1}, source="crm"))
    assert (event.event.name, event.event.event_time, event.event.source) == (UNMAPPED, RECEIVED_AT, "crm")
    assert (event.event_properties, event.user_properties, event.identifiers) == ({}, {}, ())
