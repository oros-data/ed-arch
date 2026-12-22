"""User resolution: attach each stored event to a user, inside the receipt's transaction.

processor/store.py calls this after the events are inserted and their
identifiers are in the dictionary, and before the event_identifiers rows are
written, so each row is inserted with its user_id. Only hard identifiers (the
type's is_hard in the database) name a person; not-hard ones (cookies, IPs)
follow the user the event resolves to. An anonymous id (anon_id) is hard, so
a visitor seen only through it gets a user too, and a user may hold several.
For each event, in position order:

1. No hard identifier: no user, user_id stays null.
2. Its hard identifiers belong to no user: a new user is created and every
   identifier of the event is linked to it.
3. They belong to exactly one user: the event is attached to that user, and
   each identifier of the event the user does not hold yet is linked to it.
   Holding several values of a type (an email and two phones) is never a
   conflict.
4. They belong to two or more users: that is a contradiction. Users are never
   merged automatically. A conflict row is recorded for each pair of those
   users (user_merge_conflicts, at most one open row per pair of identifiers,
   so a repeated event records nothing new) and the event is attached to a
   new user, the conflict's event_user_id, which also holds the event's
   not-hard identifiers and its hard identifiers no one owns yet (a hard
   identifier has at most one owner). Every later event showing an open
   conflict between the same users reuses that user instead of creating
   another (a resolved or dismissed conflict is never reused: a new
   conflicting event opens a new conflict and a new user); a
   person reviews the conflict and merges by setting users.root_user_id.
5. One value per person: when the event carries a value of a one_per_person
   type (lib/domain/identifiers.py) that differs from the value its user
   already holds, or two different values when it matched nobody, each
   other value belongs to another person and gets a new user of its own. The
   event goes to the first of those new users (or, when it matched nobody, to
   the user created for it in step 2), and a conflict is recorded between the
   users involved as in step 4. A user cannot conflict with itself, which is
   why the other value needs its own user.

An event an earlier delivery stored whose event_identifiers rows still have
no user_id (unresolved_events) is resolved the same way from its stored rows,
and fill_user_ids sets the user on those rows only, so a redelivered or
republished receipt repairs it and a second delivery changes nothing.

A user is always read through its root: users.root_user_id, set by a person
when merging, sends every identifier of a merged user to the root, so a
conflict a person resolved by merging no longer arises.

user_required is the chosen requires_user rule, kept in one function so it is
easy to change: an event whose type requires a user and that has no hard
identifier at all is a permanent data error (UserRequiredError), so the whole
receipt is rolled back and marked failed, and a later reprocessing can repair
it. An event that has hard identifiers always gets a user, even in a
conflict, so it never violates the rule.

Concurrency: the types' is_hard is read with FOR SHARE (see
db/identifier_types.py). A transaction-level advisory lock is taken on every
hard identifier of the receipt, in one sorted pass before any user is read, so
two receipts carrying the same value never create two users for it; the
users an event resolves to are then locked too, so the one-value-per-person
check and the reuse of a conflict's user see each other's writes. Two
receipts that lock the same users in opposite order can deadlock; Postgres
aborts one and its message is redelivered, as for any deadlock. No value is
logged; lines carry ids and counts only.
"""

import logging
import uuid
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from itertools import combinations
from types import MappingProxyType

from sqlalchemy import func, or_, select, text, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.engine import Connection

from db.models import (
    event_identifiers,
    event_types,
    identifier_types,
    identifiers,
    user_identifiers,
    user_merge_conflicts,
    users,
)

DIFFERENT_USERS = "the hard identifiers of the event belong to different users"
ONE_PER_PERSON = "the event carries a value of the one-value-per-person identifier type {types} that belongs to another person"

logger = logging.getLogger(__name__)


class UserRequiredError(ValueError):
    """Raised when an event of a type that requires a user has no hard identifier."""


@dataclass(frozen=True)
class EventIdentity:
    """One stored event to resolve: its ids, its receipt context for logs and its identifiers as (identifier id, type id)."""

    event_id: uuid.UUID
    event_type_id: uuid.UUID
    position: int
    receipt_id: str
    project: str
    source: str
    identifiers: tuple[tuple[uuid.UUID, uuid.UUID], ...]


@dataclass(frozen=True)
class Resolution:
    """The user of each resolved event (None when it has none), and how many users and conflicts were created."""

    users: Mapping[uuid.UUID, uuid.UUID | None]
    users_created: int
    conflicts: int


NOTHING_RESOLVED = Resolution(users=MappingProxyType({}), users_created=0, conflicts=0)


def user_required(requires_user: bool, hard_identifiers: int) -> bool:
    """Return whether an event breaks the requires_user rule: its type requires a user and it has no hard identifier.

    This is the chosen rule. Such an event can never be attached to a user, so
    the receipt fails permanently instead of storing an event without one.
    """
    return requires_user and hard_identifiers == 0


def identifier_hardness(connection: Connection, type_ids: Iterable[uuid.UUID]) -> dict[uuid.UUID, bool]:
    """Return is_hard by identifier type id, reading the rows FOR SHARE so a hardness change waits for this transaction."""
    wanted = sorted(set(type_ids))
    if not wanted:
        return {}
    rows = connection.execute(
        select(identifier_types.c.id, identifier_types.c.is_hard)
        .where(identifier_types.c.id.in_(wanted))
        .order_by(identifier_types.c.id)
        .with_for_update(read=True)
    ).all()
    return dict(rows)


def check_requires_user(
    connection: Connection, events: Sequence[EventIdentity], hardness: Mapping[uuid.UUID, bool]
) -> None:
    """Raise UserRequiredError when an event breaks user_required, naming its position and type, never a value."""
    if not events:
        return
    required = dict(
        connection.execute(
            select(event_types.c.id, event_types.c.requires_user).where(
                event_types.c.id.in_({event.event_type_id for event in events})
            )
        ).all()
    )
    for event in events:
        hard = sum(1 for _, type_id in event.identifiers if hardness[type_id])
        if user_required(required.get(event.event_type_id, False), hard):
            raise UserRequiredError(
                f"event at position {event.position} has a type that requires a user and no hard identifier; "
                "check that the source module extracts an email, phone or other hard identifier for it"
            )


def lock_key(value: uuid.UUID) -> int:
    """Return the advisory lock key of a UUID: its first 8 bytes as a signed 64-bit integer."""
    return int.from_bytes(value.bytes[:8], "big", signed=True)


def lock(connection: Connection, values: Iterable[uuid.UUID]) -> None:
    """Take a transaction-level advisory lock on each value, in key order, held until commit or rollback."""
    for key in sorted({lock_key(value) for value in values}):
        connection.execute(select(func.pg_advisory_xact_lock(key)))


def owners(connection: Connection, identifier_ids: Sequence[uuid.UUID]) -> dict[uuid.UUID, uuid.UUID]:
    """Return the root user owning each of the given hard identifiers that has an owner."""
    if not identifier_ids:
        return {}
    root = func.coalesce(users.c.root_user_id, users.c.id)
    rows = connection.execute(
        select(user_identifiers.c.identifier_id, root)
        .join(users, users.c.id == user_identifiers.c.user_id)
        .where(user_identifiers.c.identifier_id.in_(identifier_ids))
        .order_by(user_identifiers.c.identifier_id, root)
    ).all()
    return {identifier_id: user_id for identifier_id, user_id in rows}


def grouped(owned: Mapping[uuid.UUID, uuid.UUID]) -> dict[uuid.UUID, list[uuid.UUID]]:
    """Return the identifiers of owned grouped by their owner, each list sorted."""
    groups: dict[uuid.UUID, list[uuid.UUID]] = {}
    for identifier_id, user_id in sorted(owned.items()):
        groups.setdefault(user_id, []).append(identifier_id)
    return groups


def held_values(
    connection: Connection, user_id: uuid.UUID, type_ids: Iterable[uuid.UUID]
) -> dict[uuid.UUID, set[uuid.UUID]]:
    """Return the identifiers of the given types held by the user or any user merged into it, by type id."""
    wanted = sorted(set(type_ids))
    if not wanted:
        return {}
    rows = connection.execute(
        select(identifiers.c.identifier_type_id, identifiers.c.id)
        .join(user_identifiers, user_identifiers.c.identifier_id == identifiers.c.id)
        .join(users, users.c.id == user_identifiers.c.user_id)
        .where(
            or_(users.c.id == user_id, users.c.root_user_id == user_id),
            identifiers.c.identifier_type_id.in_(wanted),
        )
    ).all()
    held: dict[uuid.UUID, set[uuid.UUID]] = {}
    for type_id, identifier_id in rows:
        held.setdefault(type_id, set()).add(identifier_id)
    return held


def other_person_values(
    hard: Sequence[tuple[uuid.UUID, uuid.UUID]],
    held: Mapping[uuid.UUID, set[uuid.UUID]],
    one_per_person: Mapping[uuid.UUID, str],
) -> list[tuple[uuid.UUID, uuid.UUID]]:
    """Return the (identifier, type) values of one-per-person types that belong to another person than the event's user.

    A value differs when the user already holds another value of its type;
    when the user holds none, the first value (by id) is the user's and every
    other one belongs to someone else.
    """
    others = []
    for type_id in sorted(one_per_person):
        values = sorted(identifier_id for identifier_id, kind in hard if kind == type_id)
        if not values:
            continue
        kept = held.get(type_id, set())
        candidates = values if kept else values[1:]
        others.extend((identifier_id, type_id) for identifier_id in candidates if identifier_id not in kept)
    return others


def create_user(connection: Connection, project_id: uuid.UUID) -> uuid.UUID:
    """Insert a root user in the project and return its id."""
    return connection.execute(users.insert().values(project_id=project_id).returning(users.c.id)).scalar_one()


def link(connection: Connection, user_id: uuid.UUID, pairs: Iterable[tuple[uuid.UUID, bool]]) -> None:
    """Link each (identifier, is_hard) to the user, in identifier order, skipping links the user already has.

    A hard identifier owned by another user still raises IntegrityError
    through the partial unique index; the caller only passes hard identifiers
    it found without an owner while holding their lock.
    """
    rows = [
        {"user_id": user_id, "identifier_id": identifier_id, "is_hard": is_hard}
        for identifier_id, is_hard in sorted(set(pairs))
    ]
    if rows:
        connection.execute(
            insert(user_identifiers)
            .values(rows)
            .on_conflict_do_nothing(index_elements=[user_identifiers.c.user_id, user_identifiers.c.identifier_id])
        )


def conflict_user(connection: Connection, project_id: uuid.UUID, user_ids: Sequence[uuid.UUID]) -> uuid.UUID | None:
    """Return the root of the user attached to an open conflict between two of these users, or None when there is none.

    A resolved or dismissed conflict is closed: it never routes a new event.
    """
    event_user = users.alias("event_user")
    return connection.execute(
        select(func.coalesce(event_user.c.root_user_id, event_user.c.id))
        .select_from(user_merge_conflicts)
        .join(event_user, event_user.c.id == user_merge_conflicts.c.event_user_id)
        .where(
            user_merge_conflicts.c.project_id == project_id,
            user_merge_conflicts.c.status == "open",
            user_merge_conflicts.c.matched_user_id.in_(user_ids),
            user_merge_conflicts.c.conflicting_user_id.in_(user_ids),
        )
        .order_by(user_merge_conflicts.c.created_at, user_merge_conflicts.c.id)
        .limit(1)
    ).scalar_one_or_none()


def record_conflicts(
    connection: Connection,
    project_id: uuid.UUID,
    event: EventIdentity,
    parties: Mapping[uuid.UUID, Sequence[uuid.UUID]],
    event_user_id: uuid.UUID,
    reason: str,
) -> int:
    """Record one open conflict per pair of parties (user to its identifiers on the event) and return how many are new.

    Users are ordered by creation (then id) and each is represented by its
    smallest identifier id, so the same contradiction always gives the same
    (matched_identifier_id, conflicting_identifier_id) pair and a repeated
    event inserts nothing (ON CONFLICT DO NOTHING on the open-pair index).
    """
    order = connection.execute(
        select(users.c.id).where(users.c.id.in_(list(parties))).order_by(users.c.created_at, users.c.id)
    ).scalars().all()
    rows = [
        {
            "project_id": project_id,
            "event_id": event.event_id,
            "matched_user_id": matched,
            "conflicting_user_id": conflicting,
            "matched_identifier_id": min(parties[matched]),
            "conflicting_identifier_id": min(parties[conflicting]),
            "event_user_id": event_user_id,
            "reason": reason,
        }
        for matched, conflicting in combinations(order, 2)
    ]
    if not rows:
        return 0
    inserted = len(
        connection.execute(
            insert(user_merge_conflicts)
            .values(rows)
            .on_conflict_do_nothing(
                index_elements=[
                    user_merge_conflicts.c.matched_identifier_id,
                    user_merge_conflicts.c.conflicting_identifier_id,
                ],
                index_where=text("status = 'open'"),
            )
            .returning(user_merge_conflicts.c.id)
        ).all()
    )
    if inserted:
        logger.warning(
            "user conflict recorded, users not merged and event attached to the conflict's user for review: "
            "resolve it in user_merge_conflicts and merge by setting users.root_user_id if they are one person "
            "receipt_id=%s project=%s source=%s position=%d event_id=%s event_user_id=%s conflicts=%d reason=%s",
            event.receipt_id,
            event.project,
            event.source,
            event.position,
            event.event_id,
            event_user_id,
            inserted,
            reason,
        )
    return inserted


def resolve_conflict(
    connection: Connection,
    project_id: uuid.UUID,
    event: EventIdentity,
    owned: Mapping[uuid.UUID, uuid.UUID],
    linkable: Sequence[tuple[uuid.UUID, bool]],
) -> tuple[uuid.UUID, int, int]:
    """Attach an event whose hard identifiers belong to several users to the conflict's user, recording the conflicts.

    Returns (user id, users created, conflicts recorded).
    """
    parties = grouped(owned)
    existing = conflict_user(connection, project_id, list(parties))
    user_id = existing or create_user(connection, project_id)
    lock(connection, [user_id])
    others = {party: ids for party, ids in parties.items() if party != user_id}
    conflicts = record_conflicts(connection, project_id, event, others, user_id, DIFFERENT_USERS)
    link(connection, user_id, linkable)
    return user_id, 0 if existing else 1, conflicts


def resolve_other_person(
    connection: Connection,
    project_id: uuid.UUID,
    event: EventIdentity,
    matched: uuid.UUID | None,
    hard: Sequence[uuid.UUID],
    linkable: Sequence[tuple[uuid.UUID, bool]],
    others: Sequence[tuple[uuid.UUID, uuid.UUID]],
    one_per_person: Mapping[uuid.UUID, str],
) -> tuple[uuid.UUID, int, int]:
    """Give each one-per-person value of another person its own user, attach the event and record the conflicts.

    Returns (user id, users created, conflicts recorded).
    """
    other_ids = {identifier_id for identifier_id, _ in others}
    created = []
    for identifier_id, _ in others:
        user_id = create_user(connection, project_id)
        link(connection, user_id, [(identifier_id, True)])
        created.append(user_id)
    if matched is None:
        created.insert(0, create_user(connection, project_id))
    event_user = created[0]
    link(connection, event_user, [pair for pair in linkable if pair[0] not in other_ids])
    types = ", ".join(sorted({one_per_person[type_id] for _, type_id in others}))
    conflicts = record_conflicts(
        connection,
        project_id,
        event,
        grouped(owners(connection, hard)),
        event_user,
        ONE_PER_PERSON.format(types=types),
    )
    return event_user, len(created), conflicts


def resolve_event(
    connection: Connection,
    project_id: uuid.UUID,
    event: EventIdentity,
    hardness: Mapping[uuid.UUID, bool],
    one_per_person: Mapping[uuid.UUID, str],
) -> tuple[uuid.UUID | None, int, int]:
    """Return the user of one event, creating and linking users as the module rules say, with users and conflicts created."""
    pairs = sorted(set(event.identifiers))
    hard_pairs = [(identifier_id, type_id) for identifier_id, type_id in pairs if hardness[type_id]]
    if not hard_pairs:
        return None, 0, 0
    hard = [identifier_id for identifier_id, _ in hard_pairs]
    owned = owners(connection, hard)
    roots = sorted(set(owned.values()))
    lock(connection, roots)
    linkable = [(identifier_id, hardness[type_id]) for identifier_id, type_id in pairs if identifier_id not in owned]
    if len(roots) > 1:
        return resolve_conflict(connection, project_id, event, owned, linkable)
    matched = roots[0] if roots else None
    held = held_values(connection, matched, one_per_person) if matched else {}
    others = other_person_values(hard_pairs, held, one_per_person)
    if others:
        return resolve_other_person(connection, project_id, event, matched, hard, linkable, others, one_per_person)
    user_id = matched or create_user(connection, project_id)
    link(connection, user_id, linkable)
    return user_id, 0 if matched else 1, 0


def resolve_users(
    connection: Connection,
    project_id: uuid.UUID,
    events: Sequence[EventIdentity],
    hardness: Mapping[uuid.UUID, bool],
    one_per_person: Mapping[uuid.UUID, str],
) -> Resolution:
    """Resolve the user of each event, in position order, on connection inside the caller's transaction.

    hardness is identifier_hardness of every type the events carry, and
    one_per_person the names of the one-value-per-person types by type id.
    """
    if not events:
        return NOTHING_RESOLVED
    lock(
        connection,
        {identifier_id for event in events for identifier_id, type_id in event.identifiers if hardness[type_id]},
    )
    resolved: dict[uuid.UUID, uuid.UUID | None] = {}
    users_created = conflicts = 0
    for event in sorted(events, key=lambda item: item.position):
        user_id, created, recorded = resolve_event(connection, project_id, event, hardness, one_per_person)
        resolved[event.event_id] = user_id
        users_created += created
        conflicts += recorded
    return Resolution(users=MappingProxyType(resolved), users_created=users_created, conflicts=conflicts)


def unresolved_events(
    connection: Connection,
    event_ids: Mapping[uuid.UUID, tuple[int, uuid.UUID]],
    context: tuple[str, str, str],
) -> list[EventIdentity]:
    """Return the already stored events, among event_ids (id to position and type id), with an event_identifiers row lacking a user.

    context is (receipt_id, project, source) for the log lines.
    """
    if not event_ids:
        return []
    rows = connection.execute(
        select(
            event_identifiers.c.event_id,
            event_identifiers.c.identifier_id,
            event_identifiers.c.identifier_type_id,
            event_identifiers.c.user_id,
        )
        .where(event_identifiers.c.event_id.in_(list(event_ids)))
        .order_by(event_identifiers.c.event_id, event_identifiers.c.identifier_id)
    ).all()
    links: dict[uuid.UUID, list[tuple[uuid.UUID, uuid.UUID]]] = {}
    missing = set()
    for event_id, identifier_id, type_id, user_id in rows:
        links.setdefault(event_id, []).append((identifier_id, type_id))
        if user_id is None:
            missing.add(event_id)
    receipt_id, project, source = context
    return [
        EventIdentity(
            event_id=event_id,
            event_type_id=event_ids[event_id][1],
            position=event_ids[event_id][0],
            receipt_id=receipt_id,
            project=project,
            source=source,
            identifiers=tuple(links[event_id]),
        )
        for event_id in sorted(missing, key=lambda key: event_ids[key][0])
    ]


def fill_user_ids(
    connection: Connection, resolved: Mapping[uuid.UUID, uuid.UUID | None], event_ids: Iterable[uuid.UUID]
) -> int:
    """Set the user of the already stored events whose event_identifiers rows have none, and return how many events got one."""
    filled = 0
    for event_id in event_ids:
        user_id = resolved.get(event_id)
        if user_id is None:
            continue
        updated = connection.execute(
            update(event_identifiers)
            .where(event_identifiers.c.event_id == event_id, event_identifiers.c.user_id.is_(None))
            .values(user_id=user_id)
        ).rowcount
        filled += 1 if updated else 0
    return filled
