"""AWS Secrets Manager reader for the lib.secret_store interface, shared by the receiver's sender tokens and the processor's key rings.

secrets_manager_reader(environ, timeout_seconds, version_stage) returns a
reader that gets the version of each secret in version_stage (default
AWSCURRENT), in the region and at the endpoint cloud.aws.clients reads from
environ (AWS_REGION is required, AWS_ENDPOINT_URL_SECRETS_MANAGER or
AWS_ENDPOINT_URL target an emulator). The secret id is the secret's name, the
same id as in Secret Manager and in the local file store.

A secret that does not exist, that has no value in that stage yet (as
infra/aws/secrets.tf creates them) or that is scheduled for deletion reads as
None; any other error (access denied, unreachable endpoint, timeout,
throttling) is raised, so a caller never takes an unreadable store for a
missing secret. Secrets Manager answers a read of a secret pending deletion
with InvalidRequestException, an error it also uses for other invalid
requests, so only that one is told apart, by its message; any other
InvalidRequestException is raised.

Grant the role secretsmanager:GetSecretValue on the secret ARNs, for sender
tokens on the name prefix (arn:...:secret:webhook-token--*, as
infra/aws/iam.tf does): a grant on single secrets makes a missing secret
answer AccessDeniedException instead of ResourceNotFoundException, which is
raised as a store error rather than read as a missing secret.
"""

import re
from collections.abc import Mapping

from botocore.exceptions import ClientError

from cloud.aws.clients import aws_client, region
from cloud.lazy import lazily
from lib.secret_store import SecretReader, check_secret_id

CURRENT_STAGE = "AWSCURRENT"
MISSING_CODES = frozenset({"ResourceNotFoundException"})
PENDING_DELETION = re.compile(r"marked (for )?delet", re.IGNORECASE)


def missing_secret(error: ClientError) -> bool:
    """Return whether a GetSecretValue error means there is no readable secret value, as opposed to a store failure."""
    details = error.response.get("Error", {})
    if details.get("Code") in MISSING_CODES:
        return True
    return details.get("Code") == "InvalidRequestException" and bool(
        PENDING_DELETION.search(details.get("Message", ""))
    )


def secrets_manager_reader(
    environ: Mapping[str, str],
    timeout_seconds: float,
    version_stage: str = CURRENT_STAGE,
    client_factory=aws_client,
) -> SecretReader:
    """Return a reader of each secret's version in version_stage, raising ValueError when no region is set or the stage is empty."""
    region(environ)
    if not version_stage:
        raise ValueError("the Secrets Manager version stage is empty; leave it unset for AWSCURRENT")
    client = lazily(lambda: client_factory("secretsmanager", environ, timeout_seconds))

    def read(secret_id: str) -> bytes | None:
        """Return the secret's value in version_stage, or None when the secret or that value does not exist."""
        name = check_secret_id(secret_id)
        try:
            response = client().get_secret_value(SecretId=name, VersionStage=version_stage)
        except ClientError as error:
            if missing_secret(error):
                return None
            raise
        if "SecretBinary" in response:
            return bytes(response["SecretBinary"])
        return response["SecretString"].encode("utf-8")

    return read
