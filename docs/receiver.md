# Receiver and payload sender

## Receiver

The `receiver` service is a FastAPI app that stores every event it receives in
Firestore. `POST /{project}/{source}` takes a JSON body and writes one
append-only document per request to the `receipts` collection, publishes one
message announcing it on Pub/Sub (see [Receipt messages](#receipt-messages)), then answers `200`
with the `receipt_id` and `dedup_key`. Only authenticated senders are accepted
(see [Sender authentication](#sender-authentication)). It also exposes `GET /health`, which touches
neither Firestore, Pub/Sub nor the secret store and needs no token.

```bash
docker compose up -d --build receiver
curl -i -X POST http://localhost:8000/demo/pixel \
  -H 'X-Webhook-Token: local-only-demo-pixel-token' -d '{"a":1}'
```

| Answer | When |
|--------|------|
| `200`  | the receipt was written to Firestore, whether or not the Pub/Sub publish succeeded |
| `400`  | the body is not UTF-8 JSON, or cannot be canonicalized (lone surrogates, too-deep nesting, over-long integers) |
| `401`  | the `X-Webhook-Token` header is missing or wrong, or the project and source have no token secret |
| `404`  | the path does not have exactly two parts |
| `413`  | the body is larger than 393216 bytes (384 KiB, `MAX_BODY_BYTES` in `receiver/main.py`) |
| `422`  | `project` or `source` is not a slug (`^[a-z0-9]+(?:[-_][a-z0-9]+)*$`, at most 64 characters) |
| `503`  | the secret store could not be read, or the Firestore write failed or did not finish within `FIRESTORE_TIMEOUT_SECONDS` |

The receiver has no database access: a project and source are known when the
secret store holds a token secret for them, and nothing else is checked. Each document has the
`receipt_id` as its id and these fields:

| Field         | Value |
|---------------|-------|
| `receipt_id`  | random UUID, also the document id |
| `project`     | first path part |
| `source`      | second path part |
| `received_at` | Firestore timestamp, UTC |
| `body`        | the raw request body, as text |
| `dedup_key`   | sha256 of `project`, `source` and the canonical JSON body (sorted keys, no whitespace), joined by newlines |
| `status`      | `received`; the processor sets `processed` or `failed`, the reprocessor moves a receipt it republishes back to `received` and one it gives up on to `dead` (see [Reprocessor](reprocessor.md#reprocessor)) |

Identical bodies (same keys and values, in any order) sent to the same project
and source share a `dedup_key` but still get separate receipts; the key never
uses `event_id` or any timestamp.

Body size: a body over 384 KiB answers `413` on every cloud, after the token
check and before it is parsed or stored. The limit comes from the smallest
record a receipt store accepts: a DynamoDB item holds at most 400 KB, names
and values of every attribute included, while a Firestore document holds
1 MiB. 384 KiB leaves room for the other fields and every field a mark adds,
which `tests/receiver/test_main.py` checks, so a body is accepted or refused
the same way whichever cloud runs the receiver. It gives up bodies between
384 KiB and 1 MiB that Firestore alone could keep. A declared `Content-Length`
over the limit is refused without reading the body, and a body sent without
one is read only up to the limit. The refusal is logged as a `WARNING` with
`reason=body_too_large`, the size and the limit, never the body.

Settings (environment): `FIRESTORE_EMULATOR_HOST` (compose sets it to
`firestore:8080`, override with `RECEIVER_FIRESTORE_EMULATOR_HOST`),
`FIRESTORE_PROJECT_ID` (`demo-edarch`, shared with the emulator),
`FIRESTORE_COLLECTION` (`receipts`) and `FIRESTORE_TIMEOUT_SECONDS` (`5`);
`PUBSUB_EMULATOR_HOST` (compose sets it to `pubsub:8085`, override with
`RECEIVER_PUBSUB_EMULATOR_HOST`), `PUBSUB_PROJECT_ID` (`local-project`),
`PUBSUB_TOPIC` (`events`) and `PUBSUB_PUBLISH_TIMEOUT_SECONDS` (`5`). Compose
starts the receiver only once Firestore and Pub/Sub are healthy. The
host port defaults to 8000 (8080 is taken by Firestore); override it with
`RECEIVER_PORT`, for example `RECEIVER_PORT=9000 docker compose up -d --build receiver`.

The receipt store and the messaging backend sit behind interfaces (see
[Cloud backends](development.md#cloud-backends)): `RECEIPT_STORE` (default `firestore`, or `dynamodb`)
chooses where receipts are written and `MESSAGING` (default `pubsub`, or
`aws`, which publishes to SNS and consumes from SQS) how they are announced; the AWS settings are in
[Cloud backends](development.md#cloud-backends) and the compose `aws` profile runs them locally (see "AWS
(emulators)"). An empty or unknown value, or an invalid
setting of the chosen backend such as a timeout that is not a number, stops
the receiver at startup with a `CRITICAL` line naming it. Log lines name the
backend: a failed write logs `receipt store write failed` with what to check
for the chosen store, and a failed publish `receipt publish failed`.

Secret store settings: `SECRET_STORE` (no default: `file`,
`gcp-secret-manager` or `aws-secrets-manager`), `SECRETS_DIR` for `file`
(compose mounts `RECEIVER_SECRETS_DIR`, default `./secrets/local`, read-only
at `/run/secrets/edarch`), `SECRET_MANAGER_PROJECT_ID` for
`gcp-secret-manager`, `AWS_REGION` (and the endpoint overrides of "Cloud
backends") for `aws-secrets-manager`, `SECRET_STORE_TIMEOUT_SECONDS` (`5`) and
`SECRET_CACHE_SECONDS` (`60`). On AWS the secret is the Secrets Manager secret
of the same name, read in its `AWSCURRENT` stage; a secret that does not exist,
has no value yet or is scheduled for deletion is a missing secret (`401`), and
any other error, such as access denied, a store error (`503`). A
missing or wrong store setting stops the receiver at startup with a
`CRITICAL` line naming it.

Read the stored receipts back from the emulator:

```bash
curl 'localhost:8080/v1/projects/demo-edarch/databases/(default)/documents/receipts'
```

### Sender authentication

Every `POST /{project}/{source}` must carry the sender token of that project
and source in the `X-Webhook-Token` header. The receiver checks it before
reading the body, so a rejected request is answered `401` without touching
Firestore or Pub/Sub, and the same `401` body is returned whether the token is
missing, wrong, or the project and source are unknown, so callers cannot probe
which projects exist. The reason is only in the receiver log.

The accepted tokens are the non-empty lines of the secret
`webhook-token--<project>--<source>` (slugs never contain `--`, so the id
names exactly one pair). Several lines allow rotation without downtime: add
the new token as a second line, switch the sender, then remove the old line.
Tokens are compared in constant time over their sha256 digests. Answers from
the store, including "no such secret", are cached for `SECRET_CACHE_SECONDS`,
so a created, rotated or removed token takes effect within that time and
unknown project and source pairs cannot turn into one store call per request.

Why a shared token header and not an HMAC signature of the body: the senders
this receiver serves are form builders, checkout and CRM platforms and
automation tools. Most of them let a webhook carry a fixed custom header but
cannot compute a signature, and the ones that do sign (Stripe, Shopify,
Typeform, Meta, HubSpot, ...) each use their own header, encoding and signed
material, so one generic HMAC scheme would match none of them as they are.
A static token gives up what a signature adds: it does not bind the body and
does not prevent replay, and it must be kept secret on the sender side.
Platform signatures can be added later as per-source checks on top of it.
Platforms that can only be given a URL (no custom header) cannot send the
token yet; putting it in the query string would expose it in access and load
balancer logs, which is why it is not accepted there. A token used by browser
code (the pixel) is visible to anyone who loads the page: it identifies the
source but does not authenticate the sender.

The store is read through `lib/secret_store.py` (see [Shared code: `lib/`](development.md#shared-code-lib)):
locally a directory with one file per secret, in production Secret Manager.
Docker compose mounts `secrets/local/`, which holds the local-only token of
`demo/pixel` used by the payload sender and the examples; register another
pair with `python -m ops.create_client ... --secret-store file --secrets-dir
secrets/local` (see "Registering a client"), which writes the file
`webhook-token--<project>--<source>` there (the cache may take
`SECRET_CACHE_SECONDS` to see it). The naming and format of these secrets are
in `lib/sender_tokens.py`, shared by the receiver and that command.

### Receipt messages

After Firestore confirmed the write, the receiver publishes one message to
`PUBSUB_TOPIC` for the processing service. Its data is compact UTF-8 JSON
built by `lib/messages.py`, the contract the receiver and its consumers share:

```json
{"dedup_key":"f5b4...","project":"acme","received_at":"2026-10-30T00:01:32.641000+00:00","receipt_id":"d50a...","request_id":"d899...","schema_version":1,"source":"pixel"}
```

| Field            | Value |
|------------------|-------|
| `schema_version` | `1`; a consumer refuses any other version |
| `receipt_id`     | the Firestore document id |
| `project`, `source`, `dedup_key` | as stored in the receipt |
| `received_at`    | the receipt's `received_at`, ISO 8601 in UTC |
| `request_id`     | the request that stored the receipt, for log correlation |

The message carries identifiers only, never the body: personal data stays in
Firestore, and a consumer reads the body from the receipt named by
`receipt_id`. Producers call `build_receipt_message(...)`; consumers call
`parse_receipt_message(data)`, which returns the fields (with `received_at` as
a UTC `datetime`) or raises `ValueError` naming what is wrong (not JSON, wrong
`schema_version`, missing or empty field, non-UTC timestamp). Unknown fields
are ignored, so adding a field keeps version `1`; removing or changing one
needs a new version.

Failure policy: Firestore is the commitment. Once the write is confirmed the
answer is `200` even if the publish fails or does not finish within
`PUBSUB_PUBLISH_TIMEOUT_SECONDS`; the failure is logged as an `ERROR` with the
identifiers and the receipt stays in Firestore with status `received`, so the
reprocessor republishes it once it is older than its minimum age (see
[Reprocessor](reprocessor.md#reprocessor)). A publish that timed out
may still have been delivered, so consumers must tolerate a repeated
`receipt_id`. A failed Firestore write answers `503` and publishes nothing.

### Logging

The container runs `receiver/serve.py`, which calls
`lib.logs.configure_logging("receiver")` once (see [Shared code: `lib/`](development.md#shared-code-lib)) and
starts uvicorn. Every line goes to stderr as UTC timestamp, level, logger name
(the module path, `main` for the receiver) and message, with identifiers
written as `key=value`, then `service` and the request's `request_id` last:

```text
2026-10-30T00:01:32.641Z INFO main receipt stored receipt_id=d50a... project=acme source=pixel dedup_key=f5b4... body_bytes=1214 service=receiver request_id=d899...
2026-10-30T00:01:32.702Z INFO main receipt published receipt_id=d50a... project=acme source=pixel message_id=4 topic=events service=receiver request_id=d899...
2026-10-29T23:31:14.872Z WARNING main rejected request, body must be valid UTF-8 JSON: status=400 reason=invalid_json project=acme source=pixel body_bytes=4 error=JSONDecodeError service=receiver request_id=606f...
2026-10-30T00:01:39.086Z ERROR main firestore write failed, receipt not stored, answered 503: check that Firestore is reachable at ... receipt_id=1676... project=acme source=pixel collection=receipts error=TimeoutError service=receiver request_id=ef34...
2026-10-30T00:02:10.415Z ERROR main pubsub publish failed, receipt kept in Firestore with status received for a later republish, answered 200: check that Pub/Sub is reachable at ... receipt_id=9c1e... project=acme source=pixel dedup_key=f5b4... error=TimeoutError service=receiver request_id=a7d2...
```

Each request gets a `request_id`: the incoming `X-Request-ID` header when it is
1 to 128 characters of letters, digits, `.`, `_` or `-`, otherwise a fresh one.
It is returned in the `X-Request-ID` response header and printed on every line
logged while the request runs (`request_id=-` outside a request, including
uvicorn's access lines). A stored receipt logs a `receipt stored` and a
`receipt published` `INFO` line, a 400 or 422 a `WARNING` with its `reason`
(`invalid_json`, `not_canonicalizable`, `invalid_slug`), a 413 a `WARNING`
with `reason=body_too_large`, a 401 a `WARNING`
with `reason=missing_token`, `invalid_token` or `unknown_sender`, and a failed
secret store read, Firestore write or Pub/Sub publish an `ERROR` with the
traceback. Bodies are never logged, only their size, and tokens never are. `GET /health` access lines are
dropped so the healthcheck does not flood the output; every other request keeps
its access line.

`LOG_LEVEL` (`DEBUG`, `INFO`, `WARNING`, `ERROR`, `CRITICAL`; default `INFO`)
sets the level; compose passes it through. Follow one request or receipt with
grep:

```bash
docker logs receiver 2>&1 | grep request_id=d899
docker logs receiver 2>&1 | grep -E 'WARNING|ERROR'
LOG_LEVEL=DEBUG docker compose up -d receiver
```

The AWS SDK and its HTTP client (`botocore`, `boto3`, `s3transfer`,
`urllib3`) log at `WARNING` and above only, whatever `LOG_LEVEL` says
(`lib.logs.QUIET_LOGGERS`): their `INFO` lines, such as `Found credentials in
environment variables`, carry no identifier of the request they serve, and
their `DEBUG` lines carry request payloads.

## Receiver payload sender

`tests/receiver/send_payloads.py` POSTs every
`tests/receiver/payloads/<platform>/<event>.json` to
`<url>/<project>/<platform>` (the platform directory is the source) and prints
one `project platform event status receipt_id=... request_id=... PASS|FAIL`
line per payload, with `-` when the response has no receipt_id or request_id;
grep the receiver log for either id to find the matching line. It uses only
the Python standard library and exits non-zero if any payload fails.
Each request sends the token from `--token`, else `$RECEIVER_TOKEN`, else the
first line of `secrets/local/webhook-token--<project>--<platform>`, so the
defaults work against the compose receiver.

```bash
python tests/receiver/send_payloads.py
python tests/receiver/send_payloads.py --url http://localhost:8000 --project acme
python tests/receiver/send_payloads.py --platform pixel --event page_view
RECEIVER_URL=http://host:8000 RECEIVER_PROJECT=acme python tests/receiver/send_payloads.py
```

The base URL is `--url`, else `$RECEIVER_URL`, else `http://localhost:8000`.
The project is `--project`, else `$RECEIVER_PROJECT`, else `demo`.
