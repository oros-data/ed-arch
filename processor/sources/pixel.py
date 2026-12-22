"""Normalize receipts of the pixel source, the browser tracking script.

One receipt is one browser event and yields exactly one normalized event. The
body is {"data": {"event_info": {...}, "identity_info": {...}}}:

- event_info.name is the raw event name; only page_view is mapped.
- event_info.event_time is ISO 8601 with an offset (the script sends UTC with
  a Z); without a usable one the event takes received_at.
- event_info.event_id is kept as the event property source_event_id, and the
  page fields and UTMs of event_info.properties are event properties.
- identity_info.session_id is an event property and identity_info.userAgent
  the user property user_agent.
- identity_info.or_anon_id, fbp, fbc, gclid and ip are identifiers.

The other identity_info fields (window_id, session_start, gbuuid, the Google
and Shopify cookies) are not read yet.
"""

from collections.abc import Mapping
from typing import Any

from lib.domain.normalized import NormalizedEvent
from processor.payload import build_event, canonical_names, lookup, parse_body

EVENT_NAMES = canonical_names({"page_view": "page_view"})
EVENT_TIME_PATH = "data.event_info.event_time"
PAGE_PROPERTIES = (
    "page_url",
    "page_title",
    "referrer",
    "width",
    "height",
    "utm_source",
    "utm_medium",
    "utm_campaign",
    "utm_content",
    "utm_term",
)
IDENTIFIER_FIELDS = (
    ("or_anon_id", "anon_id"),
    ("fbp", "fbp"),
    ("fbc", "fbc"),
    ("gclid", "gclid"),
    ("ip", "ip"),
)


def normalize(receipt: Mapping[str, Any]) -> list[NormalizedEvent]:
    """Return the one normalized event of a pixel receipt."""
    body = parse_body(receipt.get("body"))
    event_info = lookup(body, "data.event_info")
    identity = lookup(body, "data.identity_info")
    page = lookup(event_info, "properties")
    return [
        build_event(
            receipt,
            0,
            raw_name=lookup(event_info, "name"),
            names=EVENT_NAMES,
            event_time=lookup(body, EVENT_TIME_PATH),
            event_time_path=EVENT_TIME_PATH,
            event_properties={
                "source_event_id": lookup(event_info, "event_id"),
                **{name: lookup(page, name) for name in PAGE_PROPERTIES},
                "session_id": lookup(identity, "session_id"),
            },
            user_properties={"user_agent": lookup(identity, "userAgent")},
            identifiers=[(kind, lookup(identity, field)) for field, kind in IDENTIFIER_FIELDS],
        )
    ]
