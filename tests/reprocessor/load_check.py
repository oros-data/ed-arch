"""Reprocess a large backlog on one cloud's emulators and report memory, time, reads and that every receipt was republished once.

Not a pytest test (pytest collects only test_*.py): a check run by hand on
the local stack, to size the job, with the same environment variables as the
emulator tests:

    FIRESTORE_EMULATOR_HOST=localhost:8080 PUBSUB_EMULATOR_HOST=localhost:8085 \
        python tests/reprocessor/load_check.py --cloud gcp --count 100000
    MOTO_ENDPOINT_URL=http://localhost:5050 DYNAMODB_LOCAL_ENDPOINT_URL=http://localhost:8001 \
        python tests/reprocessor/load_check.py --cloud aws --count 100000

It creates a fresh collection or table (with the index of
infra/aws/dynamodb.tf), checkpoint store and topic, writes count failed
receipts straight to the store (groups of --ties receipts share one
received_at, to exercise the paging over ties), then runs the job as a
scheduled run would, with the default page size and REPROCESSOR_MAX_COUNT
per run and pacing off, until a run ends with stopped=done. Each run starts
from the checkpoint the one before left. It reports per run the receipts
republished, the list queries, the seconds and the peak of memory the
Python allocations of the run reached (tracemalloc), and at the end the
peak resident memory of the whole process, seeding included; then it reads every receipt
back and fails unless each one is received with republish_count 1 and the
publishes equal count. On AWS the receipts live in DynamoDB Local and the
topic in moto. The resources are deleted at the end.
"""

import argparse
import dataclasses
import os
import resource
import sys
import time
import tracemalloc
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DEDUP_KEY = "ab" * 32
FIRST_RECEIVED_AT = datetime(2026, 11, 1, tzinfo=UTC)


def receipt_fields(index: int, ties: int) -> dict:
    """Return the fields of the index-th failed receipt; ties consecutive receipts share one received_at."""
    return {
        "receipt_id": str(uuid.uuid4()),
        "project": "acme",
        "source": "pixel",
        "received_at": FIRST_RECEIVED_AT + timedelta(milliseconds=index // ties),
        "body": '{"event":"page_view","padding":"%s"}' % ("x" * 2000),
        "dedup_key": DEDUP_KEY,
        "status": "failed",
        "error_type": "DataError",
        "error_message": "load check",
        "failed_at": FIRST_RECEIVED_AT,
    }


def gcp_backend(name: str):
    """Return (receipts, publisher, checkpoints, seed, read_all, cleanup) on the Firestore and Pub/Sub emulators."""
    from google.cloud import firestore, pubsub_v1

    from cloud.gcp.messaging import pubsub_publisher
    from cloud.gcp.receipts import firestore_receipt_store
    from reprocessor.checkpoints import firestore_checkpoint_store

    project = os.environ.get("PUBSUB_PROJECT_ID", "local-project")
    admin = pubsub_v1.PublisherClient()
    topic = admin.topic_path(project, name)
    admin.create_topic(name=topic)
    environ = {**os.environ, "FIRESTORE_COLLECTION": name}
    client = firestore.Client(project=os.environ.get("FIRESTORE_PROJECT_ID", "demo-edarch"))

    def seed(count: int, ties: int) -> None:
        """Write count receipts with a bulk writer."""
        writer = client.bulk_writer()
        for index in range(count):
            fields = receipt_fields(index, ties)
            writer.create(client.collection(name).document(fields["receipt_id"]), fields)
        writer.close()

    def read_all():
        """Yield (status, republish_count) of every receipt."""
        for snapshot in client.collection(name).select(["status", "republish_count"]).stream():
            fields = snapshot.to_dict()
            yield fields.get("status"), fields.get("republish_count", 0)

    def cleanup() -> None:
        """Delete the topic, the receipts and the checkpoint document."""
        admin.delete_topic(topic=topic)
        client.recursive_delete(client.collection(name))
        client.recursive_delete(client.collection(f"{name}-reprocessor"))

    return (
        firestore_receipt_store(environ),
        pubsub_publisher({"PUBSUB_PROJECT_ID": project, "PUBSUB_TOPIC": name}),
        firestore_checkpoint_store(environ),
        seed,
        read_all,
        cleanup,
    )


def aws_backend(name: str):
    """Return (receipts, publisher, checkpoints, seed, read_all, cleanup) on DynamoDB Local and moto."""
    from aws_emulators import COMPOSE_REGION, LOCAL_CREDENTIALS, adapter_environ, admin_client
    from cloud.aws.messaging import sns_publisher
    from cloud.aws.receipts import dynamodb_receipt_store, encode
    from receipt_index import INDEX_ATTRIBUTES
    from reprocessor.checkpoints import dynamodb_checkpoint_store

    os.environ.update(LOCAL_CREDENTIALS)
    os.environ.setdefault("AWS_REGION", COMPOSE_REGION)
    tables = os.environ["DYNAMODB_LOCAL_ENDPOINT_URL"]
    moto = os.environ["MOTO_ENDPOINT_URL"]
    dynamodb, sns = admin_client("dynamodb", tables), admin_client("sns", moto)
    dynamodb.create_table(
        TableName=name,
        KeySchema=[{"AttributeName": "receipt_id", "KeyType": "HASH"}],
        AttributeDefinitions=[
            {"AttributeName": field, "AttributeType": "S"} for field in ("receipt_id", "status", "received_at")
        ],
        GlobalSecondaryIndexes=[
            {
                "IndexName": "status-received_at",
                "KeySchema": [
                    {"AttributeName": "status", "KeyType": "HASH"},
                    {"AttributeName": "received_at", "KeyType": "RANGE"},
                ],
                "Projection": {"ProjectionType": "INCLUDE", "NonKeyAttributes": INDEX_ATTRIBUTES},
            }
        ],
        BillingMode="PAY_PER_REQUEST",
    )
    dynamodb.create_table(
        TableName=f"{name}-reprocessor-checkpoints",
        KeySchema=[{"AttributeName": "checkpoint_id", "KeyType": "HASH"}],
        AttributeDefinitions=[{"AttributeName": "checkpoint_id", "AttributeType": "S"}],
        BillingMode="PAY_PER_REQUEST",
    )
    topic_arn = sns.create_topic(Name=name)["TopicArn"]
    store_environ = adapter_environ(tables, DYNAMODB_TABLE=name)
    publish_environ = adapter_environ(moto, SNS_TOPIC_ARN=topic_arn)

    def seed(count: int, ties: int) -> None:
        """Write count receipts in batches of 25, as the receiver's create writes them."""
        batch = []
        for index in range(count):
            batch.append({"PutRequest": {"Item": {**encode(receipt_fields(index, ties)), "store_version": {"N": "1"}}}})
            if len(batch) == 25 or index == count - 1:
                pending = {name: batch}
                while pending:
                    pending = dynamodb.batch_write_item(RequestItems=pending).get("UnprocessedItems") or None
                batch = []

    def read_all():
        """Yield (status, republish_count) of every receipt."""
        for page in dynamodb.get_paginator("scan").paginate(
            TableName=name, ProjectionExpression="#s, republish_count", ExpressionAttributeNames={"#s": "status"}
        ):
            for item in page["Items"]:
                yield item["status"]["S"], int(item.get("republish_count", {"N": "0"})["N"])

    def cleanup() -> None:
        """Delete the tables and the topic."""
        dynamodb.delete_table(TableName=name)
        dynamodb.delete_table(TableName=f"{name}-reprocessor-checkpoints")
        sns.delete_topic(TopicArn=topic_arn)

    return (
        dynamodb_receipt_store(store_environ),
        sns_publisher(publish_environ),
        dynamodb_checkpoint_store(store_environ),
        seed,
        read_all,
        cleanup,
    )


def main() -> int:
    """Seed, reprocess run after run until done, verify and print the report; return 0 when every receipt was republished once."""
    sys.path[:0] = [str(ROOT), str(ROOT / "tests" / "support")]
    from lib.messaging import Publisher
    from reprocessor import republish

    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--cloud", choices=["gcp", "aws"], required=True)
    parser.add_argument("--count", type=int, default=100000)
    parser.add_argument("--ties", type=int, default=7)
    parser.add_argument("--max-count", type=int, default=int(republish.DEFAULTS["REPROCESSOR_MAX_COUNT"]))
    parser.add_argument("--page-size", type=int, default=int(republish.DEFAULTS["REPROCESSOR_PAGE_SIZE"]))
    arguments = parser.parse_args()
    name = f"load-{uuid.uuid4().hex[:12]}"
    receipts, publisher, checkpoints, seed, read_all, cleanup = (gcp_backend if arguments.cloud == "gcp" else aws_backend)(name)
    try:
        started = time.monotonic()
        seed(arguments.count, arguments.ties)
        print(f"seeded count={arguments.count} ties={arguments.ties} seconds={time.monotonic() - started:.1f}", flush=True)
        counters = {"queries": 0, "listed": 0, "publishes": 0}

        def list_receipts(query):
            """Count the query and the receipts it returns."""
            page = receipts.list_receipts(query)
            counters["queries"] += 1
            counters["listed"] += len(page)
            return page

        async def publish(data: bytes) -> str:
            """Count the publish and publish."""
            counters["publishes"] += 1
            return await publisher.publish(data)

        counted_store = dataclasses.replace(receipts, list_receipts=list_receipts)
        counted_publisher = Publisher(publish=publish, topic=publisher.topic, check=publisher.check)
        settings = dataclasses.replace(
            republish.load_settings({}),
            statuses=("failed",),
            max_count=arguments.max_count,
            page_size=arguments.page_size,
            max_per_second=0,
            max_seconds=0,
        )
        total_seconds, peak = 0.0, 0
        for number in range(1, arguments.count // arguments.max_count + 3):
            before = dict(counters)
            run, close = republish.run_publishes()
            tracemalloc.start()
            run_started = time.monotonic()
            try:
                summary = republish.reprocess(counted_store, counted_publisher, checkpoints, settings, f"load-{number}", run)
            finally:
                seconds = time.monotonic() - run_started
                run_peak = tracemalloc.get_traced_memory()[1]
                tracemalloc.stop()
                close()
            total_seconds += seconds
            peak = max(peak, run_peak)
            print(
                f"run={number} stopped={summary.stopped} exit_code={summary.exit_code} "
                f"republished={summary.outcomes['republished']} queries={counters['queries'] - before['queries']} "
                f"listed={counters['listed'] - before['listed']} seconds={seconds:.1f} peak_mib={run_peak / 2**20:.2f}",
                flush=True,
            )
            if summary.exit_code or summary.stopped == "done":
                break
        statuses: dict[tuple, int] = {}
        for status, count in read_all():
            statuses[(status, count)] = statuses.get((status, count), 0) + 1
        once = statuses.get(("received", 1), 0) == arguments.count and len(statuses) == 1
        print(
            f"cloud={arguments.cloud} receipts={arguments.count} runs={number} seconds={total_seconds:.1f} "
            f"receipts_per_second={arguments.count / total_seconds:.0f} peak_mib={peak / 2**20:.2f} "
            f"process_peak_rss_mib={resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024:.0f} "
            f"queries={counters['queries']} listed={counters['listed']} publishes={counters['publishes']} "
            f"by_status_and_republish_count={sorted(statuses.items())} each_republished_once={once and counters['publishes'] == arguments.count}",
            flush=True,
        )
        return 0 if once and counters["publishes"] == arguments.count else 1
    finally:
        cleanup()


if __name__ == "__main__":
    sys.exit(main())
