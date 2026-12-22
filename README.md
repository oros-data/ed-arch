# ed-arch

ed-arch is a reference architecture for event-driven data ingestion on Google
Cloud and AWS. It receives events from tracking pixels and webhooks over HTTP,
keeps every raw request, queues it, and normalizes it into events, users and
identifiers in Postgres. The same Python code runs on either cloud, chosen by
environment variables, and runs locally on emulators with Docker Compose.

It is for data and analytics engineers who collect first-party events and want
a tested starting point: services, database schema and migrations,
infrastructure as code for both clouds, deploy workflows and a test suite. It
is a template to fork and adapt, not a hosted service.

## Architecture

```mermaid
flowchart TD
    sender["Pixel or webhook sender"] -->|"POST /project/source<br/>with a sender token"| receiver
    receiver -->|"raw receipt"| receipts[("Receipt store<br/>Firestore or DynamoDB")]
    receiver -->|"receipt message"| queue[["Queue<br/>Pub/Sub or SNS and SQS"]]
    queue --> processor
    processor -->|"events, users, identifiers"| postgres[("Postgres<br/>Cloud SQL or RDS")]
    processor -->|"marks processed"| receipts
    reprocessor["reprocessor<br/>every 15 minutes"] -->|"reads stuck or failed receipts"| receipts
    reprocessor -->|"publishes them again"| queue
```

| Component | What it does | Runs on Google Cloud | Runs on AWS |
|-----------|--------------|----------------------|-------------|
| `receiver` | authenticates the sender, stores the raw receipt, publishes a message | Cloud Run service | Lambda function |
| `processor` | normalizes each receipt and stores it in Postgres | Cloud Run worker pool | ECS Fargate service |
| `reprocessor` | publishes receipts that never finished again | Cloud Run job | ECS task |
| migrations | Alembic schema in `migrations/` | Cloud SQL | RDS for PostgreSQL |

## Quickstart

You need Docker with Docker Compose v2.

```bash
docker compose up -d --build --wait
curl -X POST http://localhost:8000/demo/pixel \
  -H 'X-Webhook-Token: local-only-demo-pixel-token' \
  -H 'Content-Type: application/json' \
  -d '{"event":"page_view","email":"ana@example.com"}'
docker compose exec postgres psql -U edarch -d edarch -c 'SELECT receipt_id, created_at FROM events'
```

The first command starts the receiver, the processor, Postgres and the
Firestore and Pub/Sub emulators, runs the database migrations and registers a
`demo` project for the `pixel` source. It returns once every service is
healthy. The `curl` answers with a `receipt_id`, and a few seconds later the
query shows one row for it in `events`. The token is a local demo value kept
in `secrets/local`.

To run the AWS side on its emulators as well, add the `aws` profile: its
receiver answers on port 8002.

```bash
docker compose --profile aws up -d --build --wait
```

`docker compose down -v` stops everything and deletes the local data.

## Status

| Where | Status |
|-------|--------|
| Local, Docker Compose | Works on both sides. The stack comes up healthy and a pixel event reaches Postgres through the Google Cloud emulators and through the AWS emulators. |
| Google Cloud | Deployed and smoke-tested end to end with the November 19, 2026 code. |
| AWS | Partly applied to a real account; never deployed end to end. The receiver's Lambda function cannot answer on its URL yet, because the receiver image does not carry the Lambda Web Adapter. |

## Documentation

| Topic | File |
|-------|------|
| The receiver: endpoint, sender authentication, receipt messages, logging, the payload sender | [docs/receiver.md](docs/receiver.md) |
| The processor and normalization | [docs/processor.md](docs/processor.md) |
| The reprocessor | [docs/reprocessor.md](docs/reprocessor.md) |
| The local stack: emulators, Postgres, service readiness, container names | [docs/local-stack.md](docs/local-stack.md) |
| Database: migrations, tables, storing events, identifier keys | [docs/database.md](docs/database.md) |
| Registering a client and issuing its sender token | [docs/clients.md](docs/clients.md) |
| Deploying to Google Cloud and AWS, and the Google Cloud to AWS mapping | [docs/deploy.md](docs/deploy.md) |
| Development: tests, shared code, cloud backends, Python dependencies | [docs/development.md](docs/development.md) |

## Contributing

Pull requests are welcome. Read [CONTRIBUTING.md](CONTRIBUTING.md) first; the
full set of project rules is in [AGENTS.md](AGENTS.md). To report a security
problem, follow [SECURITY.md](SECURITY.md) instead of opening an issue.

## License

ed-arch is released under the [MIT License](LICENSE).
