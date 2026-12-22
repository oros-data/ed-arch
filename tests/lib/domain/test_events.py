"""Tests for the canonical event name catalog in lib/domain/events.py."""

from lib.domain import events


def test_catalog_holds_page_view_and_reserves_unmapped():
    """page_view is canonical, unmapped is reserved and accepted, anything else is not canonical."""
    assert events.EVENT_NAMES == frozenset({"page_view"})
    assert events.UNMAPPED not in events.EVENT_NAMES
    assert events.is_canonical("page_view")
    assert events.is_canonical(events.UNMAPPED)
    assert not events.is_canonical("scroll_depth")
