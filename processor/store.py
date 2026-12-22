"""Persist a receipt's normalized events and identifiers in Postgres, once, in one transaction.

This is the common core every platform type shares; what a type stores beyond
it lives in its own module of processor/platform_types (step 4), never here.

store_receipt writes every event of one receipt in a single transaction that
the caller's Firestore mark follows only after it committed:

1. The project must exist and be active (projects.slug); otherwise
   UnknownProjectError is raised and nothing is written, because a receipt for
   an unknown project is a configuration problem the project row fixes. The
   source is created on first sight (slug and name set to the source slug,
   type AUTO_SOURCE_TYPE) since a project may receive a new platform at any
   time.
2. The events are inserted with INSERT ... ON CONFLICT DO NOTHING on their
   identity (project, source, dedup_key, position). A redelivered receipt, or
   another receipt with the same body for the same project and source, inserts
   nothing and its children are skipped, so storing is idempotent and retries
   are safe.
3. For the events actually inserted, each distinct identifier value is sealed
   (blind index and ciphertext, see processor/identifier_crypto.py) and
   upserted into the identifiers dictionary, which keeps one row per
   (project, type, blind index).
4. Each inserted event is resolved to a user by processor/users.py (users,
   user_identifiers and user_merge_conflicts), and an event whose type
   requires a user but that has no hard identifier fails the receipt with
   UserRequiredError. Then one event_identifiers row links each event to each
   of its identifiers with the event_time and the resolved user_id. An event
   already stored by an earlier delivery whose rows still have no user_id is
   resolved too and its rows updated, so a redelivered or republished receipt
   fills what an earlier run left out.
5. When the source's type (sources.type) has a module in
   processor/platform_types, its store function is called for each event
   inserted in step 2, in position order, on the same connection, so the
   type's own tables are written in the same transaction and a failure there
   rolls back the whole receipt. A type without a module, such as the pixel,
   is stored by steps 1 to 4 alone.

Events go in position order and identifiers in (type, blind index) order, so
concurrent receipts take row locks in the same order and cannot deadlock on
each other's inserts. The event type and identifier type ids come from the
Catalog that sync_catalogs builds at startup from lib.domain, inserting
missing names and never changing an existing is_hard (that goes through
db.identifier_types); a type whose is_hard in the database differs from its
definition is logged as a warning at every startup. No value is logged; only
counts and identifiers.
"""

import logging
import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from types import MappingProxyType

from sqlalchemy import select, tuple_
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.engine import Connection, Engine

from db.models import SHA256_BYTES, event_identifiers, event_types, events, identifier_types, identifiers, projects, sources
from lib.domain.events import EVENT_NAMES, UNMAPPED
from lib.domain.identifiers import IDENTIFIER_TYPES, IdentifierType
from lib.domain.normalized import NormalizedEvent
from processor.identifier_crypto import seal_identifier
from processor.keys import IdentifierKeys
from processor.platform_types import TYPES, StoredEvent, TypeStore, type_store_for
from processor.users import (
    EventIdentity,
    check_requires_user,
    fill_user_ids,
    identifier_hardness,
    resolve_users,
    unresolved_events,
)

AUTO_SOURCE_TYPE = "unknown"

logger = logging.getLogger(__name__)


class UnknownProjectError(LookupError):
    """Raised when a receipt names a project that does not exist or is not active."""


@dataclass(frozen=True)
class Catalog:
    """The database ids of the event types and identifier types, by name."""

    event_types: Mapping[str, uuid.UUID]
    identifier_types: Mapping[str, uuid.UUID]


@dataclass(frozen=True)
class StoreResult:
    """What one receipt wrote: events inserted, events skipped as already stored, event identifier links, and user resolution.

    users_created counts new users, conflicts the new user_merge_conflicts
    rows, and users_filled the already stored events that got their missing
    user_id on this delivery.
    """

    events: int
    duplicates: int
    identifier_links: int
    users_created: int = 0
    conflicts: int = 0
    users_filled: int = 0


NOTHING_STORED = StoreResult(events=0, duplicates=0, identifier_links=0)


def sync_catalogs(connection: Connection) -> Catalog:
    """Insert the event and identifier types of lib.domain that are missing and return every id by name.

    Existing rows are never changed, so an is_hard set through
    db.identifier_types survives a restart; a row whose is_hard differs from
    its definition is logged (hardness_drift).
    """
    connection.execute(
        insert(event_types)
        .values([{"name": name} for name in sorted(EVENT_NAMES | {UNMAPPED})])
        .on_conflict_do_nothing(index_elements=[event_types.c.name])
    )
    connection.execute(
        insert(identifier_types)
        .values([{"name": item.name, "is_hard": item.is_hard} for item in IDENTIFIER_TYPES.values()])
        .on_conflict_do_nothing(index_elements=[identifier_types.c.name])
    )
    catalog = Catalog(
        event_types=MappingProxyType(dict(connection.execute(select(event_types.c.name, event_types.c.id)).all())),
        identifier_types=MappingProxyType(
            dict(connection.execute(select(identifier_types.c.name, identifier_types.c.id)).all())
        ),
    )
    logger.info(
        "catalogs synced event_types=%d identifier_types=%d",
        len(catalog.event_types),
        len(catalog.identifier_types),
    )
    stored = dict(connection.execute(select(identifier_types.c.name, identifier_types.c.is_hard)).all())
    for name, is_hard in hardness_drift(stored, IDENTIFIER_TYPES):
        logger.warning(
            "identifier type hardness in the database differs from its definition in lib/domain/identifiers.py; "
            "the database wins until it is changed (docs/database.md, Changing a type's hardness) "
            "identifier_type=%s database_is_hard=%s definition_is_hard=%s",
            name,
            is_hard,
            not is_hard,
        )
    return catalog


def hardness_drift(stored: Mapping[str, bool], definitions: Mapping[str, IdentifierType]) -> list[tuple[str, bool]]:
    """Return (name, is_hard in the database) of each defined type whose stored is_hard differs from its definition, by name."""
    return [
        (name, stored[name])
        for name in sorted(definitions)
        if name in stored and stored[name] != definitions[name].is_hard
    ]


def project_id_for(connection: Connection, slug: str) -> uuid.UUID:
    """Return the id of the active project with this slug, raising UnknownProjectError when there is none."""
    project_id = connection.execute(
        select(projects.c.id).where(projects.c.slug == slug, projects.c.is_active)
    ).scalar_one_or_none()
    if project_id is None:
        raise UnknownProjectError(f"project {slug!r} does not exist or is not active")
    return project_id


def source_for(connection: Connection, slug: str) -> tuple[uuid.UUID, str]:
    """Return the id and type of the source with this slug, creating it with AUTO_SOURCE_TYPE when it is new."""
    query = select(sources.c.id, sources.c.type).where(sources.c.slug == slug)
    source = connection.execute(query).one_or_none()
    if source is not None:
        return source.id, source.type
    created = connection.execute(
        insert(sources)
        .values(slug=slug, name=slug, type=AUTO_SOURCE_TYPE)
        .on_conflict_do_nothing()
    ).rowcount
    if created:
        logger.info("source created on its first receipt, pending commit source=%s type=%s", slug, AUTO_SOURCE_TYPE)
    source = connection.execute(query).one_or_none()
    if source is None:
        raise LookupError(
            f"source {slug!r} could not be created because another source already uses the name {slug!r}; "
            "rename that source or create this one by hand"
        )
    return source.id, source.type


def dedup_key_bytes(dedup_key: str) -> bytes:
    """Return the receiver's hex sha256 dedup_key as its 32 bytes, raising ValueError when it is not one."""
    try:
        digest = bytes.fromhex(dedup_key)
    except ValueError:
        digest = b""
    if len(digest) != SHA256_BYTES:
        raise ValueError("dedup_key is not a hex sha256 digest; check that the receipt was stored by the receiver")
    return digest


def type_id(catalog: Mapping[str, uuid.UUID], kind: str, name: str) -> uuid.UUID:
    """Return the id of a catalogued name, raising LookupError when the catalog does not know it."""
    try:
        return catalog[name]
    except KeyError:
        raise LookupError(f"{kind} {name!r} is not in the database catalog; restart the processor to sync it") from None


def insert_events(
    connection: Connection,
    items: list[NormalizedEvent],
    project_id: uuid.UUID,
    source_id: uuid.UUID,
    catalog: Catalog,
) -> dict[int, uuid.UUID]:
    """Insert the events that are not stored yet and return the new event id by position."""
    first = items[0].event
    dedup_key = dedup_key_bytes(first.dedup_key)
    receipt_id = uuid.UUID(first.receipt_id)
    rows = [
        {
            "project_id": project_id,
            "source_id": source_id,
            "dedup_key": dedup_key,
            "position": item.event.position,
            "receipt_id": receipt_id,
            "event_type_id": type_id(catalog.event_types, "event type", item.event.name),
            "event_time": item.event.event_time,
            "received_at": item.event.received_at,
            "event_properties": item.event_properties,
            "user_properties": item.user_properties,
        }
        for item in sorted(items, key=lambda item: item.event.position)
    ]
    inserted = connection.execute(
        insert(events)
        .values(rows)
        .on_conflict_do_nothing(
            index_elements=[events.c.project_id, events.c.source_id, events.c.dedup_key, events.c.position]
        )
        .returning(events.c.position, events.c.id)
    ).all()
    return dict(inserted)


def upsert_identifiers(
    connection: Connection,
    values: Iterable[tuple[str, str]],
    project_id: uuid.UUID,
    keys: IdentifierKeys,
    catalog: Catalog,
) -> dict[tuple[str, str], uuid.UUID]:
    """Store each distinct (type, value) once in the identifiers dictionary and return its id by (type, value)."""
    sealed = {}
    for kind, value in values:
        sealed[(kind, value)] = (
            type_id(catalog.identifier_types, "identifier type", kind),
            seal_identifier(keys, project_id, kind, value),
        )
    if not sealed:
        return {}
    ordered = sorted(sealed.values(), key=lambda pair: (pair[0], pair[1].value_bidx))
    connection.execute(
        insert(identifiers)
        .values(
            [
                {
                    "project_id": project_id,
                    "identifier_type_id": kind_id,
                    "value_bidx": seal.value_bidx,
                    "bidx_key_version": seal.bidx_key_version,
                    "value_enc": seal.value_enc,
                    "enc_key_version": seal.enc_key_version,
                }
                for kind_id, seal in ordered
            ]
        )
        .on_conflict_do_nothing(
            index_elements=[identifiers.c.project_id, identifiers.c.identifier_type_id, identifiers.c.value_bidx]
        )
    )
    rows = connection.execute(
        select(identifiers.c.identifier_type_id, identifiers.c.value_bidx, identifiers.c.id).where(
            identifiers.c.project_id == project_id,
            tuple_(identifiers.c.identifier_type_id, identifiers.c.value_bidx).in_(
                [(kind_id, seal.value_bidx) for kind_id, seal in ordered]
            ),
        )
    ).all()
    stored = {(kind_id, bytes(bidx)): identifier_id for kind_id, bidx, identifier_id in rows}
    return {pair: stored[(kind_id, seal.value_bidx)] for pair, (kind_id, seal) in sealed.items()}


def link_identifiers(
    connection: Connection,
    new_items: list[tuple[uuid.UUID, NormalizedEvent]],
    identifier_ids: Mapping[tuple[str, str], uuid.UUID],
    catalog: Catalog,
    user_ids: Mapping[uuid.UUID, uuid.UUID | None] = MappingProxyType({}),
) -> int:
    """Insert one event_identifiers row per new event and identifier, with the event's user, and return how many were written."""
    rows = [
        {
            "event_id": event_id,
            "identifier_id": identifier_ids[(identifier.type, identifier.value)],
            "identifier_type_id": catalog.identifier_types[identifier.type],
            "event_time": identifier.event_time,
            "user_id": user_ids.get(event_id),
        }
        for event_id, item in new_items
        for identifier in item.identifiers
    ]
    unique_rows = list({(row["event_id"], row["identifier_id"]): row for row in rows}.values())
    if unique_rows:
        connection.execute(insert(event_identifiers).values(unique_rows))
    return len(unique_rows)


def store_type(
    connection: Connection,
    new_items: list[tuple[int, NormalizedEvent]],
    project_id: uuid.UUID,
    source_id: uuid.UUID,
    source_type: str,
    types: Mapping[str, TypeStore],
) -> None:
    """Pass each newly inserted event, in position order, to the module of the source's type when there is one."""
    type_store = type_store_for(source_type, types)
    if type_store is None or not new_items:
        return
    for event_id, item in sorted(new_items, key=lambda pair: pair[1].event.position):
        type_store(connection, StoredEvent(event_id=event_id, project_id=project_id, source_id=source_id, item=item))
    first = new_items[0][1].event
    logger.debug(
        "platform type stored receipt_id=%s project=%s source=%s type=%s events=%d",
        first.receipt_id,
        first.project,
        first.source,
        source_type,
        len(new_items),
    )


def stored_events(
    connection: Connection,
    items: list[NormalizedEvent],
    project_id: uuid.UUID,
    source_id: uuid.UUID,
) -> dict[uuid.UUID, tuple[int, uuid.UUID]]:
    """Return the id, position and event type id of the receipt's events that an earlier delivery already stored."""
    if not items:
        return {}
    rows = connection.execute(
        select(events.c.id, events.c.position, events.c.event_type_id).where(
            events.c.project_id == project_id,
            events.c.source_id == source_id,
            events.c.dedup_key == dedup_key_bytes(items[0].event.dedup_key),
            events.c.position.in_([item.event.position for item in items]),
        )
    ).all()
    return {event_id: (position, event_type_id) for event_id, position, event_type_id in rows}


def event_identities(
    new_items: list[tuple[uuid.UUID, NormalizedEvent]],
    identifier_ids: Mapping[tuple[str, str], uuid.UUID],
    catalog: Catalog,
) -> list[EventIdentity]:
    """Return what user resolution needs of each newly inserted event: its ids and its identifiers' dictionary ids."""
    return [
        EventIdentity(
            event_id=event_id,
            event_type_id=catalog.event_types[item.event.name],
            position=item.event.position,
            receipt_id=item.event.receipt_id,
            project=item.event.project,
            source=item.event.source,
            identifiers=tuple(
                sorted(
                    {
                        (identifier_ids[(identifier.type, identifier.value)], catalog.identifier_types[identifier.type])
                        for identifier in item.identifiers
                    }
                )
            ),
        )
        for event_id, item in new_items
    ]


def one_per_person_types(catalog: Catalog, definitions: Mapping[str, IdentifierType]) -> dict[uuid.UUID, str]:
    """Return the name of each catalogued one-value-per-person identifier type by its database id."""
    return {
        catalog.identifier_types[name]: name
        for name, definition in definitions.items()
        if definition.one_per_person and name in catalog.identifier_types
    }


def store_events(
    connection: Connection,
    items: list[NormalizedEvent],
    keys: IdentifierKeys,
    catalog: Catalog,
    types: Mapping[str, TypeStore] = TYPES,
    definitions: Mapping[str, IdentifierType] = IDENTIFIER_TYPES,
) -> StoreResult:
    """Write one receipt's events, identifiers, users and type rows on connection, inside the caller's transaction.

    definitions are the identifier type definitions whose one_per_person flag
    user resolution reads.
    """
    if not items:
        return NOTHING_STORED
    first = items[0].event
    project_id = project_id_for(connection, first.project)
    source_id, source_type = source_for(connection, first.source)
    new_ids = insert_events(connection, items, project_id, source_id, catalog)
    new_items = [(new_ids[item.event.position], item) for item in items if item.event.position in new_ids]
    identifier_ids = upsert_identifiers(
        connection,
        sorted({(identifier.type, identifier.value) for _, item in new_items for identifier in item.identifiers}),
        project_id,
        keys,
        catalog,
    )
    earlier = stored_events(
        connection, [item for item in items if item.event.position not in new_ids], project_id, source_id
    )
    repairs = unresolved_events(connection, earlier, (first.receipt_id, first.project, first.source))
    identities = event_identities(new_items, identifier_ids, catalog)
    hardness = identifier_hardness(
        connection, {type_id for identity in identities + repairs for _, type_id in identity.identifiers}
    )
    check_requires_user(connection, identities, hardness)
    resolution = resolve_users(
        connection,
        project_id,
        identities + repairs,
        hardness,
        one_per_person_types(catalog, definitions),
    )
    links = link_identifiers(connection, new_items, identifier_ids, catalog, resolution.users)
    filled = fill_user_ids(connection, resolution.users, [repair.event_id for repair in repairs])
    store_type(connection, new_items, project_id, source_id, source_type, types)
    return StoreResult(
        events=len(new_items),
        duplicates=len(items) - len(new_items),
        identifier_links=links,
        users_created=resolution.users_created,
        conflicts=resolution.conflicts,
        users_filled=filled,
    )


def store_receipt(
    engine: Engine,
    items: list[NormalizedEvent],
    keys: IdentifierKeys,
    catalog: Catalog,
    types: Mapping[str, TypeStore] = TYPES,
    definitions: Mapping[str, IdentifierType] = IDENTIFIER_TYPES,
) -> StoreResult:
    """Write one receipt's events, identifiers, users and type rows in their own transaction, committed when this returns."""
    if not items:
        return NOTHING_STORED
    with engine.begin() as connection:
        return store_events(connection, items, keys, catalog, types, definitions)
