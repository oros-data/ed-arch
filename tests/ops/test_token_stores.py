"""Tests for ops/token_stores.py: the file store on disk, Secret Manager and Secrets Manager with fake clients, and Secrets Manager against moto.

The moto test runs when MOTO_ENDPOINT_URL is set (tests/support/aws_emulators.py)
and checks that the receiver's own Secrets Manager reader reads back the token
the store wrote.
"""

import stat
import uuid
from types import SimpleNamespace

import pytest
from botocore.exceptions import ClientError
from google.api_core import exceptions as google_exceptions

from aws_emulators import adapter_environ, admin_client, emulator_endpoint, use_local_credentials
from cloud.aws.secrets_manager import secrets_manager_reader
from ops import token_stores

SECRET_ID = "webhook-token--acme--pixel"
TOKEN = b"made-up-token"


def client_error(code, message=""):
    """Return a botocore ClientError with code and message."""
    return ClientError({"Error": {"Code": code, "Message": message}}, "Call")


def recording(calls, names, errors=None, results=None):
    """Return a fake client whose methods in names record (name, arguments) and raise or return as configured."""
    errors = errors or {}
    results = results or {}

    def method(name):
        """Return the recording method name."""

        def call(**arguments):
            """Record the call, then raise or return as configured."""
            calls.append((name, arguments))
            if name in errors:
                raise errors[name]
            return results.get(name, {})

        return call

    return SimpleNamespace(**{name: method(name) for name in names})


def test_file_store_writes_an_owner_only_file_and_then_has_a_value(tmp_path):
    """A missing file has no value; after write the file holds the token, readable by its owner only."""
    store = token_stores.file_token_store(tmp_path)
    assert store.has_value(SECRET_ID) is False
    store.write(SECRET_ID, TOKEN)
    path = tmp_path / SECRET_ID
    assert path.read_bytes() == TOKEN
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert store.has_value(SECRET_ID) is True
    assert store.read_hint(SECRET_ID) == f"cat {path}"


def test_file_store_counts_a_blank_file_as_no_value(tmp_path):
    """A file with only blank lines holds no accepted token, so a new one may be written."""
    (tmp_path / SECRET_ID).write_bytes(b"\n  \n")
    assert token_stores.file_token_store(tmp_path).has_value(SECRET_ID) is False


def test_file_store_refuses_a_missing_directory_and_bad_ids(tmp_path):
    """The directory must exist and the secret id must follow the Secret Manager rules."""
    with pytest.raises(ValueError, match="not a directory"):
        token_stores.file_token_store(tmp_path / "missing")
    with pytest.raises(ValueError, match="secret id"):
        token_stores.file_token_store(tmp_path).write("../escape", TOKEN)


def gcp_store(calls, errors=None, versions=()):
    """Return a Secret Manager store on a recording fake client listing versions."""
    names = ("list_secret_versions", "create_secret", "add_secret_version")
    client = recording(calls, names, errors, {"list_secret_versions": list(versions)})
    return token_stores.gcp_token_store("made-up-project", "made-up-region1", 7, client_factory=lambda: client)


def test_gcp_store_lists_enabled_versions_without_reading_a_value():
    """has_value lists the enabled versions of the secret with the timeout and never accesses a payload."""
    calls = []
    assert gcp_store(calls, versions=["v1"]).has_value(SECRET_ID) is True
    assert calls == [
        (
            "list_secret_versions",
            {
                "request": {"parent": f"projects/made-up-project/secrets/{SECRET_ID}", "filter": "state:ENABLED"},
                "timeout": 7,
            },
        )
    ]


@pytest.mark.parametrize(
    "errors, versions",
    [({"list_secret_versions": google_exceptions.NotFound("no secret")}, ()), ({}, ())],
)
def test_gcp_store_has_no_value_when_the_secret_or_an_enabled_version_is_missing(errors, versions):
    """A missing secret and a secret without an enabled version (as OpenTofu creates them) both have no value."""
    assert gcp_store([], errors, versions).has_value(SECRET_ID) is False


def test_gcp_store_creates_the_secret_in_one_location_then_adds_the_version():
    """write creates the secret with user-managed replication in the given location, then adds the token as a version."""
    calls = []
    gcp_store(calls).write(SECRET_ID, TOKEN)
    assert calls == [
        (
            "create_secret",
            {
                "request": {
                    "parent": "projects/made-up-project",
                    "secret_id": SECRET_ID,
                    "secret": {"replication": {"user_managed": {"replicas": [{"location": "made-up-region1"}]}}},
                },
                "timeout": 7,
            },
        ),
        (
            "add_secret_version",
            {
                "request": {"parent": f"projects/made-up-project/secrets/{SECRET_ID}", "payload": {"data": TOKEN}},
                "timeout": 7,
            },
        ),
    ]


def test_gcp_store_adds_a_version_to_an_existing_secret():
    """A secret that already exists without a value only gets the version."""
    calls = []
    gcp_store(calls, {"create_secret": google_exceptions.AlreadyExists("exists")}).write(SECRET_ID, TOKEN)
    assert [name for name, _ in calls] == ["create_secret", "add_secret_version"]


def test_gcp_store_raises_store_errors():
    """Permission denied is a store failure, never read as a missing secret."""
    store = gcp_store([], {"list_secret_versions": google_exceptions.PermissionDenied("denied")})
    with pytest.raises(google_exceptions.PermissionDenied):
        store.has_value(SECRET_ID)


@pytest.mark.parametrize("project, location", [("", "r"), ("p", "")])
def test_gcp_store_needs_a_project_and_a_location(project, location):
    """No project or location is ever assumed."""
    with pytest.raises(ValueError, match="empty"):
        token_stores.gcp_token_store(project, location, 7, client_factory=lambda: None)


def aws_store(calls, errors=None, description=None):
    """Return a Secrets Manager store on a recording fake client describing the secret as description."""
    names = ("describe_secret", "create_secret", "put_secret_value")
    client = recording(calls, names, errors, {"describe_secret": description or {}})
    return token_stores.aws_token_store({"AWS_REGION": "test-region-1"}, 7, client_factory=lambda *args: client)


@pytest.mark.parametrize(
    "description, expected",
    [
        ({"VersionIdsToStages": {"v1": ["AWSCURRENT"]}}, True),
        ({"VersionIdsToStages": {"v1": ["AWSPREVIOUS"]}}, False),
        ({}, False),
    ],
)
def test_aws_store_reads_only_the_metadata(description, expected):
    """has_value describes the secret and looks for an AWSCURRENT version, never reading the value."""
    calls = []
    assert aws_store(calls, description=description).has_value(SECRET_ID) is expected
    assert calls == [("describe_secret", {"SecretId": SECRET_ID})]


def test_aws_store_creates_a_missing_secret_with_its_value():
    """A missing secret is created with the token as its value in one call."""
    calls = []
    store = aws_store(calls, {"describe_secret": client_error("ResourceNotFoundException")})
    assert store.has_value(SECRET_ID) is False
    store.write(SECRET_ID, TOKEN)
    assert calls[-1] == ("create_secret", {"Name": SECRET_ID, "SecretString": TOKEN.decode()})


def test_aws_store_puts_the_value_of_a_secret_that_has_none():
    """A secret created without a value (as OpenTofu does) gets the token as its current value."""
    calls = []
    aws_store(calls, description={"Name": SECRET_ID}).write(SECRET_ID, TOKEN)
    assert calls[-1] == ("put_secret_value", {"SecretId": SECRET_ID, "SecretString": TOKEN.decode()})


def test_aws_store_refuses_a_secret_pending_deletion():
    """A secret scheduled for deletion is refused, naming how to restore it."""
    store = aws_store([], description={"DeletedDate": "2026-11-26"})
    with pytest.raises(token_stores.SecretPendingDeletionError, match="restore-secret"):
        store.has_value(SECRET_ID)


def test_aws_store_raises_store_errors():
    """Access denied is a store failure, never read as a missing secret."""
    store = aws_store([], {"describe_secret": client_error("AccessDeniedException")})
    with pytest.raises(ClientError):
        store.has_value(SECRET_ID)


def test_aws_store_on_moto_writes_what_the_receiver_reads(monkeypatch):
    """Against moto, a new secret and a secret without a value both end up holding the token the receiver's reader returns."""
    endpoint = emulator_endpoint("MOTO_ENDPOINT_URL")
    use_local_credentials(monkeypatch)
    environ = adapter_environ(endpoint)
    store = token_stores.aws_token_store(environ, 5)
    reader = secrets_manager_reader(environ, 5)
    admin = admin_client("secretsmanager", endpoint)
    fresh = f"webhook-token--ops-{uuid.uuid4().hex[:8]}--pixel"
    empty = f"webhook-token--ops-{uuid.uuid4().hex[:8]}--pixel"
    admin.create_secret(Name=empty)
    try:
        for secret_id in (fresh, empty):
            assert store.has_value(secret_id) is False
            store.write(secret_id, TOKEN)
            assert store.has_value(secret_id) is True
            assert reader(secret_id) == TOKEN
    finally:
        for secret_id in (fresh, empty):
            admin.delete_secret(SecretId=secret_id, ForceDeleteWithoutRecovery=True)
