# Local stack

## Firestore (emulator)

The `firestore` service runs the official Firebase Firestore emulator
(`firebase-tools`) so later steps can verify that data was saved. No real GCP
project or credentials are involved; the project id is `demo-edarch`.

```bash
docker compose up -d --build firestore
```

| What          | Default URL / port        | Env override         |
|---------------|---------------------------|----------------------|
| Firestore API | `localhost:8080`          | `FIRESTORE_PORT`     |
| Emulator UI   | <http://localhost:4000>   | `FIRESTORE_UI_PORT`  |
| Host bind     | `127.0.0.1` (local only)  | `FIRESTORE_BIND` (set `0.0.0.0` to expose) |

### Inspect the data

- **UI:** open <http://localhost:4000/firestore> to browse collections and documents.
- **REST API:**

```bash
B='localhost:8080/v1/projects/demo-edarch/databases/(default)/documents'

# write a document
curl -X PATCH "$B/events/evt-1" -H 'Content-Type: application/json' \
  -d '{"fields":{"payload":{"stringValue":"hello"}}}'

# read one document
curl "$B/events/evt-1"

# list a collection
curl "$B/events"
```

### Persistence

Data lives in the named volume `firestore-data` (mounted at `/data`). The
container imports `/data/export` on start and exports to it on exit, so
`docker compose restart|stop|down` keeps your data. `docker compose down -v`
deletes it. The export happens on graceful shutdown only: if the container is
killed (OOM, `kill -9`, host crash), writes since the last start are lost.

### Image size

`ed-arch-firestore` is about 1 GB on disk (about 255 MB compressed). It cannot
be much smaller because the emulator is a Java program shipped through the Node
`firebase-tools` CLI: the image needs a JRE (~190 MB), `firebase-tools` with its
dependencies (~285 MB) and the emulator jar plus UI (~75 MB), all baked in so
startup needs no network. It is built on `node:22-alpine`, runs as the non-root
`node` user, and has no build tools.

## Pub/Sub (message queue)

The `pubsub` service runs the Google Cloud Pub/Sub emulator, so messaging can be
developed and tested locally with no GCP account or credentials.

Image: `google/cloud-sdk:590.0.0-emulators`, the official Google image that ships
the emulators. About 450 MB compressed (about 1.7 GB on disk). It is the lightest
official option: `google/cloud-sdk:alpine` is smaller (about 130 MB) but does not
include the Pub/Sub emulator or Java, so installing them at build time ends up
larger and needs a custom build. The image is pinned for reproducible runs.

On startup, `pubsub/entrypoint.sh` starts the emulator and creates the topic and
the subscription on it through the emulator REST API, the subscription with an
exponential retry policy: a nacked message is redelivered after a backoff that
starts at `PUBSUB_RETRY_MIN_BACKOFF_SECONDS` and grows to at most
`PUBSUB_RETRY_MAX_BACKOFF_SECONDS` on repeated nacks. There is no dead-letter
topic locally; in production a message is dead-lettered after 100 deliveries
(see [Processor](processor.md#processor)). The script is idempotent: an existing topic is kept and an existing
subscription gets the retry policy applied. Both backoff values must be whole
seconds from `0` to `600` with the maximum not below the minimum; otherwise the
script prints `pubsub setup failed: ...` naming the variable and the container
stops before the emulator starts. The services never create or change the topic
or the subscription (see [Production](deploy.md#production)).

Settings (environment, all optional):

| Variable              | Default         | Meaning                    |
|-----------------------|-----------------|----------------------------|
| `PUBSUB_PORT`         | `8085`          | Port exposed on the host   |
| `PUBSUB_BIND`         | `127.0.0.1`     | Host bind (`0.0.0.0` to expose) |
| `PUBSUB_PROJECT_ID`   | `local-project` | Project id                 |
| `PUBSUB_TOPIC`        | `events`        | Topic created at startup   |
| `PUBSUB_SUBSCRIPTION` | `processer`     | Subscription on that topic |
| `PUBSUB_RETRY_MIN_BACKOFF_SECONDS` | `10` | Minimum wait before a nacked message is redelivered |
| `PUBSUB_RETRY_MAX_BACKOFF_SECONDS` | `600` | Maximum wait, reached by exponential backoff |

Bring it up and wait until `docker compose ps` shows it healthy:

    docker compose up -d pubsub
    docker compose ps

Publish a test message (`aGVsbG8=` is `hello` in base64):

    curl -X POST localhost:8085/v1/projects/local-project/topics/events:publish \
      -H 'Content-Type: application/json' \
      -d '{"messages":[{"data":"aGVsbG8="}]}'

Pull it:

    curl -X POST localhost:8085/v1/projects/local-project/subscriptions/processer:pull \
      -H 'Content-Type: application/json' \
      -d '{"maxMessages":1}'

The response has the message with `"data": "aGVsbG8="`. Other containers reach the
emulator at `pubsub:8085`; Python clients on the host set
`PUBSUB_EMULATOR_HOST=localhost:8085`.

Stop it with `docker compose down`. Messages are kept in memory only.

## AWS (emulators)

The compose profile `aws` runs the same receiver and processor images on the
AWS backends, locally and with no AWS account: moto (`motoserver/moto:5.2.5`,
the open source AWS emulator in server mode) stands in for SNS, SQS and
Secrets Manager, and DynamoDB Local (`amazon/dynamodb-local:3.3.2`, Amazon's
own emulator, in memory) for the receipts table, because it checks condition
and update expressions as strictly as DynamoDB does. A plain
`docker compose up` starts none of it.

| Service | Runs | Settings it is given |
|---------|------|----------------------|
| `dynamodb-local` | DynamoDB Local, host port `DYNAMODB_LOCAL_PORT` (`8001`) | none |
| `moto` | moto, host port `MOTO_PORT` (`5050`), and `moto/bootstrap.py` | the names below |
| `receiver-aws` | the receiver image, host port `RECEIVER_AWS_PORT` (`8002`) | `RECEIPT_STORE=dynamodb`, `MESSAGING=aws`, `SECRET_STORE=aws-secrets-manager` |
| `processor-aws` | the processor image, on the same Postgres | `RECEIPT_STORE=dynamodb`, `MESSAGING=aws`, `IDENTIFIER_KEYS_SOURCE=aws` |

On startup, `moto/entrypoint.sh` starts moto and runs `moto/bootstrap.py`
with the image's own boto3, the role `pubsub/entrypoint.sh` plays for
Pub/Sub. It creates what `infra/aws/` creates in production: the table
`DYNAMODB_TABLE` keyed by `receipt_id` (in DynamoDB Local), the topic
`SNS_TOPIC`, the queue `SQS_QUEUE` with the visibility timeout
`SQS_VISIBILITY_TIMEOUT_SECONDS`, 7 days of retention and long polling,
subscribed to the topic with raw message delivery and redriven, after
`SQS_MAX_RECEIVE_COUNT` receives, to the dead-letter queue
`SQS_DEAD_LETTER_QUEUE` (14 days of retention, redrives accepted only from
that queue), and one secret per local secret file: the sender token
`webhook-token--demo--pixel` and the two local identifier key rings of
`secrets/local/`. The count is high on purpose, as in `infra/aws/` (see
[Messages that keep failing](deploy.md#messages-that-keep-failing)): a message nacked until its project exists must
keep being retried. The script is idempotent, and its
`--check` mode, which creates nothing, is the healthcheck, so `moto` is
healthy only once every resource exists. The services never create or change
any of them.

| Variable | Default | Meaning |
|----------|---------|---------|
| `AWS_REGION` | `us-east-1` | Region of the emulated resources; moto accepts only real region names. It only names the emulator's region: nothing in the code or `infra/` defaults to one |
| `MOTO_PORT`, `MOTO_BIND` | `5050`, `127.0.0.1` | moto on the host |
| `DYNAMODB_LOCAL_PORT`, `DYNAMODB_LOCAL_BIND` | `8001`, `127.0.0.1` | DynamoDB Local on the host |
| `RECEIVER_AWS_PORT` | `8002` | The AWS receiver on the host |
| `DYNAMODB_TABLE` | `receipts` | Table, as `dynamodb_table` in `infra/aws/` |
| `SNS_TOPIC`, `SQS_QUEUE` | `events`, `processer` | Topic and queue, as `sns_topic` and `sqs_queue` in `infra/aws/` |
| `SQS_VISIBILITY_TIMEOUT_SECONDS` | `30` | The queue's own visibility timeout, as in `infra/aws/` |
| `SQS_DEAD_LETTER_QUEUE`, `SQS_MAX_RECEIVE_COUNT` | `processer-dead-letter`, `100` | Dead-letter queue and receives before a message moves there, as `sqs_dead_letter_queue` and `sqs_max_receive_count` in `infra/aws/` (5 to 1000) |
| `SQS_WAIT_TIME_SECONDS`, `SQS_LEASE_SECONDS` | `10`, `60` | The processor's long poll and lease (see [Cloud backends](development.md#cloud-backends)) |
| `SQS_RETRY_MIN_BACKOFF_SECONDS`, `SQS_RETRY_MAX_BACKOFF_SECONDS` | `10`, `600` | The processor's retry backoff, the same as Pub/Sub's |

The services reach moto with `AWS_ENDPOINT_URL=http://moto:5000` and DynamoDB
Local with `AWS_ENDPOINT_URL_DYNAMODB=http://dynamodb-local:8000`, and
authenticate with the fixed local credentials `localonly` (DynamoDB Local
accepts only letters and digits in an access key id). The topic ARN and the
queue URL carry moto's fixed account id `123456789012`.

Run the pixel path end to end, as for Google Cloud (see [Processor](processor.md#processor)):

```bash
docker compose --profile aws up -d --build --wait receiver-aws processor-aws
python tests/receiver/send_payloads.py --url http://localhost:8002 --platform pixel
docker logs processor-aws 2>&1 | grep 'handled successfully'
docker compose exec postgres psql -U edarch -d edarch -c "SELECT t.name, count(*) FROM events e JOIN event_types t ON t.id = e.event_type_id GROUP BY 1"
```

Each receipt is then an item of the `receipts` table in DynamoDB Local with
`status` `processed`; `tests/health/test_health.py` checks the AWS receiver and
the emulated resources while the profile is up.

What the emulators cannot prove, and stays unproven until a real account
runs it:

- IAM: moto does not evaluate policies, so whether the roles of
  `infra/aws/iam.tf` are enough and no more, the queue policy that lets only
  the topic send, and whether a missing sender token under the
  `webhook-token--*` grant answers `ResourceNotFoundException` (read as no
  secret) rather than `AccessDeniedException` (a store error).
- KMS: the topic's encryption with `alias/aws/sns` and the queue's
  server-side encryption.
- Cold starts and task startup, and the latency of the real endpoints against
  the timeouts.
- Networking: VPC, subnets, security groups, VPC endpoints and the region's
  service endpoints.
- RDS: IAM database authentication and TLS with the RDS CA (`db/engine.py`
  generates the token, see [Postgres on AWS](deploy.md#postgres-on-aws); no emulator checks it against
  a real instance).
- DynamoDB's real limits and throttling, and the exact error text Secrets
  Manager gives for a secret scheduled for deletion (`cloud/aws/secrets_manager.py`
  matches it to read such a secret as missing).

## Postgres

The `postgres` service runs `postgres:18.6-alpine3.24` with the server and
every session in the `UTC` time zone. Data lives in the named volume
`postgres-data`; `docker compose down -v` deletes it.

```bash
docker compose up -d postgres
docker compose ps postgres
docker compose exec postgres psql -U edarch -d edarch
```

| Variable            | Default     | Meaning                         |
|---------------------|-------------|---------------------------------|
| `POSTGRES_PORT`     | `5432`      | Port exposed on the host        |
| `POSTGRES_BIND`     | `127.0.0.1` | Host bind (`0.0.0.0` to expose) |
| `POSTGRES_USER`     | `edarch`    | Superuser created on first start |
| `POSTGRES_PASSWORD` | `edarch`    | Its password (local use only)   |
| `POSTGRES_DB`       | `edarch`    | Database created on first start |

Copy `.env.example` to `.env` to override any service setting; Docker Compose
reads `.env` automatically. User, password and database only apply when the
volume is first initialised.

## Service readiness

Every long-running service has a Docker healthcheck: `pg_isready` for Postgres, the
receiver's and the processor's `GET /health` (no Firestore, Pub/Sub or Postgres
access), the Firestore emulator's root URL, and for Pub/Sub both the topic and
the subscription created at startup, so `pubsub` is healthy only once
`pubsub/entrypoint.sh` has created both. In the `aws` profile, DynamoDB Local
answers on its port, `moto` is healthy only once `moto/bootstrap.py --check`
finds every resource, and `receiver-aws` and `processor-aws` answer
`GET /health`; `tests/infra/test_infra.py` checks that every long-running
service declares one.

Startup order (`depends_on: condition: service_healthy`, and
`service_completed_successfully` for the `setup` job):

| Order | Service | Waits for (healthy) | Why |
|-------|---------|---------------------|-----|
| 1 | `firestore`, `pubsub`, `postgres` | nothing | infrastructure; in production it exists before any service runs |
| 2 | `receiver` | `firestore`, `pubsub` | stores each receipt in Firestore, then publishes to the topic |
| 2 | `setup` | `postgres` | one-shot: runs `alembic upgrade head`, then registers the `demo` project for the `pixel` source, and exits |
| 3 | `processor` | `firestore`, `pubsub`, `postgres`, and `setup` finished with exit code 0 | pulls from the subscription, stores the events in Postgres and updates the receipt in Firestore |

In the `aws` profile `dynamodb-local` comes first, then `moto` (its bootstrap
creates the table in DynamoDB Local), then `receiver-aws` (waits for `moto`)
and `processor-aws` (waits for `moto`, `postgres` and the `setup` job).

The `reprocessor` job is not started by `docker compose up` (it is in the
`reprocessor` profile) and has no healthcheck, since it exits after one pass;
`docker compose run --rm reprocessor` waits for `firestore` and `pubsub` to be
healthy (see [Reprocessor](reprocessor.md#reprocessor)).

The receiver and the processor do not depend on each other: messages wait in
the subscription until the processor pulls them.

The `setup` job (image `ed-arch-ops`, built from `ops/Dockerfile`) has no
healthcheck, since it exits after one pass, and is not in a profile, so every
`docker compose up` runs it again. Each step is idempotent: `alembic upgrade
head` (see [Database migrations](database.md#database-migrations-alembic)) does
nothing at head, and `python -m ops.create_client --project demo --source pixel
--secret-store file` (see [Registering a client](clients.md#registering-a-client))
reuses the project and leaves the token in `secrets/local` unchanged. It
connects as the compose superuser, which the processor also uses locally, so
`python -m db.grants` is not needed here. It mounts the secrets directory
read-only, so a `RECEIVER_SECRETS_DIR` without a `webhook-token--demo--pixel`
file makes it fail; add the token file there first. When it fails, the
processors do not start and `docker compose up --wait` exits non-zero;
`docker compose logs setup` says what to check.

```bash
docker compose up -d --build
docker compose ps
curl -i http://localhost:8000/health
docker compose exec postgres pg_isready -U edarch -d edarch
```

Every service is ready once `docker compose ps` lists it as `(healthy)`.

`tests/health/test_health.py` checks that the services actually work: the
receiver `/health`, the Firestore and Pub/Sub emulators over HTTP, and a
Postgres `SELECT 1`. With the stack up, run it from a virtualenv with
`tests/requirements.txt` installed:

```bash
docker compose up -d --build --wait
python -m pytest tests/health
```

A test is skipped, naming the service, when that service is unreachable; a
Postgres authentication or missing-database error fails the test instead.

## Container names

Each service gets a short fixed container name instead of the generated
`<project>-<service>-1`:

| Service     | Default container | Env override               |
|-------------|-------------------|----------------------------|
| `receiver`  | `receiver`        | `RECEIVER_CONTAINER_NAME`  |
| `firestore` | `firestore`       | `FIRESTORE_CONTAINER_NAME` |
| `pubsub`    | `pubsub`          | `PUBSUB_CONTAINER_NAME`    |
| `postgres`  | `postgres`        | `POSTGRES_CONTAINER_NAME`  |
| `processor` | `processor`       | `PROCESSOR_CONTAINER_NAME` |
| `receiver-aws` | `receiver-aws` | `RECEIVER_AWS_CONTAINER_NAME` |
| `processor-aws` | `processor-aws` | `PROCESSOR_AWS_CONTAINER_NAME` |
| `moto`      | `moto`            | `MOTO_CONTAINER_NAME`      |
| `dynamodb-local` | `dynamodb-local` | `DYNAMODB_LOCAL_CONTAINER_NAME` |
| `reprocessor` | `reprocessor`   | `REPROCESSOR_CONTAINER_NAME` |
| `reprocessor-aws` | `reprocessor-aws` | `REPROCESSOR_AWS_CONTAINER_NAME` |
| `setup` | `setup` | `SETUP_CONTAINER_NAME` |

A container name is unique on the Docker host, so two Compose projects running
at once collide on the defaults. Set the override variables (in `.env` or the
shell) to give the second stack other names. `docker compose` commands still
use the service name (`docker compose exec postgres ...`); the container name
is for plain `docker` commands such as `docker logs receiver`.

Container names are not the only thing two stacks on one host share. A
second checkout, or this stack next to another project's, also collides on:

- the Compose project name, which defaults to the folder name, so a second
  checkout in a folder of the same name (`ed-arch`) takes over the first one's
  containers, volumes and network;
- the image tags, which `docker-compose.yml` fixes (`image: ed-arch-receiver`
  and the like), so a build in one checkout retags the images the other
  one's containers were created from;
- the host ports (`*_PORT`, for example 8000, 8080, 8085, 5432).

Give the second stack its own of each in a `.env` of its checkout
(gitignored) and, when both build images, a `docker-compose.override.yml`
that gives each built service another `image:` name:

```bash
COMPOSE_PROJECT_NAME=edarch-second
RECEIVER_CONTAINER_NAME=second-receiver
FIRESTORE_CONTAINER_NAME=second-firestore
RECEIVER_PORT=18000
FIRESTORE_PORT=18080
POSTGRES_PORT=15432
```

Set every `*_CONTAINER_NAME` and `*_PORT` of `.env.example` the same way.
Alembic and the tests read `POSTGRES_*` and the emulator variables from the
shell, not from `.env` (see [Database migrations (Alembic)](database.md#database-migrations-alembic)), so export the
ports you moved there too.
