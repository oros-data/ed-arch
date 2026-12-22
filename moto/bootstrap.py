"""Create, or check, the local AWS resources of the compose aws profile, the role pubsub/entrypoint.sh plays for Pub/Sub.

Run inside the moto container by moto/entrypoint.sh once the emulator answers,
with the image's own boto3. It creates, mirroring infra/aws/:

- the receipts table DYNAMODB_TABLE, keyed by receipt_id, on demand (in
  DynamoDB Local when AWS_ENDPOINT_URL_DYNAMODB names it, else in moto), with
  the status-received_at index projecting INDEX_ATTRIBUTES only, as
  infra/aws/dynamodb.tf declares;
- the reprocessor's checkpoint table <DYNAMODB_TABLE>-reprocessor-checkpoints,
  keyed by checkpoint_id, on demand, as infra/aws/dynamodb.tf names it;
- the topic SNS_TOPIC and the queue SQS_QUEUE with the queue attributes of
  infra/aws/messaging.tf (visibility timeout SQS_VISIBILITY_TIMEOUT_SECONDS,
  7 days of retention, 20 second long polling), subscribed to the topic with
  raw message delivery;
- the dead-letter queue SQS_DEAD_LETTER_QUEUE, keeping messages 14 days and
  accepting redrives only from SQS_QUEUE, and the redrive policy of SQS_QUEUE
  that moves a message there after SQS_MAX_RECEIVE_COUNT receives, as
  infra/aws/messaging.tf declares (a high count on purpose: a message nacked
  until its project exists must keep being retried);
- one secret per regular file of each directory in SECRET_DIRS (colon
  separated) whose name is a secret id (lib/secret_store.py: letters, digits,
  "_" and "-"), named after the file and holding its content: the local
  sender tokens and the two local identifier key rings. Other files, such as
  the key ring .json files next to the tokens, are skipped.

Every step is idempotent: an existing table, topic, subscription or secret is
kept, the queue attributes and the redrive policy are applied again and a secret gets the file's
content as its current value. With --check it creates nothing and exits 0
only when every resource exists, which is the compose healthcheck. A failure
is written to stderr naming the step and the setting to check, and exits 1.
Secret values are never written out.
"""

import json
import os
import re
import sys
from pathlib import Path

import boto3
from botocore.exceptions import ClientError

SECRET_ID = re.compile(r"[A-Za-z0-9_-]{1,255}")
RETENTION_SECONDS = "604800"
DEAD_LETTER_RETENTION_SECONDS = "1209600"
RECEIVE_WAIT_SECONDS = "20"
INDEX_ATTRIBUTES = [
    "project",
    "source",
    "dedup_key",
    "error_type",
    "republish_count",
    "republished_at",
    "publish_failure_count",
    "dead_reason",
    "store_version",
]


class SetupError(Exception):
    """A resource could not be created or is missing; its message names what to check."""


def settings() -> dict:
    """Return the resource names and secret directories from the environment, with the compose defaults."""
    return {
        "table": os.environ.get("DYNAMODB_TABLE", "receipts"),
        "checkpoint_table": os.environ.get("DYNAMODB_TABLE", "receipts") + "-reprocessor-checkpoints",
        "topic": os.environ.get("SNS_TOPIC", "events"),
        "queue": os.environ.get("SQS_QUEUE", "processer"),
        "visibility": os.environ.get("SQS_VISIBILITY_TIMEOUT_SECONDS", "30"),
        "dead_letter": os.environ.get("SQS_DEAD_LETTER_QUEUE", "processer-dead-letter"),
        "max_receive_count": os.environ.get("SQS_MAX_RECEIVE_COUNT", "100"),
        "secret_dirs": [
            Path(entry) for entry in os.environ.get("SECRET_DIRS", "").split(":") if entry
        ],
    }


def secret_files(directories: list) -> dict:
    """Return each regular file of the directories by the secret name it gives, its file name."""
    found = {}
    for directory in directories:
        if not directory.is_dir():
            raise SetupError("secret directory %s does not exist; check SECRET_DIRS" % directory)
        for path in sorted(directory.iterdir()):
            if path.is_file() and SECRET_ID.fullmatch(path.name):
                found[path.name] = path
    return found


def create_table(dynamodb, table: str) -> None:
    """Create the on-demand receipts table keyed by receipt_id, with its status-received_at index, unless it exists, and wait until it is active."""
    try:
        dynamodb.create_table(
            TableName=table,
            KeySchema=[{"AttributeName": "receipt_id", "KeyType": "HASH"}],
            AttributeDefinitions=[
                {"AttributeName": name, "AttributeType": "S"}
                for name in ("receipt_id", "status", "received_at")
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
    except ClientError as error:
        if error.response["Error"]["Code"] != "ResourceInUseException":
            raise
    dynamodb.get_waiter("table_exists").wait(TableName=table)


def create_checkpoint_table(dynamodb, table: str) -> None:
    """Create the on-demand checkpoint table keyed by checkpoint_id unless it exists, and wait until it is active."""
    try:
        dynamodb.create_table(
            TableName=table,
            KeySchema=[{"AttributeName": "checkpoint_id", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "checkpoint_id", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
    except ClientError as error:
        if error.response["Error"]["Code"] != "ResourceInUseException":
            raise
    dynamodb.get_waiter("table_exists").wait(TableName=table)


def queue_arn_of(sqs, queue_url: str) -> str:
    """Return the ARN of the queue at queue_url."""
    return sqs.get_queue_attributes(QueueUrl=queue_url, AttributeNames=["QueueArn"])[
        "Attributes"
    ]["QueueArn"]


def redrive_policy(dead_letter_arn: str, max_receive_count: str) -> str:
    """Return the redrive policy that moves a message to the dead-letter queue after max_receive_count receives."""
    return json.dumps(
        {"deadLetterTargetArn": dead_letter_arn, "maxReceiveCount": int(max_receive_count)}
    )


def queue_attributes(visibility: str, dead_letter_arn: str, max_receive_count: str) -> dict:
    """Return the queue attributes infra/aws/messaging.tf sets, the redrive policy included."""
    return {
        "VisibilityTimeout": visibility,
        "MessageRetentionPeriod": RETENTION_SECONDS,
        "ReceiveMessageWaitTimeSeconds": RECEIVE_WAIT_SECONDS,
        "RedrivePolicy": redrive_policy(dead_letter_arn, max_receive_count),
    }


def create_messaging(sns, sqs, config: dict) -> tuple:
    """Create the topic, the dead-letter queue and the queue with its redrive policy, and subscribe the queue with raw delivery once; return the topic ARN and queue URL."""
    topic_arn = sns.create_topic(Name=config["topic"])["TopicArn"]
    dead_letter_url = sqs.create_queue(QueueName=config["dead_letter"])["QueueUrl"]
    dead_letter_arn = queue_arn_of(sqs, dead_letter_url)
    queue_url = sqs.create_queue(QueueName=config["queue"])["QueueUrl"]
    sqs.set_queue_attributes(
        QueueUrl=queue_url,
        Attributes=queue_attributes(config["visibility"], dead_letter_arn, config["max_receive_count"]),
    )
    queue_arn = queue_arn_of(sqs, queue_url)
    sqs.set_queue_attributes(
        QueueUrl=dead_letter_url,
        Attributes={
            "MessageRetentionPeriod": DEAD_LETTER_RETENTION_SECONDS,
            "RedriveAllowPolicy": json.dumps(
                {"redrivePermission": "byQueue", "sourceQueueArns": [queue_arn]}
            ),
        },
    )
    if not subscribed(sns, topic_arn, queue_arn):
        sns.subscribe(
            TopicArn=topic_arn,
            Protocol="sqs",
            Endpoint=queue_arn,
            Attributes={"RawMessageDelivery": "true"},
        )
    return topic_arn, queue_url


def subscribed(sns, topic_arn: str, queue_arn: str) -> bool:
    """Return whether the queue is already subscribed to the topic."""
    pages = sns.get_paginator("list_subscriptions_by_topic").paginate(TopicArn=topic_arn)
    return any(
        subscription["Endpoint"] == queue_arn
        for page in pages
        for subscription in page["Subscriptions"]
    )


def find_topic(sns, topic: str) -> str:
    """Return the ARN of the topic named topic, raising SetupError when there is none."""
    for page in sns.get_paginator("list_topics").paginate():
        for entry in page["Topics"]:
            if entry["TopicArn"].rsplit(":", 1)[-1] == topic:
                return entry["TopicArn"]
    raise SetupError("topic %s does not exist" % topic)


def put_secret(secrets, name: str, path: Path) -> None:
    """Create the secret with the file's content, or make that content its current value when it exists."""
    value = path.read_text()
    try:
        secrets.create_secret(Name=name, SecretString=value)
    except ClientError as error:
        if error.response["Error"]["Code"] != "ResourceExistsException":
            raise
        secrets.put_secret_value(SecretId=name, SecretString=value)


def create(clients: dict, config: dict) -> str:
    """Create every resource and return the ready line."""
    create_table(clients["dynamodb"], config["table"])
    create_checkpoint_table(clients["dynamodb"], config["checkpoint_table"])
    topic_arn, queue_url = create_messaging(clients["sns"], clients["sqs"], config)
    names = secret_files(config["secret_dirs"])
    for name, path in names.items():
        put_secret(clients["secretsmanager"], name, path)
    return "ready: table=%s checkpoint_table=%s topic=%s queue=%s dead_letter_queue=%s max_receive_count=%s secrets=%s" % (
        config["table"],
        config["checkpoint_table"],
        topic_arn,
        queue_url,
        config["dead_letter"],
        config["max_receive_count"],
        ",".join(sorted(names)),
    )


def check(clients: dict, config: dict) -> str:
    """Return the ready line when every resource exists, raising SetupError naming the first missing one."""
    try:
        clients["dynamodb"].describe_table(TableName=config["table"])
        clients["dynamodb"].describe_table(TableName=config["checkpoint_table"])
        topic_arn = find_topic(clients["sns"], config["topic"])
        queue_url = clients["sqs"].get_queue_url(QueueName=config["queue"])["QueueUrl"]
        queue_arn = queue_arn_of(clients["sqs"], queue_url)
        dead_letter_url = clients["sqs"].get_queue_url(QueueName=config["dead_letter"])["QueueUrl"]
        dead_letter_arn = queue_arn_of(clients["sqs"], dead_letter_url)
        redrive = clients["sqs"].get_queue_attributes(
            QueueUrl=queue_url, AttributeNames=["RedrivePolicy"]
        )["Attributes"].get("RedrivePolicy", "{}")
        for name in secret_files(config["secret_dirs"]):
            clients["secretsmanager"].describe_secret(SecretId=name)
    except ClientError as error:
        raise SetupError("a resource is missing (%s)" % error.response["Error"]["Code"]) from error
    if not subscribed(clients["sns"], topic_arn, queue_arn):
        raise SetupError("queue %s is not subscribed to topic %s" % (config["queue"], config["topic"]))
    if json.loads(redrive).get("deadLetterTargetArn") != dead_letter_arn:
        raise SetupError(
            "queue %s has no redrive policy to %s" % (config["queue"], config["dead_letter"])
        )
    return "ready"


def main(argv: list) -> int:
    """Create the resources, or check them with --check; return the exit code."""
    region = os.environ.get("AWS_REGION", "")
    if not region:
        sys.stderr.write("aws setup failed: AWS_REGION is not set; set the emulated region\n")
        return 1
    clients = {
        service: boto3.client(service, region_name=region)
        for service in ("dynamodb", "sns", "sqs", "secretsmanager")
    }
    config = settings()
    try:
        line = (check if "--check" in argv else create)(clients, config)
    except (SetupError, ClientError) as error:
        sys.stderr.write(
            "aws setup failed: %s; check AWS_REGION, the endpoints, DYNAMODB_TABLE, SNS_TOPIC, "
            "SQS_QUEUE, SQS_DEAD_LETTER_QUEUE, SQS_MAX_RECEIVE_COUNT and SECRET_DIRS\n" % error
        )
        return 1
    sys.stdout.write(line + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
