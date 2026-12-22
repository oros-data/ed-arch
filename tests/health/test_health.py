"""Health tests against the running compose stack.

Each test calls a real service: the receiver, the Firestore and Pub/Sub
emulators over HTTP, and Postgres with SELECT 1; with the aws profile up
(`docker compose --profile aws up -d --build --wait`), also the AWS receiver
and the moto and DynamoDB Local emulators, through boto3 for the resources
moto/bootstrap.py creates. A test is skipped, with the unreachable service
named, when the stack is not up. Ports follow the same environment variables
and defaults as docker-compose.yml.
"""

import json
import os
import urllib.error
import urllib.request

import boto3
import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import OperationalError

from db.settings import database_url

HOST = "127.0.0.1"


def port(name, default):
    """Return a published service port from the environment or its compose default."""
    return os.environ.get(name) or default


def http_status(url):
    """GET the URL and return the HTTP status, skipping the test if nothing listens."""
    try:
        with urllib.request.urlopen(url, timeout=5) as response:
            return response.status
    except urllib.error.HTTPError as error:
        return error.code
    except (urllib.error.URLError, OSError) as error:
        pytest.skip(f"service unreachable at {url}: {error}; run `docker compose up -d --build --wait`")


def test_receiver_health():
    """The receiver answers 200 on /health."""
    assert http_status(f"http://{HOST}:{port('RECEIVER_PORT', '8000')}/health") == 200


def test_firestore_emulator_responds():
    """The Firestore emulator answers 200 on its root URL."""
    assert http_status(f"http://{HOST}:{port('FIRESTORE_PORT', '8080')}/") == 200


def pubsub_resource(kind, name):
    """GET a Pub/Sub emulator topic or subscription and return its JSON, skipping if the emulator is down."""
    project = port("PUBSUB_PROJECT_ID", "local-project")
    url = f"http://{HOST}:{port('PUBSUB_PORT', '8085')}/v1/projects/{project}/{kind}/{name}"
    assert http_status(url) == 200, url
    with urllib.request.urlopen(url, timeout=5) as response:
        return json.load(response)


def test_pubsub_emulator_has_topic_and_subscription_with_retry_policy():
    """pubsub/entrypoint.sh created the topic and the subscription on it with the configured retry policy."""
    project = port("PUBSUB_PROJECT_ID", "local-project")
    topic = port("PUBSUB_TOPIC", "events")
    pubsub_resource("topics", topic)
    subscription = pubsub_resource("subscriptions", port("PUBSUB_SUBSCRIPTION", "processer"))
    assert subscription["topic"] == f"projects/{project}/topics/{topic}"
    assert subscription["retryPolicy"] == {
        "minimumBackoff": f"{port('PUBSUB_RETRY_MIN_BACKOFF_SECONDS', '10')}s",
        "maximumBackoff": f"{port('PUBSUB_RETRY_MAX_BACKOFF_SECONDS', '600')}s",
    }


def test_postgres_select_one():
    """Postgres accepts a connection and answers SELECT 1."""
    engine = create_engine(
        database_url(), connect_args={"options": "-c timezone=UTC", "connect_timeout": 5}
    )
    try:
        with engine.connect() as connection:
            assert connection.execute(text("SELECT 1")).scalar() == 1
    except OperationalError as error:
        if "FATAL" in str(error.orig):
            raise
        pytest.skip(f"postgres unreachable: {error}; run `docker compose up -d --build --wait`")
    finally:
        engine.dispose()


def test_receiver_aws_health():
    """The receiver of the aws profile answers 200 on /health."""
    assert http_status(f"http://{HOST}:{port('RECEIVER_AWS_PORT', '8002')}/health") == 200


def aws_client(service, port_name, default_port):
    """Return a boto3 client of the emulator on a published port, skipping when it does not answer."""
    endpoint = f"http://{HOST}:{port(port_name, default_port)}"
    http_status(endpoint + "/")
    return boto3.client(
        service,
        region_name=port("AWS_REGION", "us-east-1"),
        endpoint_url=endpoint,
        aws_access_key_id="localonly",
        aws_secret_access_key="localonly",
    )


def test_dynamodb_local_has_the_receipts_table():
    """moto/bootstrap.py created the receipts table keyed by receipt_id in DynamoDB Local."""
    dynamodb = aws_client("dynamodb", "DYNAMODB_LOCAL_PORT", "8001")
    table = dynamodb.describe_table(TableName=port("DYNAMODB_TABLE", "receipts"))["Table"]
    assert table["KeySchema"] == [{"AttributeName": "receipt_id", "KeyType": "HASH"}]


def test_moto_has_topic_queue_subscription_and_secrets():
    """moto/bootstrap.py created the topic, the queue subscribed with raw delivery and redriven to its dead-letter queue, and the local secrets."""
    sns = aws_client("sns", "MOTO_PORT", "5050")
    sqs = aws_client("sqs", "MOTO_PORT", "5050")
    secrets = aws_client("secretsmanager", "MOTO_PORT", "5050")
    queue_url = sqs.get_queue_url(QueueName=port("SQS_QUEUE", "processer"))["QueueUrl"]
    attributes = sqs.get_queue_attributes(QueueUrl=queue_url, AttributeNames=["All"])["Attributes"]
    assert attributes["VisibilityTimeout"] == port("SQS_VISIBILITY_TIMEOUT_SECONDS", "30")
    dead_letter_url = sqs.get_queue_url(QueueName=port("SQS_DEAD_LETTER_QUEUE", "processer-dead-letter"))["QueueUrl"]
    dead_letter_arn = sqs.get_queue_attributes(QueueUrl=dead_letter_url, AttributeNames=["QueueArn"])[
        "Attributes"
    ]["QueueArn"]
    assert json.loads(attributes["RedrivePolicy"]) == {
        "deadLetterTargetArn": dead_letter_arn,
        "maxReceiveCount": int(port("SQS_MAX_RECEIVE_COUNT", "100")),
    }
    topic = next(
        entry["TopicArn"]
        for entry in sns.list_topics()["Topics"]
        if entry["TopicArn"].endswith(":" + port("SNS_TOPIC", "events"))
    )
    [subscription] = [
        entry
        for entry in sns.list_subscriptions_by_topic(TopicArn=topic)["Subscriptions"]
        if entry["Endpoint"] == attributes["QueueArn"]
    ]
    raw = sns.get_subscription_attributes(SubscriptionArn=subscription["SubscriptionArn"])
    assert raw["Attributes"]["RawMessageDelivery"] == "true"
    names = {entry["Name"] for entry in secrets.list_secrets()["SecretList"]}
    assert {
        "identifier_encryption_keyring",
        "identifier_blind_index_keyring",
        "webhook-token--demo--pixel",
    } <= names
