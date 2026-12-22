# Database

## Database migrations (Alembic)

Tables are defined in `db/models.py` (SQLAlchemy Core) and migrated with
Alembic. The database URL comes from `DATABASE_URL`; when it is unset,
`db/settings.py` builds it from the same `POSTGRES_*` variables and defaults as
the compose service (`postgresql+psycopg://edarch:edarch@127.0.0.1:5432/edarch`).
It reads them from the environment of the shell, not from `.env`, which only
`docker compose` reads: after moving the port in `.env`, export it too
(`export POSTGRES_PORT=15432`) before running `alembic`.
A custom `DATABASE_URL` must use the psycopg 3 driver (`postgresql+psycopg://`).
On AWS set `DATABASE_AUTH=aws-iam` and a URL with no password; Alembic and
`python -m db.grants` then log in with an RDS IAM token (see [Postgres on AWS](deploy.md#postgres-on-aws)).

`docker compose up` runs `alembic upgrade head` in its one-shot `setup` job
before the processors start (see
[Service readiness](local-stack.md#service-readiness)). To run Alembic yourself,
for example to write a migration, run the commands from the repository root:

```bash
docker compose up -d postgres
python -m venv .venv && . .venv/bin/activate
pip install -r db/requirements.txt

alembic upgrade head
alembic check
alembic downgrade base
alembic revision --autogenerate -m "describe the change"
```

Migrations are always generated with `--autogenerate` (never hand-written) and
validated with `alembic check`. The one exception is a data migration that
inserts configuration rows, which the repository owner requires to be
versioned with the schema: it is still generated with `alembic revision
--autogenerate` (which yields an empty revision) and then filled with literal
rows, as `0007_seed_source_catalog.py` is (see [The `sources` table](#the-sources-table)). The history was rewritten before anything was
deployed so that each table is created once in its final form, with no drop and
recreate; any local database stamped at one of the old revisions `0003` to
`0009` must be recreated (`docker compose down -v`, then `docker compose up -d
postgres`) before upgrading. `db/check_migrations.sh` runs `alembic upgrade
head` followed by `alembic check` (against the compose database unless
`DATABASE_URL` says otherwise) and exits non-zero if the models and migrations
have diverged:

```bash
./db/check_migrations.sh
```

In production the migrations run as the migration identity, not as the
processor, and are followed by `python -m db.grants`, which gives the
processor's Postgres user exactly the table privileges in `db/grants.py`
(see [Postgres: one user per service](deploy.md#postgres-one-user-per-service)); `infra/gcp/deploy/migrate.sh` runs
both.

### Revision ids

Revision ids are sequential four digit numbers (`0001`, `0002`, ...), assigned
automatically: `migrations/env.py` numbers every `alembic revision
--autogenerate -m "..."` after the current head (head `0005` gives
`0006_<message>.py`), so do not pass `--rev-id`. `tests/db/test_revisions.py`
needs no database and fails unless every id is four digits, the ids run from
`0001` with no gaps or duplicates, and there is exactly one head. When two
branches create the same number, the later one deletes its migration, updates
from `dev`, and regenerates it with `alembic revision --autogenerate`.
Autogenerate does not order table drops by foreign key (it collects them from
a set), so `migrations/env.py` also passes every new revision through
`db/autogen.py`, which drops referencing tables first and rebuilds the
downgrade to match; and `db/triggers.py` drops the `updated_at` trigger of a
removed table before the table, so the downgrade recreates it. Both keep
generated migrations correct without editing them.
`tests/db/test_revision_hook.py` runs plain `alembic revision --autogenerate`
against a temporary copy of `migrations/` and checks the next id is assigned and
an explicit `--rev-id` is kept; it needs Postgres and skips when it is down.

### Migration tests

The tests under `tests/db` run against the compose Postgres on a throwaway
database (`edarch_migrations_test`, created and dropped by each test; see
`tests/db/conftest.py`), so the development data is untouched.
`test_migrations.py` checks that `upgrade head` creates every table and its
trigger with no `alembic check` drift, that an UPDATE advances `updated_at`, and
that `downgrade base` followed by `upgrade head` round-trips.
`test_rewritten_history.py` checks that the rewritten history builds, entry by
entry, the catalog (tables, columns, constraints, indexes, triggers, functions)
the replaced `0001` to `0009` chain built, kept in
`tests/db/expected/schema_before_history_rewrite.json`.
`test_identity_schema.py` covers the identity, events and conflict tables (their
unique, partial unique and CHECK constraints and `updated_at` triggers) and the
hardness change described below. `test_store.py` stores normalized events with
`processor/store.py` and reads them back: deduplication, fan-out, the
identifiers dictionary, rollback, concurrent deliveries, and that a stored
identifier decrypts to the real value and is found by its blind index.
`test_users.py` covers user resolution as a table of examples (new, matched and
conflicting users, one-value-per-person values, anonymous ids, roots), redelivery, the
filling of a missing `user_id`, the `requires_user` rule, rollback, concurrent
receipts and the processor's database
privileges. Like the
health tests, they are skipped when Postgres is unreachable;
`test_autogen.py` (drop ordering) needs no database.
`tests/processor/test_keys.py` and `test_identifier_crypto.py` cover the key
sources and the encryption and blind index formats (golden vectors) without
any service.

```bash
docker compose up -d postgres
pip install -r tests/requirements.txt
python -m pytest tests/db
```

All timestamps are UTC. `updated_at` is refreshed by a database trigger
(`set_updated_at()`, defined in `db/triggers.py`), so every update, from code or
a manual SQL session, stamps it. To give a new table the trigger, add
`info=UPDATED_AT_TRIGGER` to its `Table(...)` in `db/models.py` and run
`alembic revision --autogenerate`; `alembic check` fails while a flagged table
has no trigger.

### The `sources` table

Sources are configuration and are versioned with the schema: migration `0007`
inserts the catalog of sources the code supports, today only the pixel (slug
`pixel`, name `Pixel`, type `pixel`), the one source with a normalizer in
`processor/sources/`. It skips a row that already exists (keeping, for
example, a `pixel` the processor created on its first receipt with type
`unknown`), and its downgrade deletes only rows equal to the ones it inserts
(failing, as it should, while events still reference them). A new source is
added the same way, by a new migration, not by hand and not by the operator
CLI; the processor still creates an unknown source on its first receipt so no
event is lost, with type `unknown`, until a migration registers it.

A source is itself a platform (for example the pixel). `sources.type` is a
non-null text column holding the kind of platform, such as `crm` or `checkout`,
so kinds can be told apart. It is plain text, not a database enum, so adding a
new kind needs no migration. The type also chooses how a source's events are
stored beyond the common core: a type with a module in
`processor/platform_types/` writes its own tables (see "Storing events in
Postgres").

### The `projects` table and slugs

`projects` holds `slug`, `name`, `is_active`, `created_at` and `updated_at`, with
the `updated_at` trigger. Projects and sources are independent: there is no
foreign key or link table between them.

`projects.slug` and `sources.slug` are non-null, unique within their own table,
and are meant to hold lowercase ASCII letters, digits and single hyphens (for
example `meta-ads`), at most 63 characters. The format is a convention, not a
database check constraint. Because `sources.slug` is `NOT NULL` with no default,
migration `0002` requires an empty `sources` table (or slugs backfilled first).

`db/models.py` sets a naming convention that reproduces PostgreSQL's default
constraint names (`<table>_pkey`, `<table>_<columns>_key`,
`<table>_<column>_fkey`, `<table>_<name>_check`, `<table>_<columns>_idx`), so
autogenerated migrations name every constraint and can drop it on downgrade.

### Identity: users and identifiers

A user is any person with a personal identifier, and every user belongs to one
project. Migration `0003` creates the identity tables below, `0004` the event
tables and `0005` `user_merge_conflicts`, each table once in its final form;
`0006` adds `user_merge_conflicts.event_user_id`.
Like every table, each has a UUID `id` primary key (`gen_random_uuid()`) and
UUID foreign keys:

- `identifier_types`: `id`, `name` (unique) and
  `is_hard` (default `false`). A hard type (email, phone, anonymous id) means
  one shared value is enough to say two records are the same person; a
  not-hard type (IP, cookie) can be shared by several people. The processor
  inserts the types of `lib/domain/identifiers.py` at startup with their
  initial hardness and never changes an existing row; it logs a warning at
  every startup for a type whose row differs from its definition.
- `identifiers`: a dictionary with one row per distinct `(project_id,
  identifier_type_id, value)`, holding no plaintext: `value_bidx` is the keyed
  blind index (HMAC-SHA256, 32 bytes, CHECKed), `value_enc` the AES-256-GCM
  ciphertext, each with `bidx_key_version` and `enc_key_version`; unique on
  `(project_id, identifier_type_id, value_bidx)`.
  See [Identifier keys](#identifier-keys). The value as first received stays in the Firestore
  receipt.
- `users`: `project_id` and `root_user_id`. A null `root_user_id` means the user
  is a root; it is never set automatically, a CHECK forbids a user pointing to
  itself, and the rule that it points to a root user of the same project is
  enforced in code.
- `user_identifiers`: links a user to an identifier, unique on
  `(user_id, identifier_id)`, with `is_hard` copied from the type. The partial
  unique index `user_identifiers_hard_identifier_id_key` (`WHERE is_hard`) lets
  a hard identifier belong to at most one user while not-hard ones are shared.
  A user may hold several identifiers of the same type.

The `is_hard` copies must follow the type, so change a type's hardness only
through `set_identifier_type_hardness` in `db/identifier_types.py`. It updates
the type and every copy in the caller's transaction. Hard to not hard always
succeeds; not hard to hard raises `HardnessConflictError` and changes nothing
while any identifier of that type is linked to more than one user.

#### Changing a type's hardness

The database wins over the code: changing `is_hard` in
`lib/domain/identifiers.py` only changes a database created afterwards, and
the processor logs a warning at every startup for a type whose row differs
from its definition. An existing database is changed once, by hand, as the
identity that runs the migrations (the processor's role may not update
`identifier_types` or `user_identifiers`); it is a data step, not a migration.
For `anon_id`, which became hard after databases existed in which it was soft:

```bash
infra/gcp/deploy/with_migrator_proxy.sh python -c "
from sqlalchemy import create_engine, select
from db.identifier_types import set_identifier_type_hardness
from db.models import identifier_types
from db.settings import database_url
engine = create_engine(database_url())
with engine.begin() as connection:
    type_id = connection.execute(select(identifier_types.c.id).where(identifier_types.c.name == 'anon_id')).scalar_one()
    print(set_identifier_type_hardness(connection, type_id, True))
"
```

No dry run is needed: if an `anon_id` is linked to more than one user (one
browser that sent two different emails while it was soft), it raises
`HardnessConflictError` and changes nothing, and the partial unique index
protects the data too. Decide which user keeps that anonymous id and delete
the other links, or merge the users through `users.root_user_id` and delete
the merged users' links, then run it again. Running it again after it
succeeded is harmless. Events stored while `anon_id` was soft and carrying no
other hard identifier keep a null `user_id` until their receipt is delivered
again (see [User resolution](#user-resolution)).

### Events

There is no systems table and no actor type. `event_types` is the catalogue of
event names (UUID `id`, `name` unique, `requires_user` default
`false`); the processor inserts the names of `lib/domain/events.py` and
`unmapped` at startup. `events` holds one row per occurrence and is
append-only by convention:

| Column | Meaning |
|--------|---------|
| `id` | UUID, `gen_random_uuid()` |
| `project_id`, `source_id` | the receipt's project and source |
| `dedup_key` | the receiver's sha256 of project, source and canonical body, as 32 bytes (CHECKed) |
| `position` | the event's index inside its receipt (fan-out), at least 0 |
| `receipt_id` | the Firestore receipt that first produced it, for correlation; not unique |
| `event_type_id` | the `event_types` row of its canonical name |
| `event_time` | when it happened: from the payload, else `received_at` (`timestamptz`, microseconds) |
| `received_at` | when the receiver stored the receipt |
| `event_properties`, `user_properties` | JSONB, default `{}` |

The unique constraint `events_project_id_source_id_dedup_key_position_key` is
the event's identity: the processor inserts with `ON CONFLICT DO NOTHING`, so
the same body sent again to the same project and source, or a redelivered
receipt, is stored once (forever, the table is not partitioned). Two
genuinely distinct events with byte-identical bodies (no event id or time in
the payload) are therefore stored once too. `events (project_id, event_time)`
is indexed for time-range reads. The table has no `user_id`; who an event
belongs to goes through its identifiers.

`event_identifiers` has one row per event and identifier: its own UUID `id`,
`event_id`, `identifier_id` (the dictionary row; the pair is unique, constraint
`event_identifiers_event_id_identifier_id_key`), `identifier_type_id`,
`event_time` and `user_id`. It is indexed by event (that unique constraint), by
`(identifier_id, event_time)` to find the events of a value, and by
`(user_id, identifier_type_id, event_time)` where `user_id` is set. `user_id`
is the user resolved at ingest (see [User resolution](#user-resolution)); it is null only for an
event with no hard identifier. The database cannot check `requires_user`
across tables; the processor validates it when it resolves users.

### Merge conflicts

Users are never merged automatically. `user_merge_conflicts` is where the
processor records a conflict between two users (`matched_user_id`,
`conflicting_user_id`, which must differ), the identifiers involved
(`matched_identifier_id`, `conflicting_identifier_id`, dictionary ids, never
values), the `event_id` that raised it, `event_user_id` (the user the
conflicting events were attached to, nullable for a row recorded by hand), a
`reason` (no values in it), and a `status` (`open`, `resolved` or `dismissed`,
checked by a CHECK constraint) with `resolved_at`.
The partial unique index `user_merge_conflicts_open_identifiers_key` keeps one
open conflict per pair of identifiers, so a person's every event does not
open a new one. The rows keep an audit trail for fixing mistakes later, such
as a badly normalized phone that split one person into two users.

## Storing events in Postgres

`processor/store.py` writes each receipt's normalized events in one
transaction (SQLAlchemy Core):

1. The receipt's project must exist in `projects` and be active; otherwise
   nothing is written and the message is nacked (see [Processor](processor.md#processor)). Create a
   project with
   `INSERT INTO projects (slug, name) VALUES ('acme', 'Acme')`.
   A source is created on its first receipt with `slug` and `name` set to the
   source slug and `type` `unknown`; set its real `type` by hand.
2. Events are inserted in position order with `ON CONFLICT DO NOTHING` on
   their identity; only the events actually inserted go on.
3. Each distinct identifier value of those events is sealed (blind index and
   ciphertext) and upserted into `identifiers`, in `(type, blind index)` order
   so concurrent receipts lock rows in the same order.
4. Each event just inserted is resolved to a user (see [User resolution](#user-resolution)),
   then one `event_identifiers` row links it to each of its identifiers with
   that `user_id`. An event an earlier delivery already stored whose rows have
   no `user_id` is resolved too and its rows updated, so a redelivered or
   republished receipt fills what an earlier run left out; nothing else of it
   is rewritten.
5. When the source's `type` has a module in `processor/platform_types/`, its
   `store(connection, stored)` is called for each event just inserted, in
   position order, inside the same transaction, to write that type's own
   tables; if it raises, the whole receipt rolls back.

Normalization is per platform (`processor/sources/<source>.py`) and storage is
per platform type, because each type is stored differently. Steps 1 to 4 are the
common core every type shares and stay in `processor/store.py`; a type that
keeps its own state (a CRM's deals and stages, for example) gets one module
`processor/platform_types/<type>.py` and its tables through Alembic, so no
single file grows with every type. A type with no module is stored by the core
alone: the pixel ends in `events` and needs no table of its own, and so do the
`unknown` sources created on their first receipt. Modules are found at startup
with the same lookup rule as the platform modules (`processor/modules.py`):
`-` read as `_`, nothing imported by a name read from the database. No type
has a module yet. How to add one is in `skills/scale-platform-types/SKILL.md`.

The transaction commits before the receipt is marked `processed`. A retry of a
receipt inserts only what is missing, so a crash at any point is repaired by
the redelivery. No value is logged; the `receipt stored` line has counts only.
Out of scope for now and noted for later: `unmapped_fields`, the outbox for
projections, partitioning, retention and export, and the reprocessing of
stored receipts (beyond filling a missing `user_id` on redelivery).

### User resolution

`processor/users.py` attaches each event to a user inside the receipt's
transaction, before its `event_identifiers` rows are written. Only hard
identifiers (the type's `is_hard` in the database) say who a person is; the
not-hard ones (cookies, IPs) are linked to whatever user the event resolves
to, and can be shared by several users. The anonymous id (`anon_id`) is hard:
it is what lets an anonymous visitor be resolved to a person later, so a
pixel page view carrying only `anon_id`, `fbp`, `fbc`, `gclid` and `ip`
creates a user, the visitor's later events join it, and the first form that
sends an email from that browser adds the email to the same user. A person
who gets a new anonymous id is fine: a user may hold any number of them
(`anon_id` is never one value per person), and the email or phone links the
new one to the same user. For each event, in position order:

| The event's hard identifiers | Result |
|------------------------------|--------|
| none | no user; `user_id` stays null |
| owned by no user | a new user, linked to every identifier of the event |
| owned by one user | the event goes to that user, which is linked to each identifier of the event it does not hold yet; an email and two phones on one person are never a conflict |
| owned by two or more users | a contradiction: one `open` conflict row per pair of those users, and the event goes to a new user (the conflict's `event_user_id`) holding the event's not-hard identifiers and its hard identifiers no one owned; a later event showing an open conflict between the same users reuses that user; once the conflict is `resolved` or `dismissed` a new conflicting event opens a new conflict and a new user |
| a value of a one-value-per-person type that differs from the one its user holds | the value belongs to another person: it gets a new user of its own, the event goes to that user, and a conflict is recorded between the two |

An anonymous id of an anonymous-only user (one whose only hard identifiers are
anonymous ids) found on an event with another user's email or phone is
recorded as an ordinary `DIFFERENT_USERS` conflict, like any other pair of
users. A later reconciliation can find anonymous-only users by querying the
identifier types of their hard identifiers (`user_identifiers` joined to
`identifiers` and `identifier_types`).

Users are never merged automatically: a person reviews `user_merge_conflicts`
and merges by setting `users.root_user_id`, and every user is read through its
root, so a merged conflict no longer arises. The same contradiction always
names the same pair of identifiers, so a repeated event records no new row (at
most one open conflict per pair, enforced by
`user_merge_conflicts_open_identifiers_key`). A type is one value per person
when its definition in `lib/domain/identifiers.py` sets `one_per_person`
(`cpf` does: a person has one CPF, so the same email with another phone and
another CPF is another person, while an email with two phones is not).

The `requires_user` rule, chosen and kept in one function
(`processor.users.user_required`) so it is easy to change: an event whose type
has `requires_user` true and that has no hard identifier at all is a
permanent data error (`UserRequiredError`). The whole receipt rolls back, no
event row is stored, the receipt is marked `failed` with its reason and the
message is acked, so a later reprocessing can repair it. An event with hard
identifiers always gets a user, even in a conflict.

Concurrent receipts carrying the same value never create two users for it:
the types' `is_hard` is read `FOR SHARE` (see `db/identifier_types.py`), a
transaction advisory lock is taken on every hard identifier of the receipt in
one sorted pass, and the users an event resolves to are locked before they
are checked or reused. Two receipts that lock the same users in opposite
order can deadlock; Postgres aborts one and its message is redelivered.

Privileges the processor's database role needs, besides `USAGE` on the
schema (checked one by one by `tests/db/test_users.py`):

| Table | Privileges |
|-------|------------|
| `projects` | `SELECT` |
| `sources`, `event_types`, `identifiers`, `events` | `SELECT`, `INSERT` |
| `identifier_types` | `SELECT`, `INSERT`, `UPDATE (updated_at)` (`SELECT ... FOR SHARE` requires an `UPDATE` privilege on one column; the processor never updates the table) |
| `event_identifiers` | `SELECT`, `INSERT`, `UPDATE (user_id, updated_at)` |
| `users`, `user_identifiers`, `user_merge_conflicts` | `SELECT`, `INSERT` |

## Identifier keys

Identifier values are personal data (emails, phones) that must stay
recoverable to send email and WhatsApp messages, so they are encrypted, not
hashed (`processor/identifier_crypto.py`):

- `value_enc`: AES-256-GCM (`cryptography`) with a fresh 12-byte nonce,
  stored as nonce plus ciphertext and tag; the project id, identifier type and
  key version are bound as associated data, so a ciphertext moved to another
  row fails to decrypt instead of giving a wrong value.
- `value_bidx`: HMAC-SHA256 of the project id, type, key version and
  normalized value under a separate blind-index key. Equal values in one
  project match through the unique index without decrypting anything, while
  without the key a value cannot be guessed and tested (unlike a plain sha256,
  which is reversible for emails and phones by guessing). The same value in
  two projects gets two different tokens.

`decrypt_identifier(keys.encryption, enc_key_version, project_id, type,
value_enc)` returns the value; `blind_index(keys.blind_index, project_id,
type, value)` gives the token to look a known value up.

The two key rings are separate secrets, `identifier_encryption_keyring` and
`identifier_blind_index_keyring`, each JSON
`{"active": 1, "keys": {"1": "<32 random bytes in base64>"}}`. `active` is the
version used for new values; older versions stay listed so their values still
decrypt. Rotating the encryption key adds a version and makes it active.
Rotating the blind-index key (or changing a normalizer) also needs the stored
tokens recomputed, which decrypting `value_enc` makes possible (no job for it
exists yet). Generate a ring with:

```bash
python -c 'import base64,json,os; print(json.dumps({"active": 1, "keys": {"1": base64.b64encode(os.urandom(32)).decode()}}))'
```

`processor/keys.py` reads both rings through one interface whose source is
`IDENTIFIER_KEYS_SOURCE`:

| Source | Reads | Use |
|--------|-------|-----|
| `file` (default) | `IDENTIFIER_KEYS_DIR/<name>` (default `/run/secrets`) | local compose secrets; in production a Secret Manager secret mounted as a file (Cloud Run secret volumes, Kubernetes) |
| `env` | `IDENTIFIER_ENCRYPTION_KEYRING`, `IDENTIFIER_BLIND_INDEX_KEYRING` | a Secret Manager secret exposed as an environment variable, as the Cloud Run worker pool does (see [Google Cloud](deploy.md#google-cloud)), or a quick local run |
| `gcp` | `projects/IDENTIFIER_KEYS_GCP_PROJECT/secrets/<name>/versions/IDENTIFIER_KEYS_GCP_VERSION` (default `latest`) through the Secret Manager API | production without a mount; the service account needs `roles/secretmanager.secretAccessor` on both secrets |
| `aws` | the AWS Secrets Manager secret `<name>` in `AWS_REGION`, stage `IDENTIFIER_KEYS_AWS_VERSION_STAGE` (default `AWSCURRENT`), waiting at most `IDENTIFIER_KEYS_AWS_TIMEOUT_SECONDS` (default `5`) | AWS; the role needs `secretsmanager:GetSecretValue` on both secrets (`infra/aws/iam.tf`). The compose `aws` profile reads the local rings from moto |

Locally, compose mounts the two committed local-only rings in
`secrets/local/` as compose secrets (`/run/secrets/<name>` in the
processor), so no GCP project is needed; override them with
`IDENTIFIER_ENCRYPTION_KEYRING_FILE` and `IDENTIFIER_BLIND_INDEX_KEYRING_FILE`.
These keys are public and protect local synthetic data only: never use them
anywhere else. Google ships no official Secret Manager emulator (the Pub/Sub
and Firestore emulators have no Secret Manager counterpart), and the community
ones are unofficial images that would hold key material, so the file source
plays that role locally behind the same interface; the `gcp` source is tested
with a stand-in client of the same call shape (`tests/processor/test_keys.py`).
Losing a key ring makes the values it protects unrecoverable: keep production
rings only in Secret Manager, with its versions as the backup.
