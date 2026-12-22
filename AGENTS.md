- All commits and pull requests must target the `dev` branch, never `master`.
- Suggestions, designs and fixes for this repository must be the most correct for its context and the developer's need, never merely the simplest; when a simpler option is chosen, say what it gives up.
- All dependency versions must be pinned to a specific exact version (Python packages, Node modules, Docker image tags and any other tool or library), never a floating range or `latest`.
- The only comments allowed in code are docstrings (module and function level); never write inline `#` comments.
- Write code in a functional style (plain functions and module-level objects), not object-oriented; define classes only where a framework strictly requires them, or as frozen data containers without behaviour (`@dataclass(frozen=True)`, see `lib/domain/normalized.py`).
- All timestamps and timezones are standardized in UTC: store timestamps as timezone-aware (`timestamptz`) values in UTC and run database sessions with the `UTC` time zone.
- Every database table must have `created_at` and `updated_at` columns (`timestamptz`, UTC); `updated_at` must be refreshed on every row update. Every new table must get the database-side `updated_at` trigger by adding `info=UPDATED_AT_TRIGGER` to its `Table(...)` in `db/models.py` (see `db/triggers.py`).
- Every table's primary key is a UUID: `id uuid DEFAULT gen_random_uuid()`, declared with the shared `id_column()` helper in `db/models.py`, and every foreign key to it is a UUID (`reference(...)`). `serial`, `bigserial`, identity columns, composite primary keys or any integer surrogate key are not allowed; express natural uniqueness with a unique constraint instead.
- Migrations must be generated with `alembic revision --autogenerate` and validated with `alembic check`, so the models in `db/models.py` and the migrations never diverge. Never hand-write a migration; the only allowed edit is deleting Alembic's `# ###` marker comment lines.
- Revision ids (`0001`, `0002`, ...) are assigned automatically by `migrations/env.py`; never pass `--rev-id`. `tests/db/test_revisions.py` enforces the sequence; when two branches create the same number, the later one regenerates its migration after updating from `dev`.
- Change an identifier type's `is_hard` only through `db/identifier_types.py`, which keeps the `user_identifiers.is_hard` copies in sync.
- Every piece of infrastructure the project uses must exist on both clouds: a resource added or changed under `infra/gcp/` needs its counterpart under `infra/aws/` in the same change, and the other way around, and the "De Google Cloud para AWS" mapping table in `docs/deploy.md` is updated with it.
- Every long-running compose service must have a healthcheck; a one-shot job (`setup`, and `reprocessor` in its own profile) has none, and services that need it wait on `service_completed_successfully`. Database work runs against the compose `postgres` service; see `docs/database.md` "Database migrations" for the commands and `docs/development.md` "Tests" for the test suites.
- Logging: every module that logs declares `logger = logging.getLogger(__name__)` at module level and never configures logging at import; only a service entrypoint calls `lib.logs.configure_logging("<service>")`, once (see `receiver/serve.py` and `docs/receiver.md` "Logging"). Use lazy `%`-style arguments (no f-strings, no `print`), put identifiers on every line as `key=value` (receipt_id, project, source, request_id, ...), write error messages that say what failed and what to check, and never log payloads, credentials or personal data (log sizes or hashes instead).
- `lib/` holds only code shared by more than one service, standard library only unless a dependency is deliberately agreed, and no module named after a standard library module: infrastructure (logging setup, request_id helpers, inter-service message contracts such as `lib/messages.py`) and, in `lib/domain/`, the domain definitions every service must agree on (identifier types and their normalization, canonical event names, the normalized event containers). Nothing specific to one service goes there: a platform's payload parsing stays in `processor/sources/`. Services build with the repository root as context so `lib/` enters the image; see `docs/development.md` "Shared code: `lib/`".
- Run the tests with `python -m pytest` after `pip install -r tests/requirements.txt` (see `docs/development.md` "Tests"); keep `tests/requirements.txt`, `receiver/requirements.txt` and `processor/requirements.txt` fully pinned, transitive dependencies included.
- Every payload fixture added to the repository must be anonymized: synthetic emails on `example.com`, fictitious phone numbers, no real names or ids, documentation-range IPs (192.0.2.0/24, 198.51.100.0/24, 203.0.113.0/24), and no real tokens, cookies, `fbp` or `fbc` values.
- Least privilege applies to every identity the repository defines: deploy roles and service accounts on both clouds, the services' runtime identities, database users, tokens, IAM roles and policies.
  - Grant only the permissions an identity needs and no more: no administrator or broad predefined role where a narrow one exists; database users get grants per table.
  - Justify every new permission or role in the pull request and list it there.
  - Roles created by automation carry a permissions boundary.
  - The rule is the same on GCP and AWS; this repository is a template, so other accounts inherit whatever it grants.
  - A reviewer or agent that finds a broader grant than needed must narrow it or raise it.

## Maintaining this file

Keep this file for knowledge useful to almost every future agent session in this project.
Do not repeat what the codebase already shows; point to the authoritative file or command instead.
Prefer rewriting or pruning existing entries over appending new ones.
When updating this file, preserve this bar for all agents and keep entries concise.
