"""Identity, events and merge-conflict schema tests against the compose postgres service.

Each test upgrades a throwaway database to head (see tests/db/conftest.py) and
checks the constraints, indexes and triggers of the tables in db/models.py, plus
db.identifier_types.set_identifier_type_hardness. Identifier values here are
stand-in bytes; tests/processor/test_store.py stores real sealed values.
"""

import hashlib
import logging
import time
import uuid
from datetime import datetime, timezone

import pytest
from sqlalchemy import insert, select, text
from sqlalchemy.exc import IntegrityError

from db.identifier_types import HardnessConflictError, set_identifier_type_hardness
from db.models import (
    event_identifiers,
    event_types,
    events,
    identifier_types,
    identifiers,
    projects,
    sources,
    user_identifiers,
    user_merge_conflicts,
    users,
)

NEW_TABLES = [
    "identifier_types",
    "identifiers",
    "users",
    "user_identifiers",
    "event_types",
    "events",
    "event_identifiers",
    "user_merge_conflicts",
]
DEDUP_KEY = hashlib.sha256(b"acme\npixel\n{}").digest()
RECEIPT_ID = uuid.UUID("4f0c2d8e-6f7a-4c1b-9a51-0d7b9c2e1f00")


def add(connection, table, **values):
    """Insert one row and return its id."""
    return connection.execute(insert(table).values(**values).returning(table.c.id)).scalar_one()


def stand_in_bidx(value):
    """Return 32 bytes standing in for the blind index of value."""
    return hashlib.sha256(value.encode()).digest()


def add_identifier(connection, project_id, type_id, value):
    """Insert an identifier whose blind index and ciphertext are stand-ins derived from value."""
    return add(
        connection,
        identifiers,
        project_id=project_id,
        identifier_type_id=type_id,
        value_bidx=stand_in_bidx(value),
        bidx_key_version=1,
        value_enc=b"stand-in ciphertext",
        enc_key_version=1,
    )


def event_values(world, position=0, **overrides):
    """Return the column values of a page_view event of the world's project and source."""
    return {
        "project_id": world["project"],
        "source_id": world["source"],
        "dedup_key": DEDUP_KEY,
        "position": position,
        "receipt_id": RECEIPT_ID,
        "event_type_id": world["page_view"],
        "event_time": datetime(2026, 10, 2, tzinfo=timezone.utc),
        "received_at": datetime(2026, 10, 2, 0, 0, 1, tzinfo=timezone.utc),
        **overrides,
    }


def link(connection, user_id, identifier_id, is_hard):
    """Link a user to an identifier, copying the type's is_hard flag."""
    return add(connection, user_identifiers, user_id=user_id, identifier_id=identifier_id, is_hard=is_hard)


def violated_constraint(engine, statement):
    """Run a statement in its own transaction and return the name of the constraint it violated."""
    with pytest.raises(IntegrityError) as error, engine.begin() as connection:
        connection.execute(statement)
    return error.value.orig.diag.constraint_name


@pytest.fixture
def world(engine):
    """Insert one row in every table and return their ids."""
    with engine.begin() as connection:
        project = add(connection, projects, slug="acme", name="Acme")
        other_project = add(connection, projects, slug="other", name="Other")
        source = connection.execute(select(sources.c.id).where(sources.c.slug == "pixel")).scalar_one()
        email = add(connection, identifier_types, name="email", is_hard=True)
        cookie = add(connection, identifier_types, name="cookie")
        alice = add(connection, users, project_id=project)
        bob = add(connection, users, project_id=project)
        alice_email = add_identifier(connection, project, email, "alice@example.com")
        bob_email = add_identifier(connection, project, email, "bob@example.com")
        shared_cookie = add_identifier(connection, project, cookie, "c-1")
        link(connection, alice, alice_email, True)
        link(connection, bob, bob_email, True)
        link(connection, alice, shared_cookie, False)
        page_view = add(connection, event_types, name="page_view")
        ids = {"project": project, "source": source, "page_view": page_view}
        event = add(connection, events, **event_values(ids))
        connection.execute(
            insert(event_identifiers).values(
                event_id=event,
                identifier_id=shared_cookie,
                identifier_type_id=cookie,
                event_time=datetime(2026, 10, 2, tzinfo=timezone.utc),
                user_id=alice,
            )
        )
        conflict = add(
            connection,
            user_merge_conflicts,
            project_id=project,
            event_id=event,
            matched_user_id=alice,
            conflicting_user_id=bob,
            matched_identifier_id=shared_cookie,
            conflicting_identifier_id=bob_email,
            reason="hard identifier belongs to another user",
        )
    return {
        "project": project,
        "other_project": other_project,
        "source": source,
        "email": email,
        "cookie": cookie,
        "alice": alice,
        "bob": bob,
        "alice_email": alice_email,
        "bob_email": bob_email,
        "shared_cookie": shared_cookie,
        "page_view": page_view,
        "event": event,
        "conflict": conflict,
    }


@pytest.mark.parametrize("table", NEW_TABLES)
def test_updated_at_trigger_fires_on_update(engine, world, table):
    """An UPDATE that does not set updated_at still advances it on every new table."""
    with engine.begin() as connection:
        before = connection.execute(text(f"SELECT max(updated_at) FROM {table}")).scalar_one()
    time.sleep(0.01)
    with engine.begin() as connection:
        after = connection.execute(
            text(f"UPDATE {table} SET created_at = created_at RETURNING updated_at")
        ).scalars().all()
    assert after and all(updated_at > before for updated_at in after)


def test_identifier_blind_index_is_unique_per_project_and_type(engine, world):
    """The same blind index cannot repeat within a project and type, but can across projects and types."""
    with engine.begin() as connection:
        assert add_identifier(connection, world["other_project"], world["email"], "alice@example.com")
        add_identifier(connection, world["project"], world["cookie"], "alice@example.com")
    assert violated_constraint(
        engine,
        insert(identifiers).values(
            project_id=world["project"],
            identifier_type_id=world["email"],
            value_bidx=stand_in_bidx("alice@example.com"),
            bidx_key_version=1,
            value_enc=b"other ciphertext",
            enc_key_version=1,
        ),
    ) == "identifiers_project_id_identifier_type_id_value_bidx_key"


def test_identifiers_hold_no_plaintext_columns(engine, world):
    """identifiers keeps only the blind index and ciphertext, and the blind index must be a 32-byte digest."""
    with engine.begin() as connection:
        columns = set(connection.execute(
            text("SELECT column_name FROM information_schema.columns WHERE table_name = 'identifiers'")
        ).scalars())
    assert {"value", "raw_value"}.isdisjoint(columns)
    assert {"value_bidx", "value_enc", "bidx_key_version", "enc_key_version"} <= columns
    assert violated_constraint(
        engine,
        insert(identifiers).values(
            project_id=world["project"],
            identifier_type_id=world["email"],
            value_bidx=b"short",
            bidx_key_version=1,
            value_enc=b"x",
            enc_key_version=1,
        ),
    ) == "identifiers_value_bidx_length_check"


def test_identifier_type_defaults_to_not_hard(engine, world):
    """identifier_types.is_hard defaults to false and names are unique."""
    with engine.begin() as connection:
        assert connection.execute(
            select(identifier_types.c.is_hard).where(identifier_types.c.id == world["cookie"])
        ).scalar_one() is False
    assert violated_constraint(engine, insert(identifier_types).values(name="email")) == "identifier_types_name_key"


def test_user_identifier_link_is_unique(engine, world):
    """A user cannot be linked twice to the same identifier."""
    assert violated_constraint(
        engine,
        insert(user_identifiers).values(user_id=world["alice"], identifier_id=world["shared_cookie"], is_hard=False),
    ) == "user_identifiers_user_id_identifier_id_key"


def test_hard_identifier_belongs_to_one_user(engine, world):
    """The partial unique index refuses a second user on a hard identifier."""
    assert violated_constraint(
        engine,
        insert(user_identifiers).values(user_id=world["bob"], identifier_id=world["alice_email"], is_hard=True),
    ) == "user_identifiers_hard_identifier_id_key"


def test_not_hard_identifier_is_shared_and_types_repeat(engine, world):
    """A not-hard identifier links to several users, and a user holds several identifiers of one type."""
    with engine.begin() as connection:
        link(connection, world["bob"], world["shared_cookie"], False)
        second_email = add_identifier(connection, world["project"], world["email"], "alice@work.example.com")
        link(connection, world["alice"], second_email, True)
        assert connection.execute(
            text("SELECT count(*) FROM user_identifiers WHERE user_id = :user"), {"user": world["alice"]}
        ).scalar_one() == 3


def test_root_user_id_cannot_point_to_itself(engine, world):
    """users.root_user_id may point to another user but never to the user itself."""
    with engine.begin() as connection:
        connection.execute(
            text("UPDATE users SET root_user_id = :root WHERE id = :id"), {"root": world["alice"], "id": world["bob"]}
        )
    assert violated_constraint(
        engine,
        text("UPDATE users SET root_user_id = id WHERE id = :id").bindparams(id=world["alice"]),
    ) == "users_root_user_id_check"


def test_event_identity_is_project_source_dedup_key_and_position(engine, world):
    """Properties default to empty objects, the identity refuses a second row, and another position or receipt id is free."""
    with engine.begin() as connection:
        event = add(connection, events, **event_values(world, position=1))
        row = connection.execute(select(events).where(events.c.id == event)).one()
        add(connection, events, **event_values(world, position=2, receipt_id=uuid.uuid4()))
    assert row.event_properties == {} and row.user_properties == {}
    assert event != world["event"]
    assert violated_constraint(
        engine, insert(events).values(**event_values(world, position=1, receipt_id=uuid.uuid4()))
    ) == "events_project_id_source_id_dedup_key_position_key"


def test_event_receipt_id_is_not_unique(engine, world):
    """Several events of one receipt share its receipt_id."""
    with engine.begin() as connection:
        for position in (1, 2, 3):
            add(connection, events, **event_values(world, position=position))
        assert connection.execute(
            text("SELECT count(*) FROM events WHERE receipt_id = :receipt"), {"receipt": RECEIPT_ID}
        ).scalar_one() == 4


@pytest.mark.parametrize(
    ("overrides", "constraint"),
    [
        ({"position": -1}, "events_position_check"),
        ({"dedup_key": b"\x00" * 31}, "events_dedup_key_length_check"),
    ],
)
def test_event_checks(engine, world, overrides, constraint):
    """position cannot be negative and dedup_key must be a 32-byte sha256 digest."""
    assert violated_constraint(engine, insert(events).values(**event_values(world, position=5) | overrides)) == constraint


def test_event_identifier_links_once_per_event_and_identifier(engine, world):
    """An event links to an identifier once; user_id may stay null until user resolution."""
    values = {
        "event_id": world["event"],
        "identifier_id": world["shared_cookie"],
        "identifier_type_id": world["cookie"],
        "event_time": datetime(2026, 10, 2, tzinfo=timezone.utc),
    }
    assert violated_constraint(engine, insert(event_identifiers).values(**values)) == "event_identifiers_event_id_identifier_id_key"
    with engine.begin() as connection:
        connection.execute(insert(event_identifiers).values(**values | {"identifier_id": world["alice_email"]}))


def test_open_conflict_is_unique_per_identifier_pair(engine, world):
    """A second open conflict for the same identifiers is refused; once resolved a new one can open."""
    values = {
        "project_id": world["project"],
        "event_id": world["event"],
        "matched_user_id": world["alice"],
        "conflicting_user_id": world["bob"],
        "matched_identifier_id": world["shared_cookie"],
        "conflicting_identifier_id": world["bob_email"],
        "reason": "again",
    }
    assert violated_constraint(
        engine, insert(user_merge_conflicts).values(**values)
    ) == "user_merge_conflicts_open_identifiers_key"
    with engine.begin() as connection:
        connection.execute(text("UPDATE user_merge_conflicts SET status = 'resolved'"))
        add(connection, user_merge_conflicts, **values)


@pytest.mark.parametrize("status", ["open", "resolved", "dismissed"])
def test_conflict_status_accepts_known_values(engine, world, status):
    """user_merge_conflicts.status accepts open, resolved and dismissed, and defaults to open."""
    with engine.begin() as connection:
        assert connection.execute(
            select(user_merge_conflicts.c.status).where(user_merge_conflicts.c.id == world["conflict"])
        ).scalar_one() == "open"
        connection.execute(
            text("UPDATE user_merge_conflicts SET status = :status"), {"status": status}
        )


def test_conflict_status_rejects_unknown_values(engine, world):
    """Any other status violates the CHECK constraint."""
    assert violated_constraint(
        engine, text("UPDATE user_merge_conflicts SET status = 'merged'")
    ) == "user_merge_conflicts_status_check"


def test_conflict_event_user_must_exist(engine, world):
    """event_user_id is optional but, when set, must name an existing user."""
    assert violated_constraint(
        engine, text("UPDATE user_merge_conflicts SET event_user_id = gen_random_uuid()")
    ) == "user_merge_conflicts_event_user_id_fkey"
    with engine.begin() as connection:
        connection.execute(text("UPDATE user_merge_conflicts SET event_user_id = matched_user_id"))


def test_conflict_needs_two_distinct_users(engine, world):
    """A conflict between a user and itself violates the CHECK constraint."""
    assert violated_constraint(
        engine, text("UPDATE user_merge_conflicts SET conflicting_user_id = matched_user_id")
    ) == "user_merge_conflicts_distinct_users_check"


def hardness(engine, type_id):
    """Return the type's is_hard and the sorted is_hard copies of its links."""
    with engine.begin() as connection:
        type_flag = connection.execute(
            select(identifier_types.c.is_hard).where(identifier_types.c.id == type_id)
        ).scalar_one()
        copies = connection.execute(
            select(user_identifiers.c.is_hard)
            .join(identifiers, identifiers.c.id == user_identifiers.c.identifier_id)
            .where(identifiers.c.identifier_type_id == type_id)
        ).scalars().all()
    return type_flag, sorted(copies)


def test_hard_type_becomes_not_hard(engine, world):
    """Hard to not hard is always allowed and updates every copy."""
    with engine.begin() as connection:
        assert set_identifier_type_hardness(connection, world["email"], False) == 2
    assert hardness(engine, world["email"]) == (False, [False, False])
    with engine.begin() as connection:
        link(connection, world["bob"], world["alice_email"], False)


def test_not_hard_type_becomes_hard_when_unshared(engine, world, caplog):
    """Not hard to hard succeeds when no identifier of the type has several users, and is logged."""
    caplog.set_level(logging.INFO, logger="db.identifier_types")
    with engine.begin() as connection:
        assert set_identifier_type_hardness(connection, world["cookie"], True) == 1
    assert hardness(engine, world["cookie"]) == (True, [True])
    [record] = [record for record in caplog.records if record.name == "db.identifier_types"]
    assert record.getMessage() == (
        "identifier type hardness set, pending caller commit "
        f"identifier_type_id={world['cookie']} was_hard=False is_hard=True user_identifiers_updated=1"
    )


def test_not_hard_type_becomes_hard_is_refused_when_shared(engine, world):
    """Not hard to hard is refused with a clear error while an identifier is shared, leaving the data untouched."""
    with engine.begin() as connection:
        link(connection, world["bob"], world["shared_cookie"], False)
    with pytest.raises(HardnessConflictError, match=str(world["shared_cookie"])), engine.begin() as connection:
        set_identifier_type_hardness(connection, world["cookie"], True)
    assert hardness(engine, world["cookie"]) == (False, [False, False])


def test_unknown_type_is_reported(engine, world):
    """Changing a type that does not exist raises LookupError."""
    with pytest.raises(LookupError), engine.begin() as connection:
        set_identifier_type_hardness(connection, uuid.uuid4(), True)
