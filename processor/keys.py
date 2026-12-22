"""Load the identifier keys from a secret store: the environment, files, Google Secret Manager or AWS Secrets Manager.

Two key rings protect identifier values (see processor/identifier_crypto.py),
each kept as its own secret so the keys stay separate:

- ENCRYPTION_KEYRING (identifier_encryption_keyring): AES-256-GCM keys that
  encrypt the value so it can be recovered;
- BLIND_INDEX_KEYRING (identifier_blind_index_keyring): HMAC-SHA256 keys that
  give the blind index used to match equal values without decrypting.

A secret holds a key ring as JSON, ``{"active": 1, "keys": {"1": "<base64>"}}``:
every key is 32 random bytes in standard base64 under its version (1 to 32767),
and active names the version used for new values. Older versions stay listed
so values they protected can still be decrypted; a new version is added and
made active to rotate.

IDENTIFIER_KEYS_SOURCE picks where secrets are read, behind one interface (a
function from a secret name to its bytes):

- ``file`` (default): the file named after the secret in IDENTIFIER_KEYS_DIR
  (default /run/secrets), where Docker Compose secrets, Kubernetes secrets and
  Cloud Run secret volumes (mounted from Secret Manager) place them;
- ``env``: the environment variable named after the secret in upper case
  (IDENTIFIER_ENCRYPTION_KEYRING, IDENTIFIER_BLIND_INDEX_KEYRING);
- ``gcp``: Google Secret Manager, secret ``projects/<IDENTIFIER_KEYS_GCP_PROJECT>/
  secrets/<name>/versions/<IDENTIFIER_KEYS_GCP_VERSION>`` (default latest),
  read with the service's own credentials;
- ``aws``: AWS Secrets Manager, the secret named after it in the region
  AWS_REGION (required), version stage IDENTIFIER_KEYS_AWS_VERSION_STAGE
  (default AWSCURRENT), read with the role's own credentials through
  cloud.aws.secrets_manager; AWS_ENDPOINT_URL_SECRETS_MANAGER or AWS_ENDPOINT_URL point
  it at an emulator.

Errors name the secret, the source and what to check, never key material.
"""

import base64
import binascii
import json
import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Any

from lib.secret_store import SecretReader

ENCRYPTION_KEYRING = "identifier_encryption_keyring"
BLIND_INDEX_KEYRING = "identifier_blind_index_keyring"
KEY_BYTES = 32
MAX_VERSION = 32767
SOURCES = ("file", "env", "gcp", "aws")
DEFAULTS = {
    "IDENTIFIER_KEYS_SOURCE": "file",
    "IDENTIFIER_KEYS_DIR": "/run/secrets",
    "IDENTIFIER_KEYS_GCP_VERSION": "latest",
    "IDENTIFIER_KEYS_AWS_VERSION_STAGE": "AWSCURRENT",
    "IDENTIFIER_KEYS_AWS_TIMEOUT_SECONDS": "5",
}

SecretSource = Callable[[str], bytes]


@dataclass(frozen=True)
class Keyring:
    """A key ring: the version used for new values and every known key by version; repr never shows the keys."""

    name: str
    active: int
    keys: Mapping[int, bytes] = field(repr=False)


@dataclass(frozen=True)
class IdentifierKeys:
    """The two key rings that protect identifier values."""

    encryption: Keyring
    blind_index: Keyring


def env_source(environ: Mapping[str, str]) -> SecretSource:
    """Return a source reading each secret from the environment variable named after it in upper case."""

    def fetch(name: str) -> bytes:
        """Return the secret's value from the environment."""
        variable = name.upper()
        value = environ.get(variable)
        if not value:
            raise LookupError(
                f"secret {name} not found: IDENTIFIER_KEYS_SOURCE=env reads it from {variable}, which is unset or empty"
            )
        return value.encode("utf-8")

    return fetch


def file_source(directory: str) -> SecretSource:
    """Return a source reading each secret from the file named after it in directory."""

    def fetch(name: str) -> bytes:
        """Return the secret's file content."""
        path = Path(directory) / name
        try:
            return path.read_bytes()
        except OSError as error:
            raise LookupError(
                f"secret {name} not found: IDENTIFIER_KEYS_SOURCE=file reads it from {path} "
                f"({type(error).__name__}); check IDENTIFIER_KEYS_DIR and that the secret is mounted"
            ) from None

    return fetch


def gcp_source(project: str, version: str = "latest", client: Any = None) -> SecretSource:
    """Return a source reading each secret from Google Secret Manager in project.

    client defaults to a SecretManagerServiceClient using the ambient
    credentials; tests pass a stand-in with the same access_secret_version.
    """
    if not project:
        raise ValueError("IDENTIFIER_KEYS_SOURCE=gcp needs IDENTIFIER_KEYS_GCP_PROJECT, the project holding the secrets")
    if client is None:
        from google.cloud import secretmanager

        client = secretmanager.SecretManagerServiceClient()

    def fetch(name: str) -> bytes:
        """Return the secret version's payload."""
        path = f"projects/{project}/secrets/{name}/versions/{version}"
        try:
            return client.access_secret_version(request={"name": path}).payload.data
        except Exception as error:
            raise LookupError(
                f"secret {name} could not be read from Secret Manager at {path} ({type(error).__name__}); "
                "check that it exists and that the service account has roles/secretmanager.secretAccessor on it"
            ) from None

    return fetch


def aws_source(environ: Mapping[str, str], reader: SecretReader | None = None) -> SecretSource:
    """Return a source reading each secret from AWS Secrets Manager.

    reader defaults to cloud.aws.secrets_manager.secrets_manager_reader for the region
    and version stage environ names; tests pass a stand-in reader. A missing
    secret and a store error both raise LookupError naming the secret and
    what to check, never its value.
    """
    stage = environ.get("IDENTIFIER_KEYS_AWS_VERSION_STAGE") or DEFAULTS["IDENTIFIER_KEYS_AWS_VERSION_STAGE"]
    if reader is None:
        from cloud.aws.secrets_manager import secrets_manager_reader
        from cloud.settings import non_negative_float

        reader = secrets_manager_reader(
            environ,
            non_negative_float(
                environ, "IDENTIFIER_KEYS_AWS_TIMEOUT_SECONDS", DEFAULTS["IDENTIFIER_KEYS_AWS_TIMEOUT_SECONDS"]
            ),
            stage,
        )

    def fetch(name: str) -> bytes:
        """Return the secret's value in the configured version stage."""
        try:
            value = reader(name)
        except Exception as error:
            raise LookupError(
                f"secret {name} could not be read from AWS Secrets Manager ({type(error).__name__}); "
                "check AWS_REGION, the endpoint and that the role has secretsmanager:GetSecretValue on it"
            ) from None
        if value is None:
            raise LookupError(
                f"secret {name} not found in AWS Secrets Manager, or it has no value in stage {stage}; "
                "check that it exists in AWS_REGION and that its value was added"
            )
        return value

    return fetch


def secret_source(
    environ: Mapping[str, str], gcp_client: Any = None, aws_reader: SecretReader | None = None
) -> SecretSource:
    """Return the secret source configured by IDENTIFIER_KEYS_SOURCE, raising ValueError for an unknown one."""
    kind = environ.get("IDENTIFIER_KEYS_SOURCE") or DEFAULTS["IDENTIFIER_KEYS_SOURCE"]
    if kind == "file":
        return file_source(environ.get("IDENTIFIER_KEYS_DIR") or DEFAULTS["IDENTIFIER_KEYS_DIR"])
    if kind == "env":
        return env_source(environ)
    if kind == "gcp":
        return gcp_source(
            environ.get("IDENTIFIER_KEYS_GCP_PROJECT", ""),
            environ.get("IDENTIFIER_KEYS_GCP_VERSION") or DEFAULTS["IDENTIFIER_KEYS_GCP_VERSION"],
            gcp_client,
        )
    if kind == "aws":
        return aws_source(environ, aws_reader)
    raise ValueError(f"IDENTIFIER_KEYS_SOURCE={kind!r} is not one of {', '.join(SOURCES)}")


def parse_version(name: str, text: Any) -> int:
    """Return a key version as an integer from 1 to MAX_VERSION, raising ValueError naming the ring otherwise."""
    if isinstance(text, bool) or not isinstance(text, int | str):
        raise ValueError(f"key ring {name}: a version must be a whole number")
    try:
        version = int(text)
    except ValueError:
        raise ValueError(f"key ring {name}: version {text!r} is not a whole number") from None
    if not 1 <= version <= MAX_VERSION:
        raise ValueError(f"key ring {name}: version {version} must be from 1 to {MAX_VERSION}")
    return version


def parse_keyring(name: str, raw: bytes) -> Keyring:
    """Return the key ring stored in a secret, raising ValueError naming what is wrong but never a key."""
    try:
        document = json.loads(raw)
    except ValueError:
        raise ValueError(f"key ring {name} is not JSON; expected {{\"active\": 1, \"keys\": {{\"1\": \"<base64>\"}}}}") from None
    if not isinstance(document, dict) or not isinstance(document.get("keys"), dict) or not document["keys"]:
        raise ValueError(f"key ring {name} needs a non-empty \"keys\" object and an \"active\" version")
    keys = {}
    for version_text, encoded in document["keys"].items():
        version = parse_version(name, version_text)
        try:
            key = base64.b64decode(encoded, validate=True) if isinstance(encoded, str) else b""
        except (binascii.Error, ValueError):
            key = b""
        if len(key) != KEY_BYTES:
            raise ValueError(f"key ring {name}: key version {version} must be {KEY_BYTES} bytes in standard base64")
        keys[version] = key
    active = parse_version(name, document.get("active"))
    if active not in keys:
        raise ValueError(f"key ring {name}: active version {active} is not in its keys ({sorted(keys)})")
    return Keyring(name=name, active=active, keys=MappingProxyType(keys))


def load_identifier_keys(environ: Mapping[str, str] = os.environ, source: SecretSource | None = None) -> IdentifierKeys:
    """Read and parse both key rings from the configured source, refusing a ring that reuses a key of the other."""
    fetch = source or secret_source(environ)
    encryption = parse_keyring(ENCRYPTION_KEYRING, fetch(ENCRYPTION_KEYRING))
    blind_index = parse_keyring(BLIND_INDEX_KEYRING, fetch(BLIND_INDEX_KEYRING))
    if set(encryption.keys.values()) & set(blind_index.keys.values()):
        raise ValueError(
            f"key rings {ENCRYPTION_KEYRING} and {BLIND_INDEX_KEYRING} share a key; each must use its own keys"
        )
    return IdentifierKeys(encryption=encryption, blind_index=blind_index)
