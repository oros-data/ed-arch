"""Small helpers every platform module in processor/sources uses to build normalized events.

A platform module reads its own payload with ordinary code and hands what it
found to build_event, which applies the rules every platform shares:

- the raw event name goes through the module's raw to canonical map; a raw
  name the map does not know gives UNMAPPED, the raw name kept in the event
  properties as RAW_EVENT_NAME, and a map naming a name outside the catalog in
  lib.domain.events is refused with ValueError;
- event_time is the payload value when it is a timezone-aware ISO 8601 value,
  converted to UTC, otherwise received_at; a value that was found but cannot
  be parsed sets event_time_issue to its JSON path so the caller can log it;
- properties whose value is None are left out;
- identifiers are normalized by their type in lib.domain.identifiers, unusable
  values dropped and repeated (type, value) pairs kept once.

Every function here is pure: no I/O and no logging.
"""

import json
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from types import MappingProxyType
from typing import Any

from lib.domain.events import RAW_EVENT_NAME, UNMAPPED, is_canonical
from lib.domain.identifiers import normalize_identifier
from lib.domain.normalized import Event, Identifier, NormalizedEvent

NO_NAMES: Mapping[str, str] = MappingProxyType({})


def parse_body(text: Any) -> Any:
    """Return the receipt body text parsed as JSON, or None when it is not valid JSON."""
    try:
        return json.loads(text)
    except (TypeError, ValueError, RecursionError):
        return None


def lookup(value: Any, path: str) -> Any:
    """Return the value at the dotted path inside value, or None when any step is missing."""
    for key in path.split("."):
        if not isinstance(value, Mapping) or key not in value:
            return None
        value = value[key]
    return value


def fan_out(body: Any, path: str) -> list[Any]:
    """Return the elements of the list at the dotted path, each to become one event.

    A missing or non-list value gives [body], so the receipt still yields one
    event and nothing is lost; an empty list gives no events.
    """
    elements = lookup(body, path)
    return elements if isinstance(elements, list) else [body]


def parse_event_time(value: Any) -> datetime | None:
    """Return value as a UTC datetime when it is a timezone-aware ISO 8601 string or datetime, else None."""
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return None
    if not isinstance(value, datetime) or value.utcoffset() is None:
        return None
    return value.astimezone(UTC)


def canonical_names(names: Mapping[str, str]) -> Mapping[str, str]:
    """Return a read-only copy of a raw to canonical event name map, raising ValueError for a name outside the catalog."""
    unknown = sorted(name for name in names.values() if not is_canonical(name))
    if unknown:
        raise ValueError(
            f"event names {', '.join(unknown)} are not in lib.domain.events.EVENT_NAMES; add them there first"
        )
    return MappingProxyType(dict(names))


def canonical_name(raw_name: Any, names: Mapping[str, str]) -> str:
    """Return the canonical name of raw_name in names, or UNMAPPED when it is not a mapped string."""
    name = names.get(raw_name, UNMAPPED) if isinstance(raw_name, str) else UNMAPPED
    if not is_canonical(name):
        raise ValueError(f"event name {name} is not in lib.domain.events.EVENT_NAMES; add it there first")
    return name


def present(values: Mapping[str, Any]) -> dict[str, Any]:
    """Return values without the entries whose value is None."""
    return {key: value for key, value in values.items() if value is not None}


def normalized_identifiers(
    found: Iterable[tuple[str, Any]], event_time: datetime
) -> tuple[Identifier, ...]:
    """Return one Identifier per usable (type, value) pair found, normalized and without repeats."""
    seen = {}
    for identifier_type, value in found:
        normalized = normalize_identifier(identifier_type, value)
        if normalized is not None:
            seen.setdefault((identifier_type, normalized), Identifier(identifier_type, normalized, event_time))
    return tuple(seen.values())


def build_event(
    receipt: Mapping[str, Any],
    position: int,
    *,
    raw_name: Any = None,
    names: Mapping[str, str] = NO_NAMES,
    event_time: Any = None,
    event_time_path: str = "",
    event_properties: Mapping[str, Any] = NO_NAMES,
    user_properties: Mapping[str, Any] = NO_NAMES,
    identifiers: Iterable[tuple[str, Any]] = (),
) -> NormalizedEvent:
    """Return the normalized event at position in the receipt from what a platform module found.

    raw_name is mapped through names, event_time (read at event_time_path)
    falls back to the receipt's received_at, None properties are dropped and
    identifiers, given as (type, raw value) pairs, are normalized.
    """
    received_at = receipt["received_at"]
    name = canonical_name(raw_name, names)
    parsed = parse_event_time(event_time)
    moment = parsed or received_at
    properties = present(event_properties)
    if name == UNMAPPED and raw_name is not None:
        properties[RAW_EVENT_NAME] = raw_name
    receipt_id = receipt["receipt_id"]
    return NormalizedEvent(
        event=Event(
            name=name,
            event_time=moment,
            received_at=received_at,
            project=receipt["project"],
            source=receipt["source"],
            receipt_id=receipt_id,
            dedup_key=receipt["dedup_key"],
            position=position,
            event_key=f"{receipt_id}:{position}",
        ),
        event_properties=properties,
        user_properties=present(user_properties),
        identifiers=normalized_identifiers(identifiers, moment),
        event_time_issue=event_time_path if parsed is None and event_time is not None else "",
    )


def unmapped_events(receipt: Mapping[str, Any]) -> list[NormalizedEvent]:
    """Return the single UNMAPPED event of a receipt whose source has no platform module."""
    return [build_event(receipt, 0)]
