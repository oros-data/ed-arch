"""Smoke test of a Google Cloud deployment: one event goes from the receiver to a Postgres row.

It runs only when SMOKE_RECEIVER_URL is set, from the deploy workflow
(.github/workflows/deploy-gcp.yml) or by hand (docs/deploy.md "Smoke test"), with:

- SMOKE_RECEIVER_URL: the receiver_url output of infra/gcp/services;
- PROJECT_ID: the Google Cloud project, for Secret Manager and Firestore;
- SMOKE_TOKEN_SECRET_ID: the sender token secret, webhook-token--<project>--<source>,
  which names the project and source the event is sent to;
- DATABASE_URL: Postgres as the migration identity, which
  infra/gcp/deploy/with_migrator_proxy.sh sets.

The test makes sure the project row exists, posts the pixel page_view fixture
with a fresh event id and time (so the dedup_key is new on every run), then
waits until the processor marked the receipt processed in Firestore, which it
does only after it pulled the receipt's Pub/Sub message and committed the
events, and finally reads the event row back by receipt_id. The token is read
from Secret Manager and never printed.
"""

import json
import os
import time
import urllib.error
import urllib.request
import uuid

import pytest
from google.cloud import firestore, secretmanager
from sqlalchemy import create_engine, func, pool, select
from sqlalchemy.dialects.postgresql import insert

from db.models import events, projects
from smoke_events import fresh_body, project_and_source

RECEIVER_URL = os.environ.get("SMOKE_RECEIVER_URL", "")
TIMEOUT_SECONDS = float(os.environ.get("SMOKE_TIMEOUT_SECONDS", "180"))
POLL_SECONDS = 3

pytestmark = pytest.mark.skipif(not RECEIVER_URL, reason="SMOKE_RECEIVER_URL is not set; this runs against a deployment")


def required(name):
    """Return the environment variable name, failing the test naming it when it is empty."""
    value = os.environ.get(name, "")
    assert value, "%s must be set for the smoke test" % name
    return value


def read_token(project_id, secret_id):
    """Return the first non-empty line of the secret's latest version, as the receiver accepts it."""
    client = secretmanager.SecretManagerServiceClient()
    name = client.secret_version_path(project_id, secret_id, "latest")
    payload = client.access_secret_version(name=name).payload.data.decode("utf-8")
    lines = [line.strip() for line in payload.splitlines() if line.strip()]
    assert lines, "secret %s has an empty value" % secret_id
    return lines[0]


def post_event(url, token, body):
    """POST body to url with the sender token and return the decoded JSON answer, failing on any status but 200."""
    request = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={"Content-Type": "application/json", "X-Webhook-Token": token},
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.loads(response.read())
    except urllib.error.HTTPError as error:
        pytest.fail("receiver answered %d to %s: %s" % (error.code, url, error.read()[:200]))


def wait_for_status(project_id, receipt_id):
    """Return the receipt's Firestore status once it is no longer received, failing after TIMEOUT_SECONDS."""
    document = firestore.Client(project=project_id).collection(
        os.environ.get("FIRESTORE_COLLECTION", "receipts")
    ).document(receipt_id)
    deadline = time.monotonic() + TIMEOUT_SECONDS
    status = None
    while time.monotonic() < deadline:
        snapshot = document.get()
        assert snapshot.exists, "receipt %s is not in Firestore although the receiver answered 200" % receipt_id
        status = snapshot.get("status")
        if status != "received":
            return status
        time.sleep(POLL_SECONDS)
    pytest.fail(
        "receipt %s still has status %s after %ss: check the processor worker pool logs for receipt_id=%s"
        % (receipt_id, status, TIMEOUT_SECONDS, receipt_id)
    )


def test_event_reaches_postgres():
    """A posted event is stored as a receipt, delivered to the processor and written to the events table."""
    project_id = required("PROJECT_ID")
    secret_id = required("SMOKE_TOKEN_SECRET_ID")
    engine = create_engine(required("DATABASE_URL"), poolclass=pool.NullPool, connect_args={"options": "-c timezone=UTC"})
    project, source = project_and_source(secret_id)
    with engine.begin() as connection:
        connection.execute(
            insert(projects).values(slug=project, name="Smoke test").on_conflict_do_nothing(index_elements=[projects.c.slug])
        )

    answer = post_event("%s/%s/%s" % (RECEIVER_URL.rstrip("/"), project, source), read_token(project_id, secret_id), fresh_body())
    receipt_id = answer["receipt_id"]

    status = wait_for_status(project_id, receipt_id)
    assert status == "processed", "receipt %s ended with status %s, see its error_type in Firestore" % (receipt_id, status)

    with engine.begin() as connection:
        stored = connection.execute(
            select(func.count()).select_from(events).where(events.c.receipt_id == uuid.UUID(receipt_id))
        ).scalar_one()
    engine.dispose()
    assert stored == 1, "receipt %s is processed but has %d rows in events" % (receipt_id, stored)
