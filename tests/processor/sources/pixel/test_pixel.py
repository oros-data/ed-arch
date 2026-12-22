"""Tests for the pixel platform module, processor/sources/pixel.py, on the page_view example."""

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from lib.domain.events import RAW_EVENT_NAME, UNMAPPED
from lib.domain.normalized import Event, Identifier
from processor.sources import pixel

PAGE_VIEW_PATH = Path(__file__).resolve().parent / "payloads" / "page_view.json"
RECEIVED_AT = datetime(2026, 10, 22, 22, 42, 20, tzinfo=UTC)
PAYLOAD_TIME = datetime(2026, 10, 22, 22, 42, 19, 148000, tzinfo=UTC)


def page_view():
    """Return the pixel page_view example payload as a dict."""
    return json.loads(PAGE_VIEW_PATH.read_text(encoding="utf-8"))


def test_page_view_event_layer(make_receipt):
    """The page_view example gives one event with its canonical name, payload time and receipt identity."""
    receipt = make_receipt(page_view())
    [result] = pixel.normalize(receipt)
    assert result.event == Event(
        name="page_view",
        event_time=PAYLOAD_TIME,
        received_at=RECEIVED_AT,
        project="acme",
        source="pixel",
        receipt_id=receipt["receipt_id"],
        dedup_key="ab" * 32,
        position=0,
        event_key=f"{receipt['receipt_id']}:0",
    )


def test_page_view_properties_are_separated(make_receipt):
    """Event properties and user properties are separate dicts; null values are left out."""
    [result] = pixel.normalize(make_receipt(page_view()))
    assert result.event_properties == {
        "source_event_id": "11111111-1111-4111-8111-111111111111",
        "page_url": "https://orosdata.com/",
        "page_title": "Octopus by Oros — Uma API. Todos seus dados. Qualquer IA.",
        "referrer": "",
        "width": 1920,
        "height": 1080,
        "session_id": "33333333-3333-4333-8333-333333333333",
    }
    assert result.user_properties == {
        "user_agent": "Mozilla/5.0 (X11; Linux x86_64; rv:100.0) Gecko/20100101 Firefox/100.0"
    }


def test_page_view_identifiers_one_row_each_with_event_time(make_receipt):
    """Every identifier found on the event is one row with its type, value and the event time; nulls are skipped."""
    [result] = pixel.normalize(make_receipt(page_view()))
    assert result.identifiers == (
        Identifier("anon_id", "22222222-2222-4222-8222-222222222222", PAYLOAD_TIME),
        Identifier("fbp", "fb.1.1700000000000.1000000001", PAYLOAD_TIME),
        Identifier("fbc", "fb.1.1700000000000.TESTCLID.SYNTHETIC", PAYLOAD_TIME),
    )


def test_utms_go_to_event_properties_and_click_ids_to_identifiers(make_receipt):
    """A UTM is an event property and a click id such as gclid an identifier of that event."""
    payload = page_view()
    payload["data"]["event_info"]["properties"]["utm_source"] = "meta"
    payload["data"]["identity_info"]["gclid"] = " Cj0KCQ "
    payload["data"]["identity_info"]["ip"] = "203.0.113.7"
    [result] = pixel.normalize(make_receipt(payload))
    assert result.event_properties["utm_source"] == "meta"
    assert ("gclid", "Cj0KCQ") in {(row.type, row.value) for row in result.identifiers}
    assert ("ip", "203.0.113.7") in {(row.type, row.value) for row in result.identifiers}


def test_event_time_defaults_to_received_at(make_receipt):
    """Without an event time in the payload the event and its identifiers take received_at, with no issue."""
    payload = page_view()
    del payload["data"]["event_info"]["event_time"]
    [result] = pixel.normalize(make_receipt(payload))
    assert result.event.event_time == RECEIVED_AT
    assert {row.event_time for row in result.identifiers} == {RECEIVED_AT}
    assert result.event_time_issue == ""


@pytest.mark.parametrize("value", ["not a time", "2026-10-22T22:42:19", 1792708938])
def test_unusable_event_time_defaults_to_received_at_and_names_the_path(make_receipt, value):
    """An event time that is not timezone-aware ISO 8601 falls back to received_at; the issue names the path only."""
    payload = page_view()
    payload["data"]["event_info"]["event_time"] = value
    [result] = pixel.normalize(make_receipt(payload))
    assert result.event.event_time == RECEIVED_AT
    assert result.event_time_issue == "data.event_info.event_time"


def test_explicit_event_time_with_offset_is_stored_in_utc(make_receipt):
    """An explicit event time with an offset is kept and converted to UTC."""
    payload = page_view()
    payload["data"]["event_info"]["event_time"] = "2026-10-22T19:00:00-03:00"
    [result] = pixel.normalize(make_receipt(payload))
    assert result.event.event_time == datetime(2026, 10, 22, 22, 0, tzinfo=UTC)
    assert (result.event.received_at, result.event_time_issue) == (RECEIVED_AT, "")


def test_unknown_raw_name_is_unmapped_and_kept(make_receipt):
    """A raw event name pixel does not map gives the reserved name, the raw one kept in the properties."""
    payload = page_view()
    payload["data"]["event_info"]["name"] = "scroll_depth"
    [result] = pixel.normalize(make_receipt(payload))
    assert result.event.name == UNMAPPED
    assert result.event_properties[RAW_EVENT_NAME] == "scroll_depth"


@pytest.mark.parametrize("body", ["not json", "[1, 2]", {"data": "x"}])
def test_unreadable_body_gives_one_unmapped_event(make_receipt, body):
    """A pixel body that is not the expected object still yields one unmapped event."""
    [result] = pixel.normalize(make_receipt(body))
    assert (result.event.name, result.event_properties, result.identifiers) == (UNMAPPED, {}, ())
