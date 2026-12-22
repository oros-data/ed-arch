"""Building the boto3 clients of the AWS adapters from the environment, with no region, account or endpoint built in.

region(environ) is AWS_REGION, else AWS_DEFAULT_REGION, and an adapter
refuses to be built without one, so the region is always chosen by whoever
runs the service (ECS and Lambda set AWS_REGION themselves). The endpoint is
the AWS one unless AWS_ENDPOINT_URL_<SERVICE> or AWS_ENDPOINT_URL names
another, the precedence the AWS SDKs use: that is how compose points the
services at the moto and DynamoDB Local emulators. Credentials come from the
SDK's default chain (environment, container or instance role) and are never
read or logged here.

aws_client builds one client with a connect and read timeout, the SDK's
standard retry mode and a connection pool sized for the threads that share
it. boto3 clients are thread safe but sessions are not, so every client gets
its own session.
"""

from collections.abc import Mapping
from typing import Any

import boto3
from botocore.config import Config

ENDPOINT_VARIABLES = {
    "dynamodb": "AWS_ENDPOINT_URL_DYNAMODB",
    "sns": "AWS_ENDPOINT_URL_SNS",
    "sqs": "AWS_ENDPOINT_URL_SQS",
    "secretsmanager": "AWS_ENDPOINT_URL_SECRETS_MANAGER",
}
GENERAL_ENDPOINT_VARIABLE = "AWS_ENDPOINT_URL"
MAX_ATTEMPTS = 3
DEFAULT_CONNECTIONS = 10


def region(environ: Mapping[str, str]) -> str:
    """Return AWS_REGION, else AWS_DEFAULT_REGION, raising ValueError when neither is set."""
    chosen = environ.get("AWS_REGION") or environ.get("AWS_DEFAULT_REGION")
    if not chosen:
        raise ValueError(
            "AWS_REGION is not set; set it (or AWS_DEFAULT_REGION) to the AWS region that holds "
            "the table, topic, queue and secrets"
        )
    return chosen


def endpoint_url(environ: Mapping[str, str], service: str) -> str | None:
    """Return the endpoint override of service, AWS_ENDPOINT_URL_<SERVICE> before AWS_ENDPOINT_URL, or None for AWS itself."""
    return environ.get(ENDPOINT_VARIABLES[service]) or environ.get(GENERAL_ENDPOINT_VARIABLE) or None


def describe(environ: Mapping[str, str], service: str) -> str:
    """Return where service is reached, naming the settings, for the check text of an adapter's error lines."""
    return (
        f"AWS {service} is reachable in region {region(environ)} at "
        f"{ENDPOINT_VARIABLES[service]} or {GENERAL_ENDPOINT_VARIABLE}="
        f"{endpoint_url(environ, service) or ''} (empty means AWS itself), with credentials "
        f"from the default chain"
    )


def aws_client(
    service: str,
    environ: Mapping[str, str],
    read_timeout: float,
    connections: int = DEFAULT_CONNECTIONS,
) -> Any:
    """Return a new boto3 client of service in the region and at the endpoint environ names.

    Raises RuntimeError when the default chain finds no credentials, so a
    missing role or key fails when the client is made, naming what to check,
    instead of on its first call.
    """
    session = boto3.session.Session()
    if session.get_credentials() is None:
        raise RuntimeError(
            f"no AWS credentials found for {service}: check the task or function role, or "
            "AWS_ACCESS_KEY_ID and AWS_SECRET_ACCESS_KEY (any value works against an emulator)"
        )
    return session.client(
        service,
        region_name=region(environ),
        endpoint_url=endpoint_url(environ, service),
        config=Config(
            connect_timeout=read_timeout,
            read_timeout=read_timeout,
            retries={"mode": "standard", "max_attempts": MAX_ATTEMPTS},
            max_pool_connections=connections,
        ),
    )
