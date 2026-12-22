"""Tests for processor/store.py against the compose postgres service.

Each test upgrades a throwaway database to head (see tests/db/conftest.py),
syncs the catalogs and stores normalized events the way the processor does,
then reads the rows back: deduplication of redelivered and repeated receipts,
fan-out, the identifiers dictionary, the absence of plaintext, that a
stored identifier decrypts back to the real value and is found by its blind
index, and the dispatch to a platform type module by sources.type. Values are synthetic (example.com emails, a 555-01xx phone).
"""

import hashlib
import logging
import threading
import uuid
from datetime import UTC, datetime
from types import MappingProxyType

import pytest
from sqlalchemy import func, select, text, update
from sqlalchemy.dialects.postgresql import insert

from db.models import event_identifiers, events, identifier_types, identifiers, projects, sources
from lib.domain.normalized import Event, Identifier, NormalizedEvent
from processor.identifier_crypto import blind_index, decrypt_identifier
from processor.keys import IdentifierKeys, Keyring
from processor.platform_types import StoredEvent
from processor.store import AUTO_SOURCE_TYPE, StoreResult, UnknownProjectError, store_receipt, sync_catalogs

KEYS = IdentifierKeys(
    encryption=Keyring("identifier_encryption_keyring", 1, MappingProxyType({1: bytes(range(32))})),
    blind_index=Keyring("identifier_blind_index_keyring", 1, MappingProxyType({1: bytes(range(32, 64))})),
)
RECEIVED_AT = datetime(2026, 11, 12, 10, 0, 0, 123456, tzinfo=UTC)
EVENT_TIME = datetime(2026, 11, 12, 9, 59, 58, 654321, tzinfo=UTC)
EMAIL = "ana@example.com"
PHONE = "+12025550123"


def normalized(position=0, receipt_id=None, body="{}", project="acme", source="pixel", values=None, name="page_view"):
    """Return one normalized event of a receipt whose dedup_key is the sha256 of body."""
    receipt_id = receipt_id or "4f0c2d8e-6f7a-4c1b-9a51-0d7b9c2e1f00"
    pairs = values if values is not None else [("email", EMAIL), ("phone", PHONE), ("anon_id", "anon-1")]
    return NormalizedEvent(
        event=Event(
            name=name,
            event_time=EVENT_TIME,
            received_at=RECEIVED_AT,
            project=project,
            source=source,
            receipt_id=receipt_id,
            dedup_key=hashlib.sha256(f"{project}\n{source}\n{body}".encode()).hexdigest(),
            position=position,
            event_key=f"{receipt_id}:{position}",
        ),
        event_properties={"page_url": "https://example.com/", "position": position},
        user_properties={"user_agent": "Mozilla/5.0"},
        identifiers=tuple(Identifier(type=kind, value=value, event_time=EVENT_TIME) for kind, value in pairs),
    )


@pytest.fixture
def catalog(engine):
    """Create the acme project and sync the catalogs, returning the catalog."""
    with engine.begin() as connection:
        connection.execute(insert(projects).values(slug="acme", name="Acme"))
        return sync_catalogs(connection)


def count(engine, table):
    """Return the number of rows in table."""
    with engine.begin() as connection:
        return connection.execute(select(func.count()).select_from(table)).scalar_one()


def counts(engine):
    """Return the row counts of events, identifiers and event_identifiers."""
    return tuple(count(engine, table) for table in (events, identifiers, event_identifiers))


def test_stored_identifier_decrypts_to_the_real_value_and_matches_by_blind_index(engine, catalog):
    """An email stored by the processor is found by its blind index and decrypts back to the value; no plaintext is stored."""
    result = store_receipt(engine, [normalized()], KEYS, catalog)
    assert result == StoreResult(events=1, duplicates=0, identifier_links=3, users_created=1)
    with engine.begin() as connection:
        project_id = connection.execute(select(projects.c.id).where(projects.c.slug == "acme")).scalar_one()
        email_type = catalog.identifier_types["email"]
        row = connection.execute(
            select(identifiers).where(
                identifiers.c.project_id == project_id,
                identifiers.c.identifier_type_id == email_type,
                identifiers.c.value_bidx == blind_index(KEYS.blind_index, project_id, "email", EMAIL),
            )
        ).one()
        linked_event = connection.execute(
            select(event_identifiers.c.event_id).where(event_identifiers.c.identifier_id == row.id)
        ).scalar_one()
        dump = connection.execute(text("SELECT string_agg(identifiers::text, '|') FROM identifiers")).scalar_one()
    assert decrypt_identifier(KEYS.encryption, row.enc_key_version, project_id, "email", row.value_enc) == EMAIL
    assert row.bidx_key_version == 1
    assert linked_event is not None
    for plaintext in (EMAIL, PHONE, "anon-1", EMAIL.encode().hex(), PHONE.encode().hex()):
        assert plaintext not in dump


def test_event_row_keeps_identity_times_and_properties(engine, catalog):
    """The event keeps project, source, dedup_key bytes, position, receipt_id, UTC times with microseconds and both property layers."""
    store_receipt(engine, [normalized()], KEYS, catalog)
    with engine.begin() as connection:
        row = connection.execute(select(events)).one()
        links = connection.execute(select(event_identifiers.c.event_time, event_identifiers.c.user_id)).all()
    assert row.dedup_key == hashlib.sha256(b"acme\npixel\n{}").digest()
    assert (row.position, str(row.receipt_id)) == (0, "4f0c2d8e-6f7a-4c1b-9a51-0d7b9c2e1f00")
    assert row.event_type_id == catalog.event_types["page_view"]
    assert row.event_time == EVENT_TIME and row.event_time.utcoffset().total_seconds() == 0
    assert row.received_at == RECEIVED_AT
    assert row.event_properties == {"page_url": "https://example.com/", "position": 0}
    assert row.user_properties == {"user_agent": "Mozilla/5.0"}
    assert len({user_id for _, user_id in links}) == 1 and links[0][1] is not None
    assert [event_time for event_time, _ in links] == [EVENT_TIME] * 3


def test_redelivered_receipt_stores_nothing_new(engine, catalog):
    """Storing the same receipt again inserts no event, identifier or link."""
    store_receipt(engine, [normalized()], KEYS, catalog)
    before = counts(engine)
    assert store_receipt(engine, [normalized()], KEYS, catalog) == StoreResult(events=0, duplicates=1, identifier_links=0)
    assert counts(engine) == before == (1, 3, 3)


def test_same_body_in_another_receipt_is_deduplicated(engine, catalog):
    """Another receipt with the same body for the same project and source is skipped; the first receipt_id is kept."""
    store_receipt(engine, [normalized()], KEYS, catalog)
    other = "9a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"
    assert store_receipt(engine, [normalized(receipt_id=other)], KEYS, catalog).duplicates == 1
    with engine.begin() as connection:
        assert [str(value) for value in connection.execute(select(events.c.receipt_id)).scalars()] == [
            "4f0c2d8e-6f7a-4c1b-9a51-0d7b9c2e1f00"
        ]


def test_fan_out_receipt_stores_each_position_and_each_value_once(engine, catalog):
    """A receipt with three events stores three rows, one dictionary row per value and one link per event and value."""
    items = [normalized(position=position, values=[("email", EMAIL), ("anon_id", f"anon-{position}")]) for position in range(3)]
    assert store_receipt(engine, items, KEYS, catalog) == StoreResult(
        events=3, duplicates=0, identifier_links=6, users_created=1
    )
    assert counts(engine) == (3, 4, 6)
    with engine.begin() as connection:
        assert connection.execute(select(events.c.position).order_by(events.c.position)).scalars().all() == [0, 1, 2]


def test_partially_stored_receipt_completes_on_retry(engine, catalog):
    """A retry carrying positions already stored inserts only the missing ones and links only them."""
    items = [normalized(position=position) for position in range(3)]
    store_receipt(engine, items[:1], KEYS, catalog)
    assert store_receipt(engine, items, KEYS, catalog) == StoreResult(events=2, duplicates=1, identifier_links=6)
    assert counts(engine) == (3, 3, 9)


def test_identifier_value_is_shared_across_receipts(engine, catalog):
    """The same email in receipts with different bodies reuses one dictionary row."""
    store_receipt(engine, [normalized(body="one")], KEYS, catalog)
    store_receipt(engine, [normalized(body="two", receipt_id=str(uuid.uuid4()))], KEYS, catalog)
    assert counts(engine) == (2, 3, 6)


@pytest.mark.parametrize("inactive", [False, True])
def test_unknown_or_inactive_project_stores_nothing(engine, catalog, inactive):
    """A receipt for a missing or inactive project raises UnknownProjectError and writes nothing, not even the source."""
    project = "acme" if inactive else "ghost"
    if inactive:
        with engine.begin() as connection:
            connection.execute(update(projects).values(is_active=False))
    with pytest.raises(UnknownProjectError, match=project):
        store_receipt(engine, [normalized(project=project, source="new-source")], KEYS, catalog)
    assert counts(engine) == (0, 0, 0)
    with engine.begin() as connection:
        assert connection.execute(select(sources.c.slug)).scalars().all() == ["pixel"]


def test_source_is_created_on_its_first_receipt(engine, catalog, caplog):
    """A new source of an existing project is created once with slug, name and the placeholder type."""
    caplog.set_level("INFO", logger="processor.store")
    store_receipt(engine, [normalized(source="crm-x", body="a")], KEYS, catalog)
    store_receipt(engine, [normalized(source="crm-x", body="b")], KEYS, catalog)
    with engine.begin() as connection:
        assert connection.execute(
            select(sources.c.slug, sources.c.name, sources.c.type).where(sources.c.slug != "pixel")
        ).all() == [("crm-x", "crm-x", AUTO_SOURCE_TYPE)]
    assert sum("source created on its first receipt" in record.getMessage() for record in caplog.records) == 1


def test_failure_rolls_back_the_whole_receipt(engine, catalog):
    """When any part of a receipt fails, none of its events, identifiers or links remain."""
    items = [normalized(position=0), normalized(position=1, values=[("not_a_type", "x")])]
    with pytest.raises(LookupError, match="not_a_type"):
        store_receipt(engine, items, KEYS, catalog)
    assert counts(engine) == (0, 0, 0)


def test_empty_receipt_writes_nothing(engine, catalog):
    """A receipt that normalizes to no event stores nothing and does not need its project."""
    assert store_receipt(engine, [], KEYS, catalog) == StoreResult(events=0, duplicates=0, identifier_links=0)


def test_catalog_sync_is_idempotent_and_keeps_hardness(engine, catalog):
    """A second sync adds nothing and keeps an is_hard changed in the database."""
    with engine.begin() as connection:
        connection.execute(update(identifier_types).where(identifier_types.c.name == "ip").values(is_hard=True))
        again = sync_catalogs(connection)
        hard = dict(connection.execute(select(identifier_types.c.name, identifier_types.c.is_hard)).all())
    assert dict(again.identifier_types) == dict(catalog.identifier_types)
    assert hard["ip"] is True and hard["email"] is True and hard["anon_id"] is True and hard["fbp"] is False
    assert {"page_view", "unmapped"} <= set(again.event_types)


def test_catalog_sync_warns_when_the_database_hardness_differs(engine, catalog, caplog):
    """A type whose stored is_hard differs from its definition is logged at startup."""
    caplog.set_level(logging.WARNING, logger="processor.store")
    with engine.begin() as connection:
        connection.execute(update(identifier_types).where(identifier_types.c.name == "anon_id").values(is_hard=False))
        sync_catalogs(connection)
    [record] = [record for record in caplog.records if record.name == "processor.store"]
    assert record.getMessage().endswith("identifier_type=anon_id database_is_hard=False definition_is_hard=True")


def test_catalog_sync_is_quiet_when_hardness_matches(engine, catalog, caplog):
    """A database that agrees with every definition logs no hardness warning."""
    caplog.set_level(logging.WARNING, logger="processor.store")
    with engine.begin() as connection:
        sync_catalogs(connection)
    assert [record for record in caplog.records if record.name == "processor.store"] == []


def test_concurrent_deliveries_store_the_receipt_once(engine, catalog):
    """Two workers storing the same receipt at once leave exactly one copy of every row."""
    items = [normalized(position=position) for position in range(5)]
    barrier = threading.Barrier(4)
    results, errors = [], []

    def worker():
        """Store the receipt after every worker is ready."""
        barrier.wait()
        try:
            results.append(store_receipt(engine, items, KEYS, catalog))
        except Exception as error:
            errors.append(error)

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert errors == []
    assert sorted(result.events for result in results) == [0, 0, 0, 5]
    assert counts(engine) == (5, 3, 15)


def register_source(engine, slug, source_type):
    """Register a source with its platform type, or set the type of one a migration already seeded (the pixel)."""
    with engine.begin() as connection:
        connection.execute(
            insert(sources)
            .values(slug=slug, name=slug, type=source_type)
            .on_conflict_do_update(index_elements=["slug"], set_={"type": source_type})
        )


def test_type_module_gets_each_new_event_in_the_receipt_transaction(engine, catalog):
    """The module of the source's type is called once per new event, in position order, before the commit."""
    register_source(engine, "crm-x", "crm-like")
    calls = []

    def store(connection, stored):
        """Record the call and what the receipt transaction and a separate connection see of the event."""
        mine = connection.execute(select(func.count()).select_from(events).where(events.c.id == stored.event_id))
        with engine.connect() as other:
            outside = other.execute(select(func.count()).select_from(events).where(events.c.id == stored.event_id))
            calls.append((stored, mine.scalar_one(), outside.scalar_one()))

    items = [normalized(position=position, source="crm-x") for position in (2, 0, 1)]
    result = store_receipt(engine, items, KEYS, catalog, {"crm_like": store})
    assert result == StoreResult(events=3, duplicates=0, identifier_links=9, users_created=1)
    with engine.begin() as connection:
        project_id = connection.execute(select(projects.c.id).where(projects.c.slug == "acme")).scalar_one()
        source_id = connection.execute(select(sources.c.id).where(sources.c.slug == "crm-x")).scalar_one()
        ids = dict(connection.execute(select(events.c.position, events.c.id)).all())
    assert [stored.item.event.position for stored, _, _ in calls] == [0, 1, 2]
    assert all(isinstance(stored, StoredEvent) for stored, _, _ in calls)
    assert [(stored.event_id, stored.project_id, stored.source_id) for stored, _, _ in calls] == [
        (ids[position], project_id, source_id) for position in (0, 1, 2)
    ]
    assert [(mine, outside) for _, mine, outside in calls] == [(1, 0)] * 3


def test_type_module_is_not_called_for_duplicates(engine, catalog):
    """A redelivered receipt inserts no event, so the type module is not called again."""
    register_source(engine, "crm-x", "crm-like")
    calls = []
    types = {"crm_like": lambda connection, stored: calls.append(stored.item.event.position)}
    store_receipt(engine, [normalized(source="crm-x")], KEYS, catalog, types)
    store_receipt(engine, [normalized(source="crm-x")], KEYS, catalog, types)
    assert calls == [0]


@pytest.mark.parametrize("source_type", ["pixel", "unknown", "crm-other"])
def test_type_without_module_is_stored_by_the_core_alone(engine, catalog, source_type):
    """A source whose type has no module, the pixel included, stores the core rows and calls no module."""
    register_source(engine, "pixel", source_type)
    calls = []
    types = {"crm_like": lambda connection, stored: calls.append(stored)}
    assert store_receipt(engine, [normalized()], KEYS, catalog, types) == StoreResult(
        events=1, duplicates=0, identifier_links=3, users_created=1
    )
    assert calls == []
    assert counts(engine) == (1, 3, 3)


def test_failing_type_module_rolls_back_the_whole_receipt(engine, catalog):
    """When the type module raises, no event, identifier or link of the receipt remains, and a retry stores it."""
    register_source(engine, "crm-x", "crm-like")
    seen = []

    def failing(connection, stored):
        """Fail on the second event, after the first one went through."""
        seen.append(stored.item.event.position)
        if stored.item.event.position == 1:
            raise RuntimeError("type table rejected the event")

    items = [normalized(position=position, source="crm-x") for position in range(3)]
    with pytest.raises(RuntimeError, match="type table rejected"):
        store_receipt(engine, items, KEYS, catalog, {"crm_like": failing})
    assert seen == [0, 1]
    assert counts(engine) == (0, 0, 0)
    calls = []
    retry = store_receipt(engine, items, KEYS, catalog, {"crm_like": lambda connection, stored: calls.append(stored)})
    assert retry == StoreResult(events=3, duplicates=0, identifier_links=9, users_created=1)
    assert len(calls) == 3
