"""Checks the infra/aws/deploy scripts whose exit code decides whether deploy-aws.yml goes on.

Each script runs against a stub aws command that answers from environment
variables: run_task.sh must fail the deploy unless the task's container exited
0, wait_processor.sh must fail when the circuit breaker rolled the new task
definition back, and the push step must fail when push_images.sh printed no
digest for an image.
"""

import json
import os
import shlex
import subprocess
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
DEPLOY = ROOT / "infra" / "aws" / "deploy"
TASK_DEFINITION = "arn:aws:ecs:xx-test-1:123456789012:task-definition/ed-arch-migrator:4"
TASK = "arn:aws:ecs:xx-test-1:123456789012:task/ed-arch/0f0f0f0f0f0f4f0f8f0f0f0f0f0f0f0f"
STUB_AWS = """#!/bin/sh
for word in "$@"; do printf '%s\\037' "$word"; done >> "$AWS_LOG"
printf '\\036' >> "$AWS_LOG"
case "$2" in
  run-task) printf '%s\\n' "$STUB_RUN_TASK" ;;
  describe-tasks) printf '%s\\n' "$STUB_DESCRIBE_TASKS" ;;
  describe-services) printf '%s\\n' "$STUB_DESCRIBE_SERVICES" ;;
esac
"""


def run_script(tmp_path: Path, script: str, arguments: list[str], answers: dict[str, str]) -> tuple[subprocess.CompletedProcess[str], list[list[str]]]:
    """Run a deploy script with the stub aws first on PATH and return its result and the aws calls it made."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    (bin_dir / "aws").write_text(STUB_AWS)
    (bin_dir / "aws").chmod(0o755)
    log = tmp_path / "aws.log"
    log.write_text("")
    environment = {
        "PATH": "%s:%s" % (bin_dir, os.environ["PATH"]),
        "AWS_LOG": str(log),
        "AWS_REGION": "xx-test-1",
        "ECS_CLUSTER": "ed-arch",
        "TASK_SUBNETS": "subnet-a,subnet-b",
        "TASK_SECURITY_GROUPS": "sg-database",
        "TASK_ASSIGN_PUBLIC_IP": "true",
        "PROCESSOR_SERVICE": "ed-arch-processor",
        "PROCESSOR_TASK_DEFINITION_ARN": "arn:aws:ecs:xx-test-1:123456789012:task-definition/ed-arch-processor:9",
        **answers,
    }
    result = subprocess.run([str(DEPLOY / script), *arguments], env=environment, capture_output=True, text=True, check=False)
    return result, [call.split("\x1f")[:-1] for call in log.read_text().split("\x1e")[:-1]]


def stopped(exit_code: str, reason: str = "Essential container in task exited") -> dict[str, str]:
    """Return the stub answers of a task that started and stopped with exit_code."""
    return {"STUB_RUN_TASK": "%s\tNone" % TASK, "STUB_DESCRIBE_TASKS": "STOPPED\t%s\t%s" % (exit_code, reason)}


def test_run_task_succeeds_only_when_the_container_exits_zero(tmp_path: Path) -> None:
    """A task whose container exited 0 succeeds, after starting it in the given subnets and security groups."""
    result, calls = run_script(tmp_path, "run_task.sh", [TASK_DEFINITION, "migrator"], stopped("0"))
    assert result.returncode == 0, result.stderr
    run = calls[0]
    assert run[:2] == ["ecs", "run-task"]
    assert run[run.index("--task-definition") + 1] == TASK_DEFINITION
    assert run[run.index("--network-configuration") + 1] == (
        "awsvpcConfiguration={subnets=[subnet-a,subnet-b],securityGroups=[sg-database],assignPublicIp=ENABLED}"
    )
    assert "--overrides" not in run


def test_run_task_fails_when_the_container_exits_non_zero(tmp_path: Path) -> None:
    """A failed migration fails the deploy and names the task's log stream."""
    result, _ = run_script(tmp_path, "run_task.sh", [TASK_DEFINITION, "migrator"], stopped("3"))
    assert result.returncode == 1
    assert "exited 3" in result.stderr and "migrator/migrator/0f0f0f0f0f0f4f0f8f0f0f0f0f0f0f0f" in result.stderr


def test_run_task_fails_when_the_container_never_ran(tmp_path: Path) -> None:
    """A task stopped before its container ran, such as an image that cannot be pulled, fails the deploy."""
    result, _ = run_script(tmp_path, "run_task.sh", [TASK_DEFINITION, "migrator"], stopped("None", "CannotPullContainerError"))
    assert result.returncode == 1
    assert "CannotPullContainerError" in result.stderr


def test_run_task_fails_when_ecs_starts_nothing(tmp_path: Path) -> None:
    """A run-task answered with a failure and no task fails at once, with the reason ECS gave."""
    result, calls = run_script(tmp_path, "run_task.sh", [TASK_DEFINITION, "migrator"], {"STUB_RUN_TASK": "None\tMISSING"})
    assert result.returncode == 1
    assert "MISSING" in result.stderr
    assert [call[1] for call in calls] == ["run-task"]


def test_run_task_overrides_the_command_as_json(tmp_path: Path) -> None:
    """Extra arguments become the container's command, as one JSON string each."""
    result, calls = run_script(
        tmp_path, "run_task.sh", [TASK_DEFINITION, "migrator", "python", "-m", "migrator.smoke", "project", 'sm"oke'], stopped("0")
    )
    assert result.returncode == 0, result.stderr
    run = calls[0]
    overrides = json.loads(run[run.index("--overrides") + 1])
    assert overrides == {"containerOverrides": [{"name": "migrator", "command": ["python", "-m", "migrator.smoke", "project", 'sm"oke']}]}


def test_wait_processor_succeeds_when_the_new_task_definition_completed(tmp_path: Path) -> None:
    """The rollout succeeds once the primary deployment runs the new task definition and has completed."""
    answer = {"STUB_DESCRIBE_SERVICES": "arn:aws:ecs:xx-test-1:123456789012:task-definition/ed-arch-processor:9\tCOMPLETED\tdone"}
    result, _ = run_script(tmp_path, "wait_processor.sh", [], answer)
    assert result.returncode == 0, result.stderr


def test_wait_processor_fails_when_the_circuit_breaker_rolled_back(tmp_path: Path) -> None:
    """A primary deployment back on the previous task definition means the new tasks never became healthy."""
    answer = {"STUB_DESCRIBE_SERVICES": "arn:aws:ecs:xx-test-1:123456789012:task-definition/ed-arch-processor:8\tCOMPLETED\trolled back"}
    result, _ = run_script(tmp_path, "wait_processor.sh", [], answer)
    assert result.returncode == 1
    assert "rolled the new tasks back" in result.stderr


def push_step_script() -> str:
    """Return the run script of the step with id push in deploy-aws.yml."""
    document = yaml.safe_load((ROOT / ".github" / "workflows" / "deploy-aws.yml").read_text())
    (step,) = [step for job in document["jobs"].values() for step in job["steps"] if step.get("id") == "push"]
    return step["run"]


def run_push_step(tmp_path: Path, printed: str) -> tuple[subprocess.CompletedProcess[str], str]:
    """Run the push step with a stub push_images.sh that prints printed and return the result and the GITHUB_OUTPUT content."""
    stub = tmp_path / "infra" / "aws" / "deploy" / "push_images.sh"
    stub.parent.mkdir(parents=True)
    stub.write_text("#!/bin/sh\nprintf '%s' " + shlex.quote(printed) + "\n")
    stub.chmod(0o755)
    output = tmp_path / "github_output"
    output.write_text("")
    result = subprocess.run(
        ["bash", "-e", "-c", push_step_script()], cwd=tmp_path, capture_output=True, text=True, env={**os.environ, "GITHUB_OUTPUT": str(output)}
    )
    return result, output.read_text()


def test_push_step_writes_the_tag_and_every_digest(tmp_path: Path) -> None:
    """The tag and the four digests push_images.sh prints become job outputs."""
    printed = "image_tag=0123456789ab\n" + "".join("%s_digest=sha256:%s\n" % (name, "a" * 64) for name in ("receiver", "processor", "reprocessor", "migrator"))
    result, written = run_push_step(tmp_path, printed)
    assert result.returncode == 0, result.stderr
    assert written == printed


def test_push_step_fails_when_a_digest_is_missing(tmp_path: Path) -> None:
    """A push_images.sh that printed no migrator digest fails the step and writes nothing."""
    printed = "image_tag=0123456789ab\n" + "".join("%s_digest=sha256:%s\n" % (name, "a" * 64) for name in ("receiver", "processor", "reprocessor"))
    result, written = run_push_step(tmp_path, printed)
    assert result.returncode != 0
    assert "migrator_digest" in result.stderr
    assert written == ""
