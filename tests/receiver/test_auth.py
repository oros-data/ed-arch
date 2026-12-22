"""Tests for the receiver's sender authentication pieces and startup: auth.py, gcp_secret_manager.py and serve.py."""

import logging
import os
from types import SimpleNamespace

import pytest
from google.api_core import exceptions

import auth
import main
import serve
from gcp_secret_manager import secret_manager_reader


def test_token_secret_id_names_one_project_and_source():
    """The secret id joins project and source with '--', which no slug contains."""
    assert auth.token_secret_id("acme", "pixel") == "webhook-token--acme--pixel"
    assert auth.token_secret_id("a-b", "c") != auth.token_secret_id("a", "b-c")


def test_accepted_tokens_are_the_non_empty_stripped_lines():
    """Each non-empty line, without surrounding whitespace or CR, is one accepted token."""
    assert auth.accepted_tokens(b" one \r\n\n two\n\t\n") == [b"one", b"two"]
    assert auth.accepted_tokens(b"\n \n") == []


@pytest.mark.parametrize(
    ("presented", "expected"),
    [(b"one", True), (b"two", True), (b"on", False), (b"one ", False), (b"", False), (b"ONE", False)],
)
def test_token_matches_only_an_exact_accepted_token(presented, expected):
    """Only a byte-for-byte equal token matches."""
    assert auth.token_matches(presented, [b"one", b"two"]) is expected


def test_token_matches_nothing_without_accepted_tokens():
    """With no accepted tokens nothing matches."""
    assert auth.token_matches(b"one", []) is False


def test_file_store_reads_secrets_from_secrets_dir(tmp_path):
    """SECRET_STORE=file reads one file per secret id from SECRETS_DIR."""
    (tmp_path / "webhook-token--acme--pixel").write_bytes(b"token\n")
    read = auth.reader_from_environment({"SECRET_STORE": "file", "SECRETS_DIR": str(tmp_path)})
    assert read("webhook-token--acme--pixel") == b"token\n"
    assert read("webhook-token--acme--other") is None


@pytest.mark.parametrize(
    ("environ", "message"),
    [
        ({}, "SECRET_STORE must be one of file, gcp-secret-manager, aws-secrets-manager"),
        ({"SECRET_STORE": "vault"}, "SECRET_STORE must be one of"),
        ({"SECRET_STORE": "file"}, "needs SECRETS_DIR"),
        ({"SECRET_STORE": "file", "SECRETS_DIR": "/does/not/exist"}, "does not exist"),
        ({"SECRET_STORE": "gcp-secret-manager"}, "needs SECRET_MANAGER_PROJECT_ID"),
        ({"SECRET_STORE": "gcp-secret-manager", "SECRET_MANAGER_PROJECT_ID": ""}, "needs SECRET_MANAGER_PROJECT_ID"),
        ({"SECRET_STORE": "aws-secrets-manager"}, "AWS_REGION is not set"),
        (
            {"SECRET_STORE": "aws-secrets-manager", "AWS_REGION": "test-region-1", "SECRET_STORE_TIMEOUT_SECONDS": "x"},
            "SECRET_STORE_TIMEOUT_SECONDS='x' is not a number",
        ),
    ],
)
def test_store_settings_are_required(environ, message):
    """A missing or wrong store setting raises ValueError naming it; no store or project is assumed."""
    with pytest.raises(ValueError, match=message):
        auth.reader_from_environment(environ)


def test_gcp_store_uses_the_configured_project(monkeypatch):
    """SECRET_STORE=gcp-secret-manager builds a Secret Manager reader for SECRET_MANAGER_PROJECT_ID."""
    built = {}

    def fake_reader(project_id, timeout_seconds):
        """Record the arguments and return a reader that answers None."""
        built.update(project_id=project_id, timeout_seconds=timeout_seconds)
        return lambda secret_id: None

    monkeypatch.setattr(auth, "secret_manager_reader", fake_reader)
    auth.reader_from_environment(
        {
            "SECRET_STORE": "gcp-secret-manager",
            "SECRET_MANAGER_PROJECT_ID": "some-project",
            "SECRET_STORE_TIMEOUT_SECONDS": "2.5",
        }
    )
    assert built == {"project_id": "some-project", "timeout_seconds": 2.5}


def test_aws_store_reads_secrets_manager_in_the_configured_region(monkeypatch):
    """SECRET_STORE=aws-secrets-manager builds a Secrets Manager reader from the environment and the timeout."""
    built = {}

    def fake_reader(environ, timeout_seconds):
        """Record the arguments and return a reader that answers None."""
        built.update(region=environ["AWS_REGION"], timeout_seconds=timeout_seconds)
        return lambda secret_id: None

    monkeypatch.setattr(auth, "secrets_manager_reader", fake_reader)
    read = auth.reader_from_environment(
        {
            "SECRET_STORE": "aws-secrets-manager",
            "AWS_REGION": "test-region-1",
            "SECRET_STORE_TIMEOUT_SECONDS": "2.5",
        }
    )
    assert read("webhook-token--acme--pixel") is None
    assert built == {"region": "test-region-1", "timeout_seconds": 2.5}


def fake_client(answers, requests):
    """Return a client factory whose access_secret_version records the request and answers from answers."""

    def access_secret_version(name, timeout):
        """Record name and timeout, then return the payload for name or raise its exception."""
        requests.append((name, timeout))
        answer = answers[name]
        if isinstance(answer, Exception):
            raise answer
        return SimpleNamespace(payload=SimpleNamespace(data=answer))

    return lambda: SimpleNamespace(access_secret_version=access_secret_version)


def version(secret_id):
    """Return the latest version name of secret_id in the test project."""
    return f"projects/some-project/secrets/{secret_id}/versions/latest"


def test_secret_manager_reader_reads_the_latest_version():
    """The reader accesses the latest version in the configured project with the timeout."""
    requests = []
    read = secret_manager_reader(
        "some-project", 3.0, client_factory=fake_client({version("s"): b"token"}, requests)
    )
    assert read("s") == b"token"
    assert requests == [(version("s"), 3.0)]


@pytest.mark.parametrize(
    "error", [exceptions.NotFound("missing"), exceptions.FailedPrecondition("disabled")]
)
def test_secret_manager_reader_reads_missing_or_disabled_as_none(error):
    """A secret that does not exist or whose latest version is disabled reads as None."""
    read = secret_manager_reader("some-project", 3.0, client_factory=fake_client({version("s"): error}, []))
    assert read("s") is None


@pytest.mark.parametrize(
    "error",
    [exceptions.PermissionDenied("denied"), exceptions.ServiceUnavailable("down"), exceptions.DeadlineExceeded("slow")],
)
def test_secret_manager_reader_raises_store_errors(error):
    """Permission, availability and timeout errors are raised, never read as a missing secret."""
    read = secret_manager_reader("some-project", 3.0, client_factory=fake_client({version("s"): error}, []))
    with pytest.raises(type(error)):
        read("s")


def test_secret_manager_reader_validates_project_and_id():
    """An empty project is refused, and an invalid id is refused before any call."""
    with pytest.raises(ValueError, match="project id is empty"):
        secret_manager_reader("", 3.0)
    requests = []
    read = secret_manager_reader("some-project", 3.0, client_factory=fake_client({}, requests))
    with pytest.raises(ValueError):
        read("a/b")
    assert requests == []


def test_serve_stops_when_the_secret_store_is_not_configured(monkeypatch, caplog):
    """serve.run logs a CRITICAL line naming the setting and exits before serving."""
    monkeypatch.delenv("SECRET_STORE", raising=False)
    monkeypatch.setattr(serve, "configure_logging", lambda service: None)
    monkeypatch.setattr(serve.uvicorn, "run", lambda *args, **kwargs: pytest.fail("served"))
    auth.token_reader.cache_clear()
    try:
        with pytest.raises(SystemExit) as stopped:
            serve.run()
    finally:
        auth.token_reader.cache_clear()
    assert stopped.value.code == 1
    [record] = [record for record in caplog.records if record.levelno == logging.CRITICAL]
    assert "receiver not started" in record.getMessage()
    assert "SECRET_STORE must be one of" in record.getMessage()


@pytest.mark.parametrize(
    ("environ", "message"),
    [
        ({"RECEIPT_STORE": "mongodb"}, "RECEIPT_STORE must be one of firestore, dynamodb, got 'mongodb'"),
        ({"RECEIPT_STORE": ""}, "RECEIPT_STORE must be one of firestore, dynamodb, got ''"),
        ({"MESSAGING": "kafka"}, "MESSAGING must be one of pubsub, aws, got 'kafka'"),
        ({"MESSAGING": "aws", "AWS_REGION": "test-region-1", "SNS_TOPIC_ARN": "", "SQS_QUEUE_URL": ""}, "is not set"),
        ({"PUBSUB_PUBLISH_TIMEOUT_SECONDS": "-1"}, "PUBSUB_PUBLISH_TIMEOUT_SECONDS='-1' must be"),
    ],
)
def test_serve_stops_when_the_receipt_store_or_messaging_is_not_configured(
    monkeypatch, caplog, tmp_path, environ, message
):
    """serve.run logs a CRITICAL line naming the RECEIPT_STORE, MESSAGING or backend setting and exits before serving."""
    monkeypatch.setenv("SECRET_STORE", "file")
    monkeypatch.setenv("SECRETS_DIR", str(tmp_path))
    for name in ("RECEIPT_STORE", "MESSAGING", "PUBSUB_PUBLISH_TIMEOUT_SECONDS"):
        monkeypatch.delenv(name, raising=False)
    for name, value in environ.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(serve, "configure_logging", lambda service: None)
    monkeypatch.setattr(serve.uvicorn, "run", lambda *args, **kwargs: pytest.fail("served"))
    caches = (auth.token_reader, main.receipt_store, main.receipt_publisher)
    for cached in caches:
        cached.cache_clear()
    try:
        with pytest.raises(SystemExit) as stopped:
            serve.run()
    finally:
        for cached in caches:
            cached.cache_clear()
    assert stopped.value.code == 1
    [record] = [record for record in caplog.records if record.levelno == logging.CRITICAL]
    assert "receiver not started" in record.getMessage()
    assert message in record.getMessage()


def test_serve_builds_the_default_backends_before_serving(monkeypatch, tmp_path):
    """With RECEIPT_STORE and MESSAGING unset the receiver starts on Firestore and Pub/Sub without creating a client."""
    monkeypatch.setenv("SECRET_STORE", "file")
    monkeypatch.setenv("SECRETS_DIR", str(tmp_path))
    for name in ("RECEIPT_STORE", "MESSAGING"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(serve, "configure_logging", lambda service: None)
    served = []
    monkeypatch.setattr(serve.uvicorn, "run", lambda *args, **kwargs: served.append(True))
    caches = (auth.token_reader, main.receipt_store, main.receipt_publisher)
    for cached in caches:
        cached.cache_clear()
    try:
        serve.run()
        assert main.receipt_store().location.startswith("Firestore collection ")
        assert main.receipt_publisher().topic.endswith("/topics/" + os.environ.get("PUBSUB_TOPIC", "events"))
    finally:
        for cached in caches:
            cached.cache_clear()
    assert served == [True]
