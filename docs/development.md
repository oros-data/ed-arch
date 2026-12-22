# Development

## Tests

`python -m pytest` runs every suite under `tests/`. `tests/receiver/test_main.py`
covers the endpoint, including authentication and its log lines, with the
in-memory receipt store of `tests/support/cloud_fakes.py`, a fake publisher
and a fake secret store;
`tests/receiver/test_auth.py` covers the token scheme, the store settings,
the Secret Manager reader (with a fake client) and the startup checks;
`tests/cloud/` covers the cloud backends on both clouds (see [Cloud backends](#cloud-backends));
`tests/lib/test_logs.py` covers the shared logging setup,
`tests/lib/test_secret_store.py` the secret store interface,
`tests/lib/test_messages.py` the receipt message contract,
`tests/processor/test_consume.py` the processor (see [Processor](processor.md#processor)),
`tests/reprocessor/` the reprocessor (see [Reprocessor](reprocessor.md#reprocessor)) and the
normalization suites are listed in [Tests of normalization](processor.md#tests-of-normalization).
`tests/infra/test_infra.py` checks `infra/gcp/` and `infra/aws/` (see
[Infrastructure as code](deploy.md#infrastructure-as-code)), `tests/infra/test_aws_bootstrap.py` runs
`infra/aws/bootstrap.sh` against a fake `aws` CLI and checks its policies, the
S3 backend and the AWS workflows (with `shellcheck` and `actionlint` when
installed, skipped otherwise), and `tests/infra/test_aws_policies.py`
evaluates the rendered policies: the deploy role can make every call each
resource type of `infra/aws` needs, and the workload boundary gives each role
its code path and nothing else. `tests/db/test_grants.py` checks the processor's
Postgres privileges (see [Postgres: one user per service](deploy.md#postgres-one-user-per-service)),
`tests/db/test_create_client.py` and `tests/ops/test_token_stores.py` the
operator CLI (see [Registering a client](clients.md#registering-a-client)) and
`tests/deploy/test_smoke_gcp.py` is the deployment smoke test, which runs only
when `SMOKE_RECEIVER_URL` is set (see [Smoke test](deploy.md#smoke-test)).
`test_writes_to_firestore_emulator` also writes through the Firestore adapter
and runs only when `FIRESTORE_EMULATOR_HOST` is set;
`test_publishes_to_pubsub_emulator` publishes through the real client to a
topic and subscription of its own, so a running processor cannot take the
message first, and runs only when `PUBSUB_EMULATOR_HOST` is set.
`tests/receiver/test_auth_stack.py` checks
authentication against a running receiver and its mounted local secrets, and
runs only when `RECEIVER_URL` is set (`RECEIVER_URL=http://localhost:8000
python -m pytest tests/receiver/test_auth_stack.py`). The migration and health
suites (see [Migration tests](database.md#migration-tests) and [Service readiness](local-stack.md#service-readiness)) need the compose stack and
skip when it is down.

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r tests/requirements.txt
python -m pytest
FIRESTORE_EMULATOR_HOST=localhost:8080 PUBSUB_EMULATOR_HOST=localhost:8085 python -m pytest
MOTO_ENDPOINT_URL=http://localhost:5050 DYNAMODB_LOCAL_ENDPOINT_URL=http://localhost:8001 python -m pytest tests/cloud
```

The last line runs the AWS adapters against the emulators of the compose `aws`
profile (`docker compose --profile aws up -d --wait moto dynamodb-local`, see
[AWS (emulators)](local-stack.md#aws-emulators)); without those two variables the AWS tests that need an
emulator skip, as the Google Cloud ones do without theirs.

The whole suite against the stack, as the `stack suite` check runs it (the
compose `setup` job runs the migrations before the processors start, see
[Service readiness](local-stack.md#service-readiness)):

```bash
docker compose --profile aws up -d --build --wait
FIRESTORE_EMULATOR_HOST=localhost:8080 PUBSUB_EMULATOR_HOST=localhost:8085 \
  MOTO_ENDPOINT_URL=http://localhost:5050 DYNAMODB_LOCAL_ENDPOINT_URL=http://localhost:8001 \
  RECEIVER_URL=http://localhost:8000 python -m pytest
```

`.github/workflows/tests.yml` runs on every pull request and every push to
`dev`. Both jobs run on the runner the optional repository variable
`TEST_RUNNER` names, and on GitHub-hosted `ubuntu-24.04` when it is unset, so a
fork works with no setup. `TEST_RUNNER` is meant for a hosted runner service
with ephemeral machines, such as Blacksmith's `blacksmith-2vcpu-ubuntu-2404`,
for a private repository with no Actions minutes left; never point it at a
self-hosted runner on a public repository, since anyone can open a pull
request there and run code on it. It is separate from `CHECK_RUNNER`, which
the plan workflows use. The `unit suite` job runs `python -m
pytest` with `tofu`, `actionlint` and `shellcheck` installed at pinned
versions, so the infrastructure checks run rather than skip; its `stack suite`
job runs the commands above. Both are required checks on `dev`, which also
refuses deletion and force pushes and takes changes only through a pull
request.

## Shared code: `lib/`

`lib/` is the top-level package for code more than one service shares:
infrastructure, and in `lib/domain/` the domain definitions every service must
agree on. It uses only the Python standard library, so any service can import
it without new dependencies; adding a third-party dependency to it needs a
deliberate decision. Nothing specific to one service belongs there.
Its modules never shadow standard library names (`lib/logs.py`, not
`lib/logging.py`).

`lib/logs.py` is the logging setup. Every service entrypoint calls
`configure_logging("<service>")` once; it reads `LOG_LEVEL`, writes the UTC
`key=value` format shown in the receiver's [Logging](receiver.md#logging) section, stamps each line
with `service` and `request_id`, and drops uvicorn's `GET /health` access
lines. It also provides the `request_id` helpers: `request_id_from(header)`
picks a safe incoming `X-Request-ID` or a new id, and `request_id_context(id)`
makes it current for one request. Modules never configure logging themselves;
each one only declares `logger = logging.getLogger(__name__)`.

`lib/messages.py` is the receipt message contract between the receiver and its
consumers (see [Receipt messages](receiver.md#receipt-messages)): it only builds and validates the message
shape, so publisher and consumer cannot drift apart. Inter-service message
contracts belong here; what a service does with a message does not.

`lib/secret_store.py` is the secret store interface: a reader is a function
from a secret id (Secret Manager naming rules) to the bytes of its current
version, `None` when there is no such secret, raising when the store cannot be
read. It provides the local directory store (`file_secret_reader`) and a
bounded time-based cache (`cached_secret_reader`). A cloud store's reader needs
its client library, so it lives outside `lib/`: the receiver's
`receiver/gcp_secret_manager.py`, and `cloud/aws/secrets_manager.py`, which both
services use on AWS.

`lib/sender_tokens.py` is the naming and format of sender tokens
(`webhook-token--<project>--<source>`, one token per line), shared by the
receiver that checks them and the operator CLI that issues them (see
[Registering a client](clients.md#registering-a-client)).

`lib/receipts.py` and `lib/messaging.py` are the receipt store and messaging
interfaces (see [Cloud backends](#cloud-backends)): frozen containers of plain functions and the
semantics every backend must keep. The backends themselves need a cloud client
library, so they live in the top-level `cloud/` package, not in `lib/`.

`lib/domain/` holds what normalization produces and every downstream service
(storage, a future data activation service) reads, so they cannot drift apart:

- `lib/domain/identifiers.py`: the identifier types (`email`, `phone`, `cpf`
  and `anon_id` hard; `fbp`, `fbc`, `gclid` and `ip` soft; `cpf` one value per
  person), each with the normalizer that returns its
  canonical value or `None` when the value is not usable. `is_hard` there is
  only the initial value of a new database (see [Changing a type's hardness](database.md#changing-a-types-hardness)).
- `lib/domain/events.py`: the catalog of canonical event names and the
  reserved `unmapped`.
- `lib/domain/normalized.py`: the frozen `Event`, `Identifier` and
  `NormalizedEvent` containers (see [Normalization](processor.md#normalization)).

How one platform's payload is read is not shared; it lives in the processor.

A service image needs `lib/` and `cloud/` next to its code, so its compose
build uses the repository root as context with its own Dockerfile (`build:
{context: ., dockerfile: receiver/Dockerfile}`). The Dockerfile installs the
service's pinned requirements first, to keep that layer cached, then copies
`lib/`, `cloud/` and the service code. The root `.dockerignore` excludes
everything except `lib/`, `cloud/`, `db/` (the processor image copies the
table definitions and engine from it) and the service folders (`receiver/`,
`processor/`, `reprocessor/`), which keeps the
build context a few kilobytes; a new service adds its folder there.

## Cloud backends

The services reach their receipt store and their messaging backend only
through two interfaces in `lib/`, so the code that stores, normalizes and
acknowledges a receipt does not depend on a cloud:

- `lib/receipts.py`, the receipt store: `create` (an async function, writing a
  receipt only if no receipt with its `receipt_id` exists), `read` (the fields
  and an opaque version), `connect` (opens the clients the
  reads and marks use, so a setup failure surfaces at startup), the two marks
  the processor makes, `mark_processed` (conditioned on the version read, so
  two deliveries racing never both mark) and `mark_failed`, and what the
  reprocessor uses: `list_receipts` (the `LISTED_FIELDS`, never the body, of
  the receipts of one status received in an interval, optionally of one
  project and source, in a stable order with a limit and a keyset cursor that
  never repeats or skips one), `mark_republished` (back to `received`, one
  more `republish_count` and `republished_at`, conditioned on the version
  listed, returning the new version), `mark_publish_failed` (gives back a
  claim whose publish failed and counts `publish_failure_count`) and
  `mark_dead` (status `dead`, the end state). A receipt in the wrong state raises
  `ReceiptExistsError`, `StaleReceiptError` or `ReceiptNotFoundError`, which the
  processor treats as transient (nack), never as permanent data errors.
- `lib/messaging.py`, messaging: a `Publisher` whose `publish` resolves to the
  message id, a `Delivery` (`data`, `message_id`, `ack`, `nack`) that the
  processor's `handle_message` settles, and a `Consumer` whose `start` runs the
  pull loop with the processor's concurrency and outstanding bounds and
  returns `stop` and `wait` (exit code `0` after a stop, `1` when the queue is
  missing or unreachable).

The adapters live in the top-level `cloud/` package, one subpackage per cloud.
`cloud/gcp/receipts.py` maps the receipt store to Firestore (the version is
the document's `update_time`, used as a `last_update_time` precondition) and
`cloud/gcp/messaging.py` maps messaging to a Pub/Sub topic and a streaming pull
subscription. `cloud/aws/receipts.py` maps the receipt store to DynamoDB and
`cloud/aws/messaging.py` messaging to an SNS topic and an SQS queue subscribed
to it with raw message delivery. `cloud/selection.py` picks them at startup:

| Variable        | Default     | Values       | Settings the backend reads |
|-----------------|-------------|--------------|----------------------------|
| `RECEIPT_STORE` | `firestore` | `firestore`  | `FIRESTORE_PROJECT_ID`, `FIRESTORE_COLLECTION`, `FIRESTORE_TIMEOUT_SECONDS`, `FIRESTORE_EMULATOR_HOST` |
|                 |             | `dynamodb`   | `DYNAMODB_TABLE` (`receipts`), `DYNAMODB_TIMEOUT_SECONDS` (`5`), and the AWS settings below |
| `MESSAGING`     | `pubsub`    | `pubsub`     | `PUBSUB_PROJECT_ID`, `PUBSUB_TOPIC`, `PUBSUB_PUBLISH_TIMEOUT_SECONDS`, `PUBSUB_SUBSCRIPTION`, `PUBSUB_EMULATOR_HOST` |
|                 |             | `aws`        | receiver: `SNS_TOPIC_ARN` (required), `SNS_PUBLISH_TIMEOUT_SECONDS` (`5`); processor: `SQS_QUEUE_URL` (required), `SQS_WAIT_TIME_SECONDS` (`10`), `SQS_LEASE_SECONDS` (`60`), `SQS_RETRY_MIN_BACKOFF_SECONDS` (`10`), `SQS_RETRY_MAX_BACKOFF_SECONDS` (`600`), `SQS_TIMEOUT_SECONDS` (`5`); and the AWS settings below |

Every AWS adapter, the Secrets Manager reader included, reads the region from
`AWS_REGION` (or `AWS_DEFAULT_REGION`) and refuses to start without one: no
region, account, topic ARN or queue URL is built in, since the repository is
a template deployed in other people's accounts and regions (ECS and Lambda set
`AWS_REGION` themselves). `AWS_ENDPOINT_URL_<SERVICE>` (`_DYNAMODB`, `_SNS`,
`_SQS`, `_SECRETS_MANAGER`) or else `AWS_ENDPOINT_URL` point a service at an
emulator, the precedence the AWS SDKs use; unset, the SDK reaches AWS itself.
Credentials come from the SDK's default chain (the task or function role in
production); a client is refused when none is found, naming what to check.

How the AWS adapters keep the interfaces' semantics:

- DynamoDB: one item per receipt keyed by `receipt_id`, every field a string,
  the timestamps as UTC ISO 8601 text read back as UTC `datetime`s. The item
  also holds `store_version`, a number the adapter owns and never returns
  among the fields: `create` writes `1` with `attribute_not_exists(receipt_id)`,
  and every mark adds 1. `mark_processed` is conditioned on `store_version`
  being the one read, which is Firestore's `last_update_time` guard: any write
  in between fails it. `mark_failed` is conditioned on
  `attribute_exists(receipt_id)`. These conditions also do what IAM cannot:
  the receiver's `PutItem` never overwrites and the processor's `UpdateItem`
  never creates (see [AWS](deploy.md#aws) under [Infrastructure as code](deploy.md#infrastructure-as-code)). Reads are
  strongly consistent.
- SNS and SQS: raw delivery drops SNS's own message id, so `publish` gives
  each message its own id in the `message_id` message attribute and returns
  it, and the consumer delivers it: receiver and processor log the same id.
  The consumer long polls (`SQS_WAIT_TIME_SECONDS`, which also bounds how long
  a stop waits for the current call) for at most 10 messages a call and never
  more than leave `PROCESSOR_MAX_OUTSTANDING` unsettled, on
  `PROCESSOR_CONCURRENCY` worker threads. A message is received with a
  visibility timeout of `SQS_LEASE_SECONDS`, its lease, and a lease thread
  extends every unsettled message's lease every third of it, for up to an
  hour, so a message waiting for a worker or for `PROCESSOR_MAX_PER_SECOND` is
  not delivered twice. `ack` deletes the message; `nack` makes it visible again
  after the Pub/Sub subscription's backoff, computed from its
  `ApproximateReceiveCount`: `SQS_RETRY_MIN_BACKOFF_SECONDS` doubled for each
  earlier receive, at most `SQS_RETRY_MAX_BACKOFF_SECONDS`. A failed `ack` or
  `nack` is logged, and the message comes back when its lease ends. On stop,
  messages received but not started are made visible at once.

The receiver, processor and reprocessor images install both client libraries (the Google Cloud libraries
and boto3) and carry every adapter, and the environment chooses one, so the
same image runs on either cloud. That gives up image size and adds the other
cloud's libraries to each image's attack surface; per-cloud requirement files
behind a build argument would give smaller images, at the cost of two
artifacts per service. An empty or unknown value, or an invalid
setting of the chosen backend, stops the service at startup with a `CRITICAL`
line naming it. Compose sets both explicitly (`RECEIPT_STORE` and `MESSAGING`
in `.env.example`).

`tests/cloud/test_receipt_store_contract.py` and
`tests/cloud/test_messaging_contract.py` are the contracts every adapter must
pass (create twice, a stale version, a missing receipt; delivery with the
published id, nack and redelivery, ack and no redelivery, the concurrency
bound, stop, a missing queue). They run against the in-memory fakes of
`tests/support/cloud_fakes.py`, which the receiver and processor tests use, and
against the emulators when `FIRESTORE_EMULATOR_HOST` and `PUBSUB_EMULATOR_HOST`
are set; on Pub/Sub each test creates and deletes its own topic and
subscription, and the ack test waits past the 10 second ack deadline. They
also run against the DynamoDB adapter on moto (`MOTO_ENDPOINT_URL`) and on
DynamoDB Local (`DYNAMODB_LOCAL_ENDPOINT_URL`), and against the SNS and SQS
adapter on moto, each test on its own table, or topic, queue and dead-letter
queue (see [AWS (emulators)](local-stack.md#aws-emulators)); there a message nacked past its queue's max
receive count must land in the dead-letter queue. `tests/cloud/test_gcp_adapters.py` checks the Google adapters
and `tests/cloud/test_aws_adapters.py` the AWS ones with fake clients
(settings, timeouts, expressions, error translation, the retry backoff, lease
extension, exit codes), plus, on moto, a message held past its lease, the
backoff of a nack and the Secrets Manager reader;
`tests/cloud/test_selection.py` checks the selection. A new adapter adds its module
under `cloud/`, its value to `cloud/selection.py` and its backend to the two
contract fixtures.

## Python dependencies

Each component keeps its own pinned requirements file, because they run in
different places: `receiver/requirements.txt` is installed into the receiver
image, `processor/requirements.txt` into the processor image,
`reprocessor/requirements.txt` (the Firestore and Pub/Sub clients the
adapters need) into the reprocessor image,
`db/requirements.txt` holds what Alembic and the models need on the host
(Alembic, Mako, MarkupSafe, SQLAlchemy, psycopg 3, and `boto3` with its
dependencies for the RDS IAM login of `DATABASE_AUTH=aws-iam`), `ops/requirements.txt`
what the operator CLI needs on the host (SQLAlchemy, psycopg 3, the Secret
Manager client and `boto3`, at the same versions as the services; the
compose `setup` job's image, `ops/Dockerfile`, installs it together with
`db/requirements.txt`), and `tests/requirements.txt`
installs all of them plus pytest and the test client, so one virtualenv runs
every suite. There is no top-level `requirements.txt`. Every package, including
transitive ones, is pinned to an exact version. The processor also pins
SQLAlchemy and psycopg 3 (the same versions as `db/requirements.txt`, since its
image imports `db/models.py` and `db/engine.py`), `cryptography` for AES-GCM
and `google-cloud-secret-manager` for the `gcp` key source. Both the receiver
and the processor pin the Google Cloud libraries and `boto3` with its
dependencies (`botocore`, `jmespath`, `python-dateutil`, `s3transfer`, `six`),
so one image runs on either cloud (see [Cloud backends](#cloud-backends)). The emulators run as
pinned images (`motoserver/moto:5.2.5`, `amazon/dynamodb-local:3.3.2`), so no
emulator is a Python dependency. `db/models.py`
imports only SQLAlchemy, so the image needs no Alembic.
