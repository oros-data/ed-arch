"""Contract of the lib.receipts interface: every receipt store adapter must pass these tests.

They run against the in-memory store of tests/support/cloud_fakes.py, which
the receiver and processor tests use as their stand-in, against the Firestore
adapter when FIRESTORE_EMULATOR_HOST points at a running Firestore emulator
(each run writes to a fresh collection), and against the DynamoDB adapter on
moto when MOTO_ENDPOINT_URL is set and on DynamoDB Local, which checks
expressions as strictly as DynamoDB does, when DYNAMODB_LOCAL_ENDPOINT_URL is
set (tests/support/aws_emulators.py; each test creates its own table and
deletes it afterwards). A new adapter joins by adding its backend to the
store fixture.
"""

import asyncio
import os
import uuid
from datetime import UTC, datetime, timedelta

import pytest

from aws_emulators import (
    adapter_environ,
    admin_client,
    emulator_endpoint,
    use_local_credentials,
)
from cloud.aws.receipts import dynamodb_receipt_store
from cloud.gcp.receipts import firestore_receipt_store
from cloud_fakes import memory_receipt_store
from receipt_index import INDEX_ATTRIBUTES
from lib.receipts import (
    LISTED_FIELDS,
    ReceiptExistsError,
    ReceiptNotFoundError,
    ReceiptQuery,
    ReceiptStoreError,
    StaleReceiptError,
)

RECEIVED_AT = datetime(2026, 11, 5, 11, 59, 0, 123456, tzinfo=UTC)
PROCESSED_AT = datetime(2026, 11, 5, 12, 0, 0, 654321, tzinfo=UTC)
FAILED_AT = datetime(2026, 11, 5, 12, 1, 0, 111111, tzinfo=UTC)
REPUBLISHED_AT = datetime(2026, 11, 5, 13, 0, 0, 222222, tzinfo=UTC)
CUTOFF = RECEIVED_AT + timedelta(hours=1)
PUBLISH_FAILED_AT = datetime(2026, 11, 5, 13, 0, 1, 333333, tzinfo=UTC)
DEAD_AT = datetime(2026, 11, 5, 14, 0, 0, 444444, tzinfo=UTC)


def memory_backend(monkeypatch):
    """Yield the in-memory receipt store."""
    yield memory_receipt_store()


def firestore_backend(monkeypatch):
    """Yield the Firestore adapter on a fresh collection of the emulator, skipping without one."""
    if not os.environ.get("FIRESTORE_EMULATOR_HOST"):
        pytest.skip("FIRESTORE_EMULATOR_HOST is not set")
    yield firestore_receipt_store(
        {**os.environ, "FIRESTORE_COLLECTION": f"contract-{uuid.uuid4().hex}"}
    )


def dynamodb_backend(variable):
    """Return the backend of the DynamoDB adapter on the emulator endpoint in variable, on a fresh table per test."""

    def backend(monkeypatch):
        """Create a table as infra/aws/dynamodb.tf does, yield the adapter on it, then delete it."""
        endpoint = emulator_endpoint(variable)
        use_local_credentials(monkeypatch)
        table = f"contract-{uuid.uuid4().hex}"
        admin = admin_client("dynamodb", endpoint)
        admin.create_table(
            TableName=table,
            KeySchema=[{"AttributeName": "receipt_id", "KeyType": "HASH"}],
            AttributeDefinitions=[
                {"AttributeName": name, "AttributeType": "S"}
                for name in ("receipt_id", "status", "received_at")
            ],
            GlobalSecondaryIndexes=[
                {
                    "IndexName": "status-received_at",
                    "KeySchema": [
                        {"AttributeName": "status", "KeyType": "HASH"},
                        {"AttributeName": "received_at", "KeyType": "RANGE"},
                    ],
                    "Projection": {"ProjectionType": "INCLUDE", "NonKeyAttributes": INDEX_ATTRIBUTES},
                }
            ],
            BillingMode="PAY_PER_REQUEST",
        )
        admin.get_waiter("table_exists").wait(TableName=table)
        try:
            yield dynamodb_receipt_store(adapter_environ(endpoint, DYNAMODB_TABLE=table))
        finally:
            admin.delete_table(TableName=table)

    return backend


BACKENDS = {
    "memory": memory_backend,
    "firestore": firestore_backend,
    "dynamodb-moto": dynamodb_backend("MOTO_ENDPOINT_URL"),
    "dynamodb-local": dynamodb_backend("DYNAMODB_LOCAL_ENDPOINT_URL"),
}


@pytest.fixture(params=sorted(BACKENDS))
def store(request, monkeypatch):
    """Yield one receipt store per backend, with create run on one event loop for the whole test."""
    backend = BACKENDS[request.param](monkeypatch)
    receipts = next(backend)
    loop = asyncio.new_event_loop()
    yield receipts, lambda receipt: loop.run_until_complete(receipts.create(receipt))
    loop.close()
    backend.close()


def new_receipt(body='{"a":1}', received_at=RECEIVED_AT, project="acme", source="pixel", status="received"):
    """Return a receipt as the receiver builds it, with a fresh receipt_id."""
    return {
        "receipt_id": str(uuid.uuid4()),
        "project": project,
        "source": source,
        "received_at": received_at,
        "body": body,
        "dedup_key": "ab" * 32,
        "status": status,
    }


def listed_ids(receipts, **query):
    """Return the receipt_ids list_receipts returns for a query with the given fields, in order."""
    settings = {"status": "received", "received_before": CUTOFF, "limit": 100, **query}
    return [stored.fields["receipt_id"] for stored in receipts.list_receipts(ReceiptQuery(**settings))]


def test_created_receipt_reads_back_with_every_field(store):
    """read returns every created field, received_at as a UTC datetime, and a version."""
    receipts, create = store
    receipt = new_receipt()
    create(receipt)
    stored = receipts.read(receipt["receipt_id"])
    assert dict(stored.fields) == receipt
    assert stored.fields["received_at"].utcoffset() == timedelta(0)
    assert stored.version is not None


def test_unknown_receipt_reads_as_none(store):
    """read of a receipt_id never created returns None."""
    receipts, _ = store
    assert receipts.read(str(uuid.uuid4())) is None


def test_second_create_raises_exists_and_keeps_the_first(store):
    """create only writes when no receipt has that receipt_id; the stored one stays unchanged."""
    receipts, create = store
    receipt = new_receipt()
    create(receipt)
    with pytest.raises(ReceiptExistsError):
        create({**receipt, "body": '{"b":2}'})
    assert receipts.read(receipt["receipt_id"]).fields["body"] == '{"a":1}'


def test_mark_processed_sets_status_and_processed_at_only(store):
    """mark_processed at the read version adds processed_at, sets status processed and changes the version."""
    receipts, create = store
    receipt = new_receipt()
    create(receipt)
    before = receipts.read(receipt["receipt_id"])
    receipts.mark_processed(receipt["receipt_id"], before.version, PROCESSED_AT)
    after = receipts.read(receipt["receipt_id"])
    assert dict(after.fields) == {**receipt, "status": "processed", "processed_at": PROCESSED_AT}
    assert after.fields["processed_at"].utcoffset() == timedelta(0)
    assert after.version != before.version


def test_mark_processed_with_a_stale_version_raises_and_writes_nothing(store):
    """Two marks conditioned on the same read: the second raises StaleReceiptError and changes nothing."""
    receipts, create = store
    receipt = new_receipt()
    create(receipt)
    version = receipts.read(receipt["receipt_id"]).version
    receipts.mark_processed(receipt["receipt_id"], version, PROCESSED_AT)
    with pytest.raises(StaleReceiptError):
        receipts.mark_processed(receipt["receipt_id"], version, PROCESSED_AT + timedelta(seconds=1))
    assert receipts.read(receipt["receipt_id"]).fields["processed_at"] == PROCESSED_AT


def test_mark_processed_after_another_write_raises_stale(store):
    """A receipt marked failed after it was read is not marked processed with the old version."""
    receipts, create = store
    receipt = new_receipt()
    create(receipt)
    version = receipts.read(receipt["receipt_id"]).version
    receipts.mark_failed(receipt["receipt_id"], "DataError", "fixed reason", FAILED_AT)
    with pytest.raises(StaleReceiptError):
        receipts.mark_processed(receipt["receipt_id"], version, PROCESSED_AT)
    fields = receipts.read(receipt["receipt_id"]).fields
    assert fields["status"] == "failed"
    assert "processed_at" not in fields


def test_mark_processed_of_a_missing_receipt_raises_stale(store):
    """mark_processed of a receipt that does not exist raises StaleReceiptError and creates nothing."""
    receipts, create = store
    other = new_receipt()
    create(other)
    version = receipts.read(other["receipt_id"]).version
    missing = str(uuid.uuid4())
    with pytest.raises(StaleReceiptError):
        receipts.mark_processed(missing, version, PROCESSED_AT)
    assert receipts.read(missing) is None


def test_mark_failed_sets_the_failure_fields(store):
    """mark_failed sets status failed, error_type, error_message and a UTC failed_at, and nothing else."""
    receipts, create = store
    receipt = new_receipt()
    create(receipt)
    receipts.mark_failed(receipt["receipt_id"], "DataError", "fixed reason", FAILED_AT)
    fields = receipts.read(receipt["receipt_id"]).fields
    assert dict(fields) == {
        **receipt,
        "status": "failed",
        "error_type": "DataError",
        "error_message": "fixed reason",
        "failed_at": FAILED_AT,
    }
    assert fields["failed_at"].utcoffset() == timedelta(0)


def test_mark_failed_is_not_conditioned_on_a_version(store):
    """mark_failed writes whatever the receipt's current version, so a second failure overwrites the first."""
    receipts, create = store
    receipt = new_receipt()
    create(receipt)
    receipts.mark_failed(receipt["receipt_id"], "DataError", "first", FAILED_AT)
    receipts.mark_failed(receipt["receipt_id"], "ValueError", "second", FAILED_AT)
    fields = receipts.read(receipt["receipt_id"]).fields
    assert (fields["error_type"], fields["error_message"]) == ("ValueError", "second")


def test_mark_failed_of_a_missing_receipt_raises_not_found(store):
    """mark_failed of a receipt that does not exist raises ReceiptNotFoundError and creates nothing."""
    receipts, _ = store
    missing = str(uuid.uuid4())
    with pytest.raises(ReceiptNotFoundError):
        receipts.mark_failed(missing, "DataError", "fixed reason", FAILED_AT)
    assert receipts.read(missing) is None


@pytest.mark.parametrize("error", [ReceiptExistsError, StaleReceiptError, ReceiptNotFoundError])
def test_store_errors_are_never_classified_as_permanent_data_errors(error):
    """The processor treats ValueError and LookupError as permanent; the store's errors are neither."""
    assert issubclass(error, ReceiptStoreError)
    assert not issubclass(error, (ValueError, LookupError))


def test_list_selects_one_status_received_strictly_before_the_cutoff(store):
    """list_receipts returns the receipts of the status received before received_before, never at or after it."""
    receipts, create = store
    old = new_receipt(received_at=RECEIVED_AT)
    at_cutoff = new_receipt(received_at=CUTOFF)
    late = new_receipt(received_at=CUTOFF + timedelta(seconds=1))
    failed = new_receipt(status="failed")
    processed = new_receipt(status="processed")
    for receipt in (old, at_cutoff, late, failed, processed):
        create(receipt)
    assert listed_ids(receipts) == [old["receipt_id"]]
    assert listed_ids(receipts, status="failed") == [failed["receipt_id"]]
    assert listed_ids(receipts, status="processed") == [processed["receipt_id"]]


def listed_fields(fields):
    """Return the LISTED_FIELDS of receipt fields, the ones list_receipts returns."""
    return {name: value for name, value in fields.items() if name in LISTED_FIELDS}


def test_list_returns_the_listed_fields_and_the_version_read_returns(store):
    """A listed receipt carries its LISTED_FIELDS, never the body, and the same version read gives, so it can be marked."""
    receipts, create = store
    receipt = new_receipt()
    create(receipt)
    (listed,) = receipts.list_receipts(ReceiptQuery(status="received", received_before=CUTOFF, limit=10))
    assert dict(listed.fields) == listed_fields(receipt)
    assert "body" not in listed.fields
    assert listed.fields["received_at"].utcoffset() == timedelta(0)
    assert listed.version == receipts.read(receipt["receipt_id"]).version
    receipts.mark_republished(receipt["receipt_id"], listed.version, REPUBLISHED_AT)


def test_list_filters_by_project_and_source(store):
    """project and source, when set, each restrict the selection; unset they select every value."""
    receipts, create = store
    acme_pixel = new_receipt(project="acme", source="pixel")
    acme_crm = new_receipt(project="acme", source="crm", received_at=RECEIVED_AT + timedelta(seconds=1))
    other_pixel = new_receipt(project="other", source="pixel", received_at=RECEIVED_AT + timedelta(seconds=2))
    for receipt in (acme_pixel, acme_crm, other_pixel):
        create(receipt)
    ids = [receipt["receipt_id"] for receipt in (acme_pixel, acme_crm, other_pixel)]
    assert listed_ids(receipts) == ids
    assert listed_ids(receipts, project="acme") == ids[:2]
    assert listed_ids(receipts, source="pixel") == [ids[0], ids[2]]
    assert listed_ids(receipts, project="acme", source="crm") == [ids[1]]
    assert listed_ids(receipts, project="missing") == []


def test_list_orders_by_received_at_then_receipt_id_and_pages_with_limit_and_after(store):
    """The order is stable, ties on received_at broken by receipt_id, and paging with after visits each receipt once."""
    receipts, create = store
    tied = [new_receipt(received_at=RECEIVED_AT) for _ in range(3)]
    earlier = new_receipt(received_at=RECEIVED_AT - timedelta(minutes=1))
    later = new_receipt(received_at=RECEIVED_AT + timedelta(minutes=1))
    for receipt in (*tied, later, earlier):
        create(receipt)
    expected = [
        earlier["receipt_id"],
        *sorted(receipt["receipt_id"] for receipt in tied),
        later["receipt_id"],
    ]
    assert listed_ids(receipts) == expected
    pages, after = [], None
    while True:
        page = receipts.list_receipts(
            ReceiptQuery(status="received", received_before=CUTOFF, limit=2, after=after)
        )
        if not page:
            break
        assert len(page) <= 2
        pages.extend(stored.fields["receipt_id"] for stored in page)
        after = (page[-1].fields["received_at"], page[-1].fields["receipt_id"])
    assert pages == expected


def test_mark_republished_moves_a_failed_receipt_back_to_received_and_counts(store):
    """mark_republished sets status received, counts each republish and keeps every other field, the failure ones too."""
    receipts, create = store
    receipt = new_receipt()
    create(receipt)
    receipts.mark_failed(receipt["receipt_id"], "DataError", "fixed reason", FAILED_AT)
    before = receipts.read(receipt["receipt_id"])
    receipts.mark_republished(receipt["receipt_id"], before.version, REPUBLISHED_AT)
    after = receipts.read(receipt["receipt_id"])
    assert dict(after.fields) == {
        **before.fields,
        "status": "received",
        "republish_count": 1,
        "republished_at": REPUBLISHED_AT,
    }
    assert after.fields["republished_at"].utcoffset() == timedelta(0)
    assert after.version != before.version
    later = REPUBLISHED_AT + timedelta(hours=1)
    receipts.mark_republished(receipt["receipt_id"], after.version, later)
    fields = receipts.read(receipt["receipt_id"]).fields
    assert (fields["status"], fields["republish_count"], fields["republished_at"]) == ("received", 2, later)


def test_mark_republished_with_a_stale_version_raises_and_writes_nothing(store):
    """A receipt marked processed since it was read is never moved back or counted."""
    receipts, create = store
    receipt = new_receipt()
    create(receipt)
    version = receipts.read(receipt["receipt_id"]).version
    receipts.mark_processed(receipt["receipt_id"], version, PROCESSED_AT)
    processed = receipts.read(receipt["receipt_id"])
    with pytest.raises(StaleReceiptError):
        receipts.mark_republished(receipt["receipt_id"], version, REPUBLISHED_AT)
    assert receipts.read(receipt["receipt_id"]) == processed


def test_two_claims_on_one_read_republish_once(store):
    """Two republishes conditioned on the same read: the second raises StaleReceiptError, the count stays 1."""
    receipts, create = store
    receipt = new_receipt()
    create(receipt)
    version = receipts.read(receipt["receipt_id"]).version
    receipts.mark_republished(receipt["receipt_id"], version, REPUBLISHED_AT)
    with pytest.raises(StaleReceiptError):
        receipts.mark_republished(receipt["receipt_id"], version, REPUBLISHED_AT)
    assert receipts.read(receipt["receipt_id"]).fields["republish_count"] == 1


def test_mark_republished_of_a_missing_receipt_raises_stale(store):
    """mark_republished of a receipt that does not exist raises StaleReceiptError and creates nothing."""
    receipts, create = store
    other = new_receipt()
    create(other)
    version = receipts.read(other["receipt_id"]).version
    missing = str(uuid.uuid4())
    with pytest.raises(StaleReceiptError):
        receipts.mark_republished(missing, version, REPUBLISHED_AT)
    assert receipts.read(missing) is None


def test_list_carries_the_republish_and_dead_fields(store):
    """The fields the reprocessor decides on, error_type, republish_count, republished_at, publish_failure_count and dead_reason, are listed; the other failure fields are not."""
    receipts, create = store
    receipt = new_receipt()
    create(receipt)
    receipts.mark_failed(receipt["receipt_id"], "DataError", "fixed reason", FAILED_AT)
    claimed = receipts.mark_republished(receipt["receipt_id"], receipts.read(receipt["receipt_id"]).version, REPUBLISHED_AT)
    receipts.mark_publish_failed(receipt["receipt_id"], claimed, "failed", None, PUBLISH_FAILED_AT)
    version = receipts.read(receipt["receipt_id"]).version
    receipts.mark_dead(receipt["receipt_id"], version, "exhausted", DEAD_AT)
    (listed,) = receipts.list_receipts(ReceiptQuery(status="dead", received_before=CUTOFF, limit=10))
    assert dict(listed.fields) == {
        **listed_fields(receipt),
        "status": "dead",
        "error_type": "DataError",
        "republish_count": 0,
        "publish_failure_count": 1,
        "dead_reason": "exhausted",
    }


def test_list_selects_received_from_inclusive(store):
    """received_from keeps the receipts received at or after it, and with received_before makes an interval."""
    receipts, create = store
    before = new_receipt(received_at=RECEIVED_AT - timedelta(microseconds=1))
    at = new_receipt(received_at=RECEIVED_AT)
    after = new_receipt(received_at=RECEIVED_AT + timedelta(minutes=1))
    for receipt in (before, at, after):
        create(receipt)
    assert listed_ids(receipts, received_from=RECEIVED_AT) == [at["receipt_id"], after["receipt_id"]]
    assert listed_ids(
        receipts, received_from=RECEIVED_AT, received_before=RECEIVED_AT + timedelta(minutes=1)
    ) == [at["receipt_id"]]
    assert listed_ids(receipts, received_from=CUTOFF) == []


def page_through(receipts, limit, claim=False, **query):
    """Return every receipt_id list_receipts returns page by page after the last position, claiming each listed receipt first when claim is set."""
    seen, after = [], None
    while True:
        page = receipts.list_receipts(
            ReceiptQuery(**{"status": "received", "received_before": CUTOFF, "limit": limit, "after": after, **query})
        )
        assert len(page) <= limit
        for stored in page:
            if claim:
                receipts.mark_republished(stored.fields["receipt_id"], stored.version, REPUBLISHED_AT)
        seen.extend(stored.fields["receipt_id"] for stored in page)
        if len(page) < limit:
            return seen
        after = (page[-1].fields["received_at"], page[-1].fields["receipt_id"])


@pytest.mark.parametrize("limit", [1, 3, 7, 40])
def test_paging_with_many_ties_returns_each_receipt_once_in_order(store, limit):
    """Pages over runs of receipts tied on received_at, on page boundaries and inside pages, never repeat or skip one."""
    receipts, create = store
    created = []
    for offset, count in ((0, 1), (1, 9), (2, 1), (3, 13), (4, 2)):
        created.extend(new_receipt(received_at=RECEIVED_AT + timedelta(seconds=offset)) for _ in range(count))
    for receipt in created:
        create(receipt)
    expected = [receipt["receipt_id"] for receipt in sorted(created, key=lambda item: (item["received_at"], item["receipt_id"]))]
    assert page_through(receipts, limit) == expected


def test_paging_while_claiming_failed_receipts_out_of_the_status_misses_none(store):
    """Claiming every listed failed receipt moves it to received, and paging on after the last position still visits every failed one once."""
    receipts, create = store
    created = [new_receipt(received_at=RECEIVED_AT + timedelta(seconds=index // 3)) for index in range(17)]
    for receipt in created:
        create(receipt)
        receipts.mark_failed(receipt["receipt_id"], "DataError", "fixed reason", FAILED_AT)
    seen = page_through(receipts, 4, claim=True, status="failed")
    assert sorted(seen) == sorted(receipt["receipt_id"] for receipt in created)
    assert len(seen) == len(set(seen))
    assert listed_ids(receipts, status="failed") == []


def test_paging_filters_by_project_with_ties(store):
    """With a project filter, ties and pages still visit every receipt of that project once and none of another."""
    receipts, create = store
    mine = [new_receipt(project="acme") for _ in range(6)]
    others = [new_receipt(project="other") for _ in range(6)]
    for receipt in (*mine, *others):
        create(receipt)
    assert page_through(receipts, 2, project="acme") == sorted(receipt["receipt_id"] for receipt in mine)


def test_mark_republished_returns_the_new_version(store):
    """mark_republished returns the version the receipt has after it, the one read returns."""
    receipts, create = store
    receipt = new_receipt()
    create(receipt)
    before = receipts.read(receipt["receipt_id"]).version
    claimed = receipts.mark_republished(receipt["receipt_id"], before, REPUBLISHED_AT)
    assert claimed == receipts.read(receipt["receipt_id"]).version
    assert claimed != before


def test_mark_publish_failed_gives_the_claim_back_and_counts_the_failure(store):
    """After a failed publish the receipt is back to its status and republished_at, its republish_count is not spent, and the failure is counted apart."""
    receipts, create = store
    receipt = new_receipt()
    create(receipt)
    receipts.mark_failed(receipt["receipt_id"], "DataError", "fixed reason", FAILED_AT)
    first = receipts.mark_republished(receipt["receipt_id"], receipts.read(receipt["receipt_id"]).version, REPUBLISHED_AT)
    receipts.mark_failed(receipt["receipt_id"], "DataError", "fixed reason", FAILED_AT)
    before = receipts.read(receipt["receipt_id"])
    later = REPUBLISHED_AT + timedelta(hours=1)
    claimed = receipts.mark_republished(receipt["receipt_id"], before.version, later)
    receipts.mark_publish_failed(receipt["receipt_id"], claimed, "failed", REPUBLISHED_AT, PUBLISH_FAILED_AT)
    after = receipts.read(receipt["receipt_id"]).fields
    assert dict(after) == {
        **before.fields,
        "status": "failed",
        "republish_count": 1,
        "republished_at": REPUBLISHED_AT,
        "publish_failure_count": 1,
        "publish_failed_at": PUBLISH_FAILED_AT,
    }
    assert after["publish_failed_at"].utcoffset() == timedelta(0)
    assert first != claimed


def test_mark_publish_failed_without_an_earlier_republish_removes_republished_at(store):
    """A first claim given back leaves no republished_at and a republish_count of 0."""
    receipts, create = store
    receipt = new_receipt()
    create(receipt)
    claimed = receipts.mark_republished(receipt["receipt_id"], receipts.read(receipt["receipt_id"]).version, REPUBLISHED_AT)
    receipts.mark_publish_failed(receipt["receipt_id"], claimed, "received", None, PUBLISH_FAILED_AT)
    fields = receipts.read(receipt["receipt_id"]).fields
    assert "republished_at" not in fields
    assert (fields["status"], fields["republish_count"], fields["publish_failure_count"]) == ("received", 0, 1)


def test_mark_publish_failed_after_another_write_raises_stale(store):
    """A claim given back after the receipt changed (processed meanwhile) raises StaleReceiptError and writes nothing."""
    receipts, create = store
    receipt = new_receipt()
    create(receipt)
    claimed = receipts.mark_republished(receipt["receipt_id"], receipts.read(receipt["receipt_id"]).version, REPUBLISHED_AT)
    receipts.mark_processed(receipt["receipt_id"], claimed, PROCESSED_AT)
    processed = receipts.read(receipt["receipt_id"])
    with pytest.raises(StaleReceiptError):
        receipts.mark_publish_failed(receipt["receipt_id"], claimed, "received", None, PUBLISH_FAILED_AT)
    assert receipts.read(receipt["receipt_id"]) == processed


def test_mark_dead_sets_the_dead_fields_and_a_dead_receipt_can_be_republished(store):
    """mark_dead sets status dead, dead_reason and a UTC dead_at; mark_republished moves it back to received, keeping the dead fields."""
    receipts, create = store
    receipt = new_receipt()
    create(receipt)
    before = receipts.read(receipt["receipt_id"])
    receipts.mark_dead(receipt["receipt_id"], before.version, "invalid", DEAD_AT)
    dead = receipts.read(receipt["receipt_id"])
    assert dict(dead.fields) == {**receipt, "status": "dead", "dead_reason": "invalid", "dead_at": DEAD_AT}
    assert dead.fields["dead_at"].utcoffset() == timedelta(0)
    assert listed_ids(receipts) == []
    assert listed_ids(receipts, status="dead") == [receipt["receipt_id"]]
    receipts.mark_republished(receipt["receipt_id"], dead.version, REPUBLISHED_AT)
    fields = receipts.read(receipt["receipt_id"]).fields
    assert (fields["status"], fields["republish_count"], fields["dead_reason"]) == ("received", 1, "invalid")


def test_mark_dead_with_a_stale_version_raises_and_writes_nothing(store):
    """A receipt that changed since it was read is not marked dead."""
    receipts, create = store
    receipt = new_receipt()
    create(receipt)
    version = receipts.read(receipt["receipt_id"]).version
    receipts.mark_processed(receipt["receipt_id"], version, PROCESSED_AT)
    processed = receipts.read(receipt["receipt_id"])
    with pytest.raises(StaleReceiptError):
        receipts.mark_dead(receipt["receipt_id"], version, "exhausted", DEAD_AT)
    with pytest.raises(StaleReceiptError):
        receipts.mark_dead(str(uuid.uuid4()), version, "exhausted", DEAD_AT)
    assert receipts.read(receipt["receipt_id"]) == processed
