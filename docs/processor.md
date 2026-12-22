# Processor

The `processor` service pulls the receipt messages the receiver publishes,
normalizes each receipt (see [Normalization](#normalization)), stores its events and
identifiers in Postgres (see [Storing events in Postgres](database.md#storing-events-in-postgres)) and marks it
handled: it sets the Firestore receipt's `status` to `processed` and adds a
UTC `processed_at`, leaving every other field as the receiver wrote it. The
order is always Postgres commit, then the Firestore mark, then the Pub/Sub
ack.

```bash
docker compose up -d --build --wait processor
docker compose exec postgres psql -U edarch -d edarch -c "INSERT INTO projects (slug, name) VALUES ('acme', 'Acme')"
docker logs processor 2>&1 | grep 'handled successfully'
```

The processor starts only after the compose `setup` job has migrated the
database and registered the `demo` project (see
[Service readiness](local-stack.md#service-readiness)); the `INSERT` adds
another project, `acme`, for a quick test.

It uses a streaming pull subscription (`google-cloud-pubsub`), so the processor
and not the publisher sets the pace. It only subscribes to the existing
`PUBSUB_SUBSCRIPTION`: it never creates the subscription or changes its retry
policy, which `pubsub/entrypoint.sh` creates locally and infrastructure as code
creates in production. When the subscription does not exist the processor logs
`subscription not found, exiting` with the subscription path and where it is
created, and exits non-zero. Three settings bound the work:

| Variable                    | Default | Meaning |
|-----------------------------|---------|---------|
| `PROCESSOR_CONCURRENCY`     | `4`     | Messages handled at once (worker threads) |
| `PROCESSOR_MAX_OUTSTANDING` | `16`    | Messages leased from Pub/Sub and not yet acked or nacked (flow control); at least the concurrency |
| `PROCESSOR_MAX_PER_SECOND`  | `10`    | Messages started per second, spaced evenly, idle time never saved for a burst; `0` turns pacing off |

It also reads `RECEIPT_STORE` (default `firestore`) and `MESSAGING` (default
`pubsub`), which choose the backends as in the receiver (see "Cloud
backends"), `PUBSUB_PROJECT_ID`, `PUBSUB_SUBSCRIPTION`,
`FIRESTORE_PROJECT_ID`, `FIRESTORE_COLLECTION` and `FIRESTORE_TIMEOUT_SECONDS`
with the same defaults as the other services, and `LOG_LEVEL`. Compose points
it at the emulators with `PUBSUB_EMULATOR_HOST=pubsub:8085` and
`FIRESTORE_EMULATOR_HOST=firestore:8080` (override with
`PROCESSOR_PUBSUB_EMULATOR_HOST` and `PROCESSOR_FIRESTORE_EMULATOR_HOST`). An
invalid value stops the processor at startup with a message naming the
variable; an empty or unknown `RECEIPT_STORE` or `MESSAGING`, an invalid
setting of the chosen backend, or a receipt store that cannot be set up (for
example missing credentials) is logged as a `CRITICAL` line naming it and the
processor exits non-zero before opening Postgres.

Postgres is reached with `DATABASE_URL` or the `POSTGRES_*` variables (see
[Database migrations](database.md#database-migrations-alembic)); compose sets `POSTGRES_HOST=postgres` and port `5432`
inside the network, and starts the processor only once Postgres is healthy.
The pool holds one connection per worker (`PROCESSOR_CONCURRENCY`), every
session in UTC (`db/engine.py`). The identifier keys come from a secret store
(see [Identifier keys](database.md#identifier-keys)). At startup the processor loads both key rings and
syncs the event and identifier type catalogs; if the keys are missing or
invalid, or Postgres is unreachable or not migrated, it logs what to check
(never key material) and exits non-zero without pulling a message.

What happens to each message (see `processor/consume.py`):

| Message | Result | Log |
|---------|--------|-----|
| valid, receipt `received` | receipt normalized, events stored in Postgres and resolved to users (committed), receipt set to `processed`, acked | `INFO receipt normalized ...` with the shape, `INFO receipt stored ... events_inserted=... events_already_stored=... identifier_links=... users_created=... user_conflicts=... users_filled=...`, then `INFO ... outcome=marked` |
| valid, receipt already `processed` | acked, nothing written | `INFO ... outcome=already_processed` |
| fails `lib/messages.py` validation, or `receipt_id` is not a UUID | acked, since it can never succeed (it is not left to reach the dead-letter queue) | `ERROR` with `message_id`, size and reason |
| receipt document not found | nacked for redelivery | `ERROR` with `receipt_id` and `message_id` |
| project not in `projects` or not active | nothing stored, receipt stays `received`, nacked; once the project row exists the next delivery stores it | `ERROR receipt project not found ...` with `project` |
| permanent data error: an event whose type requires a user but that has no hard identifier (`UserRequiredError`, see [User resolution](database.md#user-resolution)), `dedup_key` not a hex sha256 digest or another `ValueError`, event or identifier type missing from the catalog (`LookupError`), a value Postgres rejects such as `\u0000` (`DataError`) | receipt set to `failed` with `error_type`, a fixed `error_message` (never the exception text) and a UTC `failed_at`, acked so it is not redelivered forever | `ERROR receipt failed permanently` with the identifiers and `error_type` |
| transient error: Firestore or Postgres unavailable, timeout, deadlock, or any other Firestore, Postgres or normalization error | nothing committed (or committed and not marked), nacked for redelivery | `ERROR receipt processing failed` with the identifiers and error type |

Redelivery is safe: storing is idempotent (a redelivered receipt inserts
nothing, see [Storing events in Postgres](database.md#storing-events-in-postgres)), and the Firestore write only
happens while the receipt is not yet `processed` and is conditioned on the
document not having changed since it was read, so a receipt is stored and
marked once however often its message arrives. If the processor stops between
the Postgres commit and the Firestore mark, the redelivery finds the events
already stored and only marks the receipt. Each message has its own
transaction, so one that fails never holds back the others. A nacked
message comes back after the subscription's retry backoff (see [Pub/Sub](local-stack.md#pubsub-message-queue)) and
is retried until it succeeds; a permanent data error (see the table) is marked `failed` instead.
In production the retries are bounded but high: after 100 deliveries (the most
Pub/Sub allows, about 16 hours at the 600 s maximum backoff) the message moves
to the dead-letter topic `processer-dead-letter` on Google Cloud, or the
dead-letter queue of the same name on AWS, and an alert fires; the receipt
stays `received`, so once the cause is fixed (for example the project row is
created) the message is republished or redriven and stored as usual. A
message also raises an alert while the oldest one waiting is more than an
hour old. Locally only the compose `aws` profile dead-letters, as AWS does
(see [AWS (emulators)](local-stack.md#aws-emulators)); the Pub/Sub emulator setup has no dead-letter topic.
Lines carry `receipt_id`, `message_id` and the receipt's `request_id`, so one
event can be followed from the receiver to the processor; message bodies are
never logged. `LOG_LEVEL=DEBUG` adds a `message started` line with the `worker`
thread.

The healthcheck calls `GET /health` on port 8000 inside the container (not
published to the host); it answers from a small built-in server and touches
neither Pub/Sub nor Firestore. `docker compose stop processor` lets running
messages finish; leased messages not yet started go back to Pub/Sub.
`tests/processor/test_consume.py` covers the bounds with a fake Pub/Sub
subscriber client and a fake clock, and every result above with the in-memory
receipt store and a recording store; `tests/db/test_store.py` covers the real
store on Postgres.

## Normalization

Normalization turns a stored receipt into a list of normalized events. It is
organized by platform: every source has its own module
`processor/sources/<source>.py` exposing a pure `normalize(receipt)` that
returns the receipt's events, and holds everything about that platform (JSON
paths, time format, whether a list becomes one event per element or stays
inside one event as line items, which values are identifiers) as ordinary
code. The definitions other services also need live in `lib/domain/` (see
[Shared code: `lib/`](development.md#shared-code-lib)): the identifier types, the canonical event names and the
frozen containers below, the contract between normalization and every
downstream service. Each event keeps four layers apart:

| Layer | Content |
|-------|---------|
| `event` | canonical `name`, `event_time`, `received_at`, `project`, `source`, `receipt_id`, `dedup_key`, and the event's own identity in the receipt: `position` and `event_key` (`<receipt_id>:<position>`) |
| `event_properties` | what describes this event (page, UTMs, items) |
| `user_properties` | what describes the person (for the pixel, the user agent) |
| `identifiers` | one `{type, value, event_time}` row per identifier found on this event |

Identifiers stay per event (each event keeps its own `fbc`, `fbp`, ...); there
is no first or last value per user, and attribution windows are left to later
queries. The identifier types are `email`, `phone`, `cpf` and `anon_id` (hard)
and `fbp`, `fbc`, `gclid` and `ip` (soft); email is trimmed and lowercased, phone
reduced to digits with an optional leading `+`, `cpf` reduced to its 11 digits
and rejected unless both check digits are correct and the digits are not all
the same, `fbp` and `fbc` keep their case
and must have Meta's `fb.<subdomain index>.<creation time>.<value>` form, `ip`
must be an IPv4 or IPv6 address and is written in canonical form, and an
unusable value is dropped.

A module builds each event with `processor.payload.build_event`, which applies
what every platform shares: the module's raw to canonical name map (a name
outside `lib.domain.events.EVENT_NAMES` is refused), the reserved name
`unmapped` for a raw name the map does not know, with the raw name kept as
`event_properties.raw_event_name`, `event_time` from the payload when it is a
timezone-aware ISO 8601 value and `received_at` otherwise, `None` properties
left out, and identifiers normalized by type. `processor.payload.fan_out`
gives the elements of a list that become one event each.

The processor finds the module by the receipt's source. The source comes from
the request path and is untrusted, so it is never imported: at startup
`processor/sources/__init__.py` lists the package directory with `pkgutil` and
maps each module name to its `normalize`; the source, with each `-` read as `_`
(see [Adding a platform](#adding-a-platform)), is only looked up in that map. The rule lives in
`processor/modules.py` and is shared with the platform type modules (see
[Storing events in Postgres](database.md#storing-events-in-postgres)). A source without a module (or a name such as `../x`, `pixel.x` or an empty
one) gives a single `unmapped` event. Only `pixel` exists so far.

The normalized structure is not stored in Firestore: the raw store stays raw,
personal data is not duplicated there, and normalized data goes to Postgres
(see [Storing events in Postgres](database.md#storing-events-in-postgres)). The processor normalizes each receipt
before storing it and setting it `processed`, and logs the shape only, never a
value or the body:

```text
2026-11-05T23:20:01.512Z INFO processor.consume receipt normalized receipt_id=2a50... events=1 event_names=page_view event_properties=7 user_properties=1 identifiers=3 identifier_types=anon_id,fbc,fbp service=processor request_id=7bed...
```

An `event_time` found in the payload that cannot be parsed (not a
timezone-aware ISO 8601 value) falls back to `received_at` and logs a `WARNING`
with the receipt, the position and its JSON `path`, never the value.

### Inspecting a payload

`python -m processor.inspect` prints the normalized structure of a payload file
as JSON, with every value, running the same code as the processor and touching
no Firestore, Pub/Sub or network:

```bash
python -m processor.inspect pixel tests/receiver/payloads/pixel/page_view.json \
  --project acme --received-at 2026-10-22T22:42:20Z
```

prints (abbreviated here; the full output is
`tests/processor/sources/pixel/expected/page_view.json`):

```json
[
  {
    "event": {
      "name": "page_view",
      "event_time": "2026-10-22T22:42:19.148000+00:00",
      "received_at": "2026-10-22T22:42:20+00:00",
      "project": "acme",
      "source": "pixel",
      "receipt_id": "00000000-0000-0000-0000-000000000000",
      "dedup_key": "",
      "position": 0,
      "event_key": "00000000-0000-0000-0000-000000000000:0"
    },
    "event_properties": {"source_event_id": "1111...", "page_url": "https://orosdata.com/", "...": "..."},
    "user_properties": {"user_agent": "Mozilla/5.0 ..."},
    "identifiers": [
      {"type": "anon_id", "value": "2222...", "event_time": "2026-10-22T22:42:19.148000+00:00"},
      {"type": "fbp", "value": "fb.1.1700000000000.1000000001", "event_time": "..."},
      {"type": "fbc", "value": "fb.1.1700000000000.TESTCLID.SYNTHETIC", "event_time": "..."}
    ],
    "event_time_issue": ""
  }
]
```

`--project` defaults to `local` and `--received-at` (ISO 8601 with an offset)
to now in UTC. There is no stored receipt, so `receipt_id` is the nil UUID and
`dedup_key` is empty. An unknown source or a body that is not JSON still prints
its `unmapped` event, with a note on stderr. The output holds the payload's
values, so run it on anonymized or local files only.

### Adding a platform

1. Save anonymized example bodies of the platform as
   `tests/processor/sources/<source>/payloads/<case>.json` (synthetic emails on
   `example.com`, fictitious phones, documentation-range IPs, no real ids,
   tokens or cookies).
2. Create `processor/sources/<source>.py`, named exactly as the source slug in
   the receiver URL with each `-` written as `_` (a Python identifier: the slug
   `google-ads` is served by `google_ads.py`, and the slugs `google_ads` and
   `google-ads` reach the same module),
   with a docstring describing the payload and a pure `normalize(receipt)` that
   reads the body with `processor.payload` helpers and returns
   `build_event(...)` results; add any new canonical event name to
   `lib/domain/events.py` and any new identifier type to
   `lib/domain/identifiers.py`.
3. Check the result with `python -m processor.inspect <source> <payload>`, then
   save it as the golden file `tests/processor/sources/<source>/expected/<case>.json`
   with `--project acme --received-at 2026-10-22T22:42:20Z`, and review it.
4. Add focused tests in `tests/processor/sources/<source>/test_<source>.py`.
   `tests/processor/sources/test_golden.py` compares every payload with its
   golden file and fails when a platform module has none.

### Skills para o agente de código

Os guias (skills) que ajudam você a trabalhar com um agente de código ficam na
pasta `skills/`, uma subpasta por guia, cada uma com um `SKILL.md`. Eles não são
carregados automaticamente: aponte o seu agente para o arquivo, qualquer que
seja o agente que você use. Por exemplo, para adicionar uma fonte de CRM:

> Leia `skills/normalize-crm/SKILL.md` e siga o guia para adicionar ao
> processor a fonte de CRM `meu-crm`.

Os guias disponíveis:

| Guia | Para quê |
| --- | --- |
| `skills/normalize-crm/SKILL.md` | normalizar uma fonte nova (um módulo por plataforma em `processor/sources/`) |
| `skills/scale-platform-types/SKILL.md` | entender como o software escala e gravar um tipo de plataforma novo com tabelas próprias (um módulo por tipo em `processor/platform_types/`) |

## Tests of normalization

`tests/lib/domain/` covers the identifier types (email and phone formats in,
normalized value out) and the event name catalog; `tests/processor/test_payload.py`
the shared helpers, including the made-up fan-out payload
`tests/processor/payloads/made_up_deal_changes.json`, which drives
`fan_out` and `build_event` directly (it is not a platform);
`tests/processor/sources/` the discovery with hostile names, each platform and
the golden outputs; and `tests/processor/test_inspect.py` the inspect command.
Values are verified by these tests, never by logging them.

Every payload fixture in the repository must be anonymized: synthetic emails on
`example.com`, fictitious phone numbers, no real names or ids, documentation
range IPs (`192.0.2.0/24`, `198.51.100.0/24`, `203.0.113.0/24`), and no real
tokens, cookies, `fbp` or `fbc` values.

## Open normalization questions

The owner has not decided these yet; the current code uses the simplest default:

- An order with several items: kept as one event with an `items` list inside
  the event properties.
- Whether an event keeps a snapshot of the user properties: no snapshot, an
  event only holds the user properties found in its own payload.
- Where UTMs and click identifiers belong: UTMs are event properties, click
  identifiers (`fbc`, `gclid`) are rows of the identifier layer.
- Which source families come first: none yet; only the pixel `page_view`
  example module exists.
- One receipt can produce several events (a webhook carrying changes to many
  deals) while one transaction with several products stays one event with
  line items. Normalization therefore returns a list, and each platform module
  decides between fan-out (`fan_out`) and line items; no universal rule
  decides it, and line items are not modelled beyond the items list.
