"""Platform type modules: one module per platform type, named after sources.type, found at startup.

Normalization is per platform (processor/sources, one module per source slug);
storage is per platform type, because each type keeps its own state in its own
tables. processor/store.py is the common core every type shares: the project
and source, the events, the identifiers dictionary and the event identifier
links. A type whose events need nothing more, such as the pixel, has no module
here and the core alone stores it.

A type that keeps more (a crm, for example, with deals and stages) gets a
module processor/platform_types/<type>.py exposing store(connection, stored). It is
called once per event the core has just inserted, in position order, on the
same connection and inside the same transaction as the core, with a
StoredEvent carrying the new event's database ids and its normalized event.
It writes only its own type's tables (declared in db/models.py and created by
an Alembic migration) and raises to fail the receipt: the whole transaction
rolls back, core rows included, so no receipt is ever half stored. Events
skipped as duplicates are never passed again, so a redelivered receipt does
not write the type's tables twice.

The type is read from the source's row (sources.type), set by hand when the
source is registered; a source created on its first receipt has the type
unknown and no module. The name is looked up with the same rule as the source
modules (processor/modules.py): hyphens read as underscores, nothing imported
by name, names starting with _ are private helpers, and a public module
without a callable store stops startup with ValueError.
"""

import uuid
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from sqlalchemy.engine import Connection

from lib.domain.normalized import NormalizedEvent
from processor import modules


@dataclass(frozen=True)
class StoredEvent:
    """An event the common core has just inserted: its database ids and its normalized event."""

    event_id: int
    project_id: uuid.UUID
    source_id: uuid.UUID
    item: NormalizedEvent


TypeStore = Callable[[Connection, StoredEvent], None]


def discover(package: str, path: Iterable[str]) -> Mapping[str, TypeStore]:
    """Import every public module of the package at path and return its name to store function map."""
    return modules.discover(package, path, "store", "store(connection, stored)", "platform type module")


TYPES = discover(__name__, __path__)


def type_store_for(source_type: Any, types: Mapping[str, TypeStore] = TYPES) -> TypeStore | None:
    """Return the store function of the module named source_type with hyphens read as underscores, or None."""
    return modules.lookup(source_type, types)
