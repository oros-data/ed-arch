"""Sender authentication for POST /{project}/{source}: one shared token per project and source.

A sender proves it is legitimate by sending the token of its project and
source in the X-Webhook-Token header. The accepted tokens live in a secret
store under token_secret_id(project, source), "webhook-token--<project>--<source>",
one token per line; that naming and format are in lib.sender_tokens, shared
with the operator CLI that issues tokens (ops/create_client.py). Tokens are compared
in constant time over their sha256 digests, so neither their content nor their
length leaks through timing.

The store is chosen by SECRET_STORE, which has no default so a deployment
cannot silently fall back to a local store:

- "file": one file per secret id in SECRETS_DIR (the docker compose stand-in
  for Secret Manager, see lib.secret_store.file_secret_reader);
- "gcp-secret-manager": Secret Manager in the project SECRET_MANAGER_PROJECT_ID,
  which is required; no project id is ever assumed;
- "aws-secrets-manager": AWS Secrets Manager in the region AWS_REGION, which is
  required, at the endpoint AWS_ENDPOINT_URL_SECRETS_MANAGER or
  AWS_ENDPOINT_URL names when set (an emulator); see cloud.aws.secrets_manager.

Answers are cached for SECRET_CACHE_SECONDS (default 60), missing secrets
included, and a call to a cloud store waits at most
SECRET_STORE_TIMEOUT_SECONDS (default 5).
"""

import hashlib
import hmac
import os
from functools import cache

from cloud.aws.secrets_manager import secrets_manager_reader
from cloud.settings import non_negative_float
from gcp_secret_manager import secret_manager_reader
from lib.secret_store import SecretReader, cached_secret_reader, file_secret_reader
from lib.sender_tokens import TOKEN_SECRET_PREFIX, accepted_tokens, token_secret_id

TOKEN_HEADER = "X-Webhook-Token"
FILE_STORE = "file"
GCP_SECRET_MANAGER_STORE = "gcp-secret-manager"
AWS_SECRETS_MANAGER_STORE = "aws-secrets-manager"
STORES = (FILE_STORE, GCP_SECRET_MANAGER_STORE, AWS_SECRETS_MANAGER_STORE)
DEFAULT_CACHE_SECONDS = "60"
DEFAULT_STORE_TIMEOUT_SECONDS = "5"


def token_matches(presented: bytes, accepted: list[bytes]) -> bool:
    """Return whether presented equals one of the accepted tokens, comparing every one in constant time."""
    presented_digest = hashlib.sha256(presented).digest()
    matches = [
        hmac.compare_digest(presented_digest, hashlib.sha256(token).digest())
        for token in accepted
    ]
    return any(matches)


def store_reader(environ) -> SecretReader:
    """Return the uncached secret reader SECRET_STORE selects, raising ValueError naming the missing or wrong setting."""
    store = environ.get("SECRET_STORE", "")
    if store == FILE_STORE:
        directory = environ.get("SECRETS_DIR", "")
        if not directory:
            raise ValueError(
                "SECRET_STORE=file needs SECRETS_DIR, the directory holding one file per secret"
            )
        return file_secret_reader(directory)
    if store == GCP_SECRET_MANAGER_STORE:
        project_id = environ.get("SECRET_MANAGER_PROJECT_ID", "")
        if not project_id:
            raise ValueError(
                "SECRET_STORE=gcp-secret-manager needs SECRET_MANAGER_PROJECT_ID, "
                "the Google Cloud project holding the secrets"
            )
        return secret_manager_reader(
            project_id,
            float(environ.get("SECRET_STORE_TIMEOUT_SECONDS", DEFAULT_STORE_TIMEOUT_SECONDS)),
        )
    if store == AWS_SECRETS_MANAGER_STORE:
        return secrets_manager_reader(
            environ,
            non_negative_float(environ, "SECRET_STORE_TIMEOUT_SECONDS", DEFAULT_STORE_TIMEOUT_SECONDS),
        )
    raise ValueError(f"SECRET_STORE must be one of {', '.join(STORES)}, got {store!r}")


def reader_from_environment(environ) -> SecretReader:
    """Return the cached secret reader configured by environ."""
    return cached_secret_reader(
        store_reader(environ),
        float(environ.get("SECRET_CACHE_SECONDS", DEFAULT_CACHE_SECONDS)),
    )


@cache
def token_reader() -> SecretReader:
    """Return the process-wide secret reader configured by the environment, created on first use."""
    return reader_from_environment(os.environ)
