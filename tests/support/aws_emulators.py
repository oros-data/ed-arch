"""Helpers for the tests that run the AWS adapters against the local emulators of the compose aws profile.

MOTO_ENDPOINT_URL (for example http://localhost:5050, the moto service) and
DYNAMODB_LOCAL_ENDPOINT_URL (for example http://localhost:8001, the
dynamodb-local service) turn those tests on; without them they skip, as the
Google Cloud ones do without the Firestore and Pub/Sub emulators. The region
is AWS_REGION, else the compose default, since moto only accepts real region
names; the credentials are the fixed local ones compose gives the services,
letters and digits only as DynamoDB Local requires.
"""

import os

import boto3
import pytest

LOCAL_CREDENTIALS = {"AWS_ACCESS_KEY_ID": "localonly", "AWS_SECRET_ACCESS_KEY": "localonly"}
COMPOSE_REGION = "us-east-1"


def emulator_endpoint(variable: str) -> str:
    """Return the endpoint URL in variable, skipping the test when it is not set."""
    endpoint = os.environ.get(variable, "")
    if not endpoint:
        pytest.skip(f"{variable} is not set")
    return endpoint


def emulator_region() -> str:
    """Return the region the tests use against the emulators."""
    return os.environ.get("AWS_REGION") or COMPOSE_REGION


def use_local_credentials(monkeypatch) -> None:
    """Give the SDK's default credential chain the local credentials for the test, and nothing else."""
    for name, value in LOCAL_CREDENTIALS.items():
        monkeypatch.setenv(name, value)
    for name in ("AWS_SESSION_TOKEN", "AWS_PROFILE"):
        monkeypatch.delenv(name, raising=False)


def adapter_environ(endpoint: str, **settings: str) -> dict[str, str]:
    """Return the environment an adapter gets in the tests: the region, the emulator endpoint and settings."""
    return {"AWS_REGION": emulator_region(), "AWS_ENDPOINT_URL": endpoint, **settings}


def admin_client(service: str, endpoint: str):
    """Return a client for test setup and cleanup at endpoint, which the adapters never use."""
    return boto3.client(
        service,
        region_name=emulator_region(),
        endpoint_url=endpoint,
        aws_access_key_id=LOCAL_CREDENTIALS["AWS_ACCESS_KEY_ID"],
        aws_secret_access_key=LOCAL_CREDENTIALS["AWS_SECRET_ACCESS_KEY"],
    )
