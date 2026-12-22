"""Secret Manager reader for the lib.secret_store interface.

secret_manager_reader(project_id, timeout_seconds) returns a reader that
accesses projects/<project_id>/secrets/<secret_id>/versions/latest. The project
always comes from the caller's configuration; nothing here defaults to a
project. A secret that does not exist, or whose latest version is disabled or
destroyed, reads as None; any other error (permission denied, unreachable API,
timeout) is raised. Credentials are the Application Default Credentials of the
runtime (the Cloud Run service account in production).

Grant the service account roles/secretmanager.secretAccessor on the project,
optionally with an IAM condition on the secret name prefix: a grant on single
secrets makes a missing secret answer PermissionDenied instead of NotFound, and
that is raised as a store error rather than read as a missing secret.
"""

from functools import cache

from google.api_core import exceptions
from google.cloud import secretmanager

from lib.secret_store import SecretReader, check_secret_id

LATEST_VERSION = "latest"


def secret_manager_reader(
    project_id: str,
    timeout_seconds: float,
    client_factory=secretmanager.SecretManagerServiceClient,
) -> SecretReader:
    """Return a reader of the latest version of each secret in project_id, raising ValueError if project_id is empty."""
    if not project_id:
        raise ValueError("the Secret Manager project id is empty")

    @cache
    def client():
        """Return the reader's Secret Manager client, created on first use."""
        return client_factory()

    def read(secret_id: str) -> bytes | None:
        """Return the payload of the secret's latest version, or None when it is missing or disabled."""
        name = secretmanager.SecretManagerServiceClient.secret_version_path(
            project_id, check_secret_id(secret_id), LATEST_VERSION
        )
        try:
            response = client().access_secret_version(name=name, timeout=timeout_seconds)
        except (exceptions.NotFound, exceptions.FailedPrecondition):
            return None
        return bytes(response.payload.data)

    return read
