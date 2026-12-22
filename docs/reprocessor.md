# Reprocessor

The `reprocessor` is a one-shot job (`python -m reprocessor`) that finds the
receipts whose processing went wrong and republishes each one, once, to the
topic the processor pulls from. It only republishes: it neither normalizes
nor resolves identities, which the processor does when the message comes
back. It reads and writes receipts only through the receipt store and
messaging interfaces (see [Cloud backends](development.md#cloud-backends)), so the same code runs on any
cloud the adapters cover. In production it runs on a schedule, every 15
minutes by default, as a Cloud Run job on Google Cloud and an ECS task on
AWS (see [Running it in the cloud](#running-it-in-the-cloud) below); locally it runs by hand.

```bash
docker compose run --rm -e REPROCESSOR_DRY_RUN=true reprocessor
docker compose run --rm reprocessor
docker compose run --rm -e REPROCESSOR_STATUSES=failed -e REPROCESSOR_FAILED_ERROR_TYPES=DataError reprocessor
docker compose run --rm -e REPROCESSOR_PROJECT=acme,beta -e REPROCESSOR_SOURCE=pixel \
  -e REPROCESSOR_RECEIVED_FROM=2026-11-25T00:00:00Z -e REPROCESSOR_RECEIVED_TO=2026-11-26T00:00:00Z reprocessor
docker compose run --rm -e REPROCESSOR_STATUSES=dead -e REPROCESSOR_DRY_RUN=true reprocessor
docker compose --profile aws run --rm reprocessor-aws
```

The service is in the `reprocessor` compose profile, so `docker compose up`
does not start it; `docker compose run` starts it alone (it waits for the
Firestore and Pub/Sub emulators to be healthy), runs one pass and removes the
container. `reprocessor-aws` is the same image on the `aws` profile's
backends (`RECEIPT_STORE=dynamodb`, `MESSAGING=aws`), run with
`--profile aws` so its dependency exists: it waits for `moto` to be healthy and reads and republishes the receipts of DynamoDB Local to the SNS
topic `receiver-aws` publishes to. Neither has a healthcheck: it is a job that exits, not a service that
stays up, so there is nothing for a healthcheck to watch; its exit code and its
last log line say how the run went.

## What it selects

Three rules, in this order, each oldest `received_at` first:

| Rule | Receipts | Why |
|------|----------|-----|
| stuck in `received` | `status` `received`, received more than `REPROCESSOR_MIN_AGE_SECONDS` ago | the receiver answers `200` once the receipt is stored even when the publish fails (see [Receipt messages](receiver.md#receipt-messages)), so the message may never have reached the queue |
| `failed` | `status` `failed`, whatever their age; only the `error_type` values in `REPROCESSOR_FAILED_ERROR_TYPES` when it is set | the processor marked them as a permanent data error; republish them once the code or the data that failed is fixed |
| `dead` | `status` `dead`, only when `REPROCESSOR_STATUSES` names `dead`; the `error_type` filter applies too | receipts the reprocessor gave up on (below); a run that asks for them republishes each once more, whatever its `republish_count` |

Whatever its status, a receipt republished less than
`REPROCESSOR_MIN_AGE_SECONDS` ago is skipped (`skipped_recent`): its last
message, or the processing of it, may still be on its way. That cooldown
applies to `failed` receipts as well, so a schedule more frequent than the
minimum age spends a permanently failing receipt's attempts at most once per
minimum age, not once per run. Right after a fix, a run with
`REPROCESSOR_MIN_AGE_SECONDS=0` republishes such receipts at once.

`processed` receipts are never selected. There is no partially processed
status: the processor commits a receipt's events in one transaction and marks
it after the commit (see [Processor](processor.md#processor)). Every rule can be narrowed to some
projects and some sources (comma-separated; each project and source pair is
one query) and to an interval of `received_at`.

## How each receipt is handled

1. The message is built from the listed fields with
   `lib.messages.build_receipt_message`, exactly as the receiver builds it,
   with the run's `request_id` (logged at the start of the run, and carried
   on to the processor's lines). The listing never carries the body: the
   message does not need it.
2. A `received` or `failed` receipt already republished
   `REPROCESSOR_MAX_REPUBLISHES` times, or one whose fields cannot make a
   message, is marked `dead` (`mark_dead`, conditioned on the version listed)
   with `dead_reason` `exhausted` or `invalid` and a UTC `dead_at`, and logged
   at `WARNING`. A dead receipt is the end state: no scheduled run lists it
   again, so the cost of a run no longer grows with the receipts that never
   work, and a run with `REPROCESSOR_STATUSES=dead` reports them (in a dry
   run, without touching them) or republishes them once the cause is fixed.
   If the processor fails one again, the next run marks it dead again.
3. The receipt is claimed with `mark_republished`, conditioned on the version
   it was listed at: `status` becomes `received` (the status the processor
   expects of a receipt still to handle), `republish_count` grows by one and
   `republished_at` is set (UTC). The failure and dead fields stay,
   describing the last failure. If the receipt changed since it was listed
   (processed, failed again, or claimed by another run) the claim fails and
   the receipt is left alone (`changed`), so a `processed` receipt is never
   touched and two runs at once never both publish it.
4. The message is published. A publish that fails is a publish failure, not
   a processing attempt: `mark_publish_failed` gives the claim back, putting
   `status` and `republished_at` back as they were and taking the republish
   off `republish_count`, and adds one to `publish_failure_count` with a UTC
   `publish_failed_at`. A publishing outage therefore never pushes a receipt
   towards `dead`. The run then stops (`publish_failed`, exit code `1`), and
   the next run republishes the receipt.

Republishing a receipt the processor handled meanwhile is harmless: the
processor acks a receipt already `processed` without writing, and storing is
idempotent (see [Storing events in Postgres](database.md#storing-events-in-postgres)). The processor also handles a
message of a `dead` receipt that arrives late (marks it `processed`, or
`failed` again).

## Large backlogs: paging, checkpoints and the time budget

A backlog of 100 000 receipts is reprocessed over several runs, each receipt
once, without the job holding them all:

- Each query returns at most `REPROCESSOR_PAGE_SIZE` receipts, and the job
  holds one page at a time, so memory does not grow with the backlog.
- Pages are keyset pages on `(received_at, receipt_id)`: each starts strictly
  after the last receipt of the one before, so no receipt is listed twice and
  none is skipped, also when many share one `received_at` and while the job
  changes the receipts it lists.
- Each selection (one status, project, source, interval and, for `failed` and
  `dead`, the set of `REPROCESSOR_FAILED_ERROR_TYPES`) keeps a
  checkpoint, the position of the last receipt handled, written after every
  page and when the run stops. A run that reaches `REPROCESSOR_MAX_COUNT`,
  its time budget `REPROCESSOR_MAX_SECONDS` or an error is continued by the
  next run right after that position, so no page is read again; when a
  selection is read to its end its checkpoint is cleared and the next run
  starts a new pass, which finds the receipts whose cooldown has passed or
  that failed again. `REPROCESSOR_RESUME=false` starts from the beginning.
  `REPROCESSOR_MIN_AGE_SECONDS` and `REPROCESSOR_MAX_REPUBLISHES` are not part
  of the selection: they never change which receipts the query returns (it
  depends only on status, project, source and interval, and the minimum age
  only moves the `received` cutoff forward in time, which the keyset position
  stays valid across), they only decide per receipt whether a listed receipt
  is skipped, and including them would orphan the checkpoints whenever a
  setting is tuned.
- `REPROCESSOR_MAX_PER_SECOND` spaces the claims and publishes, and so the
  pages, over time.

The checkpoints live next to the receipts: on Google Cloud in the map field
`checkpoints` of one Firestore document,
`<FIRESTORE_COLLECTION>-reprocessor/checkpoints`
(`FIRESTORE_CHECKPOINT_DOCUMENT`; `infra/gcp/firestore.tf` creates it, the
emulator gets it on the first write); on AWS one item per selection in the
DynamoDB table `<DYNAMODB_TABLE>-reprocessor-checkpoints`
(`DYNAMODB_CHECKPOINT_TABLE`; `infra/aws/dynamodb.tf` and the `moto`
bootstrap create it). A dry run reads them and never writes them.

With the defaults (5 000 receipts per run, 10 per second, a run every
15 minutes) a backlog of 100 000 is republished in about 20 runs, 5 hours;
raise `REPROCESSOR_MAX_PER_SECOND` and `REPROCESSOR_MAX_COUNT` only as far as
the processor keeps up (see `PROCESSOR_MAX_PER_SECOND`), since every
republished message is a receipt it processes again.

`tests/reprocessor/load_check.py` runs the job over a large backlog on the
emulators, run after run until it is done, and reports what it measured. On
the local stack, with the defaults and pacing off:

| Backlog | Runs | Queries | Receipts listed | Time | Peak memory of a run |
|---------|------|---------|-----------------|------|----------------------|
| DynamoDB Local and moto, 100 000 failed receipts in groups of 7 tied on `received_at` | 21 (20 of 5 000, one finding nothing) | 1 001 | 100 000 | 1 154 s, about 87 per second | 0.95 MiB of Python allocations after the first run (26.6 MiB in the first, the AWS SDK loading); 159 MiB resident for the whole process, seeding included |
| Firestore and Pub/Sub emulators, the same 100 000 | stopped after 14 runs of 5 000 by the host running out of memory, not by the job | 50 per run | 5 000 per run | about 115 s per run, 43 per second | 0.35 MiB per run |

Every receipt the runs reached was listed once and republished once
(`republish_count` 1, as many publishes as receipts); the AWS run covered
all 100 000.

## Settings

| Variable | Default | Meaning |
|----------|---------|---------|
| `REPROCESSOR_STATUSES` | `received,failed` | the rules to apply, of `received`, `failed` and `dead` |
| `REPROCESSOR_MIN_AGE_SECONDS` | `900` | how long ago a `received` receipt must have been received, and any receipt last republished |
| `REPROCESSOR_FAILED_ERROR_TYPES` | empty (all) | comma-separated `error_type` values of the `failed` and `dead` receipts to republish, for example `DataError,ValueError` |
| `REPROCESSOR_PROJECT`, `REPROCESSOR_SOURCE` | empty (all) | comma-separated projects, sources to select, for example `acme,beta` |
| `REPROCESSOR_RECEIVED_FROM`, `REPROCESSOR_RECEIVED_TO` | empty (open) | ISO 8601 times with a zone, for example `2026-11-25T00:00:00Z`: only receipts received at or after the first and before the second |
| `REPROCESSOR_DRY_RUN` | `false` | `true` lists and reports what would be republished or marked dead, and writes and publishes nothing |
| `REPROCESSOR_RESUME` | `true` | continue each selection after its checkpoint; `false` starts it from the beginning |
| `REPROCESSOR_MAX_COUNT` | `5000` | the most receipts one run republishes (or would, in a dry run) |
| `REPROCESSOR_MAX_SECONDS` | `600` | the time budget of one run; past it the run stops, saves its position and exits `0`; `0` means none |
| `REPROCESSOR_MAX_PER_SECOND` | `10` | the most claims and publishes per second, spaced evenly; `0` turns pacing off |
| `REPROCESSOR_MAX_REPUBLISHES` | `5` | republishes after which a receipt that still fails is marked `dead` |
| `REPROCESSOR_PAGE_SIZE` | `100` | receipts read per receipt store query, the most held at once |

It also reads `RECEIPT_STORE`, `MESSAGING`, the settings of the receipt store,
checkpoint store and publisher they choose (see [Cloud backends](development.md#cloud-backends):
`FIRESTORE_*` and `PUBSUB_*`, or `DYNAMODB_*`, `SNS_*` and the AWS settings)
and `LOG_LEVEL`, with the same defaults as the other services; compose points
it at the emulators with `FIRESTORE_EMULATOR_HOST=firestore:8080` and
`PUBSUB_EMULATOR_HOST=pubsub:8085` (override with
`REPROCESSOR_FIRESTORE_EMULATOR_HOST` and
`REPROCESSOR_PUBSUB_EMULATOR_HOST`). An invalid value, an empty or unknown
`RECEIPT_STORE` or `MESSAGING`, or a receipt store that cannot be set up is
logged as a `CRITICAL` line naming it and the job exits `1` without reading a
receipt.

## Logs and exit code

Each receipt gets one line (`receipt republished`, `receipt would be
republished`, `receipt skipped ... outcome=...`, `receipt marked dead`,
`receipt would be marked dead`, `receipt changed since it was listed`,
`receipt publish failed`) with its identifiers, status, `error_type`,
`republish_count` and, where it applies, `publish_failure_count` and
`dead_reason`, never its body. The run ends with one summary line, at
`WARNING` when it marked a receipt dead or a publish failed and at `ERROR`
when it stopped on an error:

```text
2026-11-26T23:32:34.156Z INFO reprocessor.republish reprocessor finished dry_run=False stopped=done exit_code=0 selected_received=2 selected_failed=1 republished=3 would_republish=0 changed=0 skipped_error_type=0 skipped_recent=0 dead_exhausted=0 dead_invalid=0 would_mark_dead=0 claim_failed=0 publish_failed=0 service=reprocessor request_id=2e66...
```

`stopped` is `done` (every selection is exhausted), `max_count`,
`max_seconds` or `error`. The exit code is `0` for the first three and `1`
for `error`: a receipt store query, claim, checkpoint or publish that failed,
which comes from the backend and not from one receipt, so the run stops at the
first one, saves its position and logs what to check. A dead receipt does not
fail the run: alert on the `receipt marked dead` lines, or list the dead
receipts with a dry run of `REPROCESSOR_STATUSES=dead`. A query Firestore
cannot serve without its composite index fails here too; the indexes are
declared in `infra/gcp/firestore.tf` (see below).

## Queries and indexes

The selection is one `list_receipts` query per page: equality on `status`
(and on `project` and `source` when set), `received_at` in the interval and
before the cutoff, ordered by `received_at` and then the receipt id, after
the position of the last receipt of the page before. The Firestore emulator
needs no index, but Firestore does: `infra/gcp/firestore.tf` declares the
four composite indexes the filters can combine into, `(status, received_at)`,
`(project, status, received_at)`, `(source, status, received_at)` and
`(project, source, status, received_at)`, and the query selects only the
fields the job needs (a projection), never the body.

On AWS the counterpart is the DynamoDB global secondary index
`status-received_at` (declared in `infra/aws/dynamodb.tf` and created by the
`moto` bootstrap locally). It projects only those fields (`INCLUDE`:
`project`, `source`, `dedup_key`, `error_type`, `republish_count`,
`republished_at`, `publish_failure_count`, `dead_reason` and the adapter's
`store_version`), so the index does not hold a second copy of every body and
a page reads a few hundred bytes per receipt. The adapter queries it with
`Limit` set to the page size plus one, `project` and `source` as filter
expressions, and exact `received_at` bounds. DynamoDB gives no order to items
tied on `received_at`, so after a position `(t, id)` the adapter reads the
receipts at exactly `t` with a later receipt id, then those after `t`, and
orders ties by receipt id itself; the whole group of receipts tied on one
`received_at` is read again each time a page ends inside it, which is rare at
microsecond resolution. A project or source filter is applied after the read,
so a narrow selection of a large status still reads that status's index
items (only the projected fields); a per-project index is the next step if
that becomes the cost that matters. Index reads are eventually consistent,
which the conditional claim covers: a receipt listed at an old version fails
the claim as `changed`.

Changing the projection from `ALL` to `INCLUDE` makes OpenTofu replace the
index: DynamoDB deletes it and builds it again from the table, during which
reprocessor runs fail at the listing (exit code `1`) and nothing else is
affected; the receiver and the processor never use the index.

## Running it in the cloud

The job runs as its own identity on each cloud (`ed-arch-reprocessor`, see
[Infrastructure as code](deploy.md#infrastructure-as-code)), allowed only to query, read and update receipts,
keep its checkpoints and publish to the topic, on its own image
(`reprocessor/Dockerfile`):

| | Google Cloud (`infra/gcp/services/reprocessor.tf`) | AWS (`infra/aws/services/reprocessor.tf`) |
|---|---|---|
| Job | Cloud Run job `ed-arch-reprocessor`, one task, no retry, `reprocessor_timeout_seconds` (900) | ECS Fargate task definition `ed-arch-reprocessor`, in the scheduled tasks' HTTPS-only security group |
| Schedule | Cloud Scheduler job `ed-arch-reprocessor`, `reprocessor_schedule` (`*/15 * * * *`), as `ed-arch-scheduler`; `null` for none | EventBridge Scheduler schedule `ed-arch-reprocessor`, `reprocessor_schedule_expression` (`rate(15 minutes)`), as `ed-arch-scheduler`; `null` for none |
| Settings of every scheduled run | `reprocessor_settings`, a map of `REPROCESSOR_*` | `reprocessor_settings`, a map of `REPROCESSOR_*` |
| Logs | Cloud Logging, `resource.labels.job_name="ed-arch-reprocessor"` | CloudWatch log group `/ecs/ed-arch-reprocessor` |

A run by hand overrides the settings for that run only, for example to
reprocess some projects and sources over one interval:

```bash
gcloud run jobs execute ed-arch-reprocessor --region "$REGION" --wait \
  --update-env-vars REPROCESSOR_PROJECT=acme,REPROCESSOR_SOURCE=pixel,REPROCESSOR_RECEIVED_FROM=2026-11-25T00:00:00Z,REPROCESSOR_RECEIVED_TO=2026-11-26T00:00:00Z

aws ecs run-task --cluster ed-arch --launch-type FARGATE \
  --task-definition ed-arch-reprocessor \
  --network-configuration "awsvpcConfiguration={subnets=[$SUBNETS],securityGroups=[$SECURITY_GROUPS],assignPublicIp=ENABLED}" \
  --overrides '{"containerOverrides":[{"name":"reprocessor","environment":[{"name":"REPROCESSOR_PROJECT","value":"acme"},{"name":"REPROCESSOR_RECEIVED_FROM","value":"2026-11-25T00:00:00Z"},{"name":"REPROCESSOR_RECEIVED_TO","value":"2026-11-26T00:00:00Z"}]}]}'
```

The subnets and security groups are the `task_subnet_ids` and
`scheduled_security_group_ids` outputs of `infra/aws`. Running with
overrides needs `run.jobs.runWithOverrides` on Google Cloud (for example
`roles/run.jobsExecutorWithOverrides` on the job) and `ecs:RunTask` with
`iam:PassRole` of `ed-arch-reprocessor` and `ed-arch-ecs-execution` on AWS;
neither is granted to anyone by this repository. A targeted run is its own
selection, so it keeps its own checkpoint and never moves the scheduled
runs'.

## Trying it locally

Make each condition on the compose stack, then run the job:

- **Stuck in `received`, publish lost**: stop the emulator for longer than
  the publisher's retries, about a minute (`docker compose stop pubsub`, or
  `moto` for `receiver-aws`), send receipts (the receiver still answers
  `200` and logs `receipt publish failed`), start it again, and wait
  `REPROCESSOR_MIN_AGE_SECONDS` (or set it to `0`). A shorter stop is not
  enough: the clients retry and deliver the message when the emulator is
  back.
- **Stuck in `received`, processor down**: `docker compose stop processor`
  and send receipts.
- **`failed`**: send a pixel event with a NUL character (`\u0000`) in a text
  field such as `page_title`: Postgres refuses it and the processor marks the
  receipt `failed` with `error_type=DataError`.
- **A message nacked forever**: deactivate the project
  (`UPDATE projects SET is_active = false WHERE slug = 'demo'`); the
  processor nacks the receipt as an unknown project and it stays `received`,
  until it is marked `dead` after `REPROCESSOR_MAX_REPUBLISHES` runs.

The local Pub/Sub emulator has no dead-letter topic (`pubsub/entrypoint.sh`
sets only the retry policy), so the dead-letter policy of production
(`infra/gcp/pubsub.tf`) and its interplay with the reprocessor cannot be
tried locally on the GCP side; `moto` does have the AWS dead-letter queue.

## Reprocessor tests

`tests/reprocessor/test_republish.py` covers every rule, the cooldown, the
dead state, the publish failure accounting, the checkpoints and the time
budget, the dry run, the conditional claim, the pacing, the limits, the
summary, the settings and the entrypoint with the in-memory receipt and
checkpoint stores and a fake clock; `tests/reprocessor/test_checkpoints.py`
the two checkpoint adapters; `tests/reprocessor/test_republish_emulators.py`
runs the job on both clouds' emulators (Firestore and Pub/Sub when
`FIRESTORE_EMULATOR_HOST` and `PUBSUB_EMULATOR_HOST` are set, DynamoDB, SNS
and SQS in moto when `MOTO_ENDPOINT_URL` is set), and
`tests/cloud/test_receipt_store_contract.py` holds `list_receipts`, its
paging over ties, `mark_republished`, `mark_publish_failed` and `mark_dead`
to the same contract on every receipt store.
