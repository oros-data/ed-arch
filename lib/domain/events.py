"""The catalog of canonical event names.

A platform maps each raw event name it knows to one name of EVENT_NAMES; a
raw name it does not map, or a receipt from a source with no platform module,
becomes the reserved UNMAPPED name, and the raw name is kept in the event
properties under RAW_EVENT_NAME so nothing is lost. A name is added here only
when a platform emits it, so every downstream service sees one vocabulary.
"""

UNMAPPED = "unmapped"
RAW_EVENT_NAME = "raw_event_name"

EVENT_NAMES = frozenset({"page_view"})


def is_canonical(name: str) -> bool:
    """Return whether name is a canonical event name or the reserved UNMAPPED."""
    return name == UNMAPPED or name in EVENT_NAMES
