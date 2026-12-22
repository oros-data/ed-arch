# Contributing to ed-arch

Thank you for helping. This file covers what every pull request needs; the
complete project rules are in [AGENTS.md](AGENTS.md), which people and coding
agents follow alike.

## Pull requests

- Branch from `dev` and open the pull request against `dev`, never `master`.
- Keep one change per pull request and describe why it is needed.
- Update the documentation in `docs/` (and the front page in `README.md` when
  it changes) in the same pull request as the behaviour it describes.
- A change to the infrastructure of one cloud (`infra/gcp/` or `infra/aws/`)
  needs its counterpart on the other cloud in the same pull request, and the
  "De Google Cloud para AWS" table in [docs/deploy.md](docs/deploy.md) updated
  with it.
- Pin every new dependency to an exact version, transitive Python dependencies
  included.
- New or changed permissions follow least privilege; list and justify each one
  in the pull request.

## Tests

Start the local stack, then run the whole suite from a virtualenv:

```bash
docker compose --profile aws up -d --build --wait
python -m venv .venv && . .venv/bin/activate
pip install -r tests/requirements.txt
FIRESTORE_EMULATOR_HOST=localhost:8080 PUBSUB_EMULATOR_HOST=localhost:8085 python -m pytest
```

Suites that need a service skip, naming it, when that service is not running.
[docs/development.md](docs/development.md#tests) lists every suite and the
variables that enable the emulator tests. Payload fixtures must be anonymized:
`example.com` emails, fictitious phone numbers, documentation-range IP
addresses, and no real names, ids, tokens or cookies.

## Database migrations

Tables are defined in `db/models.py`, and migrations are never written by hand:

```bash
alembic revision --autogenerate -m "describe the change"
alembic check
```

The only edit allowed to a generated migration is deleting Alembic's `# ###`
marker comment lines. Revision ids are numbered automatically, so never pass
`--rev-id`. When another pull request merged first with the same number,
update your branch from `dev`, delete your migration and generate it again.
Every table has a UUID primary key from the `id_column()` helper, UUID
foreign keys from `reference(...)`, and `created_at` and `updated_at` columns
with `info=UPDATED_AT_TRIGGER` on its `Table(...)`, all in `db/models.py`; see
[docs/database.md](docs/database.md).

## Code style

- Functional style: plain functions and module-level objects; classes only
  where a framework requires them, or as frozen dataclasses.
- Docstrings are the only comments.
- Log with `logging.getLogger(__name__)`, lazy `%` arguments and `key=value`
  identifiers, and never log payloads, credentials or personal data.
