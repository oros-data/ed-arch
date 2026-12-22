"""Tests for the reprocessor in reprocessor/republish.py and its entrypoint reprocessor/__main__.py.

The receipt store is the in-memory one of tests/support/cloud_fakes.py, the
publisher a recording fake and time a fake clock, so no emulator is needed
and no test sleeps. tests/reprocessor/test_republish_emulators.py runs the
same job against the Firestore and Pub/Sub emulators.
"""

import dataclasses
import logging
import os
import subprocess
import sys
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from google.api_core.exceptions import ServiceUnavailable

import reprocessor.__main__ as entrypoint
from cloud_fakes import memory_checkpoint_store, memory_receipt_store
from lib.messages import build_receipt_message, parse_receipt_message
from lib.messaging import Publisher
from lib.receipts import ReceiptQuery
from reprocessor import republish

ROOT = Path(__file__).resolve().parents[2]
NOW = datetime(2026, 11, 19, 12, 0, 0, tzinfo=UTC)
OLD = NOW - timedelta(hours=2)
RECENT = NOW - timedelta(minutes=5)
REQUEST_ID = "run-1"


def receipt(status="received", received_at=OLD, project="acme", source="pixel", **extra):
    """Return a stored receipt as the receiver writes it (and the processor may mark it), with a fresh receipt_id."""
    return {
        "receipt_id": str(uuid.uuid4()),
        "project": project,
        "source": source,
        "received_at": received_at,
        "body": '{"a":1}',
        "dedup_key": "ab" * 32,
        "status": status,
        **extra,
    }


def failed(error_type="DataError", **extra):
    """Return a receipt the processor marked failed with error_type."""
    return receipt(
        status="failed",
        error_type=error_type,
        error_message="fixed reason",
        failed_at=OLD + timedelta(seconds=1),
        **extra,
    )


def settings(**overrides):
    """Return the settings of the defaults with overrides applied, pacing off."""
    return dataclasses.replace(
        republish.load_settings({"REPROCESSOR_MAX_PER_SECOND": "0"}), **overrides
    )


def recording_publisher(published, error=None):
    """Return a Publisher that appends each message's data to published and returns ids, or raises error."""

    async def publish(data):
        """Record data and return its message id, or raise the configured error."""
        if error is not None:
            raise error
        published.append(data)
        return f"m-{len(published)}"

    return Publisher(publish=publish, topic="events", check="the fake topic is reachable")


def run_job(
    records,
    config=None,
    publish_error=None,
    writes=None,
    errors=None,
    pace=None,
    store=None,
    now=NOW,
    checkpoints=None,
    elapsed=None,
):
    """Run reprocess over records with config, returning (summary, published messages as dicts, writes)."""
    writes = [] if writes is None else writes
    published = []
    receipts = store or memory_receipt_store(records, writes, errors)
    run, close = republish.run_publishes()
    try:
        summary = republish.reprocess(
            receipts,
            recording_publisher(published, publish_error),
            checkpoints or memory_checkpoint_store(),
            config or settings(),
            REQUEST_ID,
            run,
            clock=lambda: now,
            pace=pace or (lambda: None),
            elapsed=elapsed or (lambda: 0.0),
        )
    finally:
        close()
    return summary, [parse_receipt_message(data) for data in published], writes


def as_records(*receipts):
    """Return the records dict of the in-memory store holding receipts."""
    return {item["receipt_id"]: dict(item) for item in receipts}


def published_ids(messages):
    """Return the receipt_ids of the published messages, in order."""
    return [message["receipt_id"] for message in messages]


def test_received_older_than_the_minimum_age_is_republished_and_recent_is_not():
    """A received receipt older than REPROCESSOR_MIN_AGE_SECONDS is republished; a younger one waits."""
    old, recent = receipt(received_at=OLD), receipt(received_at=RECENT)
    records = as_records(old, recent)
    summary, messages, _ = run_job(records, settings(min_age_seconds=900))
    assert published_ids(messages) == [old["receipt_id"]]
    assert summary.selected == {"received": 1, "failed": 0}
    assert summary.outcomes["republished"] == 1
    assert records[recent["receipt_id"]] == recent


def test_failed_receipts_are_republished_whatever_their_age():
    """A failed receipt is republished even when it was received a moment ago."""
    young = failed(received_at=NOW - timedelta(seconds=1))
    summary, messages, _ = run_job(as_records(young), settings(min_age_seconds=900))
    assert published_ids(messages) == [young["receipt_id"]]
    assert summary.selected == {"received": 0, "failed": 1}


def test_processed_receipts_are_never_touched():
    """A processed receipt is neither published nor written, however old."""
    done = receipt(status="processed", processed_at=OLD)
    writes = []
    records = as_records(done)
    summary, messages, _ = run_job(records, writes=writes)
    assert (messages, writes) == ([], [])
    assert records[done["receipt_id"]] == done
    assert summary.selected == {"received": 0, "failed": 0}


def test_failed_receipt_is_moved_back_to_received_conditionally_then_published():
    """The reset is mark_republished conditioned on the listed version, before the publish, and records the count and time."""
    item = failed()
    writes = []
    records = as_records(item)
    _, messages, _ = run_job(records, writes=writes)
    assert writes == [
        (
            "mark_republished",
            item["receipt_id"],
            {"status": "received", "republish_count": 1, "republished_at": NOW},
            1,
        )
    ]
    assert records[item["receipt_id"]] == {
        **item,
        "status": "received",
        "republish_count": 1,
        "republished_at": NOW,
    }
    assert len(messages) == 1


def test_message_is_the_one_the_receiver_publishes():
    """The republished data is lib.messages.build_receipt_message of the stored fields with the run's request_id."""
    item = receipt()
    published = []
    run, close = republish.run_publishes()
    try:
        republish.reprocess(
            memory_receipt_store(as_records(item)),
            recording_publisher(published),
            memory_checkpoint_store(),
            settings(),
            REQUEST_ID,
            run,
            clock=lambda: NOW,
            pace=lambda: None,
        )
    finally:
        close()
    assert published == [
        build_receipt_message(
            receipt_id=item["receipt_id"],
            project="acme",
            source="pixel",
            dedup_key=item["dedup_key"],
            received_at=OLD,
            request_id=REQUEST_ID,
        )
    ]


def test_failed_receipts_can_be_limited_to_allowed_error_types():
    """With REPROCESSOR_FAILED_ERROR_TYPES set, only failed receipts of those error types are republished."""
    data_error, value_error = failed("DataError"), failed("ValueError", received_at=OLD + timedelta(seconds=1))
    summary, messages, _ = run_job(
        as_records(data_error, value_error), settings(failed_error_types=frozenset({"ValueError"}))
    )
    assert published_ids(messages) == [value_error["receipt_id"]]
    assert summary.outcomes["skipped_error_type"] == 1
    assert summary.outcomes["republished"] == 1


def test_error_type_filter_does_not_apply_to_received_receipts():
    """A received receipt has no error_type and is republished whatever the allowed list."""
    item = receipt()
    _, messages, _ = run_job(as_records(item), settings(failed_error_types=frozenset({"ValueError"})))
    assert published_ids(messages) == [item["receipt_id"]]


def test_project_and_source_restrict_the_selection():
    """REPROCESSOR_PROJECT and REPROCESSOR_SOURCE restrict both rules."""
    acme_pixel = receipt()
    acme_crm = failed(source="crm")
    other = receipt(project="other")
    records = as_records(acme_pixel, acme_crm, other)
    _, messages, _ = run_job(dict(records), settings(projects=("acme",)))
    assert sorted(published_ids(messages)) == sorted([acme_pixel["receipt_id"], acme_crm["receipt_id"]])
    _, messages, _ = run_job(dict(records), settings(sources=("crm",)))
    assert published_ids(messages) == [acme_crm["receipt_id"]]
    _, messages, _ = run_job(dict(records), settings(projects=("other",), sources=("pixel",)))
    assert published_ids(messages) == [other["receipt_id"]]


def test_several_projects_and_sources_are_each_a_selection():
    """Comma-separated projects and sources select every pair of them, and nothing else."""
    wanted = [receipt(project=project, source=source) for project in ("acme", "beta") for source in ("pixel", "crm")]
    unwanted = [receipt(project="gamma"), receipt(source="other")]
    summary, messages, _ = run_job(as_records(*wanted, *unwanted), settings(projects=("acme", "beta"), sources=("pixel", "crm")))
    assert sorted(published_ids(messages)) == sorted(item["receipt_id"] for item in wanted)
    assert summary.selected["received"] == 4


def test_received_interval_restricts_the_selection():
    """REPROCESSOR_RECEIVED_FROM is inclusive and REPROCESSOR_RECEIVED_TO exclusive."""
    start, end = OLD - timedelta(hours=1), OLD
    inside = [receipt(received_at=start), failed(received_at=end - timedelta(microseconds=1))]
    outside = [receipt(received_at=start - timedelta(microseconds=1)), failed(received_at=end)]
    _, messages, _ = run_job(as_records(*inside, *outside), settings(received_from=start, received_to=end))
    assert published_ids(messages) == [item["receipt_id"] for item in inside]


@pytest.mark.parametrize(
    ("statuses", "expected"), [(("received",), ["received"]), (("failed",), ["failed"])]
)
def test_statuses_choose_the_rules(statuses, expected):
    """REPROCESSOR_STATUSES leaves out the rules it does not list."""
    items = {"received": receipt(), "failed": failed()}
    summary, messages, _ = run_job(as_records(*items.values()), settings(statuses=statuses))
    assert published_ids(messages) == [items[status]["receipt_id"] for status in expected]
    assert set(summary.selected) == set(statuses)


def test_received_receipts_are_handled_before_failed_ones_and_each_once():
    """Received go first, so a failed receipt moved back to received in the run is not published twice."""
    stuck, broken = receipt(received_at=OLD), failed(received_at=OLD - timedelta(hours=1))
    summary, messages, _ = run_job(as_records(stuck, broken))
    assert published_ids(messages) == [stuck["receipt_id"], broken["receipt_id"]]
    assert summary.outcomes["republished"] == 2


def test_a_receipt_seen_by_both_rules_in_one_run_is_republished_once():
    """A receipt republished as received and then listed as failed (the processor failed it meanwhile) is skipped the second time, as recent."""
    item = receipt()
    records = as_records(item)
    store = memory_receipt_store(records)

    def list_receipts(query):
        """List as the store does, then, after the received pass, let the processor mark the receipt failed."""
        listed = store.list_receipts(query)
        if query.status == "failed" and query.after is None:
            return [
                dataclasses.replace(stored, fields={**stored.fields})
                for stored in store.list_receipts(dataclasses.replace(query, status="received"))
            ]
        return listed

    summary, messages, _ = run_job(records, store=dataclasses.replace(store, list_receipts=list_receipts))
    assert published_ids(messages) == [item["receipt_id"]]
    assert summary.selected == {"received": 1, "failed": 1}
    assert summary.outcomes["skipped_recent"] == 1


def test_dry_run_reports_and_writes_and_publishes_nothing():
    """In a dry run every receipt that would be republished is counted, and nothing is written or published."""
    items = [receipt(), failed(), receipt(received_at=RECENT)]
    writes = []
    records = as_records(*items)
    before = {key: dict(value) for key, value in records.items()}
    summary, messages, _ = run_job(records, settings(dry_run=True), writes=writes)
    assert (messages, writes) == ([], [])
    assert records == before
    assert summary.outcomes["would_republish"] == 2
    assert summary.outcomes["republished"] == 0
    assert summary.stopped == "done"


def test_dry_run_does_not_pace():
    """A dry run publishes nothing, so it never waits for a publish slot."""
    paced = []
    run_job(as_records(receipt(), receipt()), settings(dry_run=True), pace=lambda: paced.append(1))
    assert paced == []


def test_max_count_stops_the_run():
    """The run stops after REPROCESSOR_MAX_COUNT receipts republished, oldest first."""
    items = [receipt(received_at=OLD + timedelta(seconds=index)) for index in range(5)]
    summary, messages, _ = run_job(as_records(*items), settings(max_count=2))
    assert published_ids(messages) == [items[0]["receipt_id"], items[1]["receipt_id"]]
    assert summary.stopped == "max_count"
    assert summary.exit_code == 0


def test_max_count_bounds_a_dry_run_too():
    """A dry run counts at most REPROCESSOR_MAX_COUNT receipts it would republish."""
    items = [receipt(received_at=OLD + timedelta(seconds=index)) for index in range(4)]
    summary, _, _ = run_job(as_records(*items), settings(dry_run=True, max_count=3))
    assert (summary.outcomes["would_republish"], summary.stopped) == (3, "max_count")


def test_pages_cover_every_receipt_once():
    """With a small page size the run pages through the whole selection, each receipt once, in order."""
    items = [receipt(received_at=OLD) for _ in range(5)] + [failed() for _ in range(3)]
    queries = []
    store = memory_receipt_store(as_records(*items))

    def list_receipts(query):
        """Record the query and list."""
        queries.append(query)
        return store.list_receipts(query)

    summary, messages, _ = run_job(
        {}, settings(page_size=2), store=dataclasses.replace(store, list_receipts=list_receipts)
    )
    assert sorted(published_ids(messages)) == sorted(item["receipt_id"] for item in items)
    assert len(set(published_ids(messages))) == 8
    assert summary.selected == {"received": 5, "failed": 3}
    assert all(query.limit == 2 for query in queries)
    assert queries[0] == ReceiptQuery(
        status="received", received_before=NOW - timedelta(seconds=900), limit=2
    )


def test_a_receipt_republished_too_often_is_marked_dead(caplog):
    """A receipt whose republish_count reached REPROCESSOR_MAX_REPUBLISHES is marked dead, conditioned on the listed version, and not published."""
    item = failed(republish_count=3, republished_at=NOW - timedelta(hours=1))
    writes = []
    records = as_records(item)
    summary, messages, _ = run_job(records, settings(max_republishes=3), writes=writes)
    assert messages == []
    assert writes == [("mark_dead", item["receipt_id"], {"status": "dead", "dead_reason": "exhausted", "dead_at": NOW}, 1)]
    assert summary.outcomes["dead_exhausted"] == 1
    assert "receipt marked dead" in caplog.text
    summary, messages, _ = run_job(records, settings(max_republishes=3))
    assert (messages, summary.selected) == ([], {"received": 0, "failed": 0})


def test_an_exhausted_receipt_is_marked_dead_only_after_the_minimum_age():
    """Its last republish gets the minimum age to be processed before the receipt is given up on."""
    item = receipt(republish_count=5, republished_at=NOW - timedelta(minutes=1))
    summary, _, writes = run_job(as_records(item), settings(min_age_seconds=900))
    assert (writes, summary.outcomes["skipped_recent"]) == ([], 1)


def test_a_dry_run_reports_what_would_be_marked_dead_and_writes_nothing():
    """A dry run counts would_mark_dead and leaves the receipt as it is."""
    item = failed(republish_count=5)
    records = as_records(item)
    summary, _, writes = run_job(records, settings(dry_run=True))
    assert (writes, summary.outcomes["would_mark_dead"]) == ([], 1)
    assert records[item["receipt_id"]] == item


@pytest.mark.parametrize("make", [receipt, failed])
def test_a_receipt_republished_within_the_minimum_age_is_skipped(make):
    """A received or failed receipt republished less than the minimum age ago is not published again, so runs close together do not spend a failing receipt's attempts."""
    fresh = make(republish_count=1, republished_at=NOW - timedelta(minutes=1))
    stale = make(republish_count=1, republished_at=NOW - timedelta(hours=1))
    summary, messages, _ = run_job(as_records(fresh, stale), settings(min_age_seconds=900))
    assert published_ids(messages) == [stale["receipt_id"]]
    assert summary.outcomes["skipped_recent"] == 1


def test_a_permanently_failing_receipt_spends_one_attempt_per_minimum_age():
    """Scheduled runs a minute apart republish a receipt the processor keeps failing once per minimum age, not once per run."""
    item = failed()
    records = as_records(item)
    store = memory_receipt_store(records)
    for minute in range(33):
        run_job(records, store=store, now=NOW + timedelta(minutes=minute))
        if records[item["receipt_id"]]["status"] == "received":
            store.mark_failed(item["receipt_id"], "DataError", "fixed reason", NOW)
    assert records[item["receipt_id"]]["republish_count"] == 3


def test_dead_receipts_are_selected_only_when_asked_and_republished_once_more():
    """REPROCESSOR_STATUSES=dead republishes dead receipts whatever their republish_count; a default run never lists them."""
    item = receipt(status="dead", dead_reason="exhausted", republish_count=5, error_type="DataError")
    records = as_records(item)
    summary, messages, _ = run_job(records)
    assert (messages, summary.selected) == ([], {"received": 0, "failed": 0})
    summary, messages, _ = run_job(records, settings(statuses=("dead",), failed_error_types=frozenset({"DataError"})))
    assert published_ids(messages) == [item["receipt_id"]]
    assert summary.selected == {"dead": 1}
    assert (records[item["receipt_id"]]["status"], records[item["receipt_id"]]["republish_count"]) == ("received", 6)


def test_dead_receipts_follow_the_error_type_filter():
    """A dead receipt of an error type not asked for is left dead."""
    item = receipt(status="dead", dead_reason="exhausted", republish_count=5, error_type="ValueError")
    summary, messages, _ = run_job(as_records(item), settings(statuses=("dead",), failed_error_types=frozenset({"DataError"})))
    assert (messages, summary.outcomes["skipped_error_type"]) == ([], 1)


def test_running_twice_republishes_once():
    """A second run right after the first finds the receipts it republished too recent and publishes nothing."""
    records = as_records(receipt(), failed())
    first, messages, _ = run_job(records)
    second, again, _ = run_job(records)
    assert (len(messages), again) == (2, [])
    assert second.outcomes["skipped_recent"] == 2
    assert all(record["republish_count"] == 1 for record in records.values())


def test_a_receipt_changed_since_it_was_listed_is_left_alone():
    """When the processor marks the receipt between the listing and the claim, the claim raises Stale and nothing is published."""
    item = receipt()
    records = as_records(item)
    store = memory_receipt_store(records)

    def list_receipts(query):
        """List, then let the processor mark every listed receipt processed."""
        listed = store.list_receipts(query)
        for stored in listed:
            store.mark_processed(stored.fields["receipt_id"], stored.version, NOW)
        return listed

    summary, messages, _ = run_job(records, store=dataclasses.replace(store, list_receipts=list_receipts))
    assert messages == []
    assert summary.outcomes["changed"] == 1
    assert records[item["receipt_id"]]["status"] == "processed"
    assert "republish_count" not in records[item["receipt_id"]]


def test_publish_failure_stops_the_run_gives_the_claim_back_and_spends_no_attempt(caplog):
    """A failed publish stops the run with exit code 1, restores the receipt's status and republished_at, counts a publish failure and no attempt; the next run republishes it."""
    item = failed(republish_count=1, republished_at=NOW - timedelta(hours=1))
    records = as_records(item)
    writes = []
    summary, messages, _ = run_job(records, publish_error=ServiceUnavailable("down"), writes=writes)
    assert (messages, summary.stopped, summary.exit_code) == ([], "error", 1)
    assert summary.outcomes["publish_failed"] == 1
    assert [write[0] for write in writes] == ["mark_republished", "mark_publish_failed"]
    assert writes[1][3] == 2
    assert records[item["receipt_id"]] == {
        **item,
        "publish_failure_count": 1,
        "publish_failed_at": NOW,
    }
    assert "counted as a publish failure and not as an attempt" in caplog.text
    summary, messages, _ = run_job(records, now=NOW + timedelta(seconds=1))
    assert published_ids(messages) == [item["receipt_id"]]
    assert records[item["receipt_id"]]["republish_count"] == 2


def test_many_publish_failures_never_exhaust_a_receipt():
    """However many runs fail to publish, the receipt keeps its attempts and is never marked dead for them."""
    item = receipt()
    records = as_records(item)
    for minute in range(10):
        run_job(records, publish_error=ServiceUnavailable("down"), now=NOW + timedelta(minutes=minute))
    fields = records[item["receipt_id"]]
    assert (fields["status"], fields.get("republish_count", 0), fields["publish_failure_count"]) == ("received", 0, 10)
    assert "republished_at" not in fields


def test_a_claim_that_cannot_be_given_back_is_logged_and_the_run_still_stops(caplog):
    """When giving back the claim fails too, the error names what to check and the run stops with exit code 1."""
    summary, _, _ = run_job(
        as_records(receipt()),
        publish_error=ServiceUnavailable("down"),
        errors={"mark_publish_failed": ServiceUnavailable("down")},
    )
    assert (summary.stopped, summary.exit_code) == ("error", 1)
    assert "claim could not be given back" in caplog.text


def test_claim_failure_stops_the_run_without_publishing():
    """A receipt store error on the claim stops the run with exit code 1 and publishes nothing."""
    summary, messages, _ = run_job(
        as_records(receipt(), receipt()), errors={"mark_republished": ServiceUnavailable("down")}
    )
    assert (messages, summary.stopped, summary.exit_code) == ([], "error", 1)
    assert summary.outcomes["claim_failed"] == 1


def test_listing_failure_stops_the_run(caplog):
    """A receipt store error on the listing stops the run with exit code 1, naming what to check."""
    caplog.set_level(logging.ERROR)
    summary, messages, _ = run_job(
        as_records(receipt()), errors={"list_receipts": ServiceUnavailable("down")}
    )
    assert (messages, summary.stopped, summary.exit_code) == ([], "error", 1)
    assert "receipts could not be listed, stopping" in caplog.text
    assert "infra/gcp/firestore.tf" in caplog.text


def test_invalid_receipt_is_marked_dead_and_the_run_goes_on(caplog):
    """A receipt whose fields cannot make a message is marked dead with dead_reason invalid, never claimed; the others are republished."""
    broken = receipt(received_at=OLD - timedelta(seconds=1))
    del broken["dedup_key"]
    good = receipt()
    writes = []
    records = as_records(broken, good)
    summary, messages, _ = run_job(records, writes=writes)
    assert published_ids(messages) == [good["receipt_id"]]
    assert [write[:2] for write in writes] == [("mark_dead", broken["receipt_id"]), ("mark_republished", good["receipt_id"])]
    assert records[broken["receipt_id"]]["dead_reason"] == "invalid"
    assert (summary.outcomes["dead_invalid"], summary.exit_code) == (1, 0)
    assert "receipt field dedup_key is missing" in caplog.text


def test_publishes_are_paced():
    """The run waits for a pacer slot before each claim and publish."""
    paced = []
    run_job(as_records(receipt(), receipt(), failed()), pace=lambda: paced.append(1))
    assert len(paced) == 3


def test_resume_continues_after_the_checkpoint_and_clears_it_at_the_end():
    """A run stopped by max_count saves its position; the next run continues right after it, publishing each receipt once, and clears the checkpoint when the selection ends."""
    items = [receipt(received_at=OLD + timedelta(seconds=index // 2)) for index in range(7)]
    records = as_records(*items)
    entries = {}
    published = []
    queries = []
    store = memory_receipt_store(records)

    def list_receipts(query):
        """Record the query and list."""
        queries.append(query)
        return store.list_receipts(query)

    listing = dataclasses.replace(store, list_receipts=list_receipts)
    config = settings(statuses=("received",), max_count=3, page_size=2, min_age_seconds=0)
    for minute in range(3):
        summary, messages, _ = run_job(
            records, config, store=listing, checkpoints=memory_checkpoint_store(entries), now=NOW + timedelta(seconds=minute)
        )
        published.extend(published_ids(messages))
    expected = [item["receipt_id"] for item in sorted(items, key=lambda item: (item["received_at"], item["receipt_id"]))]
    assert published == expected
    assert summary.stopped == "done"
    assert entries == {}
    assert sum(1 for query in queries if query.after is None) == 1


def test_a_stopped_run_saves_the_position_before_the_receipt_that_failed():
    """A publish failure saves the checkpoint at the last receipt handled, so the next run starts with the one that failed."""
    first, second = receipt(received_at=OLD), receipt(received_at=OLD + timedelta(seconds=1))
    records = as_records(first, second)
    entries = {}
    store = memory_receipt_store(records)
    publish_once = {"done": 0}
    published = []

    async def publish(data):
        """Publish the first message and fail every later one."""
        if publish_once["done"]:
            raise ServiceUnavailable("down")
        publish_once["done"] += 1
        published.append(data)
        return "m-1"

    run, close = republish.run_publishes()
    try:
        summary = republish.reprocess(
            store,
            Publisher(publish=publish, topic="events", check="ok"),
            memory_checkpoint_store(entries),
            settings(statuses=("received",)),
            REQUEST_ID,
            run,
            clock=lambda: NOW,
            pace=lambda: None,
            elapsed=lambda: 0.0,
        )
    finally:
        close()
    assert summary.exit_code == 1
    [entry] = entries.values()
    assert entry["position"] == (OLD, first["receipt_id"])
    assert "status=received project=* source=*" in entry["selection"]


def test_max_seconds_stops_the_run_and_the_next_one_continues():
    """Past REPROCESSOR_MAX_SECONDS the run stops with exit code 0 after its last receipt, and the next run continues from there."""
    items = [receipt(received_at=OLD + timedelta(seconds=index)) for index in range(4)]
    records = as_records(*items)
    entries = {}
    ticks = iter([0, 1, 50, 50])
    summary, messages, _ = run_job(
        records, settings(max_seconds=30), checkpoints=memory_checkpoint_store(entries), elapsed=lambda: next(ticks)
    )
    assert (summary.stopped, summary.exit_code) == ("max_seconds", 0)
    assert published_ids(messages) == [items[0]["receipt_id"], items[1]["receipt_id"]]
    summary, messages, _ = run_job(records, checkpoints=memory_checkpoint_store(entries))
    assert published_ids(messages) == [items[2]["receipt_id"], items[3]["receipt_id"]]


def test_resume_false_starts_from_the_beginning():
    """With REPROCESSOR_RESUME=false the checkpoint is not read."""
    item = receipt()
    config = settings(resume=False)
    entries = {
        republish.selections(config)[0].checkpoint_id: {"position": (NOW, "zzz"), "selection": "s", "updated_at": NOW}
    }
    _, messages, _ = run_job(as_records(item), config, checkpoints=memory_checkpoint_store(entries))
    assert published_ids(messages) == [item["receipt_id"]]


def test_dry_run_reads_but_never_writes_checkpoints():
    """A dry run neither writes nor clears a checkpoint."""
    entries = {"other": {"position": (NOW, "x"), "selection": "s", "updated_at": NOW}}
    run_job(as_records(receipt()), settings(dry_run=True, max_count=1), checkpoints=memory_checkpoint_store(entries))
    assert list(entries) == ["other"]


def test_each_selection_has_its_own_checkpoint():
    """Statuses, projects, sources and intervals each give a different checkpoint_id."""
    config = settings(projects=("acme", "beta"), sources=("pixel",), statuses=("received", "failed", "dead"))
    identifiers = [selection.checkpoint_id for selection in republish.selections(config)]
    assert len(set(identifiers)) == 6
    later = settings(received_from=OLD)
    assert republish.selections(later)[0].checkpoint_id != republish.selections(settings())[0].checkpoint_id


def checkpoint_of(config, status):
    """Return the checkpoint_id of the selection of status in config."""
    return next(selection.checkpoint_id for selection in republish.selections(config) if selection.status == status)


def test_error_types_belong_to_the_failed_and_dead_selections_only_and_their_order_does_not_matter():
    """Allowed error types give failed and dead selections their own checkpoint, in any order, and leave received and the age and attempt limits out."""
    plain, filtered = settings(statuses=("received", "failed", "dead")), settings(
        statuses=("received", "failed", "dead"), failed_error_types=frozenset({"DataError", "ValueError"})
    )
    reordered = dataclasses.replace(filtered, failed_error_types=frozenset({"ValueError", "DataError"}))
    assert checkpoint_of(plain, "failed") != checkpoint_of(filtered, "failed")
    assert checkpoint_of(plain, "dead") != checkpoint_of(filtered, "dead")
    assert checkpoint_of(plain, "received") == checkpoint_of(filtered, "received")
    assert checkpoint_of(filtered, "failed") == checkpoint_of(reordered, "failed")
    tuned = dataclasses.replace(plain, min_age_seconds=1, max_republishes=99)
    assert checkpoint_of(plain, "failed") == checkpoint_of(tuned, "failed")


def test_a_filtered_run_and_the_scheduled_run_keep_separate_checkpoints_and_skip_nothing_of_each_other():
    """A run stopped by max_count leaves a checkpoint a run with another error type filter neither resumes from nor clears, so each receipt of each pass is still examined."""
    items = [failed("DataError", received_at=OLD + timedelta(seconds=index)) for index in range(4)]
    items += [failed("ValueError", received_at=OLD + timedelta(seconds=10 + index)) for index in range(2)]
    records = as_records(*items)
    entries = {}
    scheduled = settings(statuses=("failed",), max_count=2, min_age_seconds=0)
    summary, messages, _ = run_job(records, scheduled, checkpoints=memory_checkpoint_store(entries))
    assert summary.stopped == "max_count"
    assert list(entries) == [checkpoint_of(scheduled, "failed")]
    first = published_ids(messages)
    targeted = dataclasses.replace(scheduled, failed_error_types=frozenset({"ValueError"}), max_count=1000)
    summary, messages, _ = run_job(records, targeted, checkpoints=memory_checkpoint_store(entries))
    assert summary.stopped == "done"
    assert published_ids(messages) == [item["receipt_id"] for item in items[4:]]
    assert list(entries) == [checkpoint_of(scheduled, "failed")]
    summary, messages, _ = run_job(records, dataclasses.replace(scheduled, max_count=1000), checkpoints=memory_checkpoint_store(entries))
    assert summary.stopped == "done"
    assert first + published_ids(messages) == [item["receipt_id"] for item in items[:4]]


@pytest.mark.parametrize("operation", ["read", "write", "clear"])
def test_checkpoint_failure_stops_the_run(operation, caplog):
    """A checkpoint store error stops the run with exit code 1, naming the checkpoint store."""
    summary, _, _ = run_job(
        as_records(receipt()), checkpoints=memory_checkpoint_store(errors={operation: ServiceUnavailable("down")})
    )
    assert (summary.stopped, summary.exit_code) == ("error", 1)
    assert "checkpoint could not be" in caplog.text


def test_only_one_page_is_held_at_a_time():
    """The run asks for page_size receipts per query and drops each page before the next, whatever the selection's size."""
    items = [receipt(received_at=OLD + timedelta(microseconds=index)) for index in range(25)]
    store = memory_receipt_store(as_records(*items))
    limits = []

    def list_receipts(query):
        """Record the limit and list."""
        limits.append(query.limit)
        return store.list_receipts(query)

    summary, messages, _ = run_job({}, settings(page_size=4, statuses=("received",)), store=dataclasses.replace(store, list_receipts=list_receipts))
    assert len(messages) == 25 and len(set(published_ids(messages))) == 25
    assert set(limits) == {4} and len(limits) == 7


def test_pacer_spaces_calls_without_saving_idle_time():
    """make_pacer spaces calls 1 / max_per_second apart and lets the first call after an idle period start at once."""
    now = [0.0]
    slept = []

    def sleep(seconds):
        """Advance the fake clock by the sleep."""
        slept.append(seconds)
        now[0] += seconds

    pace = republish.make_pacer(4, clock=lambda: now[0], sleep=sleep)
    for _ in range(3):
        pace()
    assert slept == [0.25, 0.25]
    now[0] += 10
    pace()
    assert slept == [0.25, 0.25]


def test_pacer_off_never_sleeps():
    """A max_per_second of 0 never waits."""
    pace = republish.make_pacer(0, clock=lambda: 0.0, sleep=lambda seconds: pytest.fail("slept"))
    pace()
    pace()


def test_summary_counts_every_outcome_and_logs_one_line(caplog):
    """The summary has every outcome, zero or not, and log_summary writes one line with all of them."""
    caplog.set_level(logging.INFO)
    records = as_records(
        receipt(),
        failed("DataError"),
        failed("ValueError"),
        failed(republish_count=9),
    )
    config = settings(failed_error_types=frozenset({"DataError"}), max_republishes=5)
    summary, _, _ = run_job(records, config)
    assert set(summary.outcomes) == set(republish.OUTCOMES)
    assert summary.selected == {"received": 1, "failed": 3}
    assert {key: value for key, value in summary.outcomes.items() if value} == {
        "republished": 2,
        "skipped_error_type": 1,
        "dead_exhausted": 1,
    }
    caplog.clear()
    republish.log_summary(summary, config)
    [line] = caplog.messages
    assert caplog.records[0].levelno == logging.WARNING
    assert line.startswith("reprocessor finished dry_run=False stopped=done exit_code=0 ")
    assert "selected_received=1 selected_failed=3" in line
    assert (
        "republished=2 would_republish=0 changed=0 skipped_error_type=1 skipped_recent=0 dead_exhausted=1 "
        "dead_invalid=0 would_mark_dead=0 claim_failed=0 publish_failed=0"
    ) in line


def test_logs_never_carry_the_body(caplog):
    """No line of a run, dry or not, holds the receipt body."""
    caplog.set_level(logging.DEBUG)
    secret = "do-not-log-this-value@example.com"
    item = receipt(body=secret)
    run_job(as_records(item), settings(dry_run=True))
    run_job(as_records(item))
    assert secret not in caplog.text


def test_defaults():
    """Unset, the job selects received and failed receipts with the documented defaults."""
    assert republish.load_settings({}) == republish.Settings(
        statuses=("received", "failed"),
        min_age_seconds=900,
        failed_error_types=frozenset(),
        projects=(),
        sources=(),
        received_from=None,
        received_to=None,
        dry_run=False,
        resume=True,
        max_count=5000,
        max_seconds=600,
        max_per_second=10.0,
        max_republishes=5,
        page_size=100,
    )


def test_settings_are_read_from_the_environment():
    """Every REPROCESSOR_ variable is read, lists split on commas and booleans in words."""
    loaded = republish.load_settings(
        {
            "REPROCESSOR_STATUSES": " failed ,dead",
            "REPROCESSOR_MIN_AGE_SECONDS": "60",
            "REPROCESSOR_FAILED_ERROR_TYPES": "DataError, ValueError,",
            "REPROCESSOR_PROJECT": "acme, beta,acme",
            "REPROCESSOR_SOURCE": "pixel",
            "REPROCESSOR_RECEIVED_FROM": "2026-11-01T00:00:00Z",
            "REPROCESSOR_RECEIVED_TO": "2026-11-02T00:00:00-03:00",
            "REPROCESSOR_DRY_RUN": "TRUE",
            "REPROCESSOR_RESUME": "no",
            "REPROCESSOR_MAX_COUNT": "5",
            "REPROCESSOR_MAX_SECONDS": "0",
            "REPROCESSOR_MAX_PER_SECOND": "2.5",
            "REPROCESSOR_MAX_REPUBLISHES": "2",
            "REPROCESSOR_PAGE_SIZE": "10",
        }
    )
    assert loaded == republish.Settings(
        statuses=("failed", "dead"),
        min_age_seconds=60,
        failed_error_types=frozenset({"DataError", "ValueError"}),
        projects=("acme", "beta"),
        sources=("pixel",),
        received_from=datetime(2026, 11, 1, tzinfo=UTC),
        received_to=datetime(2026, 11, 2, 3, tzinfo=UTC),
        dry_run=True,
        resume=False,
        max_count=5,
        max_seconds=0,
        max_per_second=2.5,
        max_republishes=2,
        page_size=10,
    )


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("REPROCESSOR_STATUSES", "processed"),
        ("REPROCESSOR_STATUSES", ""),
        ("REPROCESSOR_MIN_AGE_SECONDS", "-1"),
        ("REPROCESSOR_MIN_AGE_SECONDS", "ten"),
        ("REPROCESSOR_DRY_RUN", "maybe"),
        ("REPROCESSOR_RESUME", "maybe"),
        ("REPROCESSOR_STATUSES", "received,processed"),
        ("REPROCESSOR_RECEIVED_FROM", "yesterday"),
        ("REPROCESSOR_RECEIVED_FROM", "2026-11-01T00:00:00"),
        ("REPROCESSOR_MAX_SECONDS", "-1"),
        ("REPROCESSOR_MAX_COUNT", "0"),
        ("REPROCESSOR_MAX_PER_SECOND", "-1"),
        ("REPROCESSOR_MAX_PER_SECOND", "inf"),
        ("REPROCESSOR_MAX_REPUBLISHES", "0"),
        ("REPROCESSOR_PAGE_SIZE", "0"),
    ],
)
def test_invalid_setting_raises_naming_it(name, value):
    """An invalid value raises ValueError naming the variable."""
    with pytest.raises(ValueError, match=name):
        republish.load_settings({name: value})


def test_an_empty_interval_is_refused():
    """REPROCESSOR_RECEIVED_FROM must come before REPROCESSOR_RECEIVED_TO."""
    with pytest.raises(ValueError, match="REPROCESSOR_RECEIVED_FROM"):
        republish.load_settings({"REPROCESSOR_RECEIVED_FROM": "2026-11-02T00:00:00Z", "REPROCESSOR_RECEIVED_TO": "2026-11-01T00:00:00Z"})


def test_main_runs_once_and_exits_with_the_summary_code(monkeypatch, caplog):
    """main builds the backends from the environment, runs one pass, logs the start and the summary and returns 0."""
    item = receipt()
    records = as_records(item)
    published = []
    monkeypatch.setattr(entrypoint, "configure_logging", lambda service: None)
    monkeypatch.setattr(
        entrypoint, "receipt_store_from_environment", lambda environ: memory_receipt_store(records)
    )
    monkeypatch.setattr(
        entrypoint, "publisher_from_environment", lambda environ: recording_publisher(published)
    )
    monkeypatch.setattr(entrypoint, "checkpoint_store_from_environment", lambda environ: memory_checkpoint_store())
    monkeypatch.setenv("REPROCESSOR_MAX_PER_SECOND", "0")
    caplog.set_level(logging.INFO)
    assert entrypoint.main() == 0
    [message] = [parse_receipt_message(data) for data in published]
    assert message["receipt_id"] == item["receipt_id"]
    assert "reprocessor started statuses=received,failed" in caplog.text
    assert "reprocessor finished dry_run=False stopped=done exit_code=0" in caplog.text


def test_main_returns_one_when_the_receipt_store_cannot_be_set_up(monkeypatch, caplog):
    """A receipt store whose connect fails stops the job before reading a receipt, with a CRITICAL line."""

    def connect():
        """Fail like a missing credential."""
        raise RuntimeError("no credentials")

    store = dataclasses.replace(memory_receipt_store({}), connect=connect)
    monkeypatch.setattr(entrypoint, "configure_logging", lambda service: None)
    monkeypatch.setattr(entrypoint, "receipt_store_from_environment", lambda environ: store)
    monkeypatch.setattr(
        entrypoint, "publisher_from_environment", lambda environ: recording_publisher([])
    )
    monkeypatch.setattr(entrypoint, "checkpoint_store_from_environment", lambda environ: memory_checkpoint_store())
    assert entrypoint.main() == 1
    assert "receipt store could not be set up, nothing republished" in caplog.text


@pytest.mark.parametrize(
    ("name", "value"),
    [("REPROCESSOR_STATUSES", "processed"), ("RECEIPT_STORE", "nope"), ("MESSAGING", "nope")],
)
def test_module_exits_one_with_a_critical_line_when_misconfigured(name, value):
    """python -m reprocessor with a wrong setting exits 1 and names it, touching no backend."""
    environment = {
        key: item for key, item in os.environ.items() if not key.startswith(("REPROCESSOR_", "FIRESTORE_", "PUBSUB_"))
    }
    result = subprocess.run(
        [sys.executable, "-m", "reprocessor"],
        cwd=ROOT,
        env={**environment, name: value},
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 1
    assert "CRITICAL" in result.stderr
    assert name in result.stderr
