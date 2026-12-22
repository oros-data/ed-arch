# Deploying to Google Cloud and AWS

## Production

In production the topic, the subscription and its retry policy are created by
infrastructure as code, not by any service; locally `pubsub/entrypoint.sh`
plays that role. The receiver and the processor only use them, with least
privilege: the receiver and the reprocessor publish to the topic (Pub/Sub
Publisher on the topic) and the processor pulls from the subscription (Pub/Sub
Subscriber on the subscription). None of them needs permission to create, update or delete topics or
subscriptions, and none carries code that would.
That infrastructure lives in `infra/`, one folder per cloud (see
[Infrastructure as code](#infrastructure-as-code)). On Google Cloud the receiver runs as a Cloud Run
service and the processor as a Cloud Run worker pool, deployed by
`.github/workflows/deploy-gcp.yml` (see [Google Cloud](#google-cloud)).

## Infrastructure as code

`infra/` holds one self-contained [OpenTofu](https://opentofu.org) `1.11.6`
configuration per cloud, so ed-arch is not tied to one provider: `infra/gcp/`
for Google Cloud and `infra/aws/` for AWS (see [AWS](#aws)). Each has its own
variables, state and lock file; they share nothing, and either one can be
applied without the other. The services choose their cloud by environment
settings (see [Cloud backends](development.md#cloud-backends)), and `infra/aws/` declares the AWS
counterparts, compute included (see [AWS](#aws)).

### Google Cloud

On Google Cloud the services run on Cloud Run in the region you choose (see
[Choosing the region](#choosing-the-region)), each as its own service account, and the processor
reaches Cloud SQL as its own Postgres user with only the table privileges it
uses. Two OpenTofu roots, both with the
`hashicorp/google` provider `8.11.0` (pinned exactly, also by each
`.terraform.lock.hcl`), and a few scripts do it:

| Path | What it is |
|------|------------|
| `infra/gcp/bootstrap.sh` | run once by the owner with gcloud: the state bucket, the Workload Identity pool and provider for GitHub, and the `ed-arch-deploy` and `ed-arch-plan` service accounts (see [One-time bootstrap](#one-time-bootstrap)) |
| `infra/gcp/` | everything the services use, state under `ed-arch/base` in the bucket |
| `infra/gcp/services/` | the two Cloud Run resources, state under `ed-arch/services`; it reads the outputs of `infra/gcp` from its state and needs the images to exist, so it is applied after them |
| `infra/gcp/deploy/` | the scripts the workflow and a person run alike: `base_outputs.sh`, `verify_secrets.sh`, `push_images.sh`, `with_migrator_proxy.sh`, `migrate.sh` |
| `.github/workflows/deploy-gcp.yml` | the deployment, end to end, ending with the smoke test (see [Automated deployment](#automated-deployment)) |
| `.github/workflows/plan-gcp.yml` | `tofu plan` of both roots on pull requests that touch `infra/`, read-only |

`infra/gcp/` declares:

| File | What it declares |
|------|------------------|
| `apis.tf` | the APIs used: Artifact Registry, Cloud Scheduler, Cloud Resource Manager, Firestore, IAM, IAM Credentials, Cloud Monitoring, Pub/Sub, Cloud Run, Secret Manager (never disabled on destroy); Cloud SQL Admin is enabled by `modules/cloud_sql` |
| `service_accounts.tf` | `ed-arch-receiver`, `ed-arch-processor` and `ed-arch-reprocessor`, one identity per service or job; `ed-arch-migrator`, which runs the migrations and no service; `ed-arch-scheduled`, which the scheduled jobs run as; and `ed-arch-scheduler`, which Cloud Scheduler starts the scheduled jobs and the reprocessor job as. The deploy service account may act as the receiver, the processor, the reprocessor, the scheduled and the scheduler accounts and impersonate the migrator, as may `migration_operators` for the migrator |
| `pubsub.tf` | the topic (`events`) and the processor's subscription (`processer`) with the same exponential retry policy as `pubsub/entrypoint.sh` (10 s to 600 s), no expiration and a dead-letter policy: after `pubsub_max_delivery_attempts` (default 100, the most Pub/Sub allows) a message moves to the topic `processer-dead-letter`, whose subscription of the same name keeps it 14 days. The receiver and the reprocessor get Pub/Sub Publisher on the topic only, the processor Pub/Sub Subscriber on the subscription only, and the Pub/Sub service agent the two roles dead lettering needs (publisher on the dead-letter topic, subscriber on the subscription) |
| `monitoring.tf` | two Cloud Monitoring alert policies: the oldest unacked message of `processer` older than `queue_age_alert_seconds` (default 3600), and any message waiting in `processer-dead-letter`; they notify `alert_notification_channels` (none by default) |
| `firestore.tf` | the `(default)` Firestore database in Native mode, with delete protection; four custom roles, `edArchReceiptWriter` (create documents) for the receiver, `edArchReceiptUpdater` (read and update documents) for the processor, `edArchReceiptReader` (read and list documents) for the scheduled jobs and `edArchReceiptReprocessor` (query, read and update documents) for the reprocessor, each granted only on that database by an IAM condition; the four composite indexes on the `firestore_collection` collection (default `receipts`) that the reprocessor's query needs, and the reprocessor's checkpoint document `<firestore_collection>-reprocessor/checkpoints`, created empty and never overwritten by an apply (`ignore_changes`), so the reprocessor only updates it (see [Reprocessor](reprocessor.md#reprocessor)) |
| `secrets.tf` | the Secret Manager secrets the code reads, created with no value and replicated in the region: `identifier_encryption_keyring` and `identifier_blind_index_keyring` (the names in `processor/keys.py`), which only the processor may read, and `webhook-token--smoke--pixel`, the smoke test's sender token, which the deploy service account may read. The receiver may read every secret named `webhook-token--...` and no other: a project-level grant with an IAM condition on the name prefix, because a grant on single secrets would make the missing secret of an unknown sender answer PermissionDenied (a `503`) instead of NotFound (a `401`) |
| `artifact_registry.tf` | the Docker repository `ed-arch` for the service images, with immutable tags |
| `postgres.tf`, `modules/cloud_sql/` | the Cloud SQL instance and database, and a Postgres user for the processor and one for the migrator (see [Postgres: one user per service](#postgres-one-user-per-service)) |
| `outputs.tf` | everything the other steps read: service account emails, topic, subscription and dead-letter subscription, secret ids, the image registry path, the Cloud SQL connection name, the database and its users |

`infra/gcp/services/` declares:

| File | What it declares |
|------|------------------|
| `receiver.tf` | the Cloud Run service `ed-arch-receiver`: public (`invoker_iam_disabled`, since senders authenticate with their token, see [Sender authentication](receiver.md#sender-authentication)), scales from 0 to `receiver_max_instances`, `SECRET_STORE=gcp-secret-manager` with the project as `SECRET_MANAGER_PROJECT_ID`, Firestore and the topic of this project; no Postgres, by design |
| `processor.tf` | the Cloud Run worker pool `ed-arch-processor` with `processor_instances` (default 1) always running, and the Cloud SQL Auth Proxy next to it (see below); Pub/Sub subscription, Firestore, `DATABASE_URL` through the proxy, and the two key rings injected from Secret Manager as `IDENTIFIER_ENCRYPTION_KEYRING` and `IDENTIFIER_BLIND_INDEX_KEYRING` (`IDENTIFIER_KEYS_SOURCE=env`) |
| `scheduled.tf` | for each entry of `scheduled_tasks` (empty by default), a Cloud Run job `ed-arch-<name>` running the processor image with the entry's `command` as `ed-arch-scheduled` (Pub/Sub Publisher on the receipts topic only, read-only Firestore on the default database), and a Cloud Scheduler job that starts it on `schedule_expression` (unix cron, UTC) as `ed-arch-scheduler`, which may only run that job. The sweep that republishes receipts left `received` is the reprocessor, which has its own job (`reprocessor.tf`). A job has no Postgres proxy |
| `reprocessor.tf` | the Cloud Run job `ed-arch-reprocessor` from the reprocessor image, as `ed-arch-reprocessor`, one task, no retry, `reprocessor_timeout_seconds` (default 900), with Firestore, its checkpoint document, the topic and `reprocessor_settings` (`REPROCESSOR_*`, empty by default) as its environment; and the Cloud Scheduler job `ed-arch-reprocessor` that starts it on `reprocessor_schedule` (default every 15 minutes, `null` for none) as `ed-arch-scheduler`, which may run only the jobs it is granted (see [Reprocessor](reprocessor.md#reprocessor)) |
| `outputs.tf` | `receiver_url`, the worker pool name, the scheduled jobs, the reprocessor job and the image tag running |

Why a worker pool for the processor: it never answers HTTP, it pulls from its
subscription, so a Cloud Run service (built around requests, with CPU
throttled between them unless told otherwise and a URL nobody calls) would
need `min_instance_count = 1` and CPU always allocated to keep the streaming
pull alive. A worker pool (GA since April 2026, supported by provider
`8.11.0`) is the Cloud Run resource made for that: no URL, no ingress, CPU
always allocated, and a fixed instance count. Its `GET /health` server still
serves the liveness probe. What it gives up: a worker pool does not autoscale
on Pub/Sub backlog by itself; raise `processor_instances` for more throughput.

The key rings are injected as environment variables because a Cloud Run
secret volume mounts one secret per directory, while the `file` source reads
both from one `IDENTIFIER_KEYS_DIR`; the value is resolved when an instance
starts, so a rotated ring reaches the processor at its next start (apply again
or restart the worker pool).

The names come from the `variables.tf` of each root, where every default and
its meaning is listed; the topic, subscription, collection and backoff
defaults must equal the compose defaults, and the secret names the constants
of `receiver/auth.py` and `processor/keys.py`, which
`tests/infra/test_infra.py` checks along with `tofu fmt`.

The Firestore roles are custom rather than `roles/datastore.user` because
that predefined role also lets either service delete and overwrite any
document; the receiver only ever creates a receipt and the processor only
reads it and updates its status. What that gives up: a deleted custom role
keeps its id for up to 37 days (it can be undeleted in the first 7), so
applying again right after `tofu destroy` fails on the two roles until they
are undeleted with `gcloud iam roles undelete` and imported. `tofu destroy`
also leaves the Firestore database in place, since it is delete-protected and
only removed from the state.

#### Postgres: one user per service

Cloud SQL for PostgreSQL 18 (`modules/cloud_sql`, enabled by the default
`cloud_sql = {}`; every field has a default) runs with the `timezone` flag set
to `UTC`, IAM database authentication, encrypted connections only, backups
with point-in-time recovery and deletion protection, and the `edarch`
database. The `edition` field (default `ENTERPRISE`) and `tier` must match:
`db-custom-*` tiers are only valid for `ENTERPRISE`, and `ENTERPRISE_PLUS`
needs a `db-perf-optimized-*` tier. `cloud_sql = null` creates no instance,
and `infra/gcp/services` then refuses to deploy the processor.

There are no passwords. Each Postgres user is a Cloud SQL IAM user named
after its service account (the email without `.gserviceaccount.com`), and the
Cloud SQL Auth Proxy logs it in with that account's token
(`--auto-iam-authn`):

| Postgres user | Used by | Rights |
|---------------|---------|--------|
| `ed-arch-processor@<project-id>.iam` | the processor, through the proxy container in its worker pool | only `db.grants.PROCESSOR_PRIVILEGES`: SELECT and INSERT on the tables `processor/store.py` uses, nothing on the others, never UPDATE, DELETE or DDL; no superuser, owns nothing |
| `ed-arch-migrator@<project-id>.iam` | `alembic upgrade head` and `python -m db.grants`, from the workflow or a person impersonating `ed-arch-migrator` | member of `cloudsqlsuperuser` and owner of the tables it creates |
| (none) | the receiver | no Postgres access at all |

The migrator is a member of `cloudsqlsuperuser` because since Postgres 15 only
the database owner (`cloudsqlsuperuser` on Cloud SQL) may create objects in the
`public` schema; that role is not a Postgres superuser. It is the one identity
allowed to change the schema, and nothing runs as it permanently.

The processor's container connects to `127.0.0.1:5432`, where the proxy
listens, with `DATABASE_URL=postgresql+psycopg://ed-arch-processor%40<project-id>.iam@127.0.0.1:5432/edarch`
and no password, so the service code is the same as with compose. Cloud Run
starts the proxy first and the processor only once the proxy's `/startup`
check answers. What the sidecar gives up: it is a second always-on container
(1 vCPU and 256 MiB) next to the processor's (1 vCPU and 512 MiB).

The processor's privileges are code, in `db/grants.py`, with the reason for
each table. `python -m db.grants --role <user>` first revokes every table
privilege the user holds, then grants the list, in one transaction, so running
it after every migration leaves exactly that list. `tests/db/test_grants.py`
fails when a table of `db/models.py` is missing from the list, and runs the
processor's catalog sync and store as a role holding only those privileges,
checking that updates, deletes, reads of other tables and DDL are refused. A
migration that adds a table therefore also adds its line to
`PROCESSOR_PRIVILEGES` (an empty tuple when the processor does not use it).

#### Choosing the region

Nothing in this repository fixes a region: the Google Cloud region (`region`
in `infra/gcp` and `infra/gcp/services`, `REGION` of the bootstrap, the
`GCP_REGION` repository variable) and the AWS region (`region` in `infra/aws`)
are inputs with no default, and a missing one is an error that names what to
set. The two clouds are independent: use the same region name, nearby regions
or unrelated ones, as suits where your senders and data are. Some resources
cannot change region afterwards: the Firestore database (its location, which
is `region` unless `firestore_location` is set, is permanent once the database
exists), and the state bucket, the Cloud SQL instance and the Artifact
Registry repository, which a different region replaces instead of moving.
Decide before the first apply. `tests/infra/test_infra.py` fails when a
variable gets a default for a region or location, or when a region name is
written into the infrastructure or the workflows.

#### One-time bootstrap

The Google Cloud project already exists and is linked to billing. With
`gcloud` and an account that is Owner of the project, from the repository
root (`<project-id>`, `<region>` and `<owner>/<repository>` are yours to
choose; nothing here assumes them):

```bash
gcloud auth login
gcloud auth application-default login
gcloud auth application-default set-quota-project <project-id>
./infra/gcp/bootstrap.sh --project <project-id> --region <region> --repository <owner>/<repository>
```

The same inputs may come from the environment instead of arguments:
`PROJECT_ID=<project-id> REGION=<region> GITHUB_REPOSITORY=<owner>/<repository> ./infra/gcp/bootstrap.sh`.
`PROJECT_ID`, `REGION` and `GITHUB_REPOSITORY` have no default, since each
belongs to whoever deploys (the repository is the one whose workflows may
deploy, so a default would trust one owner's repository for everyone); the
script stops with a usage line when one is missing. Only `DEPLOY_BRANCH`
(`--branch`) has a default, `dev`, which names no owner. It can be run again
safely. It:

1. Enables the APIs it needs itself: Cloud Resource Manager, IAM, IAM
   Credentials, Service Usage, Cloud Storage and Security Token Service. The
   others are enabled by `infra/gcp/apis.tf`.
2. Creates the state bucket `ed-arch-tfstate-<project number>` in the region
   (the project number keeps the name globally unique), with uniform access,
   public access prevention and object versioning, so every earlier state is
   kept.
3. Creates the Workload Identity pool `github` and its OIDC provider
   `ed-arch` for `https://token.actions.githubusercontent.com`, which accepts
   only tokens of `<owner>/<repository>` (attribute condition on
   `assertion.repository`). It maps two attributes: `can_deploy` is `true`
   only for a manual run (`workflow_dispatch`) on `dev` or a pushed `v*` tag,
   `can_plan` only for a pull request.
4. Creates `ed-arch-deploy`, which only `can_deploy` tokens may become, with
   the roles it needs to apply both roots: Artifact Registry Admin, Browser,
   Cloud Scheduler Admin, Cloud SQL Admin, Cloud Datastore Owner, Role
   Administrator, Service Account Admin, Monitoring AlertPolicy Editor,
   Pub/Sub Admin, Project IAM Admin, Cloud Run Admin, Secret Manager Admin,
   Service Usage Admin, and Storage Object Admin on the state bucket only.
   `infra/gcp` then lets it act as the receiver, processor and scheduler
   service accounts (to deploy them), impersonate `ed-arch-migrator` and read
   the smoke token. A bootstrap run before Cloud Scheduler Admin and
   Monitoring AlertPolicy Editor were added must be run again.
5. Creates `ed-arch-plan`, which only `can_plan` tokens may become: Viewer,
   Security Reviewer (to read IAM policies) and Storage Object Viewer on the
   bucket; it can change nothing.
6. Prints the `gh variable set` commands for the repository variables.

What the deploy account's roles give up: an account that applies IAM can grant
itself more, so it is as powerful as the infrastructure it manages. It is
protected by having no key at all (only a short-lived token from a GitHub run
of this repository on `dev` or a `v*` tag), not by its role list. Anyone who
can push to `dev` or push a tag can deploy.

Chicken-and-egg order, and why each step is where it is:

- The bootstrap cannot keep its own state in the bucket it creates, so it is a
  script of idempotent gcloud commands with no state, run by a person.
- The deploy account must exist (bootstrap) before GitHub can authenticate,
  and the repository variables can only be set once it prints them.
- The secrets are created by `infra/gcp` with no value, so the first workflow
  run creates them and stops at "Check that every secret has a value"; add the
  values (next section) and run it again.
- `infra/gcp` grants the deploy account `actAs` on the runtime service
  accounts and impersonation of the migrator, so those grants exist before the
  jobs that need them; IAM can take a minute to propagate, and a rerun fixes a
  first run that was faster.
- The images are pushed to the registry `infra/gcp` creates and the services
  in `infra/gcp/services` need those images and a migrated database, hence two
  roots applied in that order.

#### GitHub repository variables

The workflows read only repository variables; there is no GitHub secret.
Create them under Settings > Secrets and variables > Actions > Variables, or
with the commands the bootstrap prints:

| Variable | Holds | Where the value comes from |
|----------|-------|----------------------------|
| `GCP_PROJECT_ID` | your project id | the project id given to the bootstrap |
| `GCP_REGION` | your region | the region given to the bootstrap; both workflows read it as `TF_VAR_region` and have no fallback, so an unset variable fails the run |
| `GCP_WORKLOAD_IDENTITY_PROVIDER` | `projects/<project number>/locations/global/workloadIdentityPools/github/providers/ed-arch` | printed by the bootstrap; `gcloud iam workload-identity-pools providers describe ed-arch --location=global --workload-identity-pool=github --format='value(name)'` |
| `GCP_DEPLOY_SERVICE_ACCOUNT` | `ed-arch-deploy@<project-id>.iam.gserviceaccount.com` | printed by the bootstrap; while it is unset `deploy-gcp` does nothing |
| `GCP_PLAN_SERVICE_ACCOUNT` | `ed-arch-plan@<project-id>.iam.gserviceaccount.com` | printed by the bootstrap; while it is unset the pull request plan is skipped |
| `GCP_STATE_BUCKET` | `ed-arch-tfstate-<project number>` | printed by the bootstrap; `gcloud projects describe <project-id> --format='value(projectNumber)'` gives the number |
| `GCP_MIGRATION_OPERATORS` | optional, a JSON list such as `["user:you@example.com"]` | the people who may run migrations by hand; every apply sets `migration_operators` from it, so a member missing here loses the grant |
| `CHECK_RUNNER` | optional, a runner label such as `self-hosted` | the runner of the pull request plans (`plan-gcp`, `plan-aws`); unset, they run on GitHub's `ubuntu-24.04` |
| `DEPLOY_RUNNER` | optional, a runner label | the runner of every deploy job (`deploy-gcp`, `deploy-aws`); unset, they run on GitHub's `ubuntu-24.04` |

`CHECK_RUNNER` and `DEPLOY_RUNNER` are shared by both clouds' workflows and,
with `TEST_RUNNER` for the test suites (see
[docs/development.md](development.md#tests)), are the only place a runner is
chosen; the repository names no self-hosted runner. On a public repository,
leave all three unset and make no self-hosted runner available to it: anyone
can open a pull request there, and a pull request from a fork runs its own copy
of the workflows, so it can point `runs-on` at any runner the repository can
use. Also choose "Require approval for all external contributors" under
Settings > Actions > General. A self-hosted runner must be a Linux x86_64 host with `bash`, `curl`, `unzip`,
`sha256sum` and a running Docker engine (the `images` job builds and pushes
with `docker`); OpenTofu, the gcloud CLI, the AWS CLI, Python and
cloud-sql-proxy are installed by the jobs at pinned versions.

#### Secrets to add

Secret values live only in Secret Manager; OpenTofu creates each secret with
no value and never sees one. After the first apply (or the first workflow run,
which stops asking for them), add:

| Secret | Holds | Command |
|--------|-------|---------|
| `identifier_encryption_keyring` | the AES-256-GCM key ring (see [Identifier keys](database.md#identifier-keys)) | `python -c 'import base64,json,os; print(json.dumps({"active": 1, "keys": {"1": base64.b64encode(os.urandom(32)).decode()}}))' \| gcloud secrets versions add identifier_encryption_keyring --project <project-id> --data-file=-` |
| `identifier_blind_index_keyring` | the HMAC key ring, a different key | the same command with `identifier_blind_index_keyring` |
| `webhook-token--smoke--pixel` | the sender token of the smoke test's project `smoke` and source `pixel` | `python -c 'import secrets; print(secrets.token_urlsafe(32))' \| gcloud secrets versions add webhook-token--smoke--pixel --project <project-id> --data-file=-` |

Losing a key ring makes the identifiers it protects unrecoverable; keep it
only in Secret Manager. Each real sender gets its own token secret and its
project row in Postgres, both made by `python -m ops.create_client` (see
[Registering a client](clients.md#registering-a-client)); the receiver may read the secret as soon as it
exists, without any apply.

#### Automated deployment

`.github/workflows/deploy-gcp.yml` runs on a manual dispatch from `dev`
(Actions > deploy-gcp > Run workflow) and on every pushed `v*` tag, one run at
a time, once `GCP_DEPLOY_SERVICE_ACCOUNT` is set; while it is unset the run does
nothing. Each job authenticates through Workload Identity Federation as
`ed-arch-deploy`, with a token valid for that run only:

1. `infra`: `tofu init` with the state bucket, `plan` and `apply` of
   `infra/gcp`, `base_outputs.sh` reads the outputs the other jobs use,
   failing the run and naming the first one tofu cannot read, then
   `verify_secrets.sh` fails the run, naming each secret with no enabled
   version.
2. `images`: `push_images.sh` builds `receiver`, `processor` and `reprocessor` for
   `linux/amd64` and pushes them as
   `<region>-docker.pkg.dev/<project-id>/ed-arch/<service>:<tag>`, the tag being
   the 12-character short sha of the commit. The tags are immutable, so an
   image already pushed for that commit is kept, and the script refuses a
   working tree with uncommitted changes, ignoring the `gha-creds-*.json`
   credentials file that the auth action writes into the checkout. The step
   fails when the script prints no tag.
3. `migrate`: starts `cloud-sql-proxy` (`v2.27.0`, checked against its
   sha256) impersonating `ed-arch-migrator`, then runs `alembic upgrade head`,
   `alembic check` and `python -m db.grants --role <processor user>`.
4. `services`: `plan` and `apply` of `infra/gcp/services` with that tag; Cloud
   Run rolls each service to the new revision.
5. `smoke`: `tests/deploy/test_smoke_gcp.py` (see [Smoke test](#smoke-test)); a failure
   fails the run.

`.github/workflows/plan-gcp.yml` runs `tofu plan -lock=false` of both roots on
pull requests of this repository that touch `infra/` (or the two workflows),
as `ed-arch-plan`, with the pull request's commit as the image tag; it is
skipped until `GCP_PLAN_SERVICE_ACCOUNT` is set, and the services plan is
skipped until `infra/gcp` has been applied once.

There is no destroy job. `tofu destroy` cannot finish here by design: Cloud
SQL has deletion protection, the Firestore database is delete-protected and
only leaves the state, the two custom roles stay soft-deleted for up to 37
days, and destroying the secrets would lose the identifier keys. To stop
paying for the always-on processor, run `tofu -chdir=infra/gcp/services
destroy` (the services have no deletion protection) and deploy again later.

#### Deploying by hand

The same steps from a laptop, with `tofu` `1.11.6`, `gcloud`, Docker,
`cloud-sql-proxy` `v2.27.0` on the `PATH` and a virtualenv with
`db/requirements.txt` (or `tests/requirements.txt`). Add yourself to
`migration_operators` first, so you may impersonate the migrator. Once the
workflow deploys, keep `terraform.tfvars` in step with the repository
variables, or one apply undoes the other's grants. `base_outputs.sh` prints
nothing and exits non-zero, naming the output, when tofu cannot read one;
reading it into a variable first lets a script run with `set -e` stop
there, which `export $(...)` alone would not.

```bash
cp infra/gcp/terraform.tfvars.example infra/gcp/terraform.tfvars
STATE_BUCKET=ed-arch-tfstate-$(gcloud projects describe <project-id> --format='value(projectNumber)')

tofu -chdir=infra/gcp init -backend-config="bucket=$STATE_BUCKET"
tofu -chdir=infra/gcp plan -out=ed-arch.tfplan
tofu -chdir=infra/gcp apply ed-arch.tfplan
outputs=$(infra/gcp/deploy/base_outputs.sh)
export $outputs
infra/gcp/deploy/verify_secrets.sh

TAG=$(infra/gcp/deploy/push_images.sh)
infra/gcp/deploy/migrate.sh

tofu -chdir=infra/gcp/services init -backend-config="bucket=$STATE_BUCKET"
tofu -chdir=infra/gcp/services plan -var project_id=<project-id> -var region=<region> -var state_bucket="$STATE_BUCKET" -var image_tag="$TAG" -out=services.tfplan
tofu -chdir=infra/gcp/services apply services.tfplan
```

`terraform.tfvars` (ignored by git) sets `project_id`, `region`,
`deploy_service_account` and `migration_operators`; the example file holds
`<your-...>` placeholders that fail validation until replaced. Firestore takes
the region unless `firestore_location` is set, and that cannot change after
the database exists. `tofu validate` needs no state: `tofu init -backend=false`
first.

To use a newer provider, change the version in every `versions.tf` of the
cloud's folder and run `tofu -chdir=<root> init -upgrade -backend=false` in
each root, then
`tofu -chdir=<root> providers lock -platform=linux_amd64 -platform=linux_arm64 -platform=darwin_amd64 -platform=darwin_arm64 -platform=windows_amd64`
so the lock file keeps the checksums for every platform; never edit the lock
file by hand.

#### Smoke test

`tests/deploy/test_smoke_gcp.py` follows one event through the deployment and
is skipped unless `SMOKE_RECEIVER_URL` is set. It reads the token of
`SMOKE_TOKEN_SECRET_ID` from Secret Manager (never printing it), makes sure
the project `smoke` exists in Postgres, posts the pixel `page_view` fixture
with a fresh `event_id` and time to `<receiver_url>/smoke/pixel`, then waits
up to `SMOKE_TIMEOUT_SECONDS` (default 180) until the receipt's Firestore
status leaves `received`. `processed` proves the receipt was stored, its
Pub/Sub message reached the processor and the events were committed; the test
then reads the `events` row with that `receipt_id`. By hand, after a
deployment:

```bash
outputs=$(infra/gcp/deploy/base_outputs.sh)
export $outputs
export SMOKE_RECEIVER_URL=$(tofu -chdir=infra/gcp/services output -raw receiver_url)
infra/gcp/deploy/with_migrator_proxy.sh python -m pytest tests/deploy -v
```

To look at each step yourself (the token stays in a variable):

```bash
TOKEN=$(gcloud secrets versions access latest --secret webhook-token--smoke--pixel --project <project-id> | head -n 1)
curl -s -X POST "$SMOKE_RECEIVER_URL/smoke/pixel" -H "X-Webhook-Token: $TOKEN" \
  -H 'Content-Type: application/json' --data @tests/receiver/payloads/pixel/page_view.json
curl -s -H "Authorization: Bearer $(gcloud auth print-access-token)" \
  "https://firestore.googleapis.com/v1/projects/<project-id>/databases/(default)/documents/receipts/<receipt_id>"
gcloud logging read 'textPayload:"<receipt_id>"' --project <project-id> --limit 20
infra/gcp/deploy/with_migrator_proxy.sh psql "postgresql://ed-arch-migrator%40<project-id>.iam@127.0.0.1:5433/edarch" \
  -c "SELECT id, received_at FROM events WHERE receipt_id = '<receipt_id>'"
```

Run the automated test once first, so the `smoke` project row exists. The
answer carries the `receipt_id`; the Firestore document shows
`status` `processed`; the processor's log lines (`receipt normalized`,
`receipt stored`, `outcome=marked`), after the receiver's, carry the same
`receipt_id`; and the
`events` row exists. The fixture's fixed `event_id` makes a second post of it
a duplicate (`events_already_stored=1`), which the automated test avoids by
changing it.

### AWS

**`infra/aws/` has only been partly applied to a real AWS account and has
never been deployed end to end.** It passes `tofu fmt`, `tofu validate` and
the `tofu test` suites; expect to fix details on the first full deploy. It declares the AWS
counterpart of everything in `infra/gcp/`, compute included: the receiver as a
Lambda function, the processor as an ECS Fargate service and the migrations
as a one-off ECS task, which `deploy-aws.yml` deploys from images pinned by
digest (see [Automated deployment (AWS)](#automated-deployment-aws)). The code runs on AWS through the
adapters chosen by environment variable (`RECEIPT_STORE=dynamodb`,
`MESSAGING=aws`, `SECRET_STORE=aws-secrets-manager`, `DATABASE_AUTH=aws-iam`
with the RDS IAM token of `db/engine.py`, see [Cloud backends](development.md#cloud-backends)). One piece is still missing: the receiver image does not
carry the Lambda Web Adapter, so the `ed-arch-receiver` function is deployed
but cannot answer on its Function URL until the receiver is packaged for
Lambda; until then the AWS smoke test runs the receiver's code in process
instead (see [Smoke test (AWS)](#smoke-test-aws)). The row marked "sem adaptador" in "De
Google Cloud para AWS" is the one that waits on it.

Everything comes from variables: the account id and the region have no
default (the provider refuses credentials of any other account through
`allowed_account_ids`), availability zones are read from the region, and no
account id, region or zone is written in the code. Every resource is tagged
`application = ed-arch`. Two OpenTofu roots, both with the `hashicorp/aws`
provider `6.70.0` (pinned exactly, also by each `.terraform.lock.hcl`), mirror
`infra/gcp/` and `infra/gcp/services/`:

| Path | What it is |
|------|------------|
| `infra/aws/bootstrap.sh` | run once by the owner with the `aws` CLI: the state bucket, the GitHub OIDC identity provider and the `ed-arch-deploy` and `ed-arch-plan` roles (see [One-time bootstrap](#one-time-bootstrap) below) |
| `infra/aws/bootstrap/` | the policy documents the bootstrap renders with the account, region, repository, branch and resource names: the two roles' trust and permissions (the deploy role's in an inline policy and three managed policies), the workload permissions boundary and the bucket policy |
| `infra/aws/` | everything the services use, state under `ed-arch/base/terraform.tfstate` in the S3 state bucket that `infra/aws/bootstrap.sh` creates |
| `infra/aws/migration/` | the migration task definition `ed-arch-migrator` alone, state under `ed-arch/migration/terraform.tfstate`; it reads the outputs of `infra/aws` and the migrator image digest, and is applied and run before `infra/aws/services`, so the processor never runs code newer than the schema |
| `infra/aws/services/` | the receiver function, the processor service, the scheduled tasks and the reprocessor task, state under `ed-arch/services/terraform.tfstate`; it reads the outputs of `infra/aws` from its state and the image digests, so it is applied after the images are pushed and the migration ran |
| `infra/aws/deploy/` | the scripts the workflow and a person run alike: `base_outputs.sh`, `verify_secrets.sh`, `push_images.sh`, `run_task.sh` (run a one-off ECS task and exit with its container's exit code), `wait_processor.sh` (wait for the processor rollout, failing on a circuit breaker rollback) and `install_aws_cli.sh` |
| `migrator/` | the migration image (`migrator/Dockerfile`: `db/`, `migrations/`, `alembic.ini`) and `migrator/smoke.py`, the Postgres half of the AWS smoke test |
| `.github/workflows/deploy-aws.yml` | applies `infra/aws`, checks the secrets, pushes the images, runs the migration task, deploys the services and runs the smoke test (see [Automated deployment (AWS)](#automated-deployment-aws) below) |
| `.github/workflows/plan-aws.yml` | `tofu plan` of `infra/aws` on pull requests that touch it, read-only |

`infra/aws/` declares:

| File | What it declares |
|------|------------------|
| `messaging.tf` | the SNS topic (`events`) and the SQS queue (`processer`) subscribed to it with raw message delivery, retention of 7 days (as a Pub/Sub subscription), long polling and server-side encryption; a queue policy lets only that topic send to the queue. After `sqs_max_receive_count` receives (default 100, as the Pub/Sub dead-letter policy) a message moves to the dead-letter queue `processer-dead-letter`, which keeps it 14 days and accepts messages only from `processer` |
| `alarms.tf` | two CloudWatch alarms: the oldest message of `processer` older than `queue_age_alarm_seconds` (default 3600), and any message in `processer-dead-letter`; they notify `alarm_notification_arns` (none by default) |
| `dynamodb.tf` | the `receipts` table keyed by `receipt_id`, on demand, with point-in-time recovery and deletion protection, and the global secondary index `status-received_at` the reprocessor queries by status and age, which projects only the fields the reprocessor reads (`INCLUDE`, never the body; see [Reprocessor](reprocessor.md#reprocessor)); and the reprocessor's checkpoint table `<dynamodb_table>-reprocessor-checkpoints`, keyed by `checkpoint_id`, on demand, with deletion protection |
| `secrets.tf` | the Secrets Manager secrets the code reads, created with no value: `identifier_encryption_keyring` and `identifier_blind_index_keyring` (the names in `processor/keys.py`) and the smoke test's sender token `webhook-token--smoke--pixel` |
| `iam.tf` | one role per workload, including `ed-arch-reprocessor`, each trusted only by the service that runs it (see below), with inline policies limited to each ARN |
| `logs.tf` | the CloudWatch log groups of the receiver (`/aws/lambda/ed-arch-receiver`), the processor, the migration, the database users task, the scheduled tasks and the reprocessor (`/ecs/ed-arch-...`), keeping `log_retention_days` (default 30) |
| `network.tf` | the network of the processor and Postgres (see [Network](#network)) and three security groups: the processor's, the database tasks', and Postgres', which accepts port 5432 only from the first two |
| `ecr.tf` | the ECR repositories `ed-arch/receiver`, `ed-arch/processor`, `ed-arch/reprocessor` and `ed-arch/migrator`, with immutable tags and scan on push; the receiver repository lets only the `ed-arch-receiver` function of this account pull |
| `ecs.tf` | the ECS cluster `ed-arch` and the EventBridge Scheduler schedule group `ed-arch` |
| `postgres.tf`, `modules/rds_postgres/` | the RDS instance (see [Postgres on AWS](#postgres-on-aws)) and the one-off task definition `ed-arch-db-users` that creates its two users |
| `outputs.tf` | everything `infra/aws/migration`, `infra/aws/services`, the deploy scripts and a person read: role ARNs, the cluster, subnets and security groups, topic, queues, table, secrets, repositories and their registry prefix, log groups, the database, its users and its resource id |
| `versions.tf` | the provider and the `backend "s3"` block: key `ed-arch/base/terraform.tfstate`, encryption, and `use_lockfile = true`, so OpenTofu locks with a `.tflock` object next to the state (S3 conditional writes, OpenTofu 1.10 and later) and needs no DynamoDB lock table; the bucket and region are given to `tofu init` |

The topic, queue and table defaults in `infra/aws/variables.tf` must equal the
compose defaults (`PUBSUB_TOPIC`, `PUBSUB_SUBSCRIPTION`,
`FIRESTORE_COLLECTION`), and the secret names the constants of
`receiver/auth.py` and `processor/keys.py`, which `tests/infra/test_infra.py`
checks along with `tofu fmt`.

`infra/aws/services/` declares:

| File | What it declares |
|------|------------------|
| `receiver.tf` | the Lambda function `ed-arch-receiver` from the receiver image, pinned by `image_digests.receiver` (`x86_64`, `receiver_memory_mb`, `receiver_timeout_seconds`, `receiver_reserved_concurrency`, unreserved by default), logging to its log group, and its public Function URL (`authorization_type = NONE`, since senders authenticate with their token, as `invoker_iam_disabled` on Cloud Run). Function URLs created since October 2025 need two grants, and both are declared: `lambda:InvokeFunctionUrl` for the URL and `lambda:InvokeFunction` limited to calls through the URL. No VPC: the receiver never reaches Postgres |
| `processor.tf` | the task definition `ed-arch-processor` from the processor image, pinned by `image_digests.processor` (`task_cpu`, `task_memory_mb`, the key rings injected from Secrets Manager as `IDENTIFIER_ENCRYPTION_KEYRING` and `IDENTIFIER_BLIND_INDEX_KEYRING`, `/health` as container health check) and the ECS service of `processor_desired_count` Fargate tasks (default 1, at least 1), rolled back automatically by the deployment circuit breaker when new tasks do not become healthy |
| `scheduled.tf` | for each entry of `scheduled_tasks` (empty by default), a task definition `ed-arch-scheduled-<name>` running the processor image with the entry's `command` as `ed-arch-scheduled`, in the processor subnets with the `ed-arch-scheduled` security group (HTTPS out only, no Postgres), and an EventBridge Scheduler schedule that starts it on `schedule_expression` (`cron(...)` or `rate(...)`, UTC). The receipt sweep is the reprocessor, which has its own task (`reprocessor.tf`) |
| `reprocessor.tf` | the task definition `ed-arch-reprocessor` from the reprocessor image, pinned by `image_digests.reprocessor`, as `ed-arch-reprocessor`, logging to `/ecs/ed-arch-reprocessor`, with the table, its checkpoint table, the topic and `reprocessor_settings` (`REPROCESSOR_*`, empty by default) as its environment; and the EventBridge Scheduler schedule `ed-arch-reprocessor` that starts it on `reprocessor_schedule_expression` (default `rate(15 minutes)`, `null` for none) as `ed-arch-scheduler`, in the processor subnets with the `ed-arch-scheduled` security group (HTTPS out only, no Postgres) (see [Reprocessor](reprocessor.md#reprocessor)) |
| `outputs.tf` | `receiver_url`, the processor service and task definition, the scheduled and reprocessor task definitions and the images by digest |

`infra/aws/migration/` declares `migrator.tf`, the task definition
`ed-arch-migrator`: `alembic upgrade head`, `alembic check` and
`python -m db.grants --role edarch_processor`, as `ed-arch-migrator`, with
`DATABASE_AUTH=aws-iam` and a password-less `DATABASE_URL` with
`sslmode=verify-full`, from the `ed-arch/migrator` image pinned by
`image_digest`. It is a root of its own because the migration must run with
the new image before the processor is rolled out to it, and the two cannot be
ordered inside one apply.

The topic, queue and table defaults must equal the compose defaults
(`PUBSUB_TOPIC`, `PUBSUB_SUBSCRIPTION`, `FIRESTORE_COLLECTION`), the secret
names the constants of `receiver/auth.py` and `processor/keys.py`, the
dead-letter name, delivery attempts and queue age threshold their `infra/gcp`
counterparts, the Postgres version and client image the compose `postgres`
image, and each role must be trusted by its own service with the conditions
below; `tests/infra/test_infra.py` checks all of it along with `tofu fmt`.

#### Identities and trust

| Role | Trusted by | Conditions | May |
|------|------------|------------|-----|
| `ed-arch-receiver` | `lambda.amazonaws.com` | none | publish to the topic, put items in the table, read every secret named `webhook-token--...`, write its logs |
| `ed-arch-processor` | `ecs-tasks.amazonaws.com` | `aws:SourceAccount` = the account, `aws:SourceArn` like `arn:aws:ecs:<region>:<account>:*` | receive, delete and change the visibility of messages of the queue, get and update items of the table, read the two key rings, `rds-db:connect` as `edarch_processor` |
| `ed-arch-scheduled` | `ecs-tasks.amazonaws.com` | the same | publish to the topic, get, query and scan items of the table; no Postgres |
| `ed-arch-reprocessor` | `ecs-tasks.amazonaws.com` | the same | query the `status-received_at` index, update items of the table, get, update and delete items of its checkpoint table, publish to the topic; no Postgres |
| `ed-arch-migrator` | `ecs-tasks.amazonaws.com` | the same | `rds-db:connect` as `edarch_migrator`, nothing else |
| `ed-arch-ecs-execution` | `ecs-tasks.amazonaws.com` | none | used by ECS, not by the code: pull the processor, migrator and reprocessor images, write the task logs, inject the two key rings |
| `ed-arch-db-users-execution` | `ecs-tasks.amazonaws.com` | none | used by ECS to start the database users task: write its logs and inject the RDS master password |
| `ed-arch-scheduler` | `scheduler.amazonaws.com` | `aws:SourceAccount` = the account, `aws:SourceArn` = the `ed-arch` schedule group | run the `ed-arch-scheduled-*` and `ed-arch-reprocessor` task definitions in the `ed-arch` cluster and pass the scheduled, reprocessor and execution roles to ECS |

Each role's permissions are its inline policy in `iam.tf`, and the workload
permissions boundary repeats them role by role (see "One-time bootstrap
(AWS)", step 4); `tests/infra/test_aws_policies.py` fails when the two
differ, or when the boundary lets a role do anything its code path does not.

The confused deputy conditions follow what each service documents. The ECS
task role page recommends `aws:SourceAccount` and `aws:SourceArn` (with a
wildcard, since a single cluster is not supported) and EventBridge Scheduler
recommends the same keys. The Lambda execution role page and the ECS task
execution role page show trust policies with no condition, and reports
conflict on whether Lambda sends the source keys when it assumes the role
(one with the condition failed to update a function), so those two trust only
the service principal. The risk that leaves is small: only someone allowed to
pass the role (`iam:PassRole`) in this account can attach it to a function or
a task definition. This was checked against the AWS documentation, not against
an account; the first apply is the real test.

#### Network

By default (`network = {}`) `network.tf` creates a minimal VPC: `vpc_cidr`
(default `10.40.0.0/16`) over `zone_count` (default 2) availability zones of
the region, with one public subnet per zone for the tasks and one private
subnet per zone, with no route out, for Postgres. The tasks get a public IP
and reach ECR, Secrets Manager, SQS, DynamoDB and CloudWatch Logs through the
internet gateway, so there is no NAT gateway and no VPC endpoint to pay for;
their security groups allow no inbound traffic and outbound only HTTPS and
Postgres. The VPC's default security group is emptied. What that gives up: the
tasks have public addresses (nothing can connect to them, but they are not on
a private network), and traffic to the AWS APIs leaves the VPC.

To use a network you already have, set `network.existing`:

```hcl
network = {
  existing = {
    vpc_id                  = "vpc-..."
    task_subnet_ids         = ["subnet-...", "subnet-..."]
    database_subnet_ids     = ["subnet-...", "subnet-..."]
    assign_public_ip        = false
    task_security_group_ids = ["sg-..."]
  }
}
```

`assign_public_ip` is `true` only for public task subnets; private ones need a
NAT gateway or VPC endpoints for ECR, Secrets Manager, SQS, DynamoDB and
CloudWatch Logs, which `task_security_group_ids` (added to every task) can
open. The three security groups are created in that VPC either way, so only the
processor and the database tasks reach Postgres.

#### Postgres on AWS

RDS for PostgreSQL (`modules/rds_postgres`, enabled by the default
`rds_postgres = {}`; every field has a default, and `rds_postgres = null`
creates no database and makes `infra/aws/services` refuse to deploy) runs in
the private database subnets behind the Postgres security group, not publicly
accessible, with a parameter group setting `timezone` to `UTC` and
`rds.force_ssl`, IAM database authentication, encrypted storage, 7 days of
automated backups (`backup_retention_days`), deletion protection and the `edarch` database. Its version is exact,
`18.6`, the compose one, as AGENTS.md requires: the variable refuses a major
version alone such as `18`, which the RDS API treats as "its current default
minor" (whether it accepts that form for 18 was not verified; either way the
version would depend on the day of the apply), and
automatic minor upgrades are off, so the instance keeps the pinned version
until `engine_version` is changed. Whether `18.6` is still offered in the
chosen region is checked by the first apply; the AWS release notes list it.
A final snapshot is taken on delete, named `<identifier>-final-<creation
time>`, so destroying and creating the instance again never collides with the
snapshot of the previous one. RDS requires a master user: its password is
generated by RDS and kept in Secrets Manager (`manage_master_user_password`),
so OpenTofu never sees it, and only the database users task uses it.

On an AWS free tier account, creating the instance fails with
`FreeTierRestrictionError: The specified backup retention period exceeds the
maximum available to free tier customers`. The other defaults are within the
free tier (`db.t4g.micro`, 20 GiB of encrypted gp3 storage, single-AZ, no
Performance Insights or enhanced monitoring); only the backup retention needs
lowering. The deploy and plan workflows read the `rds_postgres` object from the
repository variable `AWS_RDS_POSTGRES` (JSON; unset means every default), so
set it to keep 1 day of backups:

```sh
gh variable set AWS_RDS_POSTGRES --body '{"backup_retention_days": 1}'
```

If the account still refuses 1, use `0`: it disables automated backups and
point-in-time recovery entirely, so it suits a demonstration, not data that
matters. Delete the variable (`gh variable delete AWS_RDS_POSTGRES`) to return
to the 7-day default. Fields left out of the JSON keep their defaults.

As on Google Cloud there are two Postgres users and no service password; both
log in with an IAM token (`rds-db:connect` on
`arn:aws:rds-db:<region>:<account>:dbuser:<resource id>/<user>`), over TLS:

| Postgres user | Used by | Rights |
|---------------|---------|--------|
| `edarch_processor` | the processor tasks, as `ed-arch-processor` | `CONNECT`, and only `db.grants.PROCESSOR_PRIVILEGES`, granted by the migration task |
| `edarch_migrator` | the migration task, as `ed-arch-migrator` | `CONNECT`, `USAGE` and `CREATE` on the `public` schema, owner of the tables it creates; not `rds_superuser` |
| (none) | the receiver | no Postgres access at all |

Both services log in the same way, by `db/engine.py`, with no secret
anywhere: the task definitions set `DATABASE_AUTH=aws-iam`, `AWS_REGION` and
`DATABASE_URL=postgresql+psycopg://<user>@<rds host>:5432/edarch?sslmode=verify-full`,
a URL with the Postgres user and no password (`infra/aws/services/processor.tf`
and `infra/aws/migration/migrator.tf`). For every new connection the engine signs a new token with
the task role's credentials (boto3 `generate_db_auth_token` for that host,
port, user and region; it is computed locally, no API call) and passes it as
the password; a token lasts 15 minutes and is never kept in the URL, and the
pool recycles connections after 10 minutes. TLS is checked against the RDS
certificate authorities in `db/rds-global-bundle.pem`, AWS's global bundle
(`https://truststore.pki.rds.amazonaws.com/global/global-bundle.pem`), copied
into the processor and migrator images; a URL setting `sslmode` or `sslrootcert` overrides
them, but an `sslmode` that allows plain text, a password in the URL, an
unknown `DATABASE_AUTH` or missing AWS credentials stop the service at
startup with what to set. What the bundled file gives up: it is pinned in the
repository, so a certificate authority AWS adds later is trusted only once the
file is refreshed from that URL. `DATABASE_AUTH` defaults to `url`, which uses
the URL as it is (the compose password, or the Cloud SQL Auth Proxy's
passwordless login on Google Cloud), so local and Google Cloud runs are
unchanged and never import boto3 for it.

RDS has no API that creates Postgres users, so they are created once, after
the first apply, by the task definition `ed-arch-db-users`: `psql` from the
compose Postgres image (`postgres_client_image`, the ECR Public mirror of the
Docker official image), logged in as the master user, creates both users if
they are missing, grants them `rds_iam` and the rights above. It can be run
again safely. The migrator does not need to be a superuser as on Cloud SQL,
where `cloudsqlsuperuser` is the only way to create objects in `public`; on
RDS the master user owns `public` and grants `CREATE` on it.

#### Messages that keep failing

SQS has no exponential redelivery policy. A message neither deleted nor
extended comes back after `sqs_visibility_timeout_seconds` (default 30); the
10 s to 600 s backoff of Pub/Sub comes from the processor's SQS adapter,
which changes the visibility of a failed message from its
`ApproximateReceiveCount`. The adapter receives with its own lease
(`SQS_LEASE_SECONDS`, default 60) and extends it while a worker holds the
message, so the queue's visibility timeout only applies to a message received
by something else (see [Cloud backends](development.md#cloud-backends)). After
`sqs_max_receive_count` receives the message moves to the dead-letter queue.
That queue keeps messages 14 days, longer than the source queue's 7, because
SQS counts a dead-lettered message's age from when it was first sent. To send
messages back once the cause is fixed: `aws sqs start-message-move-task
--source-arn <dead-letter queue ARN>`.

#### What the AWS side cannot match, and so gives up

- IAM cannot restrict `dynamodb:PutItem` to new items or `UpdateItem` to
  existing ones, as the Firestore custom roles do. The receiver could
  overwrite a receipt and the processor could create one; the DynamoDB
  adapter therefore always writes with a condition
  (`attribute_not_exists(receipt_id)` on put, `attribute_exists(receipt_id)`
  or the version read on update).
- A DynamoDB item holds at most 400 KB, against 1 MiB for a Firestore
  document, so the receiver refuses bodies over 384 KiB with `413` on both
  clouds (see [Receiver](receiver.md#receiver)).
- The Function URL has no WAF or throttling of its own; the only limit is
  `receiver_reserved_concurrency`.
- A deleted Secrets Manager secret keeps its name for its recovery window
  (30 days by default), so applying again right after `tofu destroy` fails
  on the three secrets until they are restored with
  `aws secretsmanager restore-secret` or deleted for good with
  `aws secretsmanager delete-secret --force-delete-without-recovery`.
  `tofu destroy` also fails on the table and the RDS instance while their
  deletion protection is on.

#### One-time bootstrap (AWS)

The account must already exist. With the `aws` CLI version 2 signed in as an
administrator of that account (`aws configure sso`, then `aws sso login`, and
`AWS_PROFILE` naming that profile), from the repository root:

```bash
./infra/aws/bootstrap.sh --account <account-id> --region <region> --repository <owner>/<repository>
```

The same inputs can be given as `AWS_ACCOUNT_ID`, `AWS_REGION` and
`GITHUB_REPOSITORY` in the environment. They are required and have no
default: the bootstrap exits naming each one that is missing or malformed,
before any AWS call. `--branch` (or `DEPLOY_BRANCH`) is optional, the
branch a manual deploy may run from, `dev` when unset, and so are the names
the policies cover (see the table after the steps). The
repository must be written with the letter case GitHub shows, since the token
claims are compared exactly. The trust policies also need the repository's
numeric id and its owner's, for GitHub's immutable subject format (below): the
bootstrap reads both with `gh api repos/<owner>/<repository>` (the `gh` CLI
signed in to an account that can read the repository), which also checks the
letter case, or takes them from `GITHUB_REPOSITORY_ID` and
`GITHUB_REPOSITORY_OWNER_ID` in the environment. It can be run again safely,
and it:

1. Checks that the credentials in use belong to the account given
   (`aws sts get-caller-identity`) and stops, changing nothing, when they do
   not, or when they are not in the standard `aws` partition.
2. Creates the state bucket `ed-arch-tfstate-<account id>-<region>` in the
   region (the account id and the region keep the name globally unique), or
   checks that the existing one is in that region, then sets: every public
   access block, bucket-owner-enforced ownership, versioning (every earlier
   state is kept), default encryption (SSE-S3), a policy denying every request
   not made over TLS, and the `application` tag. No DynamoDB lock table:
   `infra/aws` locks with a lock file in the bucket (`use_lockfile`).
3. Creates the IAM OIDC identity provider for
   `https://token.actions.githubusercontent.com` with the audience
   `sts.amazonaws.com`, or adds that audience to the provider the account
   already has (there is one per account, and other audiences on it are left
   alone).
4. Creates the customer managed policy `ed-arch-workload-boundary` from
   `infra/aws/bootstrap/workload-boundary.json`, or adds a new default version
   of it on a rerun (the oldest non-default version is deleted first when five
   exist). It is the permissions boundary of every role `infra/aws` creates,
   so a role can never do more than it allows. Every statement names the roles
   it applies to (`aws:PrincipalArn`), so each role is capped to its own code
   path (see [Identities and trust](#identities-and-trust)) and a role named `ed-arch-*` that
   `infra/aws` does not create gets nothing:

   | Role | What the boundary lets it do |
   |------|------------------------------|
   | `ed-arch-receiver` | `sns:Publish` on the topic, `dynamodb:PutItem` on the table, `secretsmanager:GetSecretValue` on the sender token secrets (by design every secret with the prefix), `logs:CreateLogStream` and `logs:PutLogEvents` in `/aws/lambda/ed-arch-receiver`; no EC2 network interface action, since the function does not run in a VPC |
   | `ed-arch-processor` | receive, delete and change the visibility of messages of the queue and read its attributes and URL; `GetItem` and `UpdateItem` on the table; read the two key rings; `rds-db:connect` as the processor user |
   | `ed-arch-scheduled` | `sns:Publish` on the topic; `GetItem`, `Query` and `Scan` on the table |
   | `ed-arch-reprocessor` | `sns:Publish` on the topic; `dynamodb:Query` on the table's `status-received_at` index and `UpdateItem` on the table; `GetItem`, `UpdateItem` and `DeleteItem` on the checkpoint table `<table>-reprocessor-checkpoints` |
   | `ed-arch-migrator` | `rds-db:connect` as the migrator user |
   | `ed-arch-ecs-execution` | `ecr:GetAuthorizationToken`, pull the processor, migrator and reprocessor images, write the logs of `/ecs/ed-arch-processor`, `/ecs/ed-arch-migrator`, `/ecs/ed-arch-scheduled` and `/ecs/ed-arch-reprocessor`, read the two key rings to inject them |
   | `ed-arch-db-users-execution` | write the logs of `/ecs/ed-arch-db-users`; read the master password secret RDS keeps (`rds!db-*`) only when it is tagged as the secret of the instance `infra/aws` creates (`aws:rds:primaryDBInstanceArn`), so no other role and no other instance's password |
   | `ed-arch-scheduler` | `ecs:RunTask` on the `ed-arch-scheduled-*` and `ed-arch-reprocessor` task definitions in the `ed-arch` cluster; `iam:PassRole` of `ed-arch-scheduled`, `ed-arch-reprocessor` and `ed-arch-ecs-execution` to ECS tasks only |

   Every resource is named in the account and region: a Secrets Manager ARN
   ends in six random characters, so a secret is `<name>-??????`, and a
   database user is `dbuser:*/<user>`, since the database resource id is not
   known when the bootstrap runs. A permissions boundary is one managed
   policy, so it must fit IAM's 6,144 characters: a role's grants on
   different services share one statement, which widens nothing, since IAM
   matches an action only against resources of its own service. The deploy
   role cannot change this policy, so it lives in the bootstrap and not in
   `infra/aws`.
5. Creates or updates `ed-arch-deploy`, which only a token of that repository
   whose `sub` claim is `<subject>:ref:refs/heads/<branch>`
   (a run on the deploy branch) or matches
   `<subject>:ref:refs/tags/v*` (a pushed `v*` tag) may
   assume, where `<subject>` is either `repo:<owner>/<repository>` or, for a
   repository whose OIDC subject GitHub makes immutable
   (`gh api repos/<owner>/<repository>/actions/oidc/customization/sub` shows
   `use_immutable_subject`), `repo:<owner>@<owner id>/<repository>@<repository id>`;
   both name only this repository, so trusting both widens nothing. IAM
   allows a role 10,240 characters of inline policy and a managed policy
   6,144, so its permissions are four documents: the inline policy
   `infra/aws/bootstrap/deploy-policy.json` and the customer managed policies
   `ed-arch-deploy-data`, `ed-arch-deploy-compute` and
   `ed-arch-deploy-network` (`deploy-data-policy.json`,
   `deploy-compute-policy.json`, `deploy-network-policy.json`), created or
   given a new default version like the boundary and attached to the role.
   The bootstrap stops before any change when a rendered document is over its
   limit, which only very long names can cause. Together they allow the
   resource types `infra/aws`, `infra/aws/migration` and `infra/aws/services`
   declare, each by name or prefix, and the calls `deploy-aws.yml` makes
   besides applying them:
   - the state bucket: list it, and read, write and delete the objects under
     `ed-arch/` (the state of the three roots and their lock files);
   - SNS: the topic by name, and subscribing only the queue to it
     (`sns:Protocol` = `sqs`, `sns:Endpoint` = the queue); SQS: the queue and
     the dead-letter queue by name; DynamoDB: the table and the
     reprocessor's checkpoint table `<table>-reprocessor-checkpoints` by
     name; Secrets
     Manager: the two key rings and the smoke token by name, never their
     values, and creating and tagging the master password secret of RDS
     (`rds!db-*`), which RDS creates with the caller's permissions. Never
     receive a message, read, update or delete an item, or read or put a
     secret value; the only data calls are the smoke test's
     `dynamodb:PutItem` on the table and `sns:Publish` on the topic (see
     [Smoke test (AWS)](#smoke-test-aws));
   - ECR: the repositories `<ecr prefix>/*`, their scanning, tag mutability
     and repository policy, and pushing images to them
     (`ecr:BatchCheckLayerAvailability`, `InitiateLayerUpload`,
     `UploadLayerPart`, `CompleteLayerUpload`, `PutImage`, with
     `ecr:GetAuthorizationToken` on `*` within the region); never pulling a
     layer or deleting an image;
   - CloudWatch Logs: the log groups `/aws/lambda/ed-arch-receiver` and
     `/ecs/ed-arch-*`; CloudWatch: the alarms `ed-arch-*`, whose actions may
     only be SNS topics of the account and region (`cloudwatch:AlarmActions`),
     so an alarm cannot stop or terminate an instance;
   - ECS: the cluster `ed-arch`, the task definitions `ed-arch-*` and the
     service `ed-arch-processor`; `ecs:RunTask` of `ed-arch-migrator` only,
     in the `ed-arch` cluster only (`ecs:cluster`), and `ecs:DescribeTasks`
     of that cluster's tasks to wait for its exit code; Lambda: the function `ed-arch-receiver`, its
     URL, concurrency and permissions; EventBridge Scheduler: the group
     `ed-arch` and its schedules `ed-arch-*`;
   - EC2: create the VPC, subnets, internet gateway, route table, security
     groups and rules only with the tag `application = ed-arch`
     (`aws:RequestTag`), write tags only in the create call
     (`ec2:CreateAction`), and change or delete only what carries that tag
     (`aws:ResourceTag`); tag the default security group of the created VPC,
     which AWS makes without tags, `Name = ed-arch-default-unused` once, and
     never open anything on it; create security groups in any VPC of the
     region (for `network.existing`);
   - RDS: the instance `<identifier>`, its parameter and subnet groups
     `<identifier>-*`, its final snapshot `<identifier>-final-*` and the
     default option group; an explicit deny on creating an instance without,
     or switching one away from, the master password RDS keeps in Secrets
     Manager (`rds:ManageMasterUserPassword`), so the deploy role can never
     set a password it knows;
   - IAM: manage the roles named `ed-arch-*`, but create a role, put or
     delete its inline policy, attach or detach a managed policy, or set its
     boundary only when the role carries the permissions boundary
     `ed-arch-workload-boundary` (`iam:PermissionsBoundary` condition); pass
     each role only to the service that runs it (`iam:PassedToService`:
     `ed-arch-receiver` to Lambda, the six task and execution roles, the
     reprocessor's included, to ECS tasks, `ed-arch-scheduler` to
     EventBridge Scheduler); create the ECS and
     RDS service-linked roles; explicit denies on `ed-arch-deploy` and
     `ed-arch-plan` themselves, on removing the boundary from a role, on
     every IAM action on the boundary policy and on its own three managed
     policies, and on assuming any role (`sts:AssumeRole` and the federated
     variants); no OIDC provider;
   - the reads AWS accepts only on `*` (EC2 `Describe*`,
     `ecs:DescribeTaskDefinition`, `logs:DescribeLogGroups`,
     `kms:DescribeKey`), within the region.
6. Creates or updates `ed-arch-plan`, which only a pull request token of that
   repository (`sub` `<subject>:pull_request`, either format) may assume,
   with `infra/aws/bootstrap/plan-policy.json`: read the state, and get, list
   and describe the resources of `infra/aws` by the same names; it can change
   nothing and reads no secret value, receipt, message or log line.
7. Warns about any managed policy attached to either role other than the
   deploy role's own three (it leaves it in place), and prints the `gh
   variable set` commands for the repository variables, every value filled
   in.

The names the policies cover are optional inputs, each the value of an
`infra/aws` variable; their defaults are that variable's default, which
`tests/infra/test_aws_bootstrap.py` checks with `tofu console`:

| Flag | Environment | `infra/aws` variable | Default |
|------|-------------|----------------------|---------|
| `--sns-topic` | `SNS_TOPIC` | `sns_topic` | `events` |
| `--sqs-queue` | `SQS_QUEUE` | `sqs_queue` | `processer` |
| `--sqs-dead-letter-queue` | `SQS_DEAD_LETTER_QUEUE` | `sqs_dead_letter_queue` | `processer-dead-letter` |
| `--dynamodb-table` | `DYNAMODB_TABLE` | `dynamodb_table` | `receipts` |
| `--sender-token-prefix` | `SENDER_TOKEN_SECRET_PREFIX` | `sender_token_secret_prefix` | `webhook-token--` |
| `--encryption-keyring-secret` | `IDENTIFIER_ENCRYPTION_KEYRING_SECRET` | `identifier_encryption_keyring_secret_name` | `identifier_encryption_keyring` |
| `--blind-index-keyring-secret` | `IDENTIFIER_BLIND_INDEX_KEYRING_SECRET` | `identifier_blind_index_keyring_secret_name` | `identifier_blind_index_keyring` |
| `--smoke-token-secret` | `SMOKE_TOKEN_SECRET` | `smoke_token_secret_name` | `webhook-token--smoke--pixel` |
| `--ecr-repository-prefix` | `ECR_REPOSITORY_PREFIX` | `ecr_repository_prefix` | `ed-arch` |
| `--rds-identifier` | `RDS_IDENTIFIER` | `rds_postgres.identifier` | `ed-arch` |
| `--processor-database-user` | `PROCESSOR_DATABASE_USER` | `rds_postgres.processor_username` | `edarch_processor` |
| `--migrator-database-user` | `MIGRATOR_DATABASE_USER` | `rds_postgres.migrator_username` | `edarch_migrator` |

The bootstrap prints the names it covers. If you change one of those
variables, run the bootstrap again with the same value, or the roles can no
longer reach the renamed resource. The other names (the roles, the cluster,
the function, the log groups, the alarms, the task definitions, the schedule
group) are fixed `ed-arch-...` names in `infra/aws`, which the policies write
as they are.

**After a change to `infra/aws/bootstrap/` is merged**, as when the compute,
network, alarm and scheduling resources were added to the policies, the owner
runs the bootstrap again, signed in as an administrator, with the same inputs
as the first time:

```bash
./infra/aws/bootstrap.sh --account <account-id> --region <region> --repository <owner>/<repository>
```

It is idempotent: it updates the boundary and the two roles' inline policies
in place (a new default version of each managed policy), creates and attaches
the deploy role's three managed policies the first time, and changes nothing
else; the GitHub repository variables stay the same. The deploy jobs that push
the images, run the migration task and send the smoke receipt need the
`PushImages`, `RegistryToken`, `RunTheMigrationTask`, `WatchTheTasksItRuns`
and `SmokeTestStoresAndPublishesAReceipt` statements, so a bootstrap run from
before they were added must be run again before `deploy-aws` gets past
`infra`. A bootstrap run from
before that change gave the deploy role no ECS, Lambda, EC2, CloudWatch
alarm, EventBridge Scheduler or `iam:PassRole` permission, so `deploy-aws`
could not apply `infra/aws`, and its boundary named log groups under
`/ed-arch/` and a database user `processor`, which `infra/aws` does not
create. `--log-group-prefix` and `--database-users` no longer exist (the log
groups are the fixed names above, and the two users are
`--processor-database-user` and `--migrator-database-user`); a rerun that
passes them stops with "unknown argument" before any AWS call.

What the deploy role can still do, and so gives up: as on Google Cloud, an
identity that applies IAM is as powerful as the infrastructure it manages.
Through the roles it can deploy (registering ECS task definitions with any
image, a public one included, since no IAM condition limits it, and passing
`ed-arch-processor` and `ed-arch-ecs-execution`; updating the
`ed-arch-receiver` function code and passing `ed-arch-receiver`) it can run
code that reads the identifier key rings, the sender tokens and the DynamoDB
receipts. What the policies keep from it is what it was designed never to
reach itself or through a role it creates: it reads no secret value, receipt,
message, image layer or log line directly (it writes one receipt and publishes
its message for the smoke test, which gives it nothing it could not already do
by deploying code); it cannot assume any role, so
creating a role or rewriting one's trust policy gives it nothing; every role
it creates carries the boundary, which grants a role it invents nothing; and
it cannot set the Postgres master password. It can still rewrite the trust
policy of the `ed-arch-*` roles (IAM has no condition on a trust policy's
content), so it could let another account assume one of the eight roles,
which then has exactly what its boundary statements allow. Its protection is
having no key at all and being assumable only by a short-lived token from a
GitHub run of this repository on the deploy branch or a `v*` tag. Run
`deploy-aws` in a GitHub environment with required reviewers so a person
approves each deploy; the trust policy then needs that environment's `sub`
claim (`<subject>:environment:<name>`, in both subject formats).

What remains broad, and why. `tests/infra/test_aws_policies.py` fails on an
allow statement whose resource is `*` or every resource of a type unless it
states its reason, and these are the reasons:

- `sns:GetSubscriptionAttributes`, `sns:SetSubscriptionAttributes`,
  `sns:Unsubscribe` and `ecs:DeregisterTaskDefinition` are on `*` within the
  region, because AWS authorizes them on no resource type: the deploy role
  could change or remove any subscription, or deregister any task
  definition, of the region.
- EC2 `Describe*`, `ecs:DescribeTaskDefinition`, `logs:DescribeLogGroups`
  and `kms:DescribeKey` are reads AWS accepts only on `*`, within the region,
  for both roles (the plan role also reads subscriptions that way).
- `rds:DescribeDBInstances` is on every RDS instance of the account and
  region, for both roles, because the AWS provider reads the database back
  by its resource id (a `dbi-resource-id` filter), which RDS authorizes only
  on `db:*`: either role can read the settings of any instance of the
  region, though no other RDS action reaches beyond the `ed-arch` instance.
- EC2 resources are named by an id AWS assigns at creation, so the network
  statements are on every VPC, subnet, internet gateway, route table,
  security group and rule of the region, under the `application = ed-arch`
  tag conditions above: a resource someone else tags `application = ed-arch`
  becomes changeable by the deploy role; it may tag any untagged security
  group `Name = ed-arch-default-unused` and remove its rules (that is how the
  created VPC's default security group is adopted), though never open it;
  and it may create a security group in any VPC of the region.
- `ecr:GetAuthorizationToken` is on `*` in the boundary, for
  `ed-arch-ecs-execution` only, and in the deploy role within the region,
  because AWS accepts it only on `*`; the token pulls or pushes nothing the
  repository grants do not allow.
- By prefix rather than name: the receiver reads every secret named
  `webhook-token--*` (one per project and source, created by an operator),
  and the deploy role may create and tag secrets named `rds!db-*`, the name
  RDS chooses for the master password secret.
- `sqs:SetQueueAttributes`, `sns:SetTopicAttributes` and
  `ecr:SetRepositoryPolicy` also write the resource policy of the queues,
  the topic and the repositories, and AWS has no condition on that policy's
  content, so the deploy role could grant another account access to them.
- The topic, queue, table and secrets keep the names the code reads
  (`events`, `processer`, `receipts`, `webhook-token--...`), which carry no
  `ed-arch` prefix, so a resource of another application of the same account
  and region with one of those names would be within reach: keep ed-arch in
  an account of its own.

The `sub` claim of a GitHub token names the branch or tag but not the event,
so any workflow of the repository running on the deploy branch (a push, not
only a manual run) could assume the role; only `deploy-aws.yml` triggers on
a manual run and a `v*` tag. Anyone who can push to the deploy branch or push
a tag can deploy. As a repository setting for anyone using this repository
as a template, create a GitHub environment with required reviewers and run
`deploy-aws` in it; the repository does not enforce this in code, and the
trust policy then needs the environment's `sub` claim. A later change that
declares another resource type fails `tests/infra/test_aws_policies.py`
until both policies cover it, and the bootstrap must then be run again.

Chicken-and-egg order, as on Google Cloud: the bootstrap cannot keep its own
state in the bucket it creates, so it is a script of idempotent `aws`
commands run by a person; the roles must exist before GitHub can assume them;
and the secrets are created by `infra/aws` with no value, so the first
workflow run creates them and stops at "Check that every secret has a value"
(add the values, then run it again).

#### GitHub repository variables (AWS)

The AWS workflows read only repository variables; there is no GitHub secret.
Create them under Settings > Secrets and variables > Actions > Variables, or
with the commands the bootstrap prints:

| Variable | Holds | Where the value comes from |
|----------|-------|----------------------------|
| `AWS_ACCOUNT_ID` | the 12-digit account id | the account given to the bootstrap; `aws sts get-caller-identity --query Account --output text`. The workflows refuse credentials of any other account (`allowed-account-ids`) and pass it as `account_id` |
| `AWS_REGION` | the region | the region given to the bootstrap; it is `region` of `infra/aws` and the state bucket's region |
| `AWS_DEPLOY_ROLE_ARN` | `arn:aws:iam::<account id>:role/ed-arch-deploy` | printed by the bootstrap; `aws iam get-role --role-name ed-arch-deploy --query Role.Arn --output text`. While it is unset `deploy-aws` does nothing |
| `AWS_PLAN_ROLE_ARN` | `arn:aws:iam::<account id>:role/ed-arch-plan` | printed by the bootstrap; `aws iam get-role --role-name ed-arch-plan --query Role.Arn --output text`. While it is unset the pull request plan is skipped |
| `AWS_STATE_BUCKET` | `ed-arch-tfstate-<account id>-<region>` | printed by the bootstrap; `aws s3api list-buckets --query "Buckets[?starts_with(Name, 'ed-arch-tfstate-')].Name" --output text` |
| `CHECK_RUNNER`, `DEPLOY_RUNNER` | optional runner labels | the same variables as on Google Cloud (see [GitHub repository variables](#github-repository-variables)) |
| `AWS_RDS_POSTGRES` | optional JSON for `rds_postgres` | set only to change an RDS default, such as the backup retention a free tier account needs (see [Postgres on AWS](#postgres-on-aws)); unset means every default. The bootstrap does not print it, since only the account's owner knows what to change |

#### Automated deployment (AWS)

`.github/workflows/deploy-aws.yml` runs on a manual dispatch from the deploy
branch (Actions > deploy-aws > Run workflow) and on every pushed `v*` tag,
one run at a time, once `AWS_DEPLOY_ROLE_ARN` is set. It assumes
`ed-arch-deploy` through GitHub OIDC
(`aws-actions/configure-aws-credentials`, pinned to a commit, in every job),
with credentials valid for that run only, and mirrors `deploy-gcp.yml` job for
job:

1. `infra`: `tofu init` with the state bucket and region, `plan` and `apply`
   of `infra/aws`, `base_outputs.sh` reads the outputs the other jobs use,
   failing the run and naming the first one tofu cannot read, then
   `verify_secrets.sh` fails the run, naming each secret of
   `required_secret_arns` with no current (`AWSCURRENT`) version.
2. `images`: `push_images.sh` builds the receiver, processor, reprocessor and
   migrator images (`linux/amd64`, `--provenance=false --sbom=false`, since
   Lambda refuses an image index), tags them with the commit's 12-character
   short sha, pushes each one the repository does not already hold (tags are
   immutable) with a Docker login kept in a temporary directory, and prints
   the tag and the digest ECR reports for each; the job fails when a digest is
   missing. The reprocessor image is pushed, as on Google Cloud, but nothing
   runs it yet (see [Reprocessor](reprocessor.md#reprocessor)).
3. `migrate`: `plan` and `apply` of `infra/aws/migration` with the migrator
   digest, then `run_task.sh` runs the `ed-arch-migrator` task on Fargate in
   the task subnets with the database security group, waits for it to stop
   (`TASK_TIMEOUT_SECONDS`, default 900) and fails the deploy unless its
   container exited 0, naming the task's log stream
   (`migrator/migrator/<task id>` in `/ecs/ed-arch-migrator`). Unlike Google
   Cloud, where `migrate.sh` runs on the runner through the Cloud SQL Auth
   Proxy, RDS has no public address, so the migration runs inside the VPC.
4. `services`: `plan` and `apply` of `infra/aws/services` with the receiver,
   processor and reprocessor digests (the reprocessor's task definition and
   schedule are applied here too), then `wait_processor.sh` waits until the service's
   primary deployment runs the new task definition and has completed, and
   fails when the deployment circuit breaker rolled it back.
5. `smoke`: `tests/deploy/test_smoke_aws.py`, see [Smoke test (AWS)](#smoke-test-aws).

The two Postgres users must exist before the first `migrate` (step 6 of
[Deploying by hand (AWS)](#deploying-by-hand-aws), once per instance); the deploy role cannot run the
`ed-arch-db-users` task, which reads the master password. A pushed `v*` tag
starts both `deploy-gcp` and `deploy-aws`.

`.github/workflows/plan-aws.yml` runs `tofu plan -lock=false` of `infra/aws`
on pull requests of this repository that touch `infra/aws/` (or the two AWS
workflows), as `ed-arch-plan`; it is skipped until `AWS_PLAN_ROLE_ARN` is
set.

#### Deploying by hand (AWS)

You need `tofu` `1.11.6`, the `aws` CLI, and credentials allowed to manage the
account, after the bootstrap has created the bucket. Both roots keep their state
in it (`backend "s3"`, with S3 lock files):

1. Pick the region and the state bucket the bootstrap created:
   `export AWS_REGION=<region>` and
   `STATE_BUCKET=ed-arch-tfstate-$(aws sts get-caller-identity --query Account --output text)-$AWS_REGION`.
2. Copy `infra/aws/terraform.tfvars.example` to `infra/aws/terraform.tfvars`
   (ignored by git) and set `account_id` and `region` (neither has a default),
   plus any other variable of `infra/aws/variables.tf` (`network`,
   `rds_postgres`, `alarm_notification_arns`, `log_retention_days`, ...).
3. Review, then create:

```bash
tofu -chdir=infra/aws init -backend-config="bucket=$STATE_BUCKET" -backend-config="region=$AWS_REGION"
tofu -chdir=infra/aws plan -out=ed-arch.tfplan
tofu -chdir=infra/aws apply ed-arch.tfplan
```

4. Check which secrets still lack a value (it fails until step 5 is done):

```bash
REQUIRED_SECRET_ARNS=$(tofu -chdir=infra/aws output -raw required_secret_arns) infra/aws/deploy/verify_secrets.sh
```

5. Add each secret's value, which OpenTofu never sees:
   `printf '%s' "$VALUE" | aws secretsmanager put-secret-value --secret-id identifier_encryption_keyring --secret-string file:///dev/stdin`,
   and the same for `identifier_blind_index_keyring` and `webhook-token--smoke--pixel`
   (see [Secrets to add](#secrets-to-add) for how each value is made).
6. Create the two Postgres users once, with the subnets and security groups
   from the outputs:

```bash
out() { tofu -chdir=infra/aws output -json "$1"; }
NETWORK="awsvpcConfiguration={subnets=$(out task_subnet_ids | tr -d '"[]'),securityGroups=$(out database_task_security_group_ids | tr -d '"[]'),assignPublicIp=$(out task_assign_public_ip | sed 's/true/ENABLED/;s/false/DISABLED/')}"
aws ecs run-task --cluster ed-arch --launch-type FARGATE \
  --task-definition "$(tofu -chdir=infra/aws output -raw db_users_task_definition_arn)" \
  --network-configuration "$NETWORK"
```

7. Push the images, run the migration, then apply the services, with the
   outputs of `base_outputs.sh` in the environment (commit first: the tag must
   name what the images contain; as on Google Cloud, reading the outputs
   into a variable first lets a script run with `set -e` stop when one
   cannot be read):

```bash
outputs=$(infra/aws/deploy/base_outputs.sh)
set -a; eval "$outputs"; set +a
infra/aws/deploy/push_images.sh | tee pushed.txt
digest() { sed -n "s/^$1_digest=//p" pushed.txt; }
VARS="-var account_id=<account id> -var region=$AWS_REGION -var state_bucket=$STATE_BUCKET"
tofu -chdir=infra/aws/migration init -backend-config="bucket=$STATE_BUCKET" -backend-config="region=$AWS_REGION"
tofu -chdir=infra/aws/migration plan $VARS -var image_digest="$(digest migrator)" -out=migration.tfplan
tofu -chdir=infra/aws/migration apply migration.tfplan
TASK_SECURITY_GROUPS=$DATABASE_TASK_SECURITY_GROUPS infra/aws/deploy/run_task.sh \
  "$(tofu -chdir=infra/aws/migration output -raw migrator_task_definition_arn)" migrator
tofu -chdir=infra/aws/services init -backend-config="bucket=$STATE_BUCKET" -backend-config="region=$AWS_REGION"
tofu -chdir=infra/aws/services plan $VARS \
  -var "image_digests={receiver = \"$(digest receiver)\", processor = \"$(digest processor)\", reprocessor = \"$(digest reprocessor)\"}" -out=services.tfplan
tofu -chdir=infra/aws/services apply services.tfplan
```

A state kept locally by an earlier `tofu init` without a backend moves to the
bucket with `tofu -chdir=infra/aws init -migrate-state` and the same
`-backend-config` flags. `tofu validate` needs no state: `tofu init -backend=false` first.

A state of `infra/aws/services` applied before the migration task moved to
`infra/aws/migration` still holds `aws_ecs_task_definition.migrator`; the next
services apply deregisters that revision, and the migration root registers
its own, so nothing has to be moved by hand.

#### Smoke test (AWS)

`tests/deploy/test_smoke_aws.py` follows one receipt to a Postgres row, as the
Google Cloud smoke test does, as the deploy role. It is skipped unless
`SMOKE_MIGRATOR_TASK_DEFINITION` is set, so `python -m pytest` never runs it
by accident. Postgres has no public address on AWS, so its two database steps
run inside the VPC as one-off tasks of the migration task definition
(`run_task.sh`, `python -m migrator.smoke`, as `ed-arch-migrator`, whose user
owns the tables):

1. `migrator.smoke project smoke` creates the project named by
   `SMOKE_TOKEN_SECRET_NAME` (`webhook-token--smoke--pixel`) when it is
   missing, so the processor does not keep the receipt in the queue.
2. The receiver function cannot answer yet (its image has no Lambda Web
   Adapter), so the test runs the receiver's own code in process: the pixel
   `page_view` fixture, with a fresh event id and time, is turned into a
   receipt, stored in DynamoDB and published to the SNS topic by the functions
   of `receiver/main.py`, with `RECEIPT_STORE=dynamodb` and `MESSAGING=aws`.
   Sender authentication is the one receiver step it does not exercise.
3. `migrator.smoke wait-event <receipt_id>` waits up to
   `SMOKE_TIMEOUT_SECONDS` (default 180) for the events row, which the
   processor commits after receiving the message from the queue, and fails
   naming the receipt to look for in `/ecs/ed-arch-processor`.

Step 2 is why the deploy role may `dynamodb:PutItem` on the table and
`sns:Publish` on the topic. Once the receiver image carries the Lambda Web
Adapter, the test posts to `receiver_url` with the smoke token instead, as on
Google Cloud; those two grants are then replaced by
`secretsmanager:GetSecretValue` on the smoke token. By hand, after the
deploy, with the deploy role's credentials and the outputs of step 7:

```bash
export SMOKE_MIGRATOR_TASK_DEFINITION=$(tofu -chdir=infra/aws/migration output -raw migrator_task_definition_arn)
export TASK_SECURITY_GROUPS=$DATABASE_TASK_SECURITY_GROUPS RECEIPT_STORE=dynamodb MESSAGING=aws
python -m pytest tests/deploy/test_smoke_aws.py -v
```

### De Google Cloud para AWS

Cada recurso de `infra/gcp/` e o equivalente que `infra/aws/` cria. A AWS
foi aplicada só em parte numa conta real e nunca foi implantada de ponta a
ponta: o código passa por `tofu fmt`, `tofu validate` e pelos testes
`tofu test`. A linha marcada "sem adaptador"
está declarada e é implantada na AWS, mas não funciona até a imagem do
receiver ser empacotada para o Lambda.

| Papel no ed-arch | Google Cloud (`infra/gcp/`) | AWS (`infra/aws/`) |
|------------------|-----------------------------|--------------------|
| Fila de recibos | tópico Pub/Sub `events` | tópico SNS `events` |
| Entrega ao processor | assinatura Pub/Sub `processer` | fila SQS `processer` assinando o tópico |
| Nova tentativa | política de retry exponencial (10 s a 600 s) | o adaptador SQS do processor muda a visibilidade da mensagem com o mesmo backoff (10 s a 600 s) |
| Mensagens que sempre falham | tópico e assinatura `processer-dead-letter` após 100 entregas, retidas 14 dias | fila SQS `processer-dead-letter` após 100 recebimentos, retidas 14 dias |
| Alertas | duas políticas do Cloud Monitoring: mensagem mais antiga acima de 1 h, mensagem na dead letter | dois alarmes do CloudWatch com os mesmos limites |
| Logs | Cloud Logging, automático | grupos de log do CloudWatch, retenção de `log_retention_days` |
| Recibos brutos | banco Firestore `(default)`, coleção `receipts` | tabela DynamoDB `receipts`, chave `receipt_id` |
| Segredos | Secret Manager: `identifier_encryption_keyring`, `identifier_blind_index_keyring`, `webhook-token--smoke--pixel`; o receiver lê só `webhook-token--*` | Secrets Manager, mesmos nomes; o receiver lê só `webhook-token--*` |
| Identidade de cada serviço | service accounts `ed-arch-receiver`, `ed-arch-processor`, `ed-arch-reprocessor`, `ed-arch-scheduled`, `ed-arch-migrator` e `ed-arch-scheduler` | roles IAM com os mesmos nomes, cada uma confiando só no serviço que a usa (Lambda, tarefas ECS, EventBridge Scheduler) |
| Quem inicia os containers | agentes de serviço do Google, automático | roles de execução `ed-arch-ecs-execution` e `ed-arch-db-users-execution` |
| Busca de recibos por status e idade (reprocessor) | quatro índices compostos do Firestore em `receipts`: `(status, received_at)`, com `project`, com `source` e com os dois; a consulta lê só os campos de que o reprocessor precisa (projeção) | índice secundário global `status-received_at` da tabela com projeção `INCLUDE` só desses campos (nunca o corpo), `Limit` do tamanho da página, `project` e `source` como filtros |
| Paginação do reprocessor | cursor `start_after` em `(received_at, id do documento)`, sem repetir nem pular recibos | cursor próprio em `(received_at, receipt_id)`: uma consulta lê os empatados em `received_at` depois do último id, a seguinte o que vem depois, sem repetir nem pular recibos |
| Checkpoints do reprocessor | documento Firestore `<coleção>-reprocessor/checkpoints`, criado vazio pelo OpenTofu | tabela DynamoDB `<tabela>-reprocessor-checkpoints`, chave `checkpoint_id` |
| Reprocessor rodando | job Cloud Run `ed-arch-reprocessor` com a imagem `reprocessor`, como `ed-arch-reprocessor`, iniciado pelo Cloud Scheduler `ed-arch-reprocessor` a cada 15 min (`reprocessor_schedule`); `REPROCESSOR_*` em `reprocessor_settings` ou por execução com `gcloud run jobs execute --update-env-vars` | tarefa ECS `ed-arch-reprocessor` com a imagem `reprocessor`, como `ed-arch-reprocessor`, iniciada pelo EventBridge Scheduler `ed-arch-reprocessor` a cada 15 min (`reprocessor_schedule_expression`); `REPROCESSOR_*` em `reprocessor_settings` ou por execução com `aws ecs run-task --overrides` |
| Permissões mínimas | papéis customizados e IAM por recurso | políticas IAM inline limitadas a cada ARN |
| Imagens dos serviços | repositório Artifact Registry `ed-arch`, tags imutáveis com o sha curto do commit | repositórios ECR `ed-arch/receiver`, `ed-arch/processor`, `ed-arch/reprocessor` e `ed-arch/migrator`, tags imutáveis com o sha curto do commit, e a função e as tarefas fixadas pelo digest |
| APIs do projeto | `google_project_service` | não existe: os serviços da AWS já vêm ativos |
| Rede | nenhuma: Cloud SQL com IP público e login IAM pelo proxy | VPC mínima (sub-redes públicas para as tarefas, privadas para o Postgres, sem NAT) ou sub-redes existentes; grupos de segurança deixam só o processor e as tarefas de banco chegarem ao Postgres |
| Postgres | módulo `cloud_sql` (Cloud SQL 18), ligado por padrão | módulo `rds_postgres` (RDS 18.6 exato), ligado por padrão |
| Usuário Postgres de cada serviço | usuários IAM do Cloud SQL `ed-arch-processor` e `ed-arch-migrator`, privilégios do processor em `db/grants.py` | usuários `edarch_processor` e `edarch_migrator` com `rds_iam`, criados pela tarefa `ed-arch-db-users`, e o mesmo `db/grants.py`; login sem senha por token IAM do RDS (`DATABASE_AUTH=aws-iam`, `db/engine.py`) |
| Identidade das migrações | service account `ed-arch-migrator`, impersonada pelo deploy | role IAM `ed-arch-migrator` da tarefa ECS `ed-arch-migrator` |
| Execução das migrações | `migrate.sh` no runner, pelo Cloud SQL Auth Proxy | tarefa ECS `ed-arch-migrator` (imagem `migrator/Dockerfile`, raiz `infra/aws/migration`) dentro da VPC, por `run_task.sh`, que falha o deploy se ela não sair com 0 |
| Receiver rodando | serviço Cloud Run `ed-arch-receiver`, público, escala até zero | função Lambda `ed-arch-receiver` com Function URL pública, escala até zero (sem adaptador: a imagem ainda não tem o Lambda Web Adapter) |
| Processor rodando | worker pool Cloud Run `ed-arch-processor`, sempre ligado, com o Cloud SQL Auth Proxy ao lado | serviço ECS Fargate `ed-arch-processor`, sempre ligado, sem load balancer, com token IAM do RDS gerado por `db/engine.py` a cada conexão; o deploy espera o rollout e falha se o circuit breaker voltar atrás |
| Tarefas agendadas | `scheduled_tasks`: job Cloud Run e Cloud Scheduler, como a service account `ed-arch-scheduled` (Pub/Sub Publisher e Firestore somente leitura), vazio por padrão | `scheduled_tasks`: tarefa ECS e EventBridge Scheduler, como a role `ed-arch-scheduled` (SNS Publish e DynamoDB somente leitura, sem Postgres), vazio por padrão |
| Estado do OpenTofu | bucket Cloud Storage `ed-arch-tfstate-<número do projeto>` (`backend "gcs"`), criado por `infra/gcp/bootstrap.sh` | bucket S3 `ed-arch-tfstate-<conta>-<região>` (`backend "s3"`, trava por arquivo `use_lockfile`, sem tabela DynamoDB), criado por `infra/aws/bootstrap.sh` |
| Login do GitHub Actions sem chave | Workload Identity Federation: pool `github`, provider `ed-arch` | provedor OIDC do IAM `token.actions.githubusercontent.com`, audiência `sts.amazonaws.com` |
| Conta do deploy | service accounts `ed-arch-deploy` (deploy) e `ed-arch-plan` (plan em pull requests) | roles IAM `ed-arch-deploy` (branch de deploy ou tag `v*`, pela claim `sub`; uma política inline e três gerenciadas, limitadas pelo nome de cada recurso de `infra/aws`) e `ed-arch-plan` (pull requests, só leitura) |
| Workflow de deploy | `.github/workflows/deploy-gcp.yml` e `plan-gcp.yml` | `deploy-aws.yml` (infra, imagens, migração, serviços e smoke test, os mesmos jobs) e `plan-aws.yml` |
| Smoke test | `tests/deploy/test_smoke_gcp.py`: POST ao receiver, status no Firestore, linha no Postgres pelo proxy | `tests/deploy/test_smoke_aws.py`: o código do receiver roda no runner (grava no DynamoDB e publica no SNS) enquanto a função não responde, e a linha no Postgres é esperada por uma tarefa ECS `migrator.smoke` dentro da VPC |
| Limite das identidades dos serviços | não há equivalente: cada service account recebe só os papéis que precisa | policy gerenciada `ed-arch-workload-boundary`, permissions boundary de toda role criada por `infra/aws`, com uma declaração por role (`aws:PrincipalArn`), criada por `infra/aws/bootstrap.sh` (a role de deploy não a altera) |
| Variáveis do repositório no GitHub | `GCP_PROJECT_ID`, `GCP_REGION`, `GCP_WORKLOAD_IDENTITY_PROVIDER`, `GCP_DEPLOY_SERVICE_ACCOUNT`, `GCP_PLAN_SERVICE_ACCOUNT`, `GCP_STATE_BUCKET`, impressas pelo bootstrap | `AWS_ACCOUNT_ID`, `AWS_REGION`, `AWS_DEPLOY_ROLE_ARN`, `AWS_PLAN_ROLE_ARN`, `AWS_STATE_BUCKET`, impressas pelo bootstrap |
