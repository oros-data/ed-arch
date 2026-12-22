"""Smoke test of an AWS deployment: one receipt goes from the receipt store and the topic to a Postgres row.

It runs only when SMOKE_MIGRATOR_TASK_DEFINITION is set, from the deploy
workflow (.github/workflows/deploy-aws.yml) or by hand (docs/deploy.md "Smoke test
(AWS)"), with the deploy role's credentials and:

- SMOKE_MIGRATOR_TASK_DEFINITION: the migrator_task_definition_arn output of
  infra/aws/migration, whose image carries migrator.smoke;
- ECS_CLUSTER, TASK_SUBNETS, TASK_SECURITY_GROUPS (the
  database_task_security_group_ids output) and TASK_ASSIGN_PUBLIC_IP, which
  infra/aws/deploy/run_task.sh starts the task with;
- SMOKE_TOKEN_SECRET_NAME: the sender token secret,
  webhook-token--<project>--<source>, which names the project and source;
- AWS_REGION, RECEIPT_STORE=dynamodb, DYNAMODB_TABLE, MESSAGING=aws and
  SNS_TOPIC_ARN, the receiver's own settings.

The receiver function's image does not carry the Lambda Web Adapter yet, so
the receiver cannot answer on its Function URL; the test stands in for its
HTTP layer and runs the receiver's own code in process instead: the receipt
is built, stored in DynamoDB and published to the SNS topic by the functions
of receiver/main.py, exactly as a POST would. Sender authentication is the
only step not exercised. Postgres has no public address, so the two database
steps run inside the VPC as one-off ECS tasks of the migration task
definition: migrator.smoke project makes sure the project exists before the
receipt is sent, and migrator.smoke wait-event waits until the processor,
which received the message from the queue, committed the event row.
"""

import asyncio
import os
import subprocess
import uuid
from pathlib import Path

import pytest

import main
from cloud.selection import publisher_from_environment, receipt_store_from_environment
from lib.messages import build_receipt_message
from smoke_events import fresh_body, project_and_source

ROOT = Path(__file__).resolve().parents[2]
RUN_TASK = ROOT / "infra" / "aws" / "deploy" / "run_task.sh"
TASK_DEFINITION = os.environ.get("SMOKE_MIGRATOR_TASK_DEFINITION", "")
TIMEOUT_SECONDS = int(os.environ.get("SMOKE_TIMEOUT_SECONDS", "180"))
TASK_START_SECONDS = 300

pytestmark = pytest.mark.skipif(
    not TASK_DEFINITION, reason="SMOKE_MIGRATOR_TASK_DEFINITION is not set; this runs against a deployment"
)


def required(name):
    """Return the environment variable name, failing the test naming it when it is empty."""
    value = os.environ.get(name, "")
    assert value, "%s must be set for the smoke test" % name
    return value


def run_in_vpc(*command, timeout_seconds):
    """Run migrator.smoke with command as a one-off migration task and fail the test when it does not exit 0."""
    result = subprocess.run(
        [str(RUN_TASK), TASK_DEFINITION, "migrator", "python", "-m", "migrator.smoke", *command],
        env={**os.environ, "TASK_TIMEOUT_SECONDS": str(timeout_seconds + TASK_START_SECONDS)},
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, "migrator.smoke %s failed: %s" % (" ".join(command), result.stderr)


async def send(project, source, body):
    """Store and publish one receipt for body as the receiver does and return its receipt_id."""
    environment = {name: required(name) for name in ("AWS_REGION", "RECEIPT_STORE", "DYNAMODB_TABLE", "MESSAGING", "SNS_TOPIC_ARN")}
    text, value = main.parse_body(project, source, body)
    receipt = main.build_receipt(project, source, text, value)
    await main.store_receipt(receipt_store_from_environment(environment), receipt)
    await publisher_from_environment(environment).publish(
        build_receipt_message(
            receipt_id=receipt["receipt_id"],
            project=project,
            source=source,
            dedup_key=receipt["dedup_key"],
            received_at=receipt["received_at"],
            request_id=uuid.uuid4().hex,
        )
    )
    return receipt["receipt_id"]


def test_receipt_reaches_postgres():
    """A stored and published receipt is delivered to the processor and written to the events table."""
    project, source = project_and_source(required("SMOKE_TOKEN_SECRET_NAME"))
    run_in_vpc("project", project, timeout_seconds=0)

    receipt_id = asyncio.run(send(project, source, fresh_body()))

    run_in_vpc("wait-event", receipt_id, "--timeout-seconds", str(TIMEOUT_SECONDS), timeout_seconds=TIMEOUT_SECONDS)
