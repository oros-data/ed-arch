"""Tests for loading the identifier key rings in processor/keys.py.

Every source is exercised without a network: env and file directly, Secret
Manager through a stand-in client with the real client's call shape, and AWS
Secrets Manager through a stand-in reader (tests/cloud/test_aws_adapters.py
covers the reader itself). Errors are checked to never carry key material.
"""

import base64
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from processor import keys

ENCRYPTION_KEY = bytes(range(32))
BLIND_INDEX_KEY = bytes(range(32, 64))
OLD_ENCRYPTION_KEY = bytes(range(64, 96))


def ring_json(active=1, **versions):
    """Return a key ring document as the secret stores it, versions given as v<N>=key bytes."""
    return json.dumps(
        {
            "active": active,
            "keys": {name[1:]: base64.b64encode(key).decode() for name, key in versions.items()},
        }
    ).encode()


SECRETS = {
    keys.ENCRYPTION_KEYRING: ring_json(2, v1=OLD_ENCRYPTION_KEY, v2=ENCRYPTION_KEY),
    keys.BLIND_INDEX_KEYRING: ring_json(1, v1=BLIND_INDEX_KEY),
}


def test_load_from_files(tmp_path):
    """The file source reads each ring from the file named after the secret, the Docker and Cloud Run layout."""
    for name, value in SECRETS.items():
        (tmp_path / name).write_bytes(value)
    loaded = keys.load_identifier_keys({"IDENTIFIER_KEYS_SOURCE": "file", "IDENTIFIER_KEYS_DIR": str(tmp_path)})
    assert loaded.encryption.active == 2
    assert dict(loaded.encryption.keys) == {1: OLD_ENCRYPTION_KEY, 2: ENCRYPTION_KEY}
    assert dict(loaded.blind_index.keys) == {1: BLIND_INDEX_KEY}


def test_file_is_the_default_source(tmp_path):
    """Without IDENTIFIER_KEYS_SOURCE the file source is used, in /run/secrets unless IDENTIFIER_KEYS_DIR says otherwise."""
    with pytest.raises(LookupError, match="/run/secrets/identifier_encryption_keyring"):
        keys.load_identifier_keys({})


def test_load_from_environment():
    """The env source reads each ring from the upper-case variable named after the secret."""
    environ = {
        "IDENTIFIER_KEYS_SOURCE": "env",
        "IDENTIFIER_ENCRYPTION_KEYRING": SECRETS[keys.ENCRYPTION_KEYRING].decode(),
        "IDENTIFIER_BLIND_INDEX_KEYRING": SECRETS[keys.BLIND_INDEX_KEYRING].decode(),
    }
    loaded = keys.load_identifier_keys(environ)
    assert loaded.encryption.keys[2] == ENCRYPTION_KEY
    assert loaded.blind_index.keys[1] == BLIND_INDEX_KEY


def fake_secret_manager(secrets, error=None):
    """Return a stand-in SecretManagerServiceClient serving secrets by full version path."""
    requested = []

    def access_secret_version(request):
        """Return the payload of the named secret version, like the real client."""
        requested.append(request["name"])
        if error is not None:
            raise error
        name = request["name"].split("/")[3]
        return SimpleNamespace(payload=SimpleNamespace(data=secrets[name]))

    return SimpleNamespace(access_secret_version=access_secret_version, requested=requested)


def test_load_from_secret_manager():
    """The gcp source reads projects/<project>/secrets/<name>/versions/<version> through the Secret Manager client."""
    client = fake_secret_manager(SECRETS)
    environ = {
        "IDENTIFIER_KEYS_SOURCE": "gcp",
        "IDENTIFIER_KEYS_GCP_PROJECT": "edarch-prod",
        "IDENTIFIER_KEYS_GCP_VERSION": "3",
    }
    loaded = keys.load_identifier_keys(environ, keys.secret_source(environ, gcp_client=client))
    assert loaded.encryption.active == 2
    assert client.requested == [
        "projects/edarch-prod/secrets/identifier_encryption_keyring/versions/3",
        "projects/edarch-prod/secrets/identifier_blind_index_keyring/versions/3",
    ]


def test_secret_manager_defaults_to_latest_and_needs_a_project():
    """The gcp source reads the latest version by default and refuses to start without a project."""
    client = fake_secret_manager(SECRETS)
    fetch = keys.secret_source({"IDENTIFIER_KEYS_SOURCE": "gcp", "IDENTIFIER_KEYS_GCP_PROJECT": "p"}, client)
    fetch(keys.BLIND_INDEX_KEYRING)
    assert client.requested == ["projects/p/secrets/identifier_blind_index_keyring/versions/latest"]
    with pytest.raises(ValueError, match="IDENTIFIER_KEYS_GCP_PROJECT"):
        keys.secret_source({"IDENTIFIER_KEYS_SOURCE": "gcp"}, client)


def test_secret_manager_error_names_the_secret_and_permission():
    """A Secret Manager failure names the secret path and the role to check."""
    fetch = keys.gcp_source("p", client=fake_secret_manager({}, error=PermissionError("denied")))
    with pytest.raises(LookupError, match="secretAccessor") as error:
        fetch(keys.ENCRYPTION_KEYRING)
    assert "projects/p/secrets/identifier_encryption_keyring/versions/latest" in str(error.value)


def test_load_from_aws_secrets_manager():
    """The aws source reads each key ring from the Secrets Manager secret named after it."""
    requested = []

    def reader(name):
        """Record the name and return the secret."""
        requested.append(name)
        return SECRETS[name]

    environ = {"IDENTIFIER_KEYS_SOURCE": "aws", "AWS_REGION": "test-region-1"}
    loaded = keys.load_identifier_keys(environ, keys.secret_source(environ, aws_reader=reader))
    assert loaded.encryption.active == 2
    assert requested == [keys.ENCRYPTION_KEYRING, keys.BLIND_INDEX_KEYRING]


def test_aws_source_needs_a_region():
    """The aws source refuses to start without AWS_REGION; no region is assumed."""
    with pytest.raises(ValueError, match="AWS_REGION is not set"):
        keys.secret_source({"IDENTIFIER_KEYS_SOURCE": "aws"})


@pytest.mark.parametrize(
    ("answer", "message"),
    [
        (None, "not found in AWS Secrets Manager, or it has no value in stage AWSCURRENT"),
        (PermissionError("denied"), "secretsmanager:GetSecretValue"),
    ],
)
def test_aws_missing_secret_or_error_names_the_secret_and_what_to_check(answer, message):
    """A missing secret and a store error both raise LookupError naming the secret and what to check."""

    def reader(name):
        """Answer None or raise the configured error."""
        if isinstance(answer, Exception):
            raise answer
        return answer

    fetch = keys.secret_source({"IDENTIFIER_KEYS_SOURCE": "aws", "AWS_REGION": "r"}, aws_reader=reader)
    with pytest.raises(LookupError, match=message) as error:
        fetch(keys.ENCRYPTION_KEYRING)
    assert keys.ENCRYPTION_KEYRING in str(error.value)


def test_unknown_source_is_refused():
    """An IDENTIFIER_KEYS_SOURCE outside file, env, gcp and aws is refused at startup."""
    with pytest.raises(ValueError, match="'vault' is not one of file, env, gcp, aws"):
        keys.secret_source({"IDENTIFIER_KEYS_SOURCE": "vault"})


@pytest.mark.parametrize(
    ("raw", "message"),
    [
        (b"not json", "is not JSON"),
        (b'{"active": 1, "keys": {}}', "non-empty"),
        (ring_json(2, v1=ENCRYPTION_KEY), "active version 2 is not in its keys"),
        (ring_json(1, v1=ENCRYPTION_KEY[:16]), "must be 32 bytes"),
        (b'{"active": 1, "keys": {"1": "%%%"}}', "must be 32 bytes"),
        (ring_json(1, v0=ENCRYPTION_KEY), "must be from 1 to 32767"),
        (ring_json(True, v1=ENCRYPTION_KEY), "must be a whole number"),
    ],
)
def test_invalid_rings_are_refused_without_showing_keys(raw, message):
    """A malformed ring is refused with a message naming the ring and the problem, never the key."""
    with pytest.raises(ValueError, match=message) as error:
        keys.parse_keyring("ring", raw)
    assert "ring" in str(error.value)
    assert base64.b64encode(ENCRYPTION_KEY).decode() not in str(error.value)


def test_rings_must_not_share_a_key():
    """The encryption and blind-index rings must use different keys."""
    shared = {
        keys.ENCRYPTION_KEYRING: ring_json(1, v1=ENCRYPTION_KEY),
        keys.BLIND_INDEX_KEYRING: ring_json(1, v1=ENCRYPTION_KEY),
    }
    with pytest.raises(ValueError, match="share a key"):
        keys.load_identifier_keys({}, shared.__getitem__)


def test_repr_hides_key_material():
    """A ring or the pair printed in a log or traceback shows versions, never keys."""
    loaded = keys.load_identifier_keys({}, SECRETS.__getitem__)
    text = repr(loaded)
    assert "identifier_encryption_keyring" in text
    for key in (ENCRYPTION_KEY, OLD_ENCRYPTION_KEY, BLIND_INDEX_KEY):
        assert repr(key) not in text
        assert base64.b64encode(key).decode() not in text


def test_local_compose_rings_are_valid():
    """The local-only rings that docker-compose.yml mounts load and use separate keys."""
    directory = Path(__file__).resolve().parents[2] / "secrets" / "local"
    loaded = keys.load_identifier_keys(
        {}, lambda name: (directory / f"{name}.json").read_bytes()
    )
    assert loaded.encryption.active == 1 and loaded.blind_index.active == 1
