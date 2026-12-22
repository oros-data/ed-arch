"""Choose the receipt store and the messaging backend from the environment, once at service startup.

RECEIPT_STORE names the receipt store (firestore, the default, or dynamodb)
and MESSAGING the messaging backend (pubsub, the default, or aws, which
publishes to an SNS topic and consumes from an SQS queue); each maps to the
adapter factory that reads that backend's own settings. An empty or unknown value, or an invalid
backend setting, raises ValueError naming it, which the service entrypoints
log as CRITICAL before exiting, so a misconfigured service never starts.
"""

from collections.abc import Mapping

from cloud.aws.messaging import sns_publisher, sqs_consumer
from cloud.aws.receipts import dynamodb_receipt_store
from cloud.gcp.messaging import pubsub_consumer, pubsub_publisher
from cloud.gcp.receipts import firestore_receipt_store
from lib.messaging import Consumer, Publisher
from lib.receipts import ReceiptStore

RECEIPT_STORE_SETTING = "RECEIPT_STORE"
MESSAGING_SETTING = "MESSAGING"
FIRESTORE = "firestore"
PUBSUB = "pubsub"
DYNAMODB = "dynamodb"
AWS = "aws"
DEFAULTS = {RECEIPT_STORE_SETTING: FIRESTORE, MESSAGING_SETTING: PUBSUB}
RECEIPT_STORES = {FIRESTORE: firestore_receipt_store, DYNAMODB: dynamodb_receipt_store}
PUBLISHERS = {PUBSUB: pubsub_publisher, AWS: sns_publisher}
CONSUMERS = {PUBSUB: pubsub_consumer, AWS: sqs_consumer}


def chosen(environ: Mapping[str, str], setting: str, choices: Mapping[str, object]) -> str:
    """Return the value of setting (its default when unset), raising ValueError when it is not one of choices."""
    value = environ.get(setting, DEFAULTS[setting])
    if value not in choices:
        raise ValueError(f"{setting} must be one of {', '.join(choices)}, got {value!r}")
    return value


def receipt_store_from_environment(environ: Mapping[str, str]) -> ReceiptStore:
    """Return the receipt store RECEIPT_STORE selects, configured by environ."""
    return RECEIPT_STORES[chosen(environ, RECEIPT_STORE_SETTING, RECEIPT_STORES)](environ)


def publisher_from_environment(environ: Mapping[str, str]) -> Publisher:
    """Return the publisher MESSAGING selects, configured by environ."""
    return PUBLISHERS[chosen(environ, MESSAGING_SETTING, PUBLISHERS)](environ)


def consumer_from_environment(
    environ: Mapping[str, str], concurrency: int, max_outstanding: int
) -> Consumer:
    """Return the consumer MESSAGING selects, configured by environ and bounded by concurrency and max_outstanding."""
    return CONSUMERS[chosen(environ, MESSAGING_SETTING, CONSUMERS)](
        environ, concurrency, max_outstanding
    )
