"""Turn a stored receipt into its list of normalized events with the module of its source.

The receipt's source picks the platform module found at startup in
processor.sources (see there for what a module holds and how the untrusted
source name is looked up); a source without a module gives the single
UNMAPPED event of processor.payload.unmapped_events. shape reduces a list of
events to what may be logged: counts, event names and identifier types, never
values. Every function here is pure: no I/O and no logging.
"""

from collections.abc import Mapping
from typing import Any

from lib.domain.normalized import NormalizedEvent
from processor.payload import unmapped_events
from processor.sources import SOURCES, Normalizer, normalizer_for


def normalize_receipt(
    receipt: Mapping[str, Any], sources: Mapping[str, Normalizer] = SOURCES
) -> list[NormalizedEvent]:
    """Return the normalized events of a receipt document as stored by the receiver."""
    normalizer = normalizer_for(receipt["source"], sources)
    return normalizer(receipt) if normalizer else unmapped_events(receipt)


def shape(events: list[NormalizedEvent]) -> dict[str, Any]:
    """Return the loggable shape of the events: counts, event names and identifier types, never values."""
    return {
        "events": len(events),
        "event_names": ",".join(sorted({item.event.name for item in events})) or "-",
        "event_properties": sum(len(item.event_properties) for item in events),
        "user_properties": sum(len(item.user_properties) for item in events),
        "identifiers": sum(len(item.identifiers) for item in events),
        "identifier_types": ",".join(
            sorted({identifier.type for item in events for identifier in item.identifiers})
        )
        or "-",
    }
