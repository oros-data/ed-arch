# Registering a client

`python -m ops.create_client` (`ops/create_client.py`) registers a client: it
creates the project, checks that the source exists, and issues the sender
token the receiver will accept for that project and source. It also has a
read-only `--check` that proves the database can be reached, which is the
quickest test of the database connection on each cloud. Install
`ops/requirements.txt` (or `tests/requirements.txt`) and run it from the
repository root.

The database is `DATABASE_URL`, reached through `db/engine.py`, so it logs in
the way the services do (the compose password locally, the Cloud SQL Auth
Proxy's IAM login on Google Cloud, and `DATABASE_AUTH=aws-iam` on RDS, an IAM
token per connection over verified TLS); every session runs in UTC. Connect as the
migration identity: the processor's user may not insert projects. In one
transaction the command:

1. looks the source up by slug and fails, listing the existing slugs, when
   it is missing; sources come from migrations (see [The `sources` table](database.md#the-sources-table)),
   never from this command;
2. inserts the project by slug (`--project-name`, default the slug) unless it
   exists; an existing project is reused and an inactive one is refused;
3. unless `webhook-token--<project>--<source>` already has a value in the
   secret store, writes a new token there (`secrets.token_urlsafe`, 256
   bits); an existing token is never read, replaced or printed;
4. commits.

The database stores no token: the receiver reads the accepted tokens from the
secret store, so the secret is the token's only copy. A store that refuses the
write rolls the project back; a commit that fails after the write leaves the
token without its project, and running the command again keeps the token and
creates the project. Every run is idempotent: a second one changes nothing and
says so. A token is printed once on standard output, between `----- BEGIN
SENDER TOKEN -----` and `----- END SENDER TOKEN -----`, with how to read it
again from the store; it is never logged, and `--no-print-token` skips
printing it (for automation, whose output may be kept). Logs go to standard
error with the project, source and secret id only. `--dry-run` runs the same
lookups in a read-only transaction and only says what it would create. The
exit code is 0 when done, 1 when nothing was committed (the log line says what
to check) and 2 for bad flags. Rotation is not automated: add a second line to
the secret as [Sender authentication](receiver.md#sender-authentication) describes.

`--secret-store` names the store the receiver's `SECRET_STORE` reads, and no
project, location or region is assumed:

| `--secret-store` | Needs | A missing secret is created |
|------------------|-------|-----------------------------|
| `file` | `--secrets-dir`, for example `secrets/local` | as a file with mode `0600` |
| `gcp-secret-manager` | `--gcp-project`, `--gcp-location` (the deployment region) | with user-managed replication in that location, as `infra/gcp/secrets.tf` creates its secrets |
| `aws-secrets-manager` | `--aws-region` or `AWS_REGION` (`AWS_ENDPOINT_URL` for moto) | with its value; one that exists without a value (as `infra/aws/secrets.tf` creates the smoke token's) gets it with `PutSecretValue` |

The compose `setup` job already runs it once for the `demo` project and the
`pixel` source on every `docker compose up` (see
[Service readiness](local-stack.md#service-readiness)), so the local demo token
works with no step of yours. To register another client locally, against the
compose Postgres and the mounted `secrets/local`:

```bash
alembic upgrade head
python -m ops.create_client --check
python -m ops.create_client --project acme --source pixel --secret-store file --secrets-dir secrets/local --dry-run
python -m ops.create_client --project acme --project-name "Acme" --source pixel --secret-store file --secrets-dir secrets/local
```

On Google Cloud, through the migrator's proxy (see [Smoke test](deploy.md#smoke-test) for the
variables `infra/gcp/deploy/base_outputs.sh` exports):

```bash
outputs=$(infra/gcp/deploy/base_outputs.sh)
export $outputs
infra/gcp/deploy/with_migrator_proxy.sh python -m ops.create_client --check
infra/gcp/deploy/with_migrator_proxy.sh python -m ops.create_client --project acme --source pixel \
  --secret-store gcp-secret-manager --gcp-project <project-id> --gcp-location <region>
```

On AWS, from a host that reaches the private RDS instance (the self-hosted
runner of `vars.DEPLOY_RUNNER`, for example), as `edarch_migrator` over TLS
with `DATABASE_AUTH=aws-iam` and the credentials of a role allowed
`rds-db:connect` for that user:

```bash
DATABASE_AUTH=aws-iam DATABASE_URL="postgresql+psycopg://edarch_migrator@<rds endpoint>:5432/edarch" \
  python -m ops.create_client --check
DATABASE_AUTH=aws-iam DATABASE_URL=... python -m ops.create_client --project acme --source pixel \
  --secret-store aws-secrets-manager --aws-region <region>
```

The identity running it needs, besides the database login above, only these
secret store permissions, limited to the sender token names:

| Cloud | Permissions | On |
|-------|-------------|----|
| Google Cloud | `secretmanager.secrets.create`, `secretmanager.versions.add`, `secretmanager.versions.list` (a custom role; `roles/secretmanager.admin` grants far more) | the project; the version permissions can carry an IAM condition on the name prefix `projects/<number>/secrets/webhook-token--`, as the receiver's grant does |
| AWS | `secretsmanager:DescribeSecret`, `secretsmanager:CreateSecret`, `secretsmanager:PutSecretValue` | `arn:aws:secretsmanager:<region>:<account>:secret:webhook-token--*` |

It never needs to read a token: whether a secret has a value is answered from
its versions' metadata (`ListSecretVersions` on Google Cloud,
`DescribeSecret` on AWS), not from the value.
