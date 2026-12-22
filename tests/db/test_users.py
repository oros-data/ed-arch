"""Tests for processor/users.py, user resolution, through the real store against the compose postgres service.

Each case of RESOLUTION_CASES stores a sequence of receipts, one event each,
and reads back which user each event was attached to, who owns each hard
identifier, and the conflicts recorded with their reasons; users are compared
by labels given in order of appearance (A, B, ...), never by their random ids.
DOCUMENT is cpf, the one-value-per-person type of lib/domain/identifiers.py,
and anon_id is the hard, anonymous, multi-value type a pixel visitor carries,
while fbp and ip stand for the not-hard ones. The rest covers redelivery, the
filling of a missing user_id, the requires_user rule, the transaction
rollback, concurrency and the
exact database privileges the processor needs. Values are synthetic
(example.com emails, 555-01xx phones, documentation-range IPs).
"""

import hashlib
import threading
import uuid
from dataclasses import replace
from datetime import UTC, datetime
from types import MappingProxyType

import pytest
from sqlalchemy import create_engine, delete, func, insert, select, text, update
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ProgrammingError

from db.identifier_types import HardnessConflictError, set_identifier_type_hardness
from db.models import (
    event_identifiers,
    event_types,
    events,
    identifier_types,
    identifiers,
    projects,
    user_identifiers,
    user_merge_conflicts,
    users,
)
from lib.domain.identifiers import IDENTIFIER_TYPES
from lib.domain.normalized import Event, Identifier, NormalizedEvent
from processor.identifier_crypto import blind_index
from processor.keys import IdentifierKeys, Keyring
from processor.store import StoreResult, store_receipt, sync_catalogs
from processor.users import DIFFERENT_USERS, UserRequiredError, user_required

KEYS = IdentifierKeys(
    encryption=Keyring("identifier_encryption_keyring", 1, MappingProxyType({1: bytes(range(32))})),
    blind_index=Keyring("identifier_blind_index_keyring", 1, MappingProxyType({1: bytes(range(32, 64))})),
)
TIME = datetime(2026, 11, 19, 12, 0, 0, tzinfo=UTC)
DOCUMENT = "cpf"
DEFINITIONS = IDENTIFIER_TYPES
ROLE = "edarch_processor_test"
ROLE_PASSWORD = "processor-test"
EMAIL_1 = ("email", "ana@example.com")
EMAIL_2 = ("email", "bia@example.com")
EMAIL_3 = ("email", "caio@example.com")
PHONE_1 = ("phone", "+12025550101")
PHONE_2 = ("phone", "+12025550102")
PHONE_3 = ("phone", "+12025550103")
DOC_1 = (DOCUMENT, "52998224725")
DOC_2 = (DOCUMENT, "11144477735")
ANON_1 = ("anon_id", "anon-1")
ANON_2 = ("anon_id", "anon-2")
ANON_3 = ("anon_id", "anon-3")
FBP_1 = ("fbp", "fb.1.1700000000.1111111111")
IP_1 = ("ip", "192.0.2.1")


def normalized(values, body, name="page_view", position=0):
    """Return one normalized event with these (type, value) identifiers, from a receipt whose body is body."""
    receipt_id = str(uuid.uuid5(uuid.NAMESPACE_URL, body))
    return NormalizedEvent(
        event=Event(
            name=name,
            event_time=TIME,
            received_at=TIME,
            project="acme",
            source="crm",
            receipt_id=receipt_id,
            dedup_key=hashlib.sha256(f"acme\ncrm\n{body}".encode()).hexdigest(),
            position=position,
            event_key=f"{receipt_id}:{position}",
        ),
        event_properties={},
        user_properties={},
        identifiers=tuple(Identifier(type=kind, value=value, event_time=TIME) for kind, value in values),
    )


@pytest.fixture
def catalog(engine):
    """Create the acme project and sync the catalogs, which seed the repository identifier types."""
    with engine.begin() as connection:
        connection.execute(insert(projects).values(slug="acme", name="Acme"))
        return sync_catalogs(connection)


def store(engine, catalog, values, body, **options):
    """Store one receipt with one event carrying values, using the test definitions."""
    return store_receipt(engine, [normalized(values, body, **options)], KEYS, catalog, definitions=DEFINITIONS)


def identifier_id(connection, catalog, pair):
    """Return the dictionary id of a (type, value) pair."""
    kind, value = pair
    project_id = connection.execute(select(projects.c.id)).scalar_one()
    return connection.execute(
        select(identifiers.c.id).where(
            identifiers.c.identifier_type_id == catalog.identifier_types[kind],
            identifiers.c.value_bidx == blind_index(KEYS.blind_index, project_id, kind, value),
        )
    ).scalar_one_or_none()


def event_users(connection, bodies):
    """Return, for each receipt body, the set of user_id values on its event's event_identifiers rows."""
    found = []
    for body in bodies:
        digest = hashlib.sha256(f"acme\ncrm\n{body}".encode()).digest()
        rows = connection.execute(
            select(event_identifiers.c.user_id)
            .join(events, events.c.id == event_identifiers.c.event_id)
            .where(events.c.dedup_key == digest)
        ).scalars().all()
        found.append(set(rows))
    return found


def snapshot(engine, catalog, bodies, pairs):
    """Return the labelled outcome: user per event, owner per hard pair, conflicts and the number of users."""
    with engine.begin() as connection:
        labels = {}

        def label(user_id):
            """Return the letter of a user id, in order of first appearance."""
            if user_id is None:
                return None
            return labels.setdefault(user_id, "ABCDEFGH"[len(labels)])

        per_event = []
        for found in event_users(connection, bodies):
            assert len(found) == 1, "every row of an event carries the same user_id"
            per_event.append(label(next(iter(found))))
        owners = {}
        for pair in pairs:
            owner = connection.execute(
                select(user_identifiers.c.user_id).where(
                    user_identifiers.c.identifier_id == identifier_id(connection, catalog, pair),
                    user_identifiers.c.is_hard,
                )
            ).scalar_one_or_none()
            owners[pair] = label(owner)
        rows = connection.execute(select(user_merge_conflicts)).all()
        conflicts = {
            (frozenset({label(row.matched_user_id), label(row.conflicting_user_id)}), label(row.event_user_id))
            for row in rows
        }
        reasons = sorted(row.reason for row in rows)
        user_count = connection.execute(select(func.count()).select_from(users)).scalar_one()
    return per_event, owners, conflicts, len(rows), user_count, reasons


RESOLUTION_CASES = {
    "no hard identifier, no user": dict(
        events=[[FBP_1, IP_1]],
        users=[None],
        owners={},
        conflicts=set(),
        rows=0,
        count=0,
    ),
    "first hard identifier creates a user": dict(
        events=[[EMAIL_1, ANON_1]],
        users=["A"],
        owners={EMAIL_1: "A"},
        conflicts=set(),
        rows=0,
        count=1,
    ),
    "a person with an email and two phones is one user": dict(
        events=[[EMAIL_1, PHONE_1], [EMAIL_1, PHONE_2], [PHONE_2]],
        users=["A", "A", "A"],
        owners={EMAIL_1: "A", PHONE_1: "A", PHONE_2: "A"},
        conflicts=set(),
        rows=0,
        count=1,
    ),
    "a shared not-hard identifier joins nobody": dict(
        events=[[EMAIL_1, IP_1], [EMAIL_2, IP_1]],
        users=["A", "B"],
        owners={EMAIL_1: "A", EMAIL_2: "B"},
        conflicts=set(),
        rows=0,
        count=2,
    ),
    "hard identifiers of two users go to a new user with a conflict": dict(
        events=[[EMAIL_1], [PHONE_2], [EMAIL_1, PHONE_2, IP_1]],
        users=["A", "B", "C"],
        owners={EMAIL_1: "A", PHONE_2: "B"},
        conflicts={(frozenset({"A", "B"}), "C")},
        rows=1,
        count=3,
    ),
    "a repeated conflict reuses its user": dict(
        events=[[EMAIL_1], [PHONE_2], [EMAIL_1, PHONE_2], [EMAIL_1, PHONE_2, IP_1]],
        users=["A", "B", "C", "C"],
        owners={EMAIL_1: "A", PHONE_2: "B"},
        conflicts={(frozenset({"A", "B"}), "C")},
        rows=1,
        count=3,
    ),
    "another identifier pair of the same users reuses the user and records its own row": dict(
        events=[[EMAIL_1, PHONE_1], [PHONE_2], [EMAIL_1, PHONE_2], [PHONE_1, PHONE_2]],
        users=["A", "B", "C", "C"],
        owners={EMAIL_1: "A", PHONE_1: "A", PHONE_2: "B"},
        conflicts={(frozenset({"A", "B"}), "C")},
        rows=2,
        count=3,
    ),
    "the conflict user takes the hard identifiers no one owned": dict(
        events=[[EMAIL_1], [PHONE_2], [EMAIL_1, PHONE_2, EMAIL_3], [EMAIL_3]],
        users=["A", "B", "C", "C"],
        owners={EMAIL_1: "A", PHONE_2: "B", EMAIL_3: "C"},
        conflicts={(frozenset({"A", "B"}), "C")},
        rows=1,
        count=3,
    ),
    "the same email with another phone and another document is another person": dict(
        events=[[EMAIL_1, PHONE_1, DOC_1], [EMAIL_1, PHONE_2, DOC_2]],
        users=["A", "B"],
        owners={EMAIL_1: "A", PHONE_1: "A", DOC_1: "A", PHONE_2: "B", DOC_2: "B"},
        conflicts={(frozenset({"A", "B"}), "B")},
        rows=1,
        count=2,
    ),
    "the same document from another phone is the same person": dict(
        events=[[EMAIL_1, DOC_1], [PHONE_1, DOC_1]],
        users=["A", "A"],
        owners={EMAIL_1: "A", DOC_1: "A", PHONE_1: "A"},
        conflicts=set(),
        rows=0,
        count=1,
    ),
    "a first document joins the user that had none": dict(
        events=[[EMAIL_1], [EMAIL_1, DOC_1]],
        users=["A", "A"],
        owners={EMAIL_1: "A", DOC_1: "A"},
        conflicts=set(),
        rows=0,
        count=1,
    ),
    "two documents on a new event split into two users": dict(
        events=[[EMAIL_1, DOC_1, DOC_2]],
        users=["A"],
        owners={EMAIL_1: "A"},
        conflicts={(frozenset({"A", "B"}), "A")},
        rows=1,
        count=2,
    ),
    "a repeated document conflict reuses the other person's user": dict(
        events=[[EMAIL_1, DOC_1], [EMAIL_1, DOC_2], [EMAIL_1, DOC_2, IP_1]],
        users=["A", "B", "B"],
        owners={EMAIL_1: "A", DOC_1: "A", DOC_2: "B"},
        conflicts={(frozenset({"A", "B"}), "B")},
        rows=1,
        count=2,
    ),
    "pixel only: an anonymous id alone creates a user": dict(
        events=[[ANON_1, FBP_1, IP_1]],
        users=["A"],
        owners={ANON_1: "A"},
        conflicts=set(),
        rows=0,
        count=1,
    ),
    "the same anonymous id on two events is one user": dict(
        events=[[ANON_1, FBP_1], [ANON_1, IP_1]],
        users=["A", "A"],
        owners={ANON_1: "A"},
        conflicts=set(),
        rows=0,
        count=1,
    ),
    "an anonymous id then an email identifies the visitor": dict(
        events=[[ANON_1, IP_1], [ANON_1, EMAIL_1], [EMAIL_1]],
        users=["A", "A", "A"],
        owners={ANON_1: "A", EMAIL_1: "A"},
        conflicts=set(),
        rows=0,
        count=1,
    ),
    "two anonymous ids for one user": dict(
        events=[[ANON_1], [ANON_1, ANON_2], [ANON_2]],
        users=["A", "A", "A"],
        owners={ANON_1: "A", ANON_2: "A"},
        conflicts=set(),
        rows=0,
        count=1,
    ),
    "a new anonymous id with a known email joins its user": dict(
        events=[[EMAIL_1, ANON_1], [EMAIL_1, ANON_2], [ANON_2]],
        users=["A", "A", "A"],
        owners={EMAIL_1: "A", ANON_1: "A", ANON_2: "A"},
        conflicts=set(),
        rows=0,
        count=1,
    ),
    "an anonymous visitor identified by another user's email is a conflict between different users": dict(
        events=[[ANON_1], [EMAIL_1], [ANON_1, EMAIL_1], [ANON_1, EMAIL_1, IP_1], [ANON_1]],
        users=["A", "B", "C", "C", "A"],
        owners={ANON_1: "A", EMAIL_1: "B"},
        conflicts={(frozenset({"A", "B"}), "C")},
        rows=1,
        count=3,
        reasons=[DIFFERENT_USERS],
    ),
    "an anonymous visitor identified by another user's phone is a conflict between different users": dict(
        events=[[ANON_1, FBP_1], [PHONE_1], [ANON_1, PHONE_1]],
        users=["A", "B", "C"],
        owners={ANON_1: "A", PHONE_1: "B"},
        conflicts={(frozenset({"A", "B"}), "C")},
        rows=1,
        count=3,
        reasons=[DIFFERENT_USERS],
    ),
    "the anonymous id of an identified user with another user's email stays different users": dict(
        events=[[ANON_1, PHONE_1], [EMAIL_1], [ANON_1, EMAIL_1]],
        users=["A", "B", "C"],
        owners={ANON_1: "A", PHONE_1: "A", EMAIL_1: "B"},
        conflicts={(frozenset({"A", "B"}), "C")},
        rows=1,
        count=3,
        reasons=[DIFFERENT_USERS],
    ),
    "two anonymous-only users on one event are different users": dict(
        events=[[ANON_1], [ANON_2], [ANON_1, ANON_2]],
        users=["A", "B", "C"],
        owners={ANON_1: "A", ANON_2: "B"},
        conflicts={(frozenset({"A", "B"}), "C")},
        rows=1,
        count=3,
        reasons=[DIFFERENT_USERS],
    ),
    "an anonymous visitor with the email of one user and the phone of another gives a reason per pair": dict(
        events=[[ANON_1], [EMAIL_1], [PHONE_1], [ANON_1, EMAIL_1, PHONE_1]],
        users=["A", "B", "C", "D"],
        owners={ANON_1: "A", EMAIL_1: "B", PHONE_1: "C"},
        conflicts={(frozenset({"A", "B"}), "D"), (frozenset({"A", "C"}), "D"), (frozenset({"B", "C"}), "D")},
        rows=3,
        count=4,
        reasons=[DIFFERENT_USERS] * 3,
    ),
}


@pytest.mark.parametrize("case", RESOLUTION_CASES.values(), ids=RESOLUTION_CASES.keys())
def test_resolution(engine, catalog, case):
    """Each sequence of events ends with the expected users, owners and conflicts."""
    bodies = [f"event-{index}" for index in range(len(case["events"]))]
    for values, body in zip(case["events"], bodies):
        store(engine, catalog, values, body)
    per_event, owners, conflicts, rows, count, reasons = snapshot(engine, catalog, bodies, case["owners"])
    assert per_event == case["users"]
    assert owners == case["owners"]
    assert conflicts == case["conflicts"]
    assert (rows, count) == (case["rows"], case["count"])
    if "reasons" in case:
        assert reasons == case["reasons"]


def test_soft_identifiers_follow_the_user(engine, catalog):
    """The not-hard identifiers of an event are linked, not hard, to its user; a shared one to each user."""
    store(engine, catalog, [EMAIL_1, IP_1], "one")
    store(engine, catalog, [EMAIL_2, IP_1], "two")
    with engine.begin() as connection:
        anon = identifier_id(connection, catalog, IP_1)
        rows = connection.execute(
            select(user_identifiers.c.is_hard).where(user_identifiers.c.identifier_id == anon)
        ).scalars().all()
    assert rows == [False, False]


def test_conflict_row_names_event_identifiers_and_a_reason_without_values(engine, catalog):
    """The conflict holds the event, both identifiers, an open status and a reason with no value in it."""
    store(engine, catalog, [EMAIL_1], "one")
    store(engine, catalog, [PHONE_2], "two")
    store(engine, catalog, [EMAIL_1, PHONE_2], "three")
    with engine.begin() as connection:
        row = connection.execute(select(user_merge_conflicts)).one()
        event_id = connection.execute(
            select(events.c.id).where(events.c.dedup_key == hashlib.sha256(b"acme\ncrm\nthree").digest())
        ).scalar_one()
        email = identifier_id(connection, catalog, EMAIL_1)
        phone = identifier_id(connection, catalog, PHONE_2)
    assert row.event_id == event_id
    assert {row.matched_identifier_id, row.conflicting_identifier_id} == {email, phone}
    assert (row.status, row.reason) == ("open", DIFFERENT_USERS)
    for value in (EMAIL_1[1], PHONE_2[1]):
        assert value not in row.reason


def test_merged_user_resolves_through_its_root(engine, catalog):
    """Once a person merges B into A with root_user_id, an event with both identifiers goes to A with no conflict."""
    store(engine, catalog, [EMAIL_1], "one")
    store(engine, catalog, [PHONE_2], "two")
    with engine.begin() as connection:
        first, second = [next(iter(found)) for found in event_users(connection, ["one", "two"])]
        connection.execute(update(users).where(users.c.id == second).values(root_user_id=first))
    result = store(engine, catalog, [EMAIL_1, PHONE_2, PHONE_3], "three")
    assert (result.users_created, result.conflicts) == (0, 0)
    with engine.begin() as connection:
        assert event_users(connection, ["three"]) == [{first}]


def test_redelivery_creates_nothing_new(engine, catalog):
    """Storing the same receipts again creates no user, link or conflict."""
    sequence = [([EMAIL_1, PHONE_1, DOC_1], "one"), ([EMAIL_1, PHONE_2, DOC_2], "two"), ([EMAIL_1, PHONE_2], "three")]
    for values, body in sequence:
        store(engine, catalog, values, body)
    before = table_counts(engine)
    for values, body in sequence:
        assert store(engine, catalog, values, body) == StoreResult(events=0, duplicates=1, identifier_links=0)
    assert table_counts(engine) == before


def table_counts(engine):
    """Return the row counts of the identity tables."""
    with engine.begin() as connection:
        return tuple(
            connection.execute(select(func.count()).select_from(table)).scalar_one()
            for table in (users, user_identifiers, user_merge_conflicts, event_identifiers)
        )


def test_redelivery_fills_a_missing_user_id(engine, catalog):
    """An event stored with no user_id (before user resolution) gets one when its receipt is delivered again."""
    store(engine, catalog, [EMAIL_1, ANON_1], "one")
    with engine.begin() as connection:
        connection.execute(text("UPDATE event_identifiers SET user_id = NULL"))
        connection.execute(text("DELETE FROM user_identifiers"))
        connection.execute(text("DELETE FROM users"))
    result = store(engine, catalog, [EMAIL_1, ANON_1], "one")
    assert result == StoreResult(events=0, duplicates=1, identifier_links=0, users_created=1, users_filled=1)
    with engine.begin() as connection:
        (found,) = event_users(connection, ["one"])
    assert len(found) == 1 and None not in found
    again = store(engine, catalog, [EMAIL_1, ANON_1], "one")
    assert again == StoreResult(events=0, duplicates=1, identifier_links=0)


def test_redelivery_fills_only_the_events_missing_a_user(engine, catalog):
    """A fan-out receipt redelivered fills the event that lost its user and leaves the others as they are."""
    items = [normalized([EMAIL_1], "fan", position=0), normalized([PHONE_1], "fan", position=1)]
    store_receipt(engine, items, KEYS, catalog, definitions=DEFINITIONS)
    with engine.begin() as connection:
        before = dict(connection.execute(select(event_identifiers.c.event_id, event_identifiers.c.user_id)).all())
        second = connection.execute(select(events.c.id).where(events.c.position == 1)).scalar_one()
        connection.execute(update(event_identifiers).where(event_identifiers.c.event_id == second).values(user_id=None))
    result = store_receipt(engine, items, KEYS, catalog, definitions=DEFINITIONS)
    assert (result.duplicates, result.users_created, result.users_filled) == (2, 0, 1)
    with engine.begin() as connection:
        after = dict(connection.execute(select(event_identifiers.c.event_id, event_identifiers.c.user_id)).all())
    assert after == before


@pytest.mark.parametrize(
    ("requires_user", "hard_identifiers", "expected"),
    [(False, 0, False), (False, 1, False), (True, 1, False), (True, 2, False), (True, 0, True)],
)
def test_user_required_rule(requires_user, hard_identifiers, expected):
    """The chosen rule: only an event that requires a user and has no hard identifier breaks it."""
    assert user_required(requires_user, hard_identifiers) is expected


def test_event_requiring_a_user_without_hard_identifier_stores_nothing(engine, catalog):
    """A receipt with an event whose type requires a user and that has only not-hard identifiers fails and writes nothing."""
    with engine.begin() as connection:
        connection.execute(update(event_types).where(event_types.c.name == "page_view").values(requires_user=True))
    items = [normalized([EMAIL_1], "mixed", position=0), normalized([FBP_1, IP_1], "mixed", position=1)]
    with pytest.raises(UserRequiredError, match="position 1"):
        store_receipt(engine, items, KEYS, catalog, definitions=DEFINITIONS)
    with engine.begin() as connection:
        assert connection.execute(select(func.count()).select_from(events)).scalar_one() == 0
    assert table_counts(engine) == (0, 0, 0, 0)
    assert store(engine, catalog, [EMAIL_1], "ok").users_created == 1


def test_failure_after_resolution_rolls_back_users_and_conflicts(engine, catalog):
    """When the platform type module fails, no user, link or conflict of the receipt remains."""
    store(engine, catalog, [EMAIL_1], "one")
    store(engine, catalog, [PHONE_2], "two")
    before = table_counts(engine)
    with engine.begin() as connection:
        connection.execute(text("UPDATE sources SET type = 'crm-like'"))

    def failing(connection, stored):
        """Fail after the users of the event were resolved."""
        raise RuntimeError("type table rejected the event")

    items = [normalized([EMAIL_1, PHONE_2, EMAIL_3], "three")]
    with pytest.raises(RuntimeError, match="type table rejected"):
        store_receipt(engine, items, KEYS, catalog, {"crm_like": failing}, DEFINITIONS)
    assert table_counts(engine) == before


def test_concurrent_receipts_with_the_same_new_email_create_one_user(engine, catalog):
    """Receipts carrying the same new email stored at once all attach to one user."""
    barrier = threading.Barrier(4)
    errors = []

    def worker(index):
        """Store a distinct receipt with the shared email once every worker is ready."""
        barrier.wait()
        try:
            store(engine, catalog, [EMAIL_1, ("anon_id", f"anon-{index}")], f"body-{index}")
        except Exception as error:
            errors.append(error)

    threads = [threading.Thread(target=worker, args=(index,)) for index in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert errors == []
    with engine.begin() as connection:
        assert connection.execute(select(func.count()).select_from(users)).scalar_one() == 1
        found = event_users(connection, [f"body-{index}" for index in range(4)])
    assert len(set().union(*found)) == 1


PROCESSOR_GRANTS = (
    "GRANT USAGE ON SCHEMA public TO {role}",
    "GRANT SELECT ON projects TO {role}",
    "GRANT SELECT, INSERT ON sources, event_types, identifier_types, identifiers, events TO {role}",
    "GRANT UPDATE (updated_at) ON identifier_types TO {role}",
    "GRANT SELECT, INSERT, UPDATE (user_id, updated_at) ON event_identifiers TO {role}",
    "GRANT SELECT, INSERT ON users, user_identifiers, user_merge_conflicts TO {role}",
)
REVOKED = {
    "identifier_types update": "REVOKE UPDATE (updated_at) ON identifier_types FROM {role}",
    "event_identifiers select": "REVOKE SELECT ON event_identifiers FROM {role}",
    "event_identifiers update": "REVOKE UPDATE (user_id, updated_at) ON event_identifiers FROM {role}",
    "users select": "REVOKE SELECT ON users FROM {role}",
    "users insert": "REVOKE INSERT ON users FROM {role}",
    "user_identifiers select": "REVOKE SELECT ON user_identifiers FROM {role}",
    "user_identifiers insert": "REVOKE INSERT ON user_identifiers FROM {role}",
    "user_merge_conflicts select": "REVOKE SELECT ON user_merge_conflicts FROM {role}",
    "user_merge_conflicts insert": "REVOKE INSERT ON user_merge_conflicts FROM {role}",
}


@pytest.fixture
def processor_engine(engine, test_url):
    """Create a login role with PROCESSOR_GRANTS on the test database and return an engine connected as it."""
    with engine.begin() as connection:
        connection.execute(text(f"DROP ROLE IF EXISTS {ROLE}"))
        connection.execute(text(f"CREATE ROLE {ROLE} LOGIN PASSWORD '{ROLE_PASSWORD}'"))
        for statement in PROCESSOR_GRANTS:
            connection.execute(text(statement.format(role=ROLE)))
    url = make_url(test_url).set(username=ROLE, password=ROLE_PASSWORD)
    restricted = create_engine(url, connect_args={"options": "-c timezone=UTC"})
    yield restricted
    restricted.dispose()
    with engine.begin() as connection:
        connection.execute(text(f"DROP OWNED BY {ROLE}"))
        connection.execute(text(f"DROP ROLE {ROLE}"))


def full_run(engine, catalog):
    """Store a creation, a match, a conflict, a document conflict and a repaired redelivery."""
    store(engine, catalog, [EMAIL_1, PHONE_1, DOC_1, ANON_1], "one")
    store(engine, catalog, [EMAIL_1, PHONE_2], "two")
    store(engine, catalog, [EMAIL_2], "three")
    store(engine, catalog, [EMAIL_1, EMAIL_2, ANON_2], "four")
    store(engine, catalog, [EMAIL_1, DOC_2], "five")
    store(engine, catalog, [EMAIL_1, PHONE_2], "two")
    store(engine, catalog, [ANON_3], "six")
    store(engine, catalog, [ANON_3, EMAIL_2], "seven")


def test_processor_grants_are_enough(engine, processor_engine):
    """The processor's catalog sync and every user resolution path run under PROCESSOR_GRANTS alone."""
    with engine.begin() as connection:
        connection.execute(insert(projects).values(slug="acme", name="Acme"))
    with processor_engine.begin() as connection:
        catalog = sync_catalogs(connection)
    full_run(processor_engine, catalog)
    with engine.begin() as connection:
        connection.execute(text("UPDATE event_identifiers SET user_id = NULL"))
    assert store(processor_engine, catalog, [EMAIL_1, PHONE_2], "two").users_filled == 1
    assert table_counts(engine)[2] == 3
    with engine.begin() as connection:
        reasons = connection.execute(select(user_merge_conflicts.c.reason)).scalars().all()
    assert DIFFERENT_USERS in reasons


@pytest.mark.parametrize("revoke", REVOKED.values(), ids=REVOKED.keys())
def test_each_new_processor_grant_is_needed(engine, processor_engine, revoke):
    """Without any one of the privileges user resolution added, some path of the run is refused."""
    with engine.begin() as connection:
        connection.execute(insert(projects).values(slug="acme", name="Acme"))
        catalog = sync_catalogs(connection)
        connection.execute(text(revoke.format(role=ROLE)))
    with pytest.raises(ProgrammingError) as error:
        full_run(processor_engine, catalog)
        with engine.begin() as connection:
            connection.execute(text("UPDATE event_identifiers SET user_id = NULL"))
        store(processor_engine, catalog, [EMAIL_1, PHONE_2], "two")
    assert error.value.orig.sqlstate == "42501"


def test_definitions_without_one_per_person_types_never_split_people(engine, catalog):
    """When no definition is one per person, two CPFs on one user are no conflict."""
    definitions = {**IDENTIFIER_TYPES, DOCUMENT: replace(IDENTIFIER_TYPES[DOCUMENT], one_per_person=False)}
    for values, body in (([EMAIL_1, DOC_1], "one"), ([EMAIL_1, DOC_2], "two")):
        store_receipt(engine, [normalized(values, body)], KEYS, catalog, definitions=definitions)
    assert table_counts(engine)[:3] == (1, 3, 0)


@pytest.mark.parametrize("closed", ["resolved", "dismissed"])
def test_a_closed_conflict_is_not_reused(engine, catalog, closed):
    """After a person resolves or dismisses a conflict, a new conflicting event opens a new conflict and a new user."""
    store(engine, catalog, [EMAIL_1], "one")
    store(engine, catalog, [PHONE_2], "two")
    first = store(engine, catalog, [EMAIL_1, PHONE_2], "three")
    with engine.begin() as connection:
        connection.execute(update(user_merge_conflicts).values(status=closed))
    second = store(engine, catalog, [EMAIL_1, PHONE_2, IP_1], "four")
    assert (first.users_created, second.users_created, second.conflicts) == (1, 1, 1)
    with engine.begin() as connection:
        third, fourth = [next(iter(found)) for found in event_users(connection, ["three", "four"])]
        statuses = {
            row.status: row.event_user_id for row in connection.execute(select(user_merge_conflicts)).all()
        }
    assert third != fourth
    assert statuses == {closed: third, "open": fourth}


def test_owner_example_same_email_other_phone_other_cpf_is_another_person(engine, catalog):
    """With the real catalog, the same email with another phone and another CPF is a new user, a conflict and its event."""
    store(engine, catalog, [EMAIL_1, PHONE_1, DOC_1], "one")
    result = store(engine, catalog, [EMAIL_1, PHONE_2, DOC_2], "two")
    assert (result.users_created, result.conflicts) == (1, 1)
    with engine.begin() as connection:
        first, second = [next(iter(found)) for found in event_users(connection, ["one", "two"])]
        conflict = connection.execute(select(user_merge_conflicts)).one()
    assert first != second
    assert conflict.event_user_id == second
    assert conflict.status == "open"


def test_pixel_redelivery_creates_nothing_new(engine, catalog):
    """Storing anonymous-only receipts and an conflict between different users again creates no user, link or conflict."""
    sequence = [([ANON_1, FBP_1, IP_1], "one"), ([ANON_1, IP_1], "two"), ([EMAIL_1], "three"), ([ANON_1, EMAIL_1], "four")]
    for values, body in sequence:
        store(engine, catalog, values, body)
    before = table_counts(engine)
    assert before[:3] == (3, 4, 1)
    for values, body in sequence:
        assert store(engine, catalog, values, body) == StoreResult(events=0, duplicates=1, identifier_links=0)
    assert table_counts(engine) == before


def test_pixel_redelivery_fills_a_user_left_out_while_anon_id_was_soft(engine, catalog):
    """An anonymous-only event stored while anon_id was not hard gets its user when its receipt is delivered again."""
    with engine.begin() as connection:
        set_identifier_type_hardness(connection, catalog.identifier_types["anon_id"], False)
    first = store(engine, catalog, [ANON_1, FBP_1], "one")
    assert first.users_created == 0
    with engine.begin() as connection:
        assert event_users(connection, ["one"]) == [{None}]
        set_identifier_type_hardness(connection, catalog.identifier_types["anon_id"], True)
    again = store(engine, catalog, [ANON_1, FBP_1], "one")
    assert (again.users_created, again.users_filled) == (1, 1)
    with engine.begin() as connection:
        (found,) = event_users(connection, ["one"])
    assert len(found) == 1 and None not in found


def test_failed_pixel_receipt_rolls_back_its_new_user(engine, catalog):
    """When the platform type module fails, the anonymous visitor's new user and links are rolled back."""
    with engine.begin() as connection:
        connection.execute(text("INSERT INTO sources (slug, name, type) VALUES ('crm', 'crm', 'crm-like')"))

    def failing(connection, stored):
        """Fail after the users of the event were resolved."""
        raise RuntimeError("type table rejected the event")

    with pytest.raises(RuntimeError, match="type table rejected"):
        store_receipt(engine, [normalized([ANON_1, FBP_1], "one")], KEYS, catalog, {"crm_like": failing}, DEFINITIONS)
    assert table_counts(engine) == (0, 0, 0, 0)
    with engine.begin() as connection:
        connection.execute(text("UPDATE sources SET type = 'unknown'"))
    assert store(engine, catalog, [ANON_1, FBP_1], "one").users_created == 1


def test_concurrent_pixel_receipts_with_the_same_new_anon_id_create_one_user(engine, catalog):
    """Receipts carrying the same new anonymous id stored at once all attach to one user."""
    barrier = threading.Barrier(4)
    errors = []

    def worker(index):
        """Store a distinct pixel receipt with the shared anonymous id once every worker is ready."""
        barrier.wait()
        try:
            store(engine, catalog, [ANON_1, ("ip", f"192.0.2.{index + 10}")], f"pixel-{index}")
        except Exception as error:
            errors.append(error)

    threads = [threading.Thread(target=worker, args=(index,)) for index in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert errors == []
    with engine.begin() as connection:
        assert connection.execute(select(func.count()).select_from(users)).scalar_one() == 1
        found = event_users(connection, [f"pixel-{index}" for index in range(4)])
    assert len(set().union(*found)) == 1


def test_making_anon_id_hard_updates_its_links_and_refuses_a_shared_anonymous_id(engine, catalog):
    """Flipping a soft anon_id to hard updates its user_identifiers copies, and is refused, changing nothing, while one is shared."""
    anon_type = catalog.identifier_types["anon_id"]
    with engine.begin() as connection:
        set_identifier_type_hardness(connection, anon_type, False)
    store(engine, catalog, [ANON_1, EMAIL_1], "one")
    store(engine, catalog, [ANON_1, EMAIL_2], "two")
    with engine.begin() as connection:
        with pytest.raises(HardnessConflictError):
            set_identifier_type_hardness(connection, anon_type, True)
    with engine.begin() as connection:
        assert connection.execute(select(identifier_types.c.is_hard).where(identifier_types.c.id == anon_type)).scalar_one() is False
        connection.execute(delete(user_identifiers).where(user_identifiers.c.identifier_id == identifier_id(connection, catalog, ANON_1), user_identifiers.c.user_id == next(iter(event_users(connection, ["two"])[0]))))
        assert set_identifier_type_hardness(connection, anon_type, True) == 1
        hard = connection.execute(
            select(user_identifiers.c.is_hard)
            .join(identifiers, identifiers.c.id == user_identifiers.c.identifier_id)
            .where(identifiers.c.identifier_type_id == anon_type)
        ).scalars().all()
    assert hard == [True]
