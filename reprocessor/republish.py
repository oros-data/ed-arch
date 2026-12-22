"""Find the receipts whose processing went wrong and republish them, once, to the queue that feeds the processor.

The reprocessor is a one-shot job: it reads the receipt store and publishes
through the lib.receipts and lib.messaging interfaces (the backends chosen by
RECEIPT_STORE and MESSAGING, cloud.selection), so it runs on any cloud. It
neither normalizes nor resolves identities: the processor does that when it
receives the message again, and it is idempotent, so a republished receipt
that was in fact handled meanwhile stores nothing new.

Three rules select receipts, in this order, each through list_receipts in
pages of page_size ordered by received_at and receipt_id:

- RECEIVED_STATUS receipts received more than min_age_seconds ago. The
  receiver answers 200 once the receipt is stored even when the publish
  fails, so such a receipt may never have reached the queue.
- FAILED_STATUS receipts, the ones the processor marked as a permanent data
  error, whatever their age, and only those whose error_type is in
  failed_error_types when that set is not empty.
- DEAD_STATUS receipts, only when statuses names it: the reprocessor gave up
  on them (see below), and a run that asks for them, usually narrowed to a
  project, a source, an interval or error types, republishes each once more,
  whatever its republish_count. A receipt that fails again goes back to dead
  on the next run.

Every rule can be narrowed to some projects, some sources (each selection is
one query per project and source) and a received_at interval
[received_from, received_to). PROCESSED_STATUS receipts are never selected.
Whatever its status, a receipt republished less than min_age_seconds ago is
left alone (SKIPPED_RECENT): its message, or its processing, may still be on
its way, so runs closer together than the minimum age neither stack up
messages nor spend a failing receipt's attempts in a burst.

Each selected receipt is republished like this: its message is built with
lib.messages.build_receipt_message from the listed fields, as the receiver
builds it, with the run's request_id; then the receipt is claimed with
mark_republished, conditioned on the version listed, which moves it back to
received (the status the processor expects of a receipt it has still to
handle) and records republish_count and republished_at; only then is the
message published. A receipt that changed since it was listed (processed,
failed again, or claimed by another run) raises StaleReceiptError and is left
alone. A publish that fails gives the claim back with mark_publish_failed:
the receipt returns to its status and republished_at, its republish_count
is not spent, and publish_failure_count and publish_failed_at record the
failed publish apart from the processing attempts.

A received or failed receipt already republished max_republishes times, and
a receipt whose listed fields cannot make a receipt message, is marked dead
(mark_dead, dead_reason exhausted or invalid) once the minimum age has passed
since its last republish, so its last message had its chance. A dead receipt
is out of every default selection, is never listed again by a scheduled run,
and is reported by a run with statuses=dead (in a dry run, without touching
it).

The work is spread over runs. Each selection (one status, project, source
and interval) keeps a checkpoint (reprocessor.checkpoints): the position of
the last receipt handled, written after every page and when the run stops,
so a run that stops on max_count, on max_seconds or on an error is continued
by the next run right after it, and cleared when the selection is read to
its end, so the next run starts a new pass. With resume false a run starts
from the beginning (and still writes its checkpoints). Only one page is held
at a time, so memory does not grow with the selection.

The run stops after max_count receipts republished (or, in a dry run, that
it would republish), after max_seconds, when every selection is exhausted, or
at the first receipt store or publish error, since those come from the
backend and not the receipt. Claims and publishes are spaced to at most
max_per_second, which also paces the pages. A dry run lists and reports and
writes and publishes nothing; it reads the checkpoints and leaves them.

The run ends with a Summary: receipts selected per status and the count of
each outcome. Only identifiers, statuses, error types and counts are logged,
never a receipt body.
"""

import asyncio
import itertools
import logging
import time
from collections.abc import Awaitable, Callable, Iterator, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from cloud.settings import non_negative_float
from lib.messages import build_receipt_message
from lib.messaging import Publisher
from lib.receipts import (
    DEAD_STATUS,
    FAILED_STATUS,
    RECEIVED_STATUS,
    ReceiptQuery,
    ReceiptStore,
    StaleReceiptError,
    StoredReceipt,
)
from reprocessor.checkpoints import CheckpointStore, Position, checkpoint_id, selection_name

SERVICE = "reprocessor"
SELECTABLE_STATUSES = (RECEIVED_STATUS, FAILED_STATUS, DEAD_STATUS)
DEFAULT_STATUSES = (RECEIVED_STATUS, FAILED_STATUS)
TRUE_VALUES = ("1", "true", "yes")
FALSE_VALUES = ("0", "false", "no")

DEAD_EXHAUSTED = "exhausted"
DEAD_INVALID = "invalid"

REPUBLISHED = "republished"
WOULD_REPUBLISH = "would_republish"
CHANGED = "changed"
SKIPPED_ERROR_TYPE = "skipped_error_type"
SKIPPED_RECENT = "skipped_recent"
MARKED_DEAD_EXHAUSTED = "dead_exhausted"
MARKED_DEAD_INVALID = "dead_invalid"
WOULD_MARK_DEAD = "would_mark_dead"
CLAIM_FAILED = "claim_failed"
PUBLISH_FAILED = "publish_failed"
OUTCOMES = (
    REPUBLISHED,
    WOULD_REPUBLISH,
    CHANGED,
    SKIPPED_ERROR_TYPE,
    SKIPPED_RECENT,
    MARKED_DEAD_EXHAUSTED,
    MARKED_DEAD_INVALID,
    WOULD_MARK_DEAD,
    CLAIM_FAILED,
    PUBLISH_FAILED,
)
DEAD_OUTCOMES = (MARKED_DEAD_EXHAUSTED, MARKED_DEAD_INVALID, WOULD_MARK_DEAD)
STOPPED_DONE = "done"
STOPPED_MAX_COUNT = "max_count"
STOPPED_MAX_SECONDS = "max_seconds"
STOPPED_ERROR = "error"

DEFAULTS = {
    "REPROCESSOR_STATUSES": ",".join(DEFAULT_STATUSES),
    "REPROCESSOR_MIN_AGE_SECONDS": "900",
    "REPROCESSOR_FAILED_ERROR_TYPES": "",
    "REPROCESSOR_PROJECT": "",
    "REPROCESSOR_SOURCE": "",
    "REPROCESSOR_RECEIVED_FROM": "",
    "REPROCESSOR_RECEIVED_TO": "",
    "REPROCESSOR_DRY_RUN": "false",
    "REPROCESSOR_RESUME": "true",
    "REPROCESSOR_MAX_COUNT": "5000",
    "REPROCESSOR_MAX_SECONDS": "600",
    "REPROCESSOR_MAX_PER_SECOND": "10",
    "REPROCESSOR_MAX_REPUBLISHES": "5",
    "REPROCESSOR_PAGE_SIZE": "100",
}

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Settings:
    """What one run selects and how fast and how far it goes; see load_settings for each environment variable."""

    statuses: tuple[str, ...]
    min_age_seconds: int
    failed_error_types: frozenset[str]
    projects: tuple[str, ...]
    sources: tuple[str, ...]
    received_from: datetime | None
    received_to: datetime | None
    dry_run: bool
    resume: bool
    max_count: int
    max_seconds: int
    max_per_second: float
    max_republishes: int
    page_size: int


@dataclass(frozen=True)
class Summary:
    """The result of one run: receipts selected per status, receipts per outcome, why it stopped and the exit code."""

    selected: Mapping[str, int]
    outcomes: Mapping[str, int]
    stopped: str
    exit_code: int


@dataclass(frozen=True)
class Selection:
    """One query the run pages through: a status, one project or None for all, one source or None for all, and its checkpoint."""

    status: str
    project: str | None
    source: str | None
    name: str
    checkpoint_id: str


def text_setting(environ: Mapping[str, str], name: str) -> str:
    """Return the environment variable name, or its default when unset, without surrounding spaces."""
    return environ.get(name, DEFAULTS[name]).strip()


def int_setting(environ: Mapping[str, str], name: str, minimum: int) -> int:
    """Return the environment variable name as an integer of at least minimum, raising ValueError otherwise."""
    text = text_setting(environ, name)
    try:
        value = int(text)
    except ValueError as error:
        raise ValueError(f"{name}={text!r} is not an integer; set a whole number of at least {minimum}") from error
    if value < minimum:
        raise ValueError(f"{name}={text!r} must be at least {minimum}")
    return value


def bool_setting(environ: Mapping[str, str], name: str) -> bool:
    """Return the environment variable name as a boolean (true, false, 1, 0, yes, no), raising ValueError otherwise."""
    text = text_setting(environ, name).lower()
    if text in TRUE_VALUES:
        return True
    if text in FALSE_VALUES:
        return False
    raise ValueError(f"{name}={text!r} must be true or false")


def list_setting(environ: Mapping[str, str], name: str) -> tuple[str, ...]:
    """Return the distinct comma-separated values of the environment variable name, in order, without empty ones."""
    values = (value.strip() for value in text_setting(environ, name).split(","))
    return tuple(dict.fromkeys(value for value in values if value))


def time_setting(environ: Mapping[str, str], name: str) -> datetime | None:
    """Return the environment variable name as a UTC datetime, or None when empty, raising ValueError unless it is ISO 8601 with a time zone."""
    text = text_setting(environ, name)
    if not text:
        return None
    try:
        moment = datetime.fromisoformat(text)
    except ValueError as error:
        raise ValueError(f"{name}={text!r} is not an ISO 8601 time; write it like 2026-11-25T00:00:00Z") from error
    if moment.utcoffset() is None:
        raise ValueError(f"{name}={text!r} has no time zone; end it with Z or an offset such as +00:00")
    return moment.astimezone(UTC)


def load_settings(environ: Mapping[str, str]) -> Settings:
    """Return the reprocessor's settings from environ, applying DEFAULTS and raising ValueError naming the first invalid one.

    REPROCESSOR_STATUSES: the comma-separated rules to apply, of received, failed and dead (dead only when named).
    REPROCESSOR_MIN_AGE_SECONDS: how long ago a received receipt must have been received, and any receipt last republished.
    REPROCESSOR_FAILED_ERROR_TYPES: comma-separated error_type values the failed and dead rules keep; empty keeps every one.
    REPROCESSOR_PROJECT, REPROCESSOR_SOURCE: comma-separated projects and sources to select; empty selects all.
    REPROCESSOR_RECEIVED_FROM, REPROCESSOR_RECEIVED_TO: ISO 8601 times with a zone; only receipts received at or
    after the first and before the second are selected; empty leaves that side open.
    REPROCESSOR_DRY_RUN: report what would be republished or marked dead, writing and publishing nothing.
    REPROCESSOR_RESUME: continue each selection after its checkpoint; false starts it from the beginning.
    REPROCESSOR_MAX_COUNT: the most receipts one run republishes (or would republish, in a dry run).
    REPROCESSOR_MAX_SECONDS: the time budget of one run, after which it stops and the next run continues; 0 means none.
    REPROCESSOR_MAX_PER_SECOND: the most claims and publishes per second; 0 turns pacing off.
    REPROCESSOR_MAX_REPUBLISHES: the most times one receipt is republished before it is marked dead.
    REPROCESSOR_PAGE_SIZE: receipts read from the receipt store per query, the most held in memory at once.
    The receipt store, checkpoint and messaging backends read their own settings (see cloud.selection and
    reprocessor.checkpoints).
    """
    statuses = list_setting(environ, "REPROCESSOR_STATUSES")
    unknown = [status for status in statuses if status not in SELECTABLE_STATUSES]
    if not statuses or unknown:
        raise ValueError(
            f"REPROCESSOR_STATUSES={text_setting(environ, 'REPROCESSOR_STATUSES')!r} must list one or "
            f"more of {', '.join(SELECTABLE_STATUSES)}, separated by commas"
        )
    received_from = time_setting(environ, "REPROCESSOR_RECEIVED_FROM")
    received_to = time_setting(environ, "REPROCESSOR_RECEIVED_TO")
    if received_from is not None and received_to is not None and received_from >= received_to:
        raise ValueError(
            f"REPROCESSOR_RECEIVED_FROM={text_setting(environ, 'REPROCESSOR_RECEIVED_FROM')!r} must be before "
            f"REPROCESSOR_RECEIVED_TO={text_setting(environ, 'REPROCESSOR_RECEIVED_TO')!r}"
        )
    return Settings(
        statuses=tuple(status for status in SELECTABLE_STATUSES if status in statuses),
        min_age_seconds=int_setting(environ, "REPROCESSOR_MIN_AGE_SECONDS", 0),
        failed_error_types=frozenset(list_setting(environ, "REPROCESSOR_FAILED_ERROR_TYPES")),
        projects=list_setting(environ, "REPROCESSOR_PROJECT"),
        sources=list_setting(environ, "REPROCESSOR_SOURCE"),
        received_from=received_from,
        received_to=received_to,
        dry_run=bool_setting(environ, "REPROCESSOR_DRY_RUN"),
        resume=bool_setting(environ, "REPROCESSOR_RESUME"),
        max_count=int_setting(environ, "REPROCESSOR_MAX_COUNT", 1),
        max_seconds=int_setting(environ, "REPROCESSOR_MAX_SECONDS", 0),
        max_per_second=non_negative_float(
            environ, "REPROCESSOR_MAX_PER_SECOND", DEFAULTS["REPROCESSOR_MAX_PER_SECOND"]
        ),
        max_republishes=int_setting(environ, "REPROCESSOR_MAX_REPUBLISHES", 1),
        page_size=int_setting(environ, "REPROCESSOR_PAGE_SIZE", 1),
    )


def make_pacer(
    max_per_second: float,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> Callable[[], None]:
    """Return a function that blocks until the next start slot, so at most max_per_second calls start per second.

    Slots are 1 / max_per_second apart; after an idle period the next call
    starts at once, idle time never saved up for a burst. A max_per_second of 0
    returns a function that never waits. The run is sequential, so no lock.
    """
    if max_per_second == 0:
        return lambda: None
    interval = 1.0 / max_per_second
    state = {"next_slot": float("-inf")}

    def pace() -> None:
        """Wait for the next free slot and reserve the one after it."""
        now = clock()
        slot = max(now, state["next_slot"])
        state["next_slot"] = slot + interval
        if slot > now:
            sleep(slot - now)

    return pace


def utc_now() -> datetime:
    """Return the current time as a timezone-aware UTC datetime."""
    return datetime.now(UTC)


def selections(settings: Settings) -> list[Selection]:
    """Return the selections of a run, by status in rule order, then by project and source as configured."""
    found = []
    for status, project, source in itertools.product(
        settings.statuses, settings.projects or (None,), settings.sources or (None,)
    ):
        error_types = settings.failed_error_types if status in (FAILED_STATUS, DEAD_STATUS) else frozenset()
        name = selection_name(status, project, source, settings.received_from, settings.received_to, error_types)
        found.append(Selection(status, project, source, name, checkpoint_id(name)))
    return found


def pages(
    receipts: ReceiptStore,
    settings: Settings,
    selection: Selection,
    received_before: datetime,
    after: Position | None,
) -> Iterator[list[StoredReceipt]]:
    """Yield the pages of one selection after the position after, ending after the first page shorter than page_size.

    Each page starts strictly after the last receipt of the one before
    (keyset paging), so receipts claimed meanwhile are neither skipped nor
    seen twice, and only one page is held at a time.
    """
    if settings.received_from is not None and settings.received_from >= received_before:
        return
    while True:
        page = receipts.list_receipts(
            ReceiptQuery(
                status=selection.status,
                received_before=received_before,
                limit=settings.page_size,
                project=selection.project,
                source=selection.source,
                after=after,
                received_from=settings.received_from,
            )
        )
        yield page
        if len(page) < settings.page_size:
            return
        after = position(page[-1])


def position(stored: StoredReceipt) -> Position:
    """Return the (received_at, receipt_id) position of a listed receipt."""
    return stored.fields["received_at"], stored.fields["receipt_id"]


def skip_reason(stored: StoredReceipt, settings: Settings, recent_cutoff: datetime) -> str | None:
    """Return the outcome of a receipt left alone, or None to go on with it.

    A failed or dead receipt whose error_type is not allowed, and any receipt
    republished after recent_cutoff (its message, or its processing, is as
    fresh as the minimum age allows), are left alone.
    """
    fields = stored.fields
    if (
        fields.get("status") in (FAILED_STATUS, DEAD_STATUS)
        and settings.failed_error_types
        and fields.get("error_type") not in settings.failed_error_types
    ):
        return SKIPPED_ERROR_TYPE
    republished_at = fields.get("republished_at")
    if republished_at is not None and republished_at >= recent_cutoff:
        return SKIPPED_RECENT
    return None


def exhausted(stored: StoredReceipt, settings: Settings) -> bool:
    """Return whether a received or failed receipt was republished max_republishes times; a dead one selected explicitly never is."""
    fields = stored.fields
    return fields.get("status") != DEAD_STATUS and fields.get("republish_count", 0) >= settings.max_republishes


def receipt_message(fields: Mapping[str, Any], request_id: str) -> bytes:
    """Return the receipt message the receiver would publish for these stored fields, raising ValueError when one is missing or malformed."""
    try:
        values = {name: fields[name] for name in ("receipt_id", "project", "source", "dedup_key", "received_at")}
    except KeyError as error:
        raise ValueError(f"receipt field {error.args[0]} is missing") from error
    for name in ("receipt_id", "project", "source", "dedup_key"):
        if not isinstance(values[name], str) or not values[name]:
            raise ValueError(f"receipt field {name} is not a non-empty string")
    if not isinstance(values["received_at"], datetime):
        raise ValueError("receipt field received_at is not a timestamp")
    return build_receipt_message(**values, request_id=request_id)


def store_error(receipts: ReceiptStore, action: str, receipt_id: Any, status: Any, error: Exception) -> str:
    """Log a receipt store error on one receipt as the reason the run stops and return CLAIM_FAILED."""
    logger.error(
        "receipt could not be %s, stopping: check that %s receipt_id=%s status=%s store=%r error=%s",
        action,
        receipts.check,
        receipt_id,
        status,
        receipts.location,
        type(error).__name__,
        exc_info=error,
    )
    return CLAIM_FAILED


def mark_dead(
    stored: StoredReceipt,
    receipts: ReceiptStore,
    settings: Settings,
    reason: str,
    detail: str,
    clock: Callable[[], datetime],
) -> str:
    """Mark a receipt dead for reason (or report it in a dry run) and return its outcome."""
    fields = stored.fields
    receipt_id = fields.get("receipt_id")
    outcome = MARKED_DEAD_EXHAUSTED if reason == DEAD_EXHAUSTED else MARKED_DEAD_INVALID
    if settings.dry_run:
        logger.warning(
            "receipt would be marked dead receipt_id=%s project=%s source=%s status=%s dead_reason=%s "
            "error_type=%s republish_count=%s detail=%s",
            receipt_id,
            fields.get("project") or "-",
            fields.get("source") or "-",
            fields.get("status"),
            reason,
            fields.get("error_type") or "-",
            fields.get("republish_count", 0),
            detail,
        )
        return WOULD_MARK_DEAD
    try:
        receipts.mark_dead(receipt_id, stored.version, reason, clock())
    except StaleReceiptError:
        logger.info("receipt changed since it was listed, left alone receipt_id=%s status=%s", receipt_id, fields.get("status"))
        return CHANGED
    except Exception as error:
        return store_error(receipts, "marked dead", receipt_id, fields.get("status"), error)
    logger.warning(
        "receipt marked dead, no longer republished by scheduled runs: check its error_type and "
        "republish it with REPROCESSOR_STATUSES=dead once the cause is fixed receipt_id=%s project=%s "
        "source=%s previous_status=%s dead_reason=%s error_type=%s republish_count=%s detail=%s",
        receipt_id,
        fields.get("project") or "-",
        fields.get("source") or "-",
        fields.get("status"),
        reason,
        fields.get("error_type") or "-",
        fields.get("republish_count", 0),
        detail,
    )
    return outcome


def give_back(
    stored: StoredReceipt,
    receipts: ReceiptStore,
    claimed_version: Any,
    clock: Callable[[], datetime],
) -> None:
    """Give back the claim of a receipt whose publish failed, logging (never raising) when that fails too."""
    fields = stored.fields
    receipt_id = fields["receipt_id"]
    try:
        receipts.mark_publish_failed(
            receipt_id, claimed_version, fields["status"], fields.get("republished_at"), clock()
        )
    except Exception as error:
        logger.error(
            "receipt claim could not be given back after its publish failed, it stays received with "
            "this attempt counted: check that %s receipt_id=%s store=%r error=%s",
            receipts.check,
            receipt_id,
            receipts.location,
            type(error).__name__,
            exc_info=error,
        )


def republish_one(
    stored: StoredReceipt,
    receipts: ReceiptStore,
    publisher: Publisher,
    settings: Settings,
    request_id: str,
    recent_cutoff: datetime,
    run: Callable[[Awaitable[str]], str],
    pace: Callable[[], None],
    clock: Callable[[], datetime],
) -> str:
    """Handle one selected receipt and return its outcome; a receipt store or publish error is logged and returned as CLAIM_FAILED or PUBLISH_FAILED."""
    fields = stored.fields
    receipt_id = fields.get("receipt_id")
    status = fields.get("status")
    reason = skip_reason(stored, settings, recent_cutoff)
    if reason is not None:
        logger.info(
            "receipt skipped receipt_id=%s status=%s outcome=%s error_type=%s republish_count=%s",
            receipt_id,
            status,
            reason,
            fields.get("error_type") or "-",
            fields.get("republish_count", 0),
        )
        return reason
    try:
        data = receipt_message(fields, request_id)
    except ValueError as error:
        pace()
        return mark_dead(stored, receipts, settings, DEAD_INVALID, str(error), clock)
    if exhausted(stored, settings):
        pace()
        return mark_dead(
            stored,
            receipts,
            settings,
            DEAD_EXHAUSTED,
            f"republished {fields.get('republish_count', 0)} of REPROCESSOR_MAX_REPUBLISHES={settings.max_republishes} times",
            clock,
        )
    if settings.dry_run:
        logger.info(
            "receipt would be republished receipt_id=%s project=%s source=%s status=%s error_type=%s "
            "republish_count=%s publish_failure_count=%s dead_reason=%s",
            receipt_id,
            fields["project"],
            fields["source"],
            status,
            fields.get("error_type") or "-",
            fields.get("republish_count", 0),
            fields.get("publish_failure_count", 0),
            fields.get("dead_reason") or "-",
        )
        return WOULD_REPUBLISH
    pace()
    try:
        claimed_version = receipts.mark_republished(receipt_id, stored.version, clock())
    except StaleReceiptError:
        logger.info("receipt changed since it was listed, left alone receipt_id=%s status=%s", receipt_id, status)
        return CHANGED
    except Exception as error:
        return store_error(receipts, "claimed for republishing", receipt_id, status, error)
    try:
        message_id = run(publisher.publish(data))
    except Exception as error:
        logger.error(
            "receipt publish failed, counted as a publish failure and not as an attempt, receipt left "
            "%s for the next run, stopping: check that %s receipt_id=%s project=%s source=%s topic=%s "
            "publish_failure_count=%d error=%s",
            status,
            publisher.check,
            receipt_id,
            fields["project"],
            fields["source"],
            publisher.topic,
            fields.get("publish_failure_count", 0) + 1,
            type(error).__name__,
            exc_info=error,
        )
        give_back(stored, receipts, claimed_version, clock)
        return PUBLISH_FAILED
    logger.info(
        "receipt republished receipt_id=%s project=%s source=%s previous_status=%s error_type=%s "
        "republish_count=%d message_id=%s topic=%s",
        receipt_id,
        fields["project"],
        fields["source"],
        status,
        fields.get("error_type") or "-",
        fields.get("republish_count", 0) + 1,
        message_id,
        publisher.topic,
    )
    return REPUBLISHED


def cutoff(settings: Settings, status: str, started: datetime) -> datetime:
    """Return the received_at a receipt of status must be received before: the minimum age for received, now for the others, and never after received_to."""
    moment = started - timedelta(seconds=settings.min_age_seconds) if status == RECEIVED_STATUS else started
    return moment if settings.received_to is None else min(moment, settings.received_to)


def stopwatch() -> Callable[[], float]:
    """Return a function giving the seconds since stopwatch was called, on the monotonic clock."""
    start = time.monotonic()
    return lambda: time.monotonic() - start


def reprocess(
    receipts: ReceiptStore,
    publisher: Publisher,
    checkpoints: CheckpointStore,
    settings: Settings,
    request_id: str,
    run: Callable[[Awaitable[str]], str],
    clock: Callable[[], datetime] = utc_now,
    pace: Callable[[], None] | None = None,
    elapsed: Callable[[], float] | None = None,
) -> Summary:
    """Select the receipts the settings ask for, handle each at most once, and return the Summary of the run.

    run drives one publish coroutine to its message id (an event loop's
    run_until_complete); elapsed returns the seconds since the run started
    (stopwatch by default). The cutoffs are taken once, at the start, so
    receipts received during the run wait for the next one. The exit code is 1
    when the run stopped on a receipt store, checkpoint or publish error, 0
    otherwise; a receipt marked dead is logged and counted, and the run goes
    on.
    """
    pace = make_pacer(settings.max_per_second) if pace is None else pace
    elapsed = stopwatch() if elapsed is None else elapsed
    started = clock()
    recent_cutoff = started - timedelta(seconds=settings.min_age_seconds)
    selected = {status: 0 for status in settings.statuses}
    outcomes = {outcome: 0 for outcome in OUTCOMES}
    republished = 0

    def failed(action: str, selection: Selection, check: str, error: Exception) -> None:
        """Log a listing or checkpoint error, naming what to check."""
        logger.error(
            "%s: check that %s %s store=%r checkpoints=%r error=%s",
            action,
            check,
            selection.name,
            receipts.location,
            checkpoints.location,
            type(error).__name__,
            exc_info=error,
        )

    def saved(selection: Selection, last: Position | None) -> bool:
        """Write the checkpoint of selection at last, the position of the last receipt handled, and return whether that worked; nothing is written in a dry run or before any receipt."""
        if settings.dry_run or last is None:
            return True
        try:
            checkpoints.write(selection.checkpoint_id, last, selection.name, clock())
        except Exception as error:
            failed("checkpoint could not be written, the next run repeats this page", selection, checkpoints.check, error)
            return False
        return True

    def stop(selection: Selection, last: Position | None, stopped: str, exit_code: int) -> Summary:
        """Save the checkpoint of selection and return the Summary of a run that stops now, with exit code 1 when the save failed."""
        if not saved(selection, last):
            stopped, exit_code = STOPPED_ERROR, 1
        return Summary(selected, outcomes, stopped, exit_code)

    for selection in selections(settings):
        try:
            last = checkpoints.read(selection.checkpoint_id) if settings.resume else None
        except Exception as error:
            failed("checkpoint could not be read, stopping", selection, checkpoints.check, error)
            return Summary(selected, outcomes, STOPPED_ERROR, 1)
        if last is not None:
            logger.info(
                "selection resumed after its checkpoint %s after_received_at=%s after_receipt_id=%s",
                selection.name,
                last[0].isoformat(),
                last[1],
            )
        selection_pages = pages(receipts, settings, selection, cutoff(settings, selection.status, started), last)
        while True:
            try:
                page = next(selection_pages)
            except StopIteration:
                break
            except Exception as error:
                failed(
                    "receipts could not be listed, stopping",
                    selection,
                    f"{receipts.check} and, outside the emulator, that the receipt store's index for this "
                    "query exists (infra/gcp/firestore.tf, infra/aws/dynamodb.tf)",
                    error,
                )
                return stop(selection, last, STOPPED_ERROR, 1)
            for stored in page:
                if settings.max_seconds and elapsed() >= settings.max_seconds:
                    return stop(selection, last, STOPPED_MAX_SECONDS, 0)
                selected[selection.status] += 1
                outcome = republish_one(
                    stored, receipts, publisher, settings, request_id, recent_cutoff, run, pace, clock
                )
                outcomes[outcome] += 1
                if outcome in (CLAIM_FAILED, PUBLISH_FAILED):
                    return stop(selection, last, STOPPED_ERROR, 1)
                last = position(stored)
                if outcome in (REPUBLISHED, WOULD_REPUBLISH):
                    republished += 1
                if republished >= settings.max_count:
                    return stop(selection, last, STOPPED_MAX_COUNT, 0)
            if not saved(selection, last):
                return Summary(selected, outcomes, STOPPED_ERROR, 1)
        if not settings.dry_run:
            try:
                checkpoints.clear(selection.checkpoint_id)
            except Exception as error:
                failed("checkpoint could not be cleared, stopping", selection, checkpoints.check, error)
                return Summary(selected, outcomes, STOPPED_ERROR, 1)
    return Summary(selected, outcomes, STOPPED_DONE, 0)


def log_summary(summary: Summary, settings: Settings) -> None:
    """Log the one line that sums up a run: settings that shape it, selected per status, outcomes and why it stopped."""
    level = logging.INFO
    if any(summary.outcomes[outcome] for outcome in (*DEAD_OUTCOMES, PUBLISH_FAILED)):
        level = logging.WARNING
    if summary.exit_code:
        level = logging.ERROR
    logger.log(
        level,
        "reprocessor finished dry_run=%s stopped=%s exit_code=%d %s %s",
        settings.dry_run,
        summary.stopped,
        summary.exit_code,
        " ".join("selected_%s=%d" % item for item in summary.selected.items()),
        " ".join("%s=%d" % item for item in summary.outcomes.items()),
    )


def run_publishes() -> tuple[Callable[[Awaitable[str]], str], Callable[[], None]]:
    """Return a function that runs one publish coroutine on a dedicated event loop, and the function that closes the loop."""
    runner = asyncio.Runner()
    return runner.run, runner.close
