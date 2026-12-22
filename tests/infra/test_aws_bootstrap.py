"""Checks the AWS one-time bootstrap, the state backend of infra/aws and the two AWS workflows.

infra/aws/bootstrap.sh runs against a fake aws CLI that records every call
and keeps a copy of every policy document it is given, so the tests see what
the script would create in a real account without one: the inputs it
refuses, the account check that stops it before any change, the create and
update paths of a first run and a rerun, the policies after rendering, and
the gh variable commands it prints. Apart from the optional ones, the
workflows must read only the variables the bootstrap prints, assume the role meant for their trigger and
pin every action to a commit.
"""

import json
import os
import re
import shlex
import shutil
import subprocess
from fnmatch import fnmatchcase
from pathlib import Path

import pytest
import yaml

from aws_bootstrap import (
    ACCOUNT,
    AWS,
    BOOTSTRAP,
    BOUNDARY_ARN,
    BUCKET,
    DEPLOY_DOCUMENTS,
    DEPLOY_MANAGED_POLICIES,
    DEPLOY_ROLE_ARN,
    IMMUTABLE_REPOSITORY,
    INPUTS,
    OWNER_ID,
    PLAN_ROLE_ARN,
    REGION,
    REPOSITORY,
    REPOSITORY_ID,
    ROOT,
    TEMPLATES,
    actions,
    deploy_policy,
    mutating,
    policy,
    resources,
    run_bootstrap,
    statements,
)

WORKFLOWS = ROOT / ".github" / "workflows"
PLAN_WORKFLOW = WORKFLOWS / "plan-aws.yml"
DEPLOY_WORKFLOW = WORKFLOWS / "deploy-aws.yml"

PRINTED_VARIABLES = {
    "AWS_ACCOUNT_ID": ACCOUNT,
    "AWS_REGION": REGION,
    "AWS_DEPLOY_ROLE_ARN": DEPLOY_ROLE_ARN,
    "AWS_PLAN_ROLE_ARN": PLAN_ROLE_ARN,
    "AWS_STATE_BUCKET": BUCKET,
}
OPTIONAL_VARIABLES = {"CHECK_RUNNER", "DEPLOY_RUNNER", "AWS_RDS_POSTGRES"}
READ_ONLY_ACTION = re.compile(r"^[a-z0-9-]+:(Get|List|Describe)[A-Za-z]*\*?$")
DATA_READS = {
    "dynamodb:BatchGetItem",
    "dynamodb:GetItem",
    "dynamodb:Query",
    "dynamodb:Scan",
    "secretsmanager:GetSecretValue",
    "sqs:ReceiveMessage",
    "ecr:BatchGetImage",
    "ecr:GetDownloadUrlForLayer",
    "logs:FilterLogEvents",
    "logs:GetLogEvents",
    "logs:GetQueryResults",
    "logs:StartQuery",
}
REGION_NAME = re.compile(
    r"\b(?:(?:us|europe|asia|australia|me|africa|northamerica|southamerica)-[a-z]+[0-9]+"
    r"|(?:us|eu|ap|sa|ca|me|af|il|mx|cn)(?:-gov)?-[a-z]+-[0-9])\b"
)
ACCOUNT_ID = re.compile(r"(?<![0-9])[0-9]{12}(?![0-9])")


@pytest.mark.parametrize(
    "inputs, arguments, missing",
    [
        ({}, [], ["AWS_ACCOUNT_ID", "AWS_REGION", "GITHUB_REPOSITORY"]),
        ({"AWS_ACCOUNT_ID": ACCOUNT, "GITHUB_REPOSITORY": REPOSITORY}, [], ["AWS_REGION"]),
        ({"AWS_REGION": REGION, "GITHUB_REPOSITORY": REPOSITORY}, [], ["AWS_ACCOUNT_ID"]),
        ({"AWS_ACCOUNT_ID": ACCOUNT, "AWS_REGION": REGION}, [], ["GITHUB_REPOSITORY"]),
        ({"AWS_ACCOUNT_ID": ACCOUNT, "GITHUB_REPOSITORY": REPOSITORY}, ["--region", ""], ["AWS_REGION"]),
    ],
)
def test_bootstrap_requires_account_region_and_repository(
    tmp_path: Path, inputs: dict[str, str], arguments: list[str], missing: list[str]
) -> None:
    """Without an account id, a region and a repository the bootstrap exits 2 before any aws call, naming each missing one."""
    result, calls, _ = run_bootstrap(tmp_path, arguments, inputs)
    assert result.returncode == 2, result.stderr
    for name in ("AWS_ACCOUNT_ID", "AWS_REGION", "GITHUB_REPOSITORY"):
        assert ("bootstrap: %s is not set" % name in result.stderr) == (name in missing), name
    assert "usage:" in result.stderr
    assert calls == []


@pytest.mark.parametrize(
    "name, value",
    [
        ("AWS_ACCOUNT_ID", "12345"),
        ("AWS_ACCOUNT_ID", "00001111222a"),
        ("AWS_REGION", "Region 1"),
        ("GITHUB_REPOSITORY", "no-owner"),
        ("GITHUB_REPOSITORY", "owner/repo/extra"),
        ("DEPLOY_BRANCH", "release/*"),
        ("DEPLOY_BRANCH", "a|b"),
    ],
)
def test_bootstrap_rejects_malformed_inputs(tmp_path: Path, name: str, value: str) -> None:
    """An input that would not form a valid ARN, bucket name or exact sub claim stops the bootstrap before any aws call."""
    result, calls, _ = run_bootstrap(tmp_path, inputs={**INPUTS, name: value})
    assert result.returncode == 2, result.stderr
    assert "bootstrap: %s=%s is not valid" % (name, value) in result.stderr
    assert calls == []


def test_bootstrap_rejects_unknown_arguments_and_options_without_a_value(tmp_path: Path) -> None:
    """An unknown argument, or an option given last with no value, stops the bootstrap with the usage line."""
    result, _, _ = run_bootstrap(tmp_path, ["--zone", "x"])
    assert result.returncode == 2 and "unknown argument --zone" in result.stderr
    result, _, _ = run_bootstrap(tmp_path, ["--account"])
    assert result.returncode == 2 and "bootstrap: --account needs a value" in result.stderr


def test_bootstrap_refuses_credentials_of_another_account(tmp_path: Path) -> None:
    """Credentials of any other account stop the bootstrap after the identity check and before any change."""
    result, calls, _ = run_bootstrap(tmp_path, fake={"FAKE_CALLER_ACCOUNT": "999988887777"})
    assert result.returncode == 1
    assert "belong to account 999988887777, not AWS_ACCOUNT_ID=%s" % ACCOUNT in result.stderr
    assert calls and all(call.startswith("sts get-caller-identity") for call in calls)


def test_bootstrap_refuses_another_partition(tmp_path: Path) -> None:
    """Credentials outside the aws partition stop the bootstrap, since every ARN it writes is arn:aws:."""
    result, calls, _ = run_bootstrap(
        tmp_path, fake={"FAKE_CALLER_ARN": "arn:aws-cn:sts::%s:assumed-role/Admin/someone" % ACCOUNT}
    )
    assert result.returncode == 1
    assert "not in the standard aws partition" in result.stderr
    assert mutating(calls) == []


def test_first_run_creates_everything_and_prints_the_variables(tmp_path: Path) -> None:
    """In an empty account the bootstrap creates the bucket, the provider, the boundary, both roles and the deploy role's managed policies, then prints one gh command per variable with its value."""
    result, calls, files = run_bootstrap(
        tmp_path,
        ["--account", ACCOUNT, "--region", REGION, "--repository", REPOSITORY],
        inputs={"GITHUB_REPOSITORY_ID": REPOSITORY_ID, "GITHUB_REPOSITORY_OWNER_ID": OWNER_ID},
    )
    assert result.returncode == 0, result.stderr
    changes = mutating(calls)
    assert "s3 mb s3://%s --region %s" % (BUCKET, REGION) in changes
    for setting in (
        "put-public-access-block",
        "put-bucket-ownership-controls",
        "put-bucket-versioning",
        "put-bucket-encryption",
        "put-bucket-policy",
    ):
        assert any(call.startswith("s3api %s --bucket %s --expected-bucket-owner %s" % (setting, BUCKET, ACCOUNT)) for call in changes), setting
    assert any("BlockPublicAcls=true,IgnorePublicAcls=true,BlockPublicPolicy=true,RestrictPublicBuckets=true" in call for call in changes)
    assert any("Status=Enabled" in call for call in changes)
    assert any(
        call.startswith("iam create-open-id-connect-provider --url https://token.actions.githubusercontent.com --client-id-list sts.amazonaws.com")
        for call in changes
    )
    for role in ("ed-arch-deploy", "ed-arch-plan"):
        assert any(call.startswith("iam create-role --role-name %s " % role) for call in changes), role
        assert any(call.startswith("iam put-role-policy --role-name %s --policy-name %s " % (role, role)) for call in changes), role
    assert not any(call.startswith(("iam update-", "iam add-client-id")) for call in changes)
    printed = [line for line in result.stdout.splitlines() if line.startswith("gh variable set ")]
    assert printed == [
        "gh variable set %s --repo %s --body %s" % (name, REPOSITORY, value) for name, value in PRINTED_VARIABLES.items()
    ]
    assert sorted(path.name for path in files.iterdir()) == sorted(
        [*DEPLOY_DOCUMENTS, "deploy-trust.json", "plan-policy.json", "plan-trust.json", "state-bucket-policy.json", "workload-boundary.json"]
    )
    assert any(call.startswith("iam create-policy --policy-name ed-arch-workload-boundary ") for call in changes)
    assert not any(call.startswith("iam create-policy-version") for call in changes)
    created = [call.split()[3] for call in changes if call.startswith(("iam create-policy ", "iam create-role "))]
    assert created == ["ed-arch-workload-boundary", "ed-arch-deploy", *DEPLOY_MANAGED_POLICIES, "ed-arch-plan"]
    for name, document in DEPLOY_MANAGED_POLICIES.items():
        assert any(call.startswith("iam create-policy --policy-name %s --policy-document file://" % name) and call.split()[5].endswith("/" + document) for call in changes), name
    attached = [call for call in changes if call.startswith("iam attach-role-policy ")]
    assert attached == [
        "iam attach-role-policy --role-name ed-arch-deploy --policy-arn arn:aws:iam::%s:policy/%s" % (ACCOUNT, name) for name in DEPLOY_MANAGED_POLICIES
    ]


def test_rerun_updates_in_place(tmp_path: Path) -> None:
    """With everything already there the bootstrap creates nothing: it reapplies the bucket settings, adds the audience and rewrites both roles' trust and policy."""
    result, calls, _ = run_bootstrap(tmp_path, fake={"FAKE_EXISTING": "bucket oidc role boundary"})
    assert result.returncode == 0, result.stderr
    changes = mutating(calls)
    assert not any(call.startswith(("s3 mb", "iam create-role", "iam create-policy ", "iam create-open")) for call in changes)
    assert any(
        call.startswith("iam add-client-id-to-open-id-connect-provider --open-id-connect-provider-arn arn:aws:iam::%s:oidc-provider/token.actions.githubusercontent.com --client-id sts.amazonaws.com" % ACCOUNT)
        for call in changes
    )
    for role in ("ed-arch-deploy", "ed-arch-plan"):
        assert any(call.startswith("iam update-assume-role-policy --role-name %s " % role) for call in changes), role
        assert any(call.startswith("iam put-role-policy --role-name %s " % role) for call in changes), role
    assert any(call.startswith("s3api put-bucket-policy") for call in changes)
    for policy_arn in [BOUNDARY_ARN, *("arn:aws:iam::%s:policy/%s" % (ACCOUNT, name) for name in DEPLOY_MANAGED_POLICIES)]:
        assert any(call.startswith("iam create-policy-version --policy-arn %s " % policy_arn) and "--set-as-default" in call for call in changes), policy_arn
    assert not any(call.startswith(("iam create-policy ", "iam delete-policy-version")) for call in changes)
    assert len([call for call in changes if call.startswith("iam attach-role-policy --role-name ed-arch-deploy ")]) == len(DEPLOY_MANAGED_POLICIES)


def test_rerun_makes_room_for_a_new_boundary_version_when_five_exist(tmp_path: Path) -> None:
    """With five versions of the boundary policy the oldest non-default one is deleted before the new default version is created."""
    result, calls, _ = run_bootstrap(tmp_path, fake={"FAKE_EXISTING": "boundary", "FAKE_VERSION_COUNT": "5"})
    assert result.returncode == 0, result.stderr
    changes = mutating(calls)
    deleted = next(i for i, call in enumerate(changes) if call.startswith("iam delete-policy-version --policy-arn %s --version-id v1" % BOUNDARY_ARN))
    created = next(i for i, call in enumerate(changes) if call.startswith("iam create-policy-version"))
    assert deleted < created


def test_rerun_refuses_a_bucket_in_another_region(tmp_path: Path) -> None:
    """A state bucket of that name in another region stops the bootstrap before it changes the bucket."""
    result, calls, _ = run_bootstrap(tmp_path, fake={"FAKE_EXISTING": "bucket", "FAKE_BUCKET_REGION": "yy-test-2"})
    assert result.returncode == 1
    assert "exists in region yy-test-2, not %s" % REGION in result.stderr
    assert mutating(calls) == []


def test_bootstrap_warns_about_managed_policies_it_did_not_grant(tmp_path: Path) -> None:
    """A managed policy someone attached to a bootstrap role is named in a warning and left in place."""
    attached = "arn:aws:iam::aws:policy/AdministratorAccess"
    result, calls, _ = run_bootstrap(tmp_path, fake={"FAKE_ATTACHED": attached})
    assert result.returncode == 0, result.stderr
    assert "ed-arch-deploy also has these managed policies attached" in result.stderr and attached in result.stderr
    assert "ed-arch-plan also has these managed policies attached" in result.stderr
    assert not any(call.startswith("iam detach-role-policy") for call in calls)


def test_bootstrap_does_not_warn_about_the_deploy_policies_it_attaches(tmp_path: Path) -> None:
    """The deploy role's own managed policies are expected on it, so only another policy is named in the warning."""
    own = " ".join("arn:aws:iam::%s:policy/%s" % (ACCOUNT, name) for name in DEPLOY_MANAGED_POLICIES)
    result, _, _ = run_bootstrap(tmp_path, fake={"FAKE_ATTACHED": own})
    assert result.returncode == 0, result.stderr
    assert "ed-arch-deploy also has" not in result.stderr
    assert "ed-arch-plan also has these managed policies attached" in result.stderr and own in result.stderr


@pytest.fixture(name="rendered")
def rendered_policies(tmp_path: Path) -> Path:
    """Run the bootstrap once for the branch release/next and return the folder of rendered policy documents."""
    result, _, files = run_bootstrap(tmp_path, inputs={**INPUTS, "DEPLOY_BRANCH": "release/next"})
    assert result.returncode == 0, result.stderr
    return files


def test_rendered_documents_have_no_placeholder_left(rendered: Path) -> None:
    """Every @NAME@ placeholder of the templates is replaced."""
    for path in rendered.iterdir():
        assert not re.search(r"@[A-Z_]+@", path.read_text()), path.name


def test_deploy_role_trusts_only_the_deploy_branch_and_version_tags(rendered: Path) -> None:
    """Only a GitHub token for sts.amazonaws.com of the repository, on the deploy branch or a v* tag, may assume the deploy role."""
    trust = policy(rendered, "deploy-trust.json")
    provider = "arn:aws:iam::%s:oidc-provider/token.actions.githubusercontent.com" % ACCOUNT
    subjects = []
    for statement in statements(trust):
        assert statement["Principal"] == {"Federated": provider}
        assert statement["Action"] == "sts:AssumeRoleWithWebIdentity"
        condition = statement["Condition"]
        assert condition["StringEquals"]["token.actions.githubusercontent.com:aud"] == "sts.amazonaws.com"
        assert set(condition) <= {"StringEquals", "StringLike"}
        for operator in ("StringEquals", "StringLike"):
            subject = condition.get(operator, {}).get("token.actions.githubusercontent.com:sub")
            if subject is not None:
                subjects.append((operator, subject))
    assert sorted(subjects) == [
        ("StringEquals", ["repo:%s:ref:refs/heads/release/next" % name for name in (REPOSITORY, IMMUTABLE_REPOSITORY)]),
        ("StringLike", ["repo:%s:ref:refs/tags/v*" % name for name in (REPOSITORY, IMMUTABLE_REPOSITORY)]),
    ]
    assert len(statements(trust)) == 2 and not statements(trust, "Deny")


def test_plan_role_trusts_only_pull_requests(rendered: Path) -> None:
    """Only a pull request token of the repository may assume the plan role."""
    (statement,) = policy(rendered, "plan-trust.json")["Statement"]
    assert statement["Effect"] == "Allow"
    assert statement["Action"] == "sts:AssumeRoleWithWebIdentity"
    assert statement["Condition"] == {
        "StringEquals": {
            "token.actions.githubusercontent.com:aud": "sts.amazonaws.com",
            "token.actions.githubusercontent.com:sub": ["repo:%s:pull_request" % name for name in (REPOSITORY, IMMUTABLE_REPOSITORY)],
        }
    }


FAKE_GH = r"""#!/bin/sh
printf '%s\n' "$*" >> "$FAKE_GH_LOG"
[ "$1 $2" = "api repos/$FAKE_GH_REPOSITORY" ] || exit 1
printf '%s\n%s\n%s\n' "$FAKE_GH_FULL_NAME" "$FAKE_GH_ID" "$FAKE_GH_OWNER_ID"
"""


def run_bootstrap_with_gh(tmp_path: Path, inputs: dict[str, str], full_name: str = REPOSITORY) -> tuple[subprocess.CompletedProcess[str], list[str], Path, list[str]]:
    """Run the bootstrap with a fake gh CLI first on the PATH that answers gh api repos/<repository> with full_name and the two ids; also return the gh calls."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(parents=True)
    (bin_dir / "gh").write_text(FAKE_GH)
    (bin_dir / "gh").chmod(0o755)
    gh_log = tmp_path / "gh.log"
    gh_log.write_text("")
    fake = {
        "FAKE_GH_LOG": str(gh_log),
        "FAKE_GH_REPOSITORY": REPOSITORY,
        "FAKE_GH_FULL_NAME": full_name,
        "FAKE_GH_ID": REPOSITORY_ID,
        "FAKE_GH_OWNER_ID": OWNER_ID,
    }
    result, calls, files = run_bootstrap(tmp_path, inputs=inputs, fake=fake)
    return result, calls, files, gh_log.read_text().splitlines()


def test_bootstrap_looks_up_the_repository_ids_with_gh(tmp_path: Path) -> None:
    """Without GITHUB_REPOSITORY_ID and GITHUB_REPOSITORY_OWNER_ID the bootstrap reads both from gh api, so the immutable subject never needs typing."""
    inputs = {name: value for name, value in INPUTS.items() if name not in ("GITHUB_REPOSITORY_ID", "GITHUB_REPOSITORY_OWNER_ID")}
    result, _, files, gh_calls = run_bootstrap_with_gh(tmp_path, inputs)
    assert result.returncode == 0, result.stderr
    assert gh_calls and all(call.startswith("api repos/%s " % REPOSITORY) for call in gh_calls)
    (statement,) = policy(files, "plan-trust.json")["Statement"]
    assert "repo:%s:pull_request" % IMMUTABLE_REPOSITORY in statement["Condition"]["StringEquals"]["token.actions.githubusercontent.com:sub"]


def test_bootstrap_uses_given_ids_without_gh(tmp_path: Path) -> None:
    """With both ids given the bootstrap never calls gh."""
    result, _, _, gh_calls = run_bootstrap_with_gh(tmp_path, INPUTS)
    assert result.returncode == 0, result.stderr
    assert gh_calls == []


def test_bootstrap_refuses_a_repository_name_in_another_letter_case(tmp_path: Path) -> None:
    """A repository GitHub names with other letter case stops the bootstrap before any aws call, since the classic sub claim is compared exactly."""
    inputs = {name: value for name, value in INPUTS.items() if name != "GITHUB_REPOSITORY_ID"}
    result, calls, _, _ = run_bootstrap_with_gh(tmp_path, inputs, full_name="Example-Owner/example-repo")
    assert result.returncode == 2
    assert "GitHub names the repository Example-Owner/example-repo" in result.stderr
    assert calls == []


@pytest.mark.parametrize("name, value", [("GITHUB_REPOSITORY_ID", "12a"), ("GITHUB_REPOSITORY_OWNER_ID", "0"), ("GITHUB_REPOSITORY_ID", "1*")])
def test_bootstrap_rejects_malformed_repository_ids(tmp_path: Path, name: str, value: str) -> None:
    """A repository or owner id that is not a positive number stops the bootstrap before any aws call, so no trust policy gets a pattern in its subject."""
    result, calls, _ = run_bootstrap(tmp_path, inputs={**INPUTS, name: value})
    assert result.returncode == 2
    assert "bootstrap: %s=%s is not valid" % (name, value) in result.stderr
    assert calls == []


def test_plan_role_can_only_read_metadata_and_the_state(rendered: Path) -> None:
    """The plan role only gets, lists and describes; the one object it may read is the state, and never a secret value, a receipt or a message."""
    document = policy(rendered, "plan-policy.json")
    assert not statements(document, "Deny")
    for statement in statements(document):
        for action in actions(statement):
            assert READ_ONLY_ACTION.match(action), action
            assert not any(fnmatchcase(read, action) for read in DATA_READS), action
            assert action.count("*") <= 1 and action.endswith("*") == (action.split(":")[1] in {"Get*", "List*", "Describe*"}), action
            assert action != "dynamodb:Get*", action
            if action == "s3:GetObject":
                assert resources(statement) == ["arn:aws:s3:::%s/ed-arch/*" % BUCKET]


def test_deploy_role_is_scoped_to_the_account_region_and_names(rendered: Path) -> None:
    """No deploy action is a service wildcard or a data read, every resource is in the account and region (a "*" only within the region), and the bootstrap roles are denied."""
    document = deploy_policy(rendered)
    for statement in statements(document):
        for action in actions(statement):
            assert action != "*" and not action.endswith(":*"), action
            assert action not in DATA_READS and not any(fnmatchcase(read, action) for read in DATA_READS), action
        for resource in resources(statement):
            if resource == "*":
                assert statement["Condition"] == {"StringEquals": {"aws:RequestedRegion": REGION}}
            elif resource.startswith("arn:aws:s3:::"):
                assert resource.startswith("arn:aws:s3:::%s" % BUCKET), resource
            elif resource.startswith("arn:aws:iam::"):
                assert resource.startswith("arn:aws:iam::%s:role/" % ACCOUNT), resource
            else:
                assert (":%s:%s:" % (REGION, ACCOUNT)) in resource, resource
    assert not any(action.startswith("iam:") and "OpenIDConnectProvider" in action for statement in statements(document) for action in actions(statement))
    deny = {statement["Sid"]: statement for statement in statements(document, "Deny")}
    assert set(resources(deny["NeverTheBootstrapRoles"])) == {DEPLOY_ROLE_ARN, PLAN_ROLE_ARN}
    assert deny["NeverTheBootstrapRoles"]["Action"] == "iam:*"


def test_deploy_role_writes_roles_only_with_the_boundary_and_cannot_touch_it(rendered: Path) -> None:
    """Every role-writing action is allowed only with the boundary as iam:PermissionsBoundary; removing the boundary, changing its policy or the deploy role's own policies and assuming any role are denied."""
    document = deploy_policy(rendered)
    writes = {"iam:AttachRolePolicy", "iam:CreateRole", "iam:DeleteRolePolicy", "iam:DetachRolePolicy", "iam:PutRolePermissionsBoundary", "iam:PutRolePolicy"}
    role_resource = "arn:aws:iam::%s:role/ed-arch-*" % ACCOUNT
    granted: dict[str, list[dict]] = {}
    for statement in statements(document):
        for action in actions(statement):
            if action.startswith("iam:") and (action in writes or action.startswith(("iam:Put", "iam:Attach", "iam:Create"))):
                granted.setdefault(action, []).append(statement.get("Condition"))
    assert set(granted) == writes | {"iam:CreateServiceLinkedRole"}
    for action in writes:
        assert granted[action] == [{"StringEquals": {"iam:PermissionsBoundary": BOUNDARY_ARN}}], action
    for statement in statements(document):
        if writes & set(actions(statement)):
            assert resources(statement) == [role_resource]
    deny = {statement["Sid"]: statement for statement in statements(document, "Deny")}
    assert deny["NeverRemoveTheBoundary"]["Action"] == "iam:DeleteRolePermissionsBoundary"
    assert resources(deny["NeverRemoveTheBoundary"]) == [role_resource]
    assert deny["NeverChangeTheBoundaryPolicy"]["Action"] == "iam:*"
    assert resources(deny["NeverChangeTheBoundaryPolicy"]) == [BOUNDARY_ARN]
    assert deny["NeverChangeTheDeployPolicies"]["Action"] == "iam:*"
    assert resources(deny["NeverChangeTheDeployPolicies"]) == ["arn:aws:iam::%s:policy/ed-arch-deploy-*" % ACCOUNT]
    assert "sts:AssumeRole" in actions(deny["NeverAssumeARole"]) and resources(deny["NeverAssumeARole"]) == ["*"]
    assert "Condition" not in deny["NeverAssumeARole"]


def test_deploy_role_policies_are_split_only_by_size(rendered: Path) -> None:
    """The inline policy keeps the state, IAM and the denies that guard them; no Sid repeats across the four documents."""
    sids = [statement["Sid"] for name in DEPLOY_DOCUMENTS for statement in policy(rendered, name)["Statement"]]
    assert len(sids) == len(set(sids))
    inline = {statement["Sid"] for statement in policy(rendered, "deploy-policy.json")["Statement"]}
    assert {"StateBucket", "StateAndLockObjects", "ServiceRolesOnlyWithTheBoundary", "NeverTheBootstrapRoles", "NeverRemoveTheBoundary", "NeverChangeTheBoundaryPolicy", "NeverChangeTheDeployPolicies", "NeverAssumeARole"} <= inline


def boundary_resources(files: Path) -> list[str]:
    """Return every resource of the rendered workload boundary."""
    return [resource for statement in statements(policy(files, "workload-boundary.json")) for resource in resources(statement)]


def test_workload_boundary_allows_only_scoped_service_actions(rendered: Path) -> None:
    """The boundary has no sts action, its one IAM action is passing the scheduled and reprocessor task roles to ECS, no action is a wildcard, and it names every resource from the defaults."""
    document = policy(rendered, "workload-boundary.json")
    assert not statements(document, "Deny")
    for statement in statements(document):
        for action in actions(statement):
            assert not action.startswith("sts:") and "*" not in action, action
            if action.startswith("iam:"):
                assert action == "iam:PassRole" and statement["Condition"]["StringEquals"] == {"iam:PassedToService": "ecs-tasks.amazonaws.com"}
    found = boundary_resources(rendered)
    prefix = ":%s:%s:" % (REGION, ACCOUNT)
    role = "arn:aws:iam::%s:role/ed-arch-" % ACCOUNT
    assert sorted(set(found)) == sorted(
        [
            "*",
            "arn:aws:sns%sevents" % prefix,
            "arn:aws:sqs%sprocesser" % prefix,
            "arn:aws:dynamodb%stable/receipts" % prefix,
            "arn:aws:dynamodb%stable/receipts/index/status-received_at" % prefix,
            "arn:aws:dynamodb%stable/receipts-reprocessor-checkpoints" % prefix,
            "arn:aws:secretsmanager%ssecret:webhook-token--*" % prefix,
            "arn:aws:secretsmanager%ssecret:identifier_encryption_keyring-??????" % prefix,
            "arn:aws:secretsmanager%ssecret:identifier_blind_index_keyring-??????" % prefix,
            "arn:aws:secretsmanager%ssecret:rds!db-*" % prefix,
            "arn:aws:rds-db%sdbuser:*/edarch_processor" % prefix,
            "arn:aws:rds-db%sdbuser:*/edarch_migrator" % prefix,
            "arn:aws:logs%slog-group:/aws/lambda/ed-arch-receiver:*" % prefix,
            "arn:aws:logs%slog-group:/ecs/ed-arch-processor:*" % prefix,
            "arn:aws:logs%slog-group:/ecs/ed-arch-migrator:*" % prefix,
            "arn:aws:logs%slog-group:/ecs/ed-arch-scheduled:*" % prefix,
            "arn:aws:logs%slog-group:/ecs/ed-arch-reprocessor:*" % prefix,
            "arn:aws:logs%slog-group:/ecs/ed-arch-db-users:*" % prefix,
            "arn:aws:ecr%srepository/ed-arch/processor" % prefix,
            "arn:aws:ecr%srepository/ed-arch/migrator" % prefix,
            "arn:aws:ecr%srepository/ed-arch/reprocessor" % prefix,
            "arn:aws:ecs%stask-definition/ed-arch-scheduled-*" % prefix,
            "arn:aws:ecs%stask-definition/ed-arch-reprocessor:*" % prefix,
            role + "scheduled",
            role + "reprocessor",
            role + "ecs-execution",
        ]
    )


def test_rerun_with_other_names_renders_them_in_every_policy(tmp_path: Path) -> None:
    """Names given as flags or environment variables replace every default in the boundary and the deploy and plan policies, and the summary names what is covered."""
    result, _, files = run_bootstrap(
        tmp_path,
        [
            "--sns-topic", "t1",
            "--sqs-queue", "q1",
            "--sqs-dead-letter-queue", "dl1",
            "--dynamodb-table", "tb1",
            "--ecr-repository-prefix", "team/images",
            "--rds-identifier", "pg1",
            "--processor-database-user", "a_user",
        ],
        inputs={
            **INPUTS,
            "SENDER_TOKEN_SECRET_PREFIX": "tok-",
            "IDENTIFIER_ENCRYPTION_KEYRING_SECRET": "enc",
            "IDENTIFIER_BLIND_INDEX_KEYRING_SECRET": "blind",
            "SMOKE_TOKEN_SECRET": "tok-smoke",
            "MIGRATOR_DATABASE_USER": "b_user",
        },
    )
    assert result.returncode == 0, result.stderr
    prefix = ":%s:%s:" % (REGION, ACCOUNT)
    boundary = set(boundary_resources(files))
    for resource in [
        "arn:aws:sns%st1" % prefix,
        "arn:aws:sqs%sq1" % prefix,
        "arn:aws:dynamodb%stable/tb1" % prefix,
        "arn:aws:dynamodb%stable/tb1/index/status-received_at" % prefix,
        "arn:aws:dynamodb%stable/tb1-reprocessor-checkpoints" % prefix,
        "arn:aws:secretsmanager%ssecret:tok-*" % prefix,
        "arn:aws:secretsmanager%ssecret:enc-??????" % prefix,
        "arn:aws:secretsmanager%ssecret:blind-??????" % prefix,
        "arn:aws:rds-db%sdbuser:*/a_user" % prefix,
        "arn:aws:rds-db%sdbuser:*/b_user" % prefix,
        "arn:aws:ecr%srepository/team/images/processor" % prefix,
    ]:
        assert resource in boundary, resource
    deploy = {resource for statement in deploy_policy(files)["Statement"] for resource in resources(statement)}
    for resource in [
        "arn:aws:sqs%sdl1" % prefix,
        "arn:aws:secretsmanager%ssecret:tok-smoke-??????" % prefix,
        "arn:aws:ecr%srepository/team/images/*" % prefix,
        "arn:aws:rds%sdb:pg1" % prefix,
    ]:
        assert resource in deploy, resource
    rendered = "".join(path.read_text() for path in files.iterdir())
    for default in ("events", "processer", "receipts", "webhook-token--", "identifier_", "edarch_", "repository/ed-arch/", "db:ed-arch"):
        assert default not in rendered, default
    assert "topic t1, queues q1 and dl1, table tb1" in result.stdout


@pytest.mark.parametrize(
    "name, value",
    [
        ("SNS_TOPIC", "a b"),
        ("SQS_QUEUE", "q|x"),
        ("SQS_DEAD_LETTER_QUEUE", "d*"),
        ("DYNAMODB_TABLE", "t*"),
        ("SENDER_TOKEN_SECRET_PREFIX", "a/b"),
        ("IDENTIFIER_ENCRYPTION_KEYRING_SECRET", "k&"),
        ("IDENTIFIER_BLIND_INDEX_KEYRING_SECRET", "k?"),
        ("SMOKE_TOKEN_SECRET", "webhook-token--a*"),
        ("ECR_REPOSITORY_PREFIX", "Ed-Arch"),
        ("ECR_REPOSITORY_PREFIX", "a//b"),
        ("ECR_REPOSITORY_PREFIX", "a/*"),
        ("RDS_IDENTIFIER", "1db"),
        ("RDS_IDENTIFIER", "a--b"),
        ("RDS_IDENTIFIER", "db*"),
        ("PROCESSOR_DATABASE_USER", "Bad"),
        ("MIGRATOR_DATABASE_USER", "a,b"),
    ],
)
def test_bootstrap_rejects_malformed_policy_names(tmp_path: Path, name: str, value: str) -> None:
    """A name with a character that would widen or break an ARN stops the bootstrap before any aws call."""
    result, calls, _ = run_bootstrap(tmp_path, inputs={**INPUTS, name: value})
    assert result.returncode == 2, result.stderr
    assert "bootstrap: %s=%s is not valid" % (name, value) in result.stderr
    assert calls == []


def test_bootstrap_rejects_a_smoke_token_the_receiver_could_not_read(tmp_path: Path) -> None:
    """The smoke test's sender token must start with the sender token prefix, as infra/aws requires, or the receiver could not read it."""
    result, calls, _ = run_bootstrap(tmp_path, inputs={**INPUTS, "SMOKE_TOKEN_SECRET": "other-token"})
    assert result.returncode == 2, result.stderr
    assert "SMOKE_TOKEN_SECRET=other-token is not valid; it must start with SENDER_TOKEN_SECRET_PREFIX=webhook-token--" in result.stderr
    assert calls == []


@pytest.mark.parametrize(
    "inputs, document, limit",
    [
        ({"SQS_DEAD_LETTER_QUEUE": "d" * 1500}, "deploy-data-policy.json", 6144),
        ({"SNS_TOPIC": "t" * 1500}, "workload-boundary.json", 6144),
    ],
)
def test_bootstrap_refuses_a_policy_over_the_iam_size_limit(tmp_path: Path, inputs: dict[str, str], document: str, limit: int) -> None:
    """Names long enough to push a rendered document over its IAM size limit stop the bootstrap before it changes anything, naming the document."""
    result, calls, _ = run_bootstrap(tmp_path, inputs={**INPUTS, **inputs})
    assert result.returncode == 2, result.stderr
    assert "bootstrap: %s renders to " % document in result.stderr and "over the IAM limit of %d" % limit in result.stderr
    assert mutating(calls) == []


def test_default_policies_leave_room_under_the_iam_size_limits(tmp_path: Path) -> None:
    """With the default names and a long region every document stays under its IAM limit (whitespace does not count), so the documented inputs fit."""
    result, _, files = run_bootstrap(tmp_path, inputs={**INPUTS, "AWS_REGION": "xx-southeast-9"})
    assert result.returncode == 0, result.stderr
    limits = {"deploy-policy.json": 10240, "plan-policy.json": 10240, "workload-boundary.json": 6144, **{name: 6144 for name in DEPLOY_MANAGED_POLICIES.values()}}
    for name, limit in limits.items():
        assert len(re.sub(r"\s", "", (files / name).read_text())) < limit, name


def test_bootstrap_name_defaults_equal_the_infra_variable_defaults(tmp_path: Path) -> None:
    """Giving the bootstrap the defaults tofu evaluates for the infra/aws variables renders the same policies as giving it nothing; skipped without tofu."""
    tofu = shutil.which("tofu")
    if tofu is None:
        pytest.skip("tofu is not installed")
    variables = {
        "SNS_TOPIC": "sns_topic",
        "SQS_QUEUE": "sqs_queue",
        "SQS_DEAD_LETTER_QUEUE": "sqs_dead_letter_queue",
        "DYNAMODB_TABLE": "dynamodb_table",
        "SENDER_TOKEN_SECRET_PREFIX": "sender_token_secret_prefix",
        "IDENTIFIER_ENCRYPTION_KEYRING_SECRET": "identifier_encryption_keyring_secret_name",
        "IDENTIFIER_BLIND_INDEX_KEYRING_SECRET": "identifier_blind_index_keyring_secret_name",
        "SMOKE_TOKEN_SECRET": "smoke_token_secret_name",
        "ECR_REPOSITORY_PREFIX": "ecr_repository_prefix",
        "RDS_IDENTIFIER": "rds_postgres.identifier",
        "PROCESSOR_DATABASE_USER": "rds_postgres.processor_username",
        "MIGRATOR_DATABASE_USER": "rds_postgres.migrator_username",
    }
    work = tmp_path / "tofu"
    work.mkdir()
    shutil.copy(AWS / "variables.tf", work / "variables.tf")
    expression = "jsonencode({%s})" % ", ".join("%s = var.%s" % (name, variable) for name, variable in variables.items())
    evaluated = subprocess.run(
        [tofu, "console", "-no-color", "-var", "account_id=%s" % ACCOUNT, "-var", "region=%s" % REGION],
        input=expression,
        capture_output=True,
        text=True,
        cwd=work,
        env={"PATH": os.environ["PATH"], "HOME": str(work)},
        check=False,
    )
    assert evaluated.returncode == 0, evaluated.stderr
    defaults = json.loads(json.loads(evaluated.stdout.strip().splitlines()[-1]))
    explicit = {name: defaults[name] for name in variables}
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    _, _, plain = run_bootstrap(tmp_path / "a")
    _, _, given = run_bootstrap(tmp_path / "b", inputs={**INPUTS, **explicit})
    for name in ["workload-boundary.json", "plan-policy.json", *DEPLOY_DOCUMENTS]:
        assert (plain / name).read_text() == (given / name).read_text(), name


def test_every_plan_role_read_is_allowed_to_the_deploy_role(rendered: Path) -> None:
    """Each action the plan role has on a resource is also granted to the deploy role on the same resource and not denied to it, so an apply never lacks a read the plan has."""
    deploy = deploy_policy(rendered)
    denied = [(actions(s), resources(s)) for s in statements(deploy, "Deny")]
    for statement in statements(policy(rendered, "plan-policy.json")):
        for action in actions(statement):
            for resource in resources(statement):
                granted = [
                    s
                    for s in statements(deploy)
                    if resource in resources(s) and any(action == pattern or fnmatchcase(action, pattern) for pattern in actions(s))
                ]
                assert granted, (action, resource)
                assert not any(
                    resource in denied_resources and any(fnmatchcase(action, pattern) for pattern in denied_actions)
                    for denied_actions, denied_resources in denied
                ), (action, resource)


def test_state_bucket_refuses_plain_http(rendered: Path) -> None:
    """The state bucket policy denies every request not made over TLS."""
    (statement,) = policy(rendered, "state-bucket-policy.json")["Statement"]
    assert statement["Effect"] == "Deny" and statement["Principal"] == "*" and statement["Action"] == "s3:*"
    assert set(resources(statement)) == {"arn:aws:s3:::%s" % BUCKET, "arn:aws:s3:::%s/*" % BUCKET}
    assert statement["Condition"] == {"Bool": {"aws:SecureTransport": "false"}}


def test_state_backend_locks_with_an_s3_lock_file() -> None:
    """The backend "s3" block of infra/aws/versions.tf, the owned contract no tofu command prints without a network and credentials, keeps the state in S3 under ed-arch/base with the S3 lock file and leaves the bucket and region to tofu init."""
    text = (AWS / "versions.tf").read_text()
    match = re.search(r'backend "s3" \{(.*?)\n  \}', text, re.DOTALL)
    assert match, "infra/aws/versions.tf has no backend \"s3\" block"
    settings = dict(re.findall(r"^\s*(\w+)\s*=\s*(.+?)\s*$", match.group(1), re.MULTILINE))
    assert settings == {"key": '"ed-arch/base/terraform.tfstate"', "encrypt": "true", "use_lockfile": "true"}


def load_workflow(path: Path) -> dict:
    """Parse a workflow into a dict, with the YAML 1.1 key `on` read back as "on"."""
    document = yaml.safe_load(path.read_text())
    document["on"] = document.pop(True)
    return document


def workflow_steps(path: Path, job: str | None = None) -> list[dict]:
    """Return the steps of one job of a workflow, or of every job in order."""
    jobs = load_workflow(path)["jobs"]
    return [step for name, body in jobs.items() if job in (None, name) for step in body["steps"]]


def workflow_variables(path: Path) -> set[str]:
    """Return the repository variables a workflow reads, from every string of its parsed model."""
    found: set[str] = set()

    def walk(node: object) -> None:
        if isinstance(node, dict):
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)
        elif isinstance(node, str):
            found.update(re.findall(r"\bvars\.([A-Z0-9_]+)", node))

    walk(load_workflow(path))
    return found


def credentials_steps(path: Path) -> list[dict]:
    """Return the configure-aws-credentials step of each job of a workflow, failing when a job has none or several."""
    steps = []
    for job in load_workflow(path)["jobs"]:
        (step,) = [step for step in workflow_steps(path, job) if step.get("uses", "").startswith("aws-actions/configure-aws-credentials@")]
        steps.append(step)
    return steps


def run_tofu_steps(path: Path, tmp_path: Path, job: str | None = None) -> list[list[str]]:
    """Run every `tofu ...` run step of one job of a workflow (the only job when job is None) in bash with a stub tofu and return the argument lists tofu was called with; the steps see the variables a runner would set."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(parents=True)
    log = tmp_path / "tofu.log"
    (bin_dir / "tofu").write_text("#!/bin/sh\nprintf '%s\\n' \"$*\" >> \"$TOFU_LOG\"\n")
    (bin_dir / "tofu").chmod(0o755)
    jobs = load_workflow(path)["jobs"]
    if job is None:
        (job,) = jobs
    environment = {
        "PATH": "%s:%s" % (bin_dir, os.environ["PATH"]),
        "TOFU_LOG": str(log),
        "AWS_REGION": REGION,
        "AWS_STATE_BUCKET": BUCKET,
    }
    log.write_text("")
    for step in jobs[job]["steps"]:
        if step.get("run", "").startswith("tofu"):
            result = subprocess.run(["bash", "-e", "-c", step["run"]], env=environment, cwd=tmp_path, capture_output=True, text=True, check=False)
            assert result.returncode == 0, result.stderr
    return [shlex.split(line) for line in log.read_text().splitlines()]


def test_workflows_read_only_the_variables_the_bootstrap_prints() -> None:
    """Every variable the AWS workflows read, apart from the optional ones, is one the bootstrap prints a gh command for, and each printed one is read.

    The optional ones are the runner labels and AWS_RDS_POSTGRES, the rds_postgres
    tuning an account sets only when it needs other than the defaults (see docs/deploy.md
    "Postgres on AWS"), so the bootstrap has no value to print for them.
    """
    read = workflow_variables(PLAN_WORKFLOW) | workflow_variables(DEPLOY_WORKFLOW)
    assert read - OPTIONAL_VARIABLES == set(PRINTED_VARIABLES)
    assert OPTIONAL_VARIABLES <= read
    assert "CHECK_RUNNER" in workflow_variables(PLAN_WORKFLOW) and "DEPLOY_RUNNER" not in workflow_variables(PLAN_WORKFLOW)
    assert "DEPLOY_RUNNER" in workflow_variables(DEPLOY_WORKFLOW) and "CHECK_RUNNER" not in workflow_variables(DEPLOY_WORKFLOW)
    assert "AWS_PLAN_ROLE_ARN" in workflow_variables(PLAN_WORKFLOW) and "AWS_DEPLOY_ROLE_ARN" not in workflow_variables(PLAN_WORKFLOW)
    assert "AWS_DEPLOY_ROLE_ARN" in workflow_variables(DEPLOY_WORKFLOW) and "AWS_PLAN_ROLE_ARN" not in workflow_variables(DEPLOY_WORKFLOW)


def test_plan_workflow_runs_on_aws_pull_requests_without_locking(tmp_path: Path) -> None:
    """plan-aws triggers only on pull requests touching infra/aws or the AWS workflows, assumes the plan role, and runs init with the bucket and region then plan without the lock, never apply."""
    document = load_workflow(PLAN_WORKFLOW)
    assert document["on"] == {
        "pull_request": {"paths": ["infra/aws/**", ".github/workflows/deploy-aws.yml", ".github/workflows/plan-aws.yml"]}
    }
    assert document["permissions"] == {"contents": "read", "id-token": "write"}
    assert "concurrency" not in document
    (step,) = credentials_steps(PLAN_WORKFLOW)
    assert step["with"]["role-to-assume"] == "${{ vars.AWS_PLAN_ROLE_ARN }}"
    assert step["with"]["allowed-account-ids"] == "${{ vars.AWS_ACCOUNT_ID }}"
    calls = run_tofu_steps(PLAN_WORKFLOW, tmp_path)
    assert calls == [
        ["-chdir=infra/aws", "init", "-backend-config=bucket=%s" % BUCKET, "-backend-config=region=%s" % REGION],
        ["-chdir=infra/aws", "plan", "-lock=false"],
    ]


DEPLOY_JOB_ROOTS = {"infra": "infra/aws", "migrate": "infra/aws/migration", "services": "infra/aws/services"}
DEPLOY_JOB_NEEDS = {
    "infra": set(),
    "images": {"infra"},
    "migrate": {"infra", "images"},
    "services": {"infra", "images", "migrate"},
    "smoke": {"infra", "migrate", "services"},
}


def test_deploy_workflow_runs_on_dispatch_and_version_tags_only(tmp_path: Path) -> None:
    """deploy-aws triggers on a manual dispatch or a pushed v* tag, one run at a time, assumes the deploy role in every job, applies each root's saved plan and only then checks the secrets."""
    document = load_workflow(DEPLOY_WORKFLOW)
    assert document["on"] == {"workflow_dispatch": None, "push": {"tags": ["v*"]}}
    assert document["concurrency"] == {"group": "deploy-aws", "cancel-in-progress": False}
    assert document["permissions"] == {"contents": "read", "id-token": "write"}
    for step in credentials_steps(DEPLOY_WORKFLOW):
        assert step["with"]["role-to-assume"] == "${{ vars.AWS_DEPLOY_ROLE_ARN }}"
        assert step["with"]["allowed-account-ids"] == "${{ vars.AWS_ACCOUNT_ID }}"
    for job, root in DEPLOY_JOB_ROOTS.items():
        calls = run_tofu_steps(DEPLOY_WORKFLOW, tmp_path / job, job)
        assert [call[:2] for call in calls] == [["-chdir=%s" % root, "init"], ["-chdir=%s" % root, "plan"], ["-chdir=%s" % root, "apply"]], job
        assert calls[0][2:] == ["-backend-config=bucket=%s" % BUCKET, "-backend-config=region=%s" % REGION]
        assert calls[2][2:] == [calls[1][2].removeprefix("-out=")]
    runs = [step.get("run", "") for step in workflow_steps(DEPLOY_WORKFLOW, "infra")]
    apply_at = next(i for i, run in enumerate(runs) if "apply" in run.split())
    verify_at = next(i for i, run in enumerate(runs) if "verify_secrets.sh" in run)
    assert apply_at < verify_at


def test_deploy_workflow_migrates_before_the_services_and_smoke_tests_last() -> None:
    """The images are pushed after infra/aws is applied, the migration task runs before infra/aws/services is applied, and the smoke test runs after both."""
    jobs = load_workflow(DEPLOY_WORKFLOW)["jobs"]
    needs = {name: {body["needs"]} if isinstance(body.get("needs"), str) else set(body.get("needs", [])) for name, body in jobs.items()}
    assert needs == DEPLOY_JOB_NEEDS
    migrate = [step.get("run", "") for step in workflow_steps(DEPLOY_WORKFLOW, "migrate")]
    applied = next(i for i, run in enumerate(migrate) if "apply" in run.split())
    ran = next(i for i, run in enumerate(migrate) if "run_task.sh" in run)
    assert applied < ran


@pytest.mark.parametrize("path", [PLAN_WORKFLOW, DEPLOY_WORKFLOW], ids=lambda path: path.name)
def test_workflow_actions_are_pinned_to_a_commit(path: Path) -> None:
    """Every action is pinned to a full commit sha."""
    uses = [step["uses"] for step in workflow_steps(path) if "uses" in step]
    assert uses
    for action in uses:
        assert re.fullmatch(r"[\w.-]+/[\w.-]+@[0-9a-f]{40}", action), action


def new_files() -> list[Path]:
    """Return the files of the AWS bootstrap and workflows, where no account or region may be written."""
    return sorted(
        [BOOTSTRAP, PLAN_WORKFLOW, DEPLOY_WORKFLOW, AWS / "versions.tf", *TEMPLATES.iterdir(), *(AWS / "deploy").iterdir()]
    )


def test_no_literal_account_or_region() -> None:
    """The bootstrap, its templates, the deploy script, the backend and the AWS workflows name no account id and no region."""
    found = {
        "%s:%d" % (path.relative_to(ROOT), number): line.strip()
        for path in new_files()
        for number, line in enumerate(path.read_text().splitlines(), 1)
        if REGION_NAME.search(line) or ACCOUNT_ID.search(line)
    }
    assert not found, "the account and the region are inputs, never written into the repository: %s" % found


@pytest.mark.parametrize("path", [BOOTSTRAP, *sorted((AWS / "deploy").glob("*.sh"))], ids=lambda path: path.name)
def test_scripts_pass_shellcheck(path: Path) -> None:
    """shellcheck reports nothing for the AWS scripts; skipped when shellcheck is not installed."""
    shellcheck = shutil.which("shellcheck")
    if shellcheck is None:
        pytest.skip("shellcheck is not installed")
    result = subprocess.run([shellcheck, str(path)], capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stdout
    assert os.access(path, os.X_OK), "%s is not executable" % path


def test_workflows_pass_actionlint() -> None:
    """actionlint reports nothing for the AWS workflows; skipped when actionlint is not installed."""
    actionlint = shutil.which("actionlint")
    if actionlint is None:
        pytest.skip("actionlint is not installed")
    result = subprocess.run(
        [actionlint, str(PLAN_WORKFLOW), str(DEPLOY_WORKFLOW)], capture_output=True, text=True, cwd=ROOT, check=False
    )
    assert result.returncode == 0, result.stdout
