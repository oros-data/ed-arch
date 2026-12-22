"""The normalized event: the contract between normalization and every downstream service.

Each normalized event keeps four layers apart:

- event: the canonical event name, event_time, received_at, project, source,
  receipt_id, dedup_key, and its own identity inside the receipt (position and
  event_key, the receipt_id plus that position), so one receipt yielding many
  events can still be deduplicated per event.
- event_properties: a dict of what describes this event (page, UTMs, items).
- user_properties: a dict of what describes the person.
- identifiers: one Identifier per identifier found on this event, each with
  its type (see lib.domain.identifiers), normalized value and the event's
  event_time. Identifiers are kept per event; there is no first or last value
  per user here.

All times are timezone-aware UTC datetimes.
"""

from dataclasses import dataclass
from datetime import datetime
from typing import Any


@dataclass(frozen=True)
class Event:
    """The event layer: what happened, when, and where it came from."""

    name: str
    event_time: datetime
    received_at: datetime
    project: str
    source: str
    receipt_id: str
    dedup_key: str
    position: int
    event_key: str


@dataclass(frozen=True)
class Identifier:
    """One identifier found on one event, with its normalized value and the event's time."""

    type: str
    value: str
    event_time: datetime


@dataclass(frozen=True)
class NormalizedEvent:
    """One normalized event: the event, its properties, the user properties and its identifiers.

    event_time_issue is the JSON path of an event_time value that was found
    but could not be parsed (never the value), so received_at was used; it is
    empty otherwise and is for logging only.
    """

    event: Event
    event_properties: dict[str, Any]
    user_properties: dict[str, Any]
    identifiers: tuple[Identifier, ...]
    event_time_issue: str = ""
