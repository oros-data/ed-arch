"""Write a sender token to the secret store the receiver reads, once, never replacing one already there.

The operator CLI (ops/create_client.py) issues a token through a TokenStore:
a frozen container of two plain functions over a secret id.

- has_value(secret_id) tells whether the secret already holds a current value,
  without reading that value, so the CLI never handles an existing token;
- write(secret_id, value) creates the secret when it is missing and gives it
  value as its current version.

The three stores are the ones the receiver's SECRET_STORE selects
(receiver/auth.py), with the same secret ids:

- file_token_store: one file per secret id in a directory (the compose
  stand-in, secrets/local), written with mode 0600;
- gcp_token_store: Secret Manager in a given project; a missing secret is
  created with user-managed replication in one location, as infra/gcp creates
  its secrets, and the value is added as a new version;
- aws_token_store: Secrets Manager in the region (and emulator endpoint)
  cloud.aws.clients reads from the environment; a missing secret is created
  with its value, and one that exists with no current value (as infra/aws
  creates the smoke token's) gets it with PutSecretValue. A secret scheduled
  for deletion is refused, naming the command that restores it.

No project, location or region is ever assumed: each comes from the caller.
A store error (permission denied, unreachable endpoint) is raised as it is,
so the CLI can roll back the database transaction and say what to check.
Values are never logged.
"""

import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

from botocore.exceptions import ClientError
from google.api_core import exceptions as google_exceptions
from google.cloud import secretmanager

from cloud.aws.clients import aws_client
from cloud.lazy import lazily
from lib.secret_store import check_secret_id
from lib.sender_tokens import accepted_tokens

ENABLED_VERSIONS = "state:ENABLED"
AWS_CURRENT_STAGE = "AWSCURRENT"
FILE_MODE = 0o600


@dataclass(frozen=True)
class TokenStore:
    """The functions the operator CLI needs from a secret store, and how to name it in messages."""

    name: str
    has_value: Callable[[str], bool]
    write: Callable[[str, bytes], None]
    read_hint: Callable[[str], str]


class SecretPendingDeletionError(RuntimeError):
    """The secret exists but is scheduled for deletion, so it can neither be read nor written."""


def file_token_store(directory: str | Path) -> TokenStore:
    """Return a store of one file per secret id in directory, raising ValueError when it is not a directory."""
    root = Path(directory)
    if not root.is_dir():
        raise ValueError(f"secret directory {root} does not exist or is not a directory")

    def has_value(secret_id: str) -> bool:
        """Return whether the secret's file exists and holds at least one token line."""
        try:
            return bool(accepted_tokens((root / check_secret_id(secret_id)).read_bytes()))
        except FileNotFoundError:
            return False

    def write(secret_id: str, value: bytes) -> None:
        """Write value as the secret's file, readable by its owner only."""
        path = root / check_secret_id(secret_id)
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, FILE_MODE)
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(value)
        os.chmod(path, FILE_MODE)

    def read_hint(secret_id: str) -> str:
        """Return the command that prints the secret."""
        return f"cat {root / secret_id}"

    return TokenStore("file", has_value, write, read_hint)


def gcp_token_store(
    project_id: str,
    location: str,
    timeout_seconds: float,
    client_factory=secretmanager.SecretManagerServiceClient,
) -> TokenStore:
    """Return a Secret Manager store in project_id replicating new secrets to location, raising ValueError when either is empty."""
    if not project_id:
        raise ValueError("the Secret Manager project id is empty")
    if not location:
        raise ValueError("the Secret Manager replica location is empty")
    client = lazily(client_factory)

    def has_value(secret_id: str) -> bool:
        """Return whether the secret exists and has an enabled version, listing versions without reading any."""
        parent = secretmanager.SecretManagerServiceClient.secret_path(project_id, check_secret_id(secret_id))
        try:
            versions = client().list_secret_versions(
                request={"parent": parent, "filter": ENABLED_VERSIONS}, timeout=timeout_seconds
            )
            return any(True for _ in versions)
        except google_exceptions.NotFound:
            return False

    def write(secret_id: str, value: bytes) -> None:
        """Create the secret when it is missing, then add value as its newest version."""
        name = check_secret_id(secret_id)
        try:
            client().create_secret(
                request={
                    "parent": f"projects/{project_id}",
                    "secret_id": name,
                    "secret": {"replication": {"user_managed": {"replicas": [{"location": location}]}}},
                },
                timeout=timeout_seconds,
            )
        except google_exceptions.AlreadyExists:
            pass
        client().add_secret_version(
            request={
                "parent": secretmanager.SecretManagerServiceClient.secret_path(project_id, name),
                "payload": {"data": value},
            },
            timeout=timeout_seconds,
        )

    def read_hint(secret_id: str) -> str:
        """Return the command that prints the secret's latest version."""
        return f"gcloud secrets versions access latest --secret {secret_id} --project {project_id}"

    return TokenStore("gcp-secret-manager", has_value, write, read_hint)


def aws_token_store(
    environ: Mapping[str, str], timeout_seconds: float, client_factory=aws_client
) -> TokenStore:
    """Return a Secrets Manager store in the region and at the endpoint environ names."""
    client = lazily(lambda: client_factory("secretsmanager", environ, timeout_seconds))

    def describe(secret_id: str) -> dict | None:
        """Return the secret's description, None when it does not exist, raising when it is scheduled for deletion."""
        try:
            description = client().describe_secret(SecretId=check_secret_id(secret_id))
        except ClientError as error:
            if error.response.get("Error", {}).get("Code") == "ResourceNotFoundException":
                return None
            raise
        if description.get("DeletedDate"):
            raise SecretPendingDeletionError(
                f"secret {secret_id} is scheduled for deletion; restore it with "
                f"aws secretsmanager restore-secret --secret-id {secret_id}, or wait until it is deleted"
            )
        return description

    def has_value(secret_id: str) -> bool:
        """Return whether the secret exists and has a version in AWSCURRENT, reading its metadata only."""
        description = describe(secret_id)
        if description is None:
            return False
        stages = description.get("VersionIdsToStages", {}).values()
        return any(AWS_CURRENT_STAGE in labels for labels in stages)

    def write(secret_id: str, value: bytes) -> None:
        """Create the secret with value, or put value as the current version of a secret that has none."""
        text = value.decode("ascii")
        if describe(secret_id) is None:
            client().create_secret(Name=secret_id, SecretString=text)
            return
        client().put_secret_value(SecretId=secret_id, SecretString=text)

    def read_hint(secret_id: str) -> str:
        """Return the command that prints the secret's current value."""
        return (
            f"aws secretsmanager get-secret-value --secret-id {secret_id} "
            "--query SecretString --output text"
        )

    return TokenStore("aws-secrets-manager", has_value, write, read_hint)
