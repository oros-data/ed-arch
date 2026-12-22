"""Tests for processor/normalize.py: the receipt's source picks its platform module."""

import json
from pathlib import Path

import pytest

from lib.domain.events import UNMAPPED
from processor import normalize

PAGE_VIEW_PATH = Path(__file__).resolve().parents[1] / "receiver" / "payloads" / "pixel" / "page_view.json"


def test_pixel_receipt_uses_the_pixel_module(make_receipt):
    """A pixel receipt is normalized by processor.sources.pixel."""
    [event] = normalize.normalize_receipt(make_receipt(PAGE_VIEW_PATH.read_text(encoding="utf-8")))
    assert (event.event.name, event.event.source) == ("page_view", "pixel")


@pytest.mark.parametrize("body", [{"a": 1}, "not json", "[1, 2]"])
def test_source_without_module_gives_one_unmapped_event(make_receipt, body):
    """A receipt from a source with no platform module still yields one unmapped event with empty layers."""
    [event] = normalize.normalize_receipt(make_receipt(body, source="crm"))
    assert event.event.name == UNMAPPED
    assert (event.event_properties, event.user_properties, event.identifiers) == ({}, {}, ())


def test_sources_can_be_given_explicitly(make_receipt):
    """normalize_receipt dispatches through the given source map, so a caller can supply its own."""
    calls = []
    sources = {"crm": lambda receipt: calls.append(receipt["source"]) or []}
    assert normalize.normalize_receipt(make_receipt({}, source="crm"), sources) == []
    assert calls == ["crm"]


def test_shape_holds_only_counts_and_names(make_receipt):
    """The loggable shape holds only counts and names, never values."""
    body = json.loads(PAGE_VIEW_PATH.read_text(encoding="utf-8"))
    assert normalize.shape(normalize.normalize_receipt(make_receipt(body))) == {
        "events": 1,
        "event_names": "page_view",
        "event_properties": 7,
        "user_properties": 1,
        "identifiers": 3,
        "identifier_types": "anon_id,fbc,fbp",
    }


def test_shape_of_no_events():
    """An empty list has a shape with zero counts and dashes for the names."""
    assert normalize.shape([]) == {
        "events": 0,
        "event_names": "-",
        "event_properties": 0,
        "user_properties": 0,
        "identifiers": 0,
        "identifier_types": "-",
    }
