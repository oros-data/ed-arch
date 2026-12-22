"""Runs infra/aws/bootstrap.sh against a fake aws CLI and evaluates the IAM policies it renders, for tests.

run_bootstrap puts a fake aws CLI first on the PATH that records every call
and keeps a copy of every policy document it is given, so a test sees what
the script would create in a real account without one. evaluate decides an
(action, resource) request against rendered policy documents the way IAM
does for one identity: an explicit deny wins, otherwise some allow must
match, each statement matching on its actions, its resources and every
condition it sets. Only the condition operators the templates use are
known; any other one fails the test instead of being guessed.
"""

import json
import os
import subprocess
from fnmatch import fnmatchcase
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
AWS = ROOT / "infra" / "aws"
BOOTSTRAP = AWS / "bootstrap.sh"
TEMPLATES = AWS / "bootstrap"

ACCOUNT = "000011112222"
REGION = "xx-test-1"
REPOSITORY = "example-owner/example-repo"
BOUNDARY_ARN = "arn:aws:iam::%s:policy/ed-arch-workload-boundary" % ACCOUNT
BUCKET = "ed-arch-tfstate-%s-%s" % (ACCOUNT, REGION)
DEPLOY_ROLE_ARN = "arn:aws:iam::%s:role/ed-arch-deploy" % ACCOUNT
PLAN_ROLE_ARN = "arn:aws:iam::%s:role/ed-arch-plan" % ACCOUNT
REPOSITORY_ID = "1000000001"
OWNER_ID = "2000000002"
IMMUTABLE_REPOSITORY = "example-owner@%s/example-repo@%s" % (OWNER_ID, REPOSITORY_ID)
INPUTS = {
    "AWS_ACCOUNT_ID": ACCOUNT,
    "AWS_REGION": REGION,
    "GITHUB_REPOSITORY": REPOSITORY,
    "GITHUB_REPOSITORY_ID": REPOSITORY_ID,
    "GITHUB_REPOSITORY_OWNER_ID": OWNER_ID,
}
DEPLOY_MANAGED_POLICIES = {
    "ed-arch-deploy-data": "deploy-data-policy.json",
    "ed-arch-deploy-compute": "deploy-compute-policy.json",
    "ed-arch-deploy-network": "deploy-network-policy.json",
}
DEPLOY_DOCUMENTS = ["deploy-policy.json", *DEPLOY_MANAGED_POLICIES.values()]

FAKE_AWS = r"""#!/bin/sh
printf '%s\n' "$*" >> "$FAKE_AWS_LOG"
for argument in "$@"; do
  case "$argument" in
    file://*) cp "${argument#file://}" "$FAKE_AWS_FILES/" ;;
  esac
done
case "$1 $2" in
  "sts get-caller-identity")
    case "$*" in
      *Account*) echo "$FAKE_CALLER_ACCOUNT" ;;
      *) echo "$FAKE_CALLER_ARN" ;;
    esac
    ;;
  "s3api head-bucket")
    case " $FAKE_EXISTING " in
      *" bucket "*) case "$*" in *BucketRegion*) echo "$FAKE_BUCKET_REGION" ;; esac ;;
      *) exit 254 ;;
    esac
    ;;
  "iam get-open-id-connect-provider")
    case " $FAKE_EXISTING " in *" oidc "*) ;; *) exit 254 ;; esac
    ;;
  "iam get-role")
    case " $FAKE_EXISTING " in *" role "*) ;; *) exit 254 ;; esac
    ;;
  "iam get-policy")
    case " $FAKE_EXISTING " in *" boundary "*) ;; *) exit 254 ;; esac
    ;;
  "iam list-policy-versions")
    case "$*" in
      *length*) echo "${FAKE_VERSION_COUNT:-1}" ;;
      *) echo "v1" ;;
    esac
    ;;
  "iam list-attached-role-policies")
    echo "${FAKE_ATTACHED:-None}"
    ;;
esac
exit 0
"""


def run_bootstrap(
    tmp_path: Path,
    arguments: list[str] | None = None,
    inputs: dict[str, str] | None = None,
    fake: dict[str, str] | None = None,
) -> tuple[subprocess.CompletedProcess[str], list[str], Path]:
    """Run infra/aws/bootstrap.sh with a bare environment and the fake aws CLI first on the PATH; return the result, the aws calls and the folder of policy documents."""
    bin_dir = tmp_path / "bin"
    files = tmp_path / "files"
    bin_dir.mkdir(exist_ok=True)
    files.mkdir(exist_ok=True)
    (bin_dir / "aws").write_text(FAKE_AWS)
    (bin_dir / "aws").chmod(0o755)
    log = tmp_path / "aws.log"
    log.write_text("")
    environment = {
        "PATH": "%s:%s" % (bin_dir, os.environ["PATH"]),
        "FAKE_AWS_LOG": str(log),
        "FAKE_AWS_FILES": str(files),
        "FAKE_CALLER_ACCOUNT": ACCOUNT,
        "FAKE_CALLER_ARN": "arn:aws:sts::%s:assumed-role/Admin/someone" % ACCOUNT,
        "FAKE_EXISTING": "",
        "FAKE_BUCKET_REGION": REGION,
        **(INPUTS if inputs is None else inputs),
        **(fake or {}),
    }
    result = subprocess.run(
        ["sh", str(BOOTSTRAP), *(arguments or [])],
        capture_output=True,
        text=True,
        env=environment,
        check=False,
    )
    return result, log.read_text().splitlines(), files


def mutating(calls: list[str]) -> list[str]:
    """Return the aws calls that change something: everything but the reads the script makes."""
    reads = ("sts get-caller-identity", "s3api head-bucket", "iam get-", "iam list-")
    return [call for call in calls if not call.startswith(reads)]


def policy(files: Path, name: str) -> dict:
    """Load a rendered policy document the fake aws CLI kept."""
    return json.loads((files / name).read_text())


def deploy_policy(files: Path) -> dict:
    """Return every statement the deploy role gets, its inline policy and its managed policies, as one document."""
    return {"Statement": [statement for name in DEPLOY_DOCUMENTS for statement in policy(files, name)["Statement"]]}


def statements(document: dict, effect: str = "Allow") -> list[dict]:
    """Return the statements of a policy document with the given effect."""
    return [statement for statement in document["Statement"] if statement["Effect"] == effect]


def as_list(value: str | list[str]) -> list[str]:
    """Return a policy element that may be one string or a list as a list."""
    return [value] if isinstance(value, str) else value


def actions(statement: dict) -> list[str]:
    """Return a statement's actions as a list."""
    return as_list(statement["Action"])


def resources(statement: dict) -> list[str]:
    """Return a statement's resources as a list."""
    return as_list(statement["Resource"])


def condition_holds(operator: str, key: str, expected: str | list[str], context: dict[str, str | list[str]]) -> bool:
    """Decide one condition key of one operator against the request context, as IAM does for the operators the templates use."""
    wanted = as_list(expected)
    if operator == "Null":
        return (key not in context) == (wanted == ["true"])
    if operator.startswith("ForAllValues:"):
        inner = operator.removeprefix("ForAllValues:")
        return all(condition_holds(inner, key, wanted, {key: value}) for value in as_list(context.get(key, [])))
    if key not in context:
        return False
    given = as_list(context[key])
    if operator in ("StringEquals", "ArnEquals"):
        return any(value == pattern for value in given for pattern in wanted)
    if operator in ("StringLike", "ArnLike"):
        return any(fnmatchcase(value, pattern) for value in given for pattern in wanted)
    if operator == "Bool":
        return any(value.lower() == pattern for value in given for pattern in wanted)
    raise AssertionError("the policy evaluator of the tests does not know the condition operator %s" % operator)


def statement_matches(statement: dict, action: str, resource: str, context: dict[str, str | list[str]]) -> bool:
    """Whether a statement applies to an action on a resource with the given request context."""
    if not any(fnmatchcase(action.lower(), pattern.lower()) for pattern in actions(statement)):
        return False
    if not any(fnmatchcase(resource, pattern) for pattern in resources(statement)):
        return False
    return all(
        condition_holds(operator, key, expected, context)
        for operator, keys in statement.get("Condition", {}).items()
        for key, expected in keys.items()
    )


def evaluate(document: dict, action: str, resource: str, context: dict[str, str | list[str]]) -> str:
    """Return "allow", "deny" (an explicit deny matches) or "implicit-deny" for one request against a policy document."""
    if any(statement_matches(s, action, resource, context) for s in statements(document, "Deny")):
        return "deny"
    if any(statement_matches(s, action, resource, context) for s in statements(document)):
        return "allow"
    return "implicit-deny"
