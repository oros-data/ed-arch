"""Checks infra/aws/deploy/base_outputs.sh and infra/gcp/deploy/base_outputs.sh, and the deploy workflow step that writes what they print into GITHUB_OUTPUT.

Each script runs from a copy of the repository layout whose infra/<cloud> root
declares only the outputs the script reads, applied to a local state by the
real tofu. With every output in the state the script prints each one as
NAME=value. When tofu cannot read one, because infra/<cloud> was never
initialized with its state backend or the state lacks that output, the script
must exit non-zero, name the output and print no value, and the "Read the
outputs" step of deploy-<cloud>.yml must fail and write nothing, so no later
step or job goes on with empty values and fails on them with a message that
hides the cause. The tests skip when tofu is not installed.
"""

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
ARN = "arn:aws:secretsmanager:xx-test-1:123456789012:secret:%s"
CLOUDS = {
    "aws": {
        "backend": "s3",
        "outputs": {
            "ecr_registry_prefix": '"123456789012.dkr.ecr.xx-test-1.amazonaws.com/ed-arch"',
            "ecs_cluster_name": '"ed-arch"',
            "required_secret_arns": '"%s,%s,%s"'
            % (
                ARN % "identifier_encryption_keyring-Ab12Cd",
                ARN % "identifier_blind_index_keyring-Ef34Gh",
                ARN % "webhook-token--smoke--pixel-Ij56Kl",
            ),
            "smoke_token_secret_name": '"webhook-token--smoke--pixel"',
            "dynamodb_table": '"receipts"',
            "sns_topic_arn": '"arn:aws:sns:xx-test-1:123456789012:events"',
            "task_subnet_ids": '["subnet-0a1b2c3d4e5f60718", "subnet-0f1e2d3c4b5a69788"]',
            "database_task_security_group_ids": '["sg-0123456789abcdef0"]',
            "task_assign_public_ip": "true",
        },
        "printed": (
            "REGISTRY=123456789012.dkr.ecr.xx-test-1.amazonaws.com/ed-arch\n"
            "ECS_CLUSTER=ed-arch\n"
            "REQUIRED_SECRET_ARNS=arn:aws:secretsmanager:xx-test-1:123456789012:secret:identifier_encryption_keyring-Ab12Cd,"
            "arn:aws:secretsmanager:xx-test-1:123456789012:secret:identifier_blind_index_keyring-Ef34Gh,"
            "arn:aws:secretsmanager:xx-test-1:123456789012:secret:webhook-token--smoke--pixel-Ij56Kl\n"
            "SMOKE_TOKEN_SECRET_NAME=webhook-token--smoke--pixel\n"
            "DYNAMODB_TABLE=receipts\n"
            "SNS_TOPIC_ARN=arn:aws:sns:xx-test-1:123456789012:events\n"
            "TASK_SUBNETS=subnet-0a1b2c3d4e5f60718,subnet-0f1e2d3c4b5a69788\n"
            "DATABASE_TASK_SECURITY_GROUPS=sg-0123456789abcdef0\n"
            "TASK_ASSIGN_PUBLIC_IP=true\n"
        ),
    },
    "gcp": {
        "backend": "gcs",
        "outputs": {
            "project_id": '"example-project"',
            "region": '"test-region1"',
            "artifact_registry_url": '"test-region1-docker.pkg.dev/example-project/ed-arch"',
            "cloud_sql_connection_name": '"example-project:test-region1:ed-arch"',
            "database_name": '"edarch"',
            "migrator_service_account": '"ed-arch-migrator@example-project.iam.gserviceaccount.com"',
            "processor_database_user": '"ed-arch-processor@example-project.iam"',
            "required_secret_ids": '"identifier_encryption_keyring,identifier_blind_index_keyring,webhook-token--smoke--pixel"',
            "smoke_token_secret_id": '"webhook-token--smoke--pixel"',
        },
        "printed": (
            "PROJECT_ID=example-project\n"
            "REGION=test-region1\n"
            "REGISTRY=test-region1-docker.pkg.dev/example-project/ed-arch\n"
            "CLOUD_SQL_CONNECTION_NAME=example-project:test-region1:ed-arch\n"
            "DATABASE_NAME=edarch\n"
            "MIGRATOR_SERVICE_ACCOUNT=ed-arch-migrator@example-project.iam.gserviceaccount.com\n"
            "PROCESSOR_DATABASE_USER=ed-arch-processor@example-project.iam\n"
            "REQUIRED_SECRET_IDS=identifier_encryption_keyring,identifier_blind_index_keyring,webhook-token--smoke--pixel\n"
            "SMOKE_TOKEN_SECRET_ID=webhook-token--smoke--pixel\n"
        ),
    },
}
DOCS_POINTER = re.compile(r'\(see (docs/[a-z-]+\.md) "([^"]+)"\)$', re.MULTILINE)


def require_tofu() -> str:
    """Return the tofu binary, skipping the test when it is not installed."""
    tofu = shutil.which("tofu")
    if tofu is None:
        pytest.skip("tofu is not installed")
    return tofu


def environment(tmp_path: Path) -> dict[str, str]:
    """Return an environment holding only PATH and a scratch HOME, so no TF_* setting of the caller reaches tofu."""
    return {"PATH": os.environ["PATH"], "HOME": str(tmp_path)}


def write_root(tmp_path: Path, cloud: str, outputs: dict[str, str], backend: str | None = None) -> Path:
    """Copy the cloud's base_outputs.sh into tmp_path/infra/<cloud>/deploy and declare outputs, and the backend when given, in tmp_path/infra/<cloud>."""
    root = tmp_path / "infra" / cloud
    (root / "deploy").mkdir(parents=True)
    shutil.copy2(ROOT / "infra" / cloud / "deploy" / "base_outputs.sh", root / "deploy" / "base_outputs.sh")
    declarations = "".join('output "%s" {\n  value = %s\n}\n' % item for item in outputs.items())
    if backend is not None:
        declarations += 'terraform {\n  backend "%s" {}\n}\n' % backend
    (root / "outputs.tf").write_text(declarations)
    return root


def apply_root(tofu: str, tmp_path: Path, cloud: str, outputs: dict[str, str]) -> None:
    """Write the root with outputs and apply it to a local state."""
    root = write_root(tmp_path, cloud, outputs)
    for command in (["init", "-input=false", "-no-color"], ["apply", "-auto-approve", "-input=false", "-no-color"]):
        result = subprocess.run([tofu, "-chdir=%s" % root, *command], env=environment(tmp_path), capture_output=True, text=True, check=False)
        assert result.returncode == 0, "tofu %s failed: %s" % (command[0], result.stderr)


def run_script(tmp_path: Path, cloud: str) -> subprocess.CompletedProcess[str]:
    """Run the copied base_outputs.sh of cloud."""
    script = tmp_path / "infra" / cloud / "deploy" / "base_outputs.sh"
    return subprocess.run([str(script)], env=environment(tmp_path), capture_output=True, text=True, check=False)


def run_read_outputs_step(tmp_path: Path, cloud: str) -> tuple[subprocess.CompletedProcess[str], str]:
    """Run the step with id base of deploy-<cloud>.yml under GitHub's default bash -e from tmp_path and return the result and the GITHUB_OUTPUT content."""
    document = yaml.safe_load((ROOT / ".github" / "workflows" / ("deploy-%s.yml" % cloud)).read_text())
    (step,) = [step for job in document["jobs"].values() for step in job["steps"] if step.get("id") == "base"]
    output = tmp_path / "github_output"
    output.write_text("")
    result = subprocess.run(
        ["bash", "-e", "-c", step["run"]],
        cwd=tmp_path,
        env={**environment(tmp_path), "GITHUB_OUTPUT": str(output)},
        capture_output=True,
        text=True,
        check=False,
    )
    return result, output.read_text()


@pytest.mark.parametrize("cloud", sorted(CLOUDS))
def test_prints_every_output(cloud: str, tmp_path: Path) -> None:
    """With every output in the state, the script prints each one as NAME=value, a list as its items joined by commas."""
    apply_root(require_tofu(), tmp_path, cloud, CLOUDS[cloud]["outputs"])
    result = run_script(tmp_path, cloud)
    assert result.returncode == 0, result.stderr
    assert result.stdout == CLOUDS[cloud]["printed"]


@pytest.mark.parametrize(("cloud", "missing"), [(cloud, name) for cloud in sorted(CLOUDS) for name in CLOUDS[cloud]["outputs"]])
def test_fails_naming_an_output_the_state_lacks(cloud: str, missing: str, tmp_path: Path) -> None:
    """A state without one output, as after an apply older than that output, fails the script, which names it and prints no value."""
    outputs = {name: value for name, value in CLOUDS[cloud]["outputs"].items() if name != missing}
    apply_root(require_tofu(), tmp_path, cloud, outputs)
    result = run_script(tmp_path, cloud)
    assert result.returncode != 0
    assert "could not read the output %s of infra/%s" % (missing, cloud) in result.stderr
    assert result.stdout == ""


@pytest.mark.parametrize("cloud", sorted(CLOUDS))
def test_fails_when_the_state_backend_was_never_initialized(cloud: str, tmp_path: Path) -> None:
    """Without tofu init, the script fails on its first output, prints no value and points at a docs section that exists."""
    require_tofu()
    write_root(tmp_path, cloud, CLOUDS[cloud]["outputs"], CLOUDS[cloud]["backend"])
    result = run_script(tmp_path, cloud)
    assert result.returncode != 0
    first = next(iter(CLOUDS[cloud]["outputs"]))
    assert "could not read the output %s of infra/%s" % (first, cloud) in result.stderr
    assert result.stdout == ""
    pointer = DOCS_POINTER.search(result.stderr)
    assert pointer is not None, result.stderr
    document, section = pointer.groups()
    assert "#### %s" % section in (ROOT / document).read_text().splitlines()


@pytest.mark.parametrize("cloud", sorted(CLOUDS))
def test_read_outputs_step_writes_every_output(cloud: str, tmp_path: Path) -> None:
    """The step hands every value the script prints to the later steps and jobs through GITHUB_OUTPUT."""
    apply_root(require_tofu(), tmp_path, cloud, CLOUDS[cloud]["outputs"])
    result, written = run_read_outputs_step(tmp_path, cloud)
    assert result.returncode == 0, result.stderr
    assert written == CLOUDS[cloud]["printed"]


@pytest.mark.parametrize("cloud", sorted(CLOUDS))
def test_read_outputs_step_fails_and_writes_nothing_when_an_output_is_unreadable(cloud: str, tmp_path: Path) -> None:
    """When the script fails, the step fails too, though its output is piped to tee, and GITHUB_OUTPUT stays empty."""
    require_tofu()
    write_root(tmp_path, cloud, CLOUDS[cloud]["outputs"], CLOUDS[cloud]["backend"])
    result, written = run_read_outputs_step(tmp_path, cloud)
    assert result.returncode != 0
    assert written == ""
