"""Tests for cloud/selection.py: RECEIPT_STORE and MESSAGING choose the adapters, defaults keep Firestore and Pub/Sub, dynamodb and sqs choose AWS."""

import pytest

from cloud import selection
from cloud.aws import messaging as aws_messaging
from cloud.aws import receipts as aws_receipts
from cloud.gcp import messaging, receipts


def test_defaults_choose_firestore_and_pubsub_with_the_compose_names():
    """Unset settings select Firestore and Pub/Sub with the names docker-compose.yml and .env.example use."""
    store = selection.receipt_store_from_environment({})
    publisher = selection.publisher_from_environment({})
    consumer = selection.consumer_from_environment({}, 4, 16)
    assert store.location == "Firestore collection receipts in project demo-edarch"
    assert "FIRESTORE_TIMEOUT_SECONDS=5.0" in store.check
    assert publisher.topic == "projects/local-project/topics/events"
    assert "PUBSUB_PUBLISH_TIMEOUT_SECONDS=5.0" in publisher.check
    assert consumer.queue == "projects/local-project/subscriptions/processer"


def test_explicit_values_choose_the_same_adapters():
    """RECEIPT_STORE=firestore and MESSAGING=pubsub, as compose sets them, select the same adapters."""
    environ = {
        "RECEIPT_STORE": "firestore",
        "MESSAGING": "pubsub",
        "FIRESTORE_PROJECT_ID": "other",
        "FIRESTORE_COLLECTION": "inbox",
        "PUBSUB_PROJECT_ID": "proj",
        "PUBSUB_TOPIC": "t",
        "PUBSUB_SUBSCRIPTION": "s",
    }
    assert selection.receipt_store_from_environment(environ).location == (
        "Firestore collection inbox in project other"
    )
    assert selection.publisher_from_environment(environ).topic == "projects/proj/topics/t"
    assert selection.consumer_from_environment(environ, 1, 1).queue == "projects/proj/subscriptions/s"


def test_aws_values_choose_dynamodb_sns_and_sqs():
    """RECEIPT_STORE=dynamodb and MESSAGING=aws select the AWS adapters with their own settings."""
    environ = {
        "RECEIPT_STORE": "dynamodb",
        "MESSAGING": "aws",
        "AWS_REGION": "test-region-1",
        "DYNAMODB_TABLE": "inbox",
        "SNS_TOPIC_ARN": "arn:aws:sns:test-region-1:000000000000:t",
        "SQS_QUEUE_URL": "https://sqs.example.com/000000000000/q",
    }
    store = selection.receipt_store_from_environment(environ)
    assert store.location == "DynamoDB table inbox in region test-region-1"
    assert "DYNAMODB_TIMEOUT_SECONDS=5.0" in store.check
    publisher = selection.publisher_from_environment(environ)
    assert publisher.topic == environ["SNS_TOPIC_ARN"]
    assert "SNS_PUBLISH_TIMEOUT_SECONDS=5.0" in publisher.check
    assert selection.consumer_from_environment(environ, 1, 1).queue == environ["SQS_QUEUE_URL"]


@pytest.mark.parametrize(
    ("build", "environ", "message"),
    [
        (selection.receipt_store_from_environment, {"RECEIPT_STORE": "dynamodb"}, "AWS_REGION is not set"),
        (
            selection.publisher_from_environment,
            {"MESSAGING": "aws", "AWS_REGION": "test-region-1"},
            "SNS_TOPIC_ARN is not set",
        ),
        (
            lambda environ: selection.consumer_from_environment(environ, 1, 1),
            {"MESSAGING": "aws", "AWS_REGION": "test-region-1"},
            "SQS_QUEUE_URL is not set",
        ),
    ],
)
def test_aws_backends_without_their_required_settings_are_refused(build, environ, message):
    """The AWS backends assume no region, topic or queue: a missing one raises ValueError naming it."""
    with pytest.raises(ValueError, match=message):
        build(environ)


@pytest.mark.parametrize("value", ["", "DynamoDB", "Firestore"])
def test_unknown_receipt_store_is_refused_naming_the_setting(value):
    """An empty or unknown RECEIPT_STORE raises ValueError naming the setting, the choices and the value."""
    with pytest.raises(
        ValueError, match=f"RECEIPT_STORE must be one of firestore, dynamodb, got '{value}'"
    ):
        selection.receipt_store_from_environment({"RECEIPT_STORE": value})


@pytest.mark.parametrize("value", ["", "SQS", "PubSub", "sqs"])
def test_unknown_messaging_is_refused_naming_the_setting(value):
    """An empty or unknown MESSAGING raises ValueError for the publisher and the consumer alike."""
    message = f"MESSAGING must be one of pubsub, aws, got '{value}'"
    with pytest.raises(ValueError, match=message):
        selection.publisher_from_environment({"MESSAGING": value})
    with pytest.raises(ValueError, match=message):
        selection.consumer_from_environment({"MESSAGING": value}, 1, 1)


@pytest.mark.parametrize(
    ("build", "environ", "message"),
    [
        (
            selection.receipt_store_from_environment,
            {"FIRESTORE_TIMEOUT_SECONDS": "soon"},
            "FIRESTORE_TIMEOUT_SECONDS='soon' is not a number",
        ),
        (
            selection.receipt_store_from_environment,
            {"FIRESTORE_TIMEOUT_SECONDS": "-1"},
            "FIRESTORE_TIMEOUT_SECONDS='-1' must be a finite number of at least 0",
        ),
        (
            selection.publisher_from_environment,
            {"PUBSUB_PUBLISH_TIMEOUT_SECONDS": "nan"},
            "PUBSUB_PUBLISH_TIMEOUT_SECONDS='nan' must be a finite number of at least 0",
        ),
    ],
)
def test_invalid_backend_setting_is_refused_naming_it(build, environ, message):
    """An invalid timeout of the chosen backend raises ValueError naming the variable."""
    with pytest.raises(ValueError, match=message):
        build(environ)


def test_building_creates_no_client():
    """Choosing the backends at startup only reads settings; clients are created on first use."""

    def refuse(**kwargs):
        """Fail the test if a client is created."""
        raise AssertionError("client created at build time")

    receipts.firestore_receipt_store({}, async_client_factory=refuse, client_factory=refuse)
    messaging.pubsub_publisher({}, client_factory=refuse)
    messaging.pubsub_consumer({}, 1, 1, client_factory=refuse)


def test_consumer_only_names_the_subscription():
    """The processor builds the subscription path and has nothing that could create or change it."""
    assert not hasattr(messaging, "ensure_subscription")
    assert not hasattr(messaging, "create_subscription")


def test_aws_adapters_never_create_or_change_the_table_topic_or_queue():
    """The AWS adapters call only the data actions infra/aws/iam.tf grants, never one that creates or changes a resource."""
    source = "\n".join(
        module.__loader__.get_source(module.__name__) for module in (aws_messaging, aws_receipts)
    )
    for action in ("create_table", "update_table", "create_topic", "subscribe", "create_queue", "set_queue_attributes"):
        assert f".{action}(" not in source, action
