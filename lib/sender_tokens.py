"""The naming and format of sender tokens, shared by the receiver that checks them and the operator CLI that issues them.

A sender token authenticates the POSTs of one project and source. The accepted
tokens live in a secret store (lib.secret_store) under
token_secret_id(project, source), "webhook-token--<project>--<source>": slugs
never contain "--", so the id names exactly one project and source. The
secret holds one token per line, so a token can be rotated without downtime
(add the new line, move the sender, remove the old line); accepted_tokens
reads those lines back. infra/gcp and infra/aws grant the receiver read access
to the prefix TOKEN_SECRET_PREFIX followed by "--" and nothing else.
"""

TOKEN_SECRET_PREFIX = "webhook-token"


def token_secret_id(project: str, source: str) -> str:
    """Return the id of the secret holding the accepted tokens of project and source."""
    return f"{TOKEN_SECRET_PREFIX}--{project}--{source}"


def accepted_tokens(secret_value: bytes) -> list[bytes]:
    """Return the non-empty lines of a secret value, stripped of surrounding whitespace."""
    return [line.strip() for line in secret_value.splitlines() if line.strip()]
