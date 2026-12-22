"""Checks infra/gcp/deploy/push_images.sh and the deploy-gcp.yml step that runs it.

The script runs in a temporary git repository against stub docker and gcloud
commands: the credentials file that google-github-actions/auth writes into the
checkout must not count as a dirty tree, any other change must. The workflow
step runs against stub scripts: a failure or an empty tag must fail the step.
"""

import os
import shutil
import subprocess
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = ROOT / ".github" / "workflows"
SCRIPT = ROOT / "infra" / "gcp" / "deploy" / "push_images.sh"
REGISTRY = "registry.example.com/project/repo"


def push_step_script() -> str:
    """Return the run script of the step with id push in deploy-gcp.yml."""
    document = yaml.safe_load((WORKFLOWS / "deploy-gcp.yml").read_text())
    steps = [step for job in document["jobs"].values() for step in job.get("steps", []) if step.get("id") == "push"]
    assert len(steps) == 1
    return steps[0]["run"]


def run_push_step(tmp_path: Path, stub_body: str) -> tuple[subprocess.CompletedProcess[str], str]:
    """Run the push step script with a stub push_images.sh and return the result and the GITHUB_OUTPUT content."""
    stub = tmp_path / "infra" / "gcp" / "deploy" / "push_images.sh"
    stub.parent.mkdir(parents=True)
    stub.write_text(stub_body)
    stub.chmod(0o755)
    output = tmp_path / "github_output"
    output.write_text("")
    result = subprocess.run(
        ["sh", "-c", push_step_script()],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        env={**os.environ, "GITHUB_OUTPUT": str(output)},
    )
    return result, output.read_text()


def test_push_step_fails_when_push_images_fails(tmp_path: Path) -> None:
    """A failing push_images.sh fails the step and writes no image_tag."""
    result, written = run_push_step(tmp_path, "#!/bin/sh\nexit 1\n")
    assert result.returncode != 0
    assert "image_tag" not in written


def test_push_step_fails_when_push_images_prints_nothing(tmp_path: Path) -> None:
    """A push_images.sh that exits 0 with no output fails the step and writes no image_tag."""
    result, written = run_push_step(tmp_path, "#!/bin/sh\nexit 0\n")
    assert result.returncode != 0
    assert "image_tag" not in written


def test_push_step_writes_the_tag(tmp_path: Path) -> None:
    """A push_images.sh that prints a tag has it written as image_tag."""
    result, written = run_push_step(tmp_path, "#!/bin/sh\necho abc123def456\n")
    assert result.returncode == 0, result.stderr
    assert written == "image_tag=abc123def456\n"


def make_repository(tmp_path: Path) -> Path:
    """Create a git repository holding a copy of the script and a committed file, with stub docker and gcloud on the PATH."""
    repository = tmp_path / "repo"
    script = repository / "infra" / "gcp" / "deploy" / "push_images.sh"
    script.parent.mkdir(parents=True)
    shutil.copy(SCRIPT, script)
    (repository / "tracked.txt").write_text("one\n")
    stubs = tmp_path / "bin"
    stubs.mkdir()
    scripts = {
        "docker": "#!/bin/sh\nexit 0\n",
        "gcloud": '#!/bin/sh\n[ "$1" = artifacts ] && exit 1\nexit 0\n',
    }
    for name, body in scripts.items():
        stub = stubs / name
        stub.write_text(body)
        stub.chmod(0o755)
    environment = {
        **os.environ,
        "GIT_AUTHOR_NAME": "test",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "test",
        "GIT_COMMITTER_EMAIL": "test@example.com",
    }
    for command in (["init", "--quiet"], ["add", "."], ["commit", "--quiet", "-m", "initial"]):
        subprocess.run(["git", "-C", str(repository), *command], check=True, env=environment)
    return repository


def run_script(repository: Path, tmp_path: Path) -> subprocess.CompletedProcess[str]:
    """Run the copied script with the stubs first on the PATH."""
    return subprocess.run(
        ["sh", str(repository / "infra" / "gcp" / "deploy" / "push_images.sh")],
        capture_output=True,
        text=True,
        env={**os.environ, "REGISTRY": REGISTRY, "PATH": "%s:%s" % (tmp_path / "bin", os.environ["PATH"])},
    )


def test_push_images_accepts_the_credentials_file(tmp_path: Path) -> None:
    """An untracked gha-creds-*.json in the checkout does not stop the script, and it prints a 12 character tag."""
    repository = make_repository(tmp_path)
    (repository / "gha-creds-test.json").write_text("{}\n")
    result = run_script(repository, tmp_path)
    assert result.returncode == 0, result.stderr
    assert len(result.stdout.strip()) == 12


def test_push_images_refuses_a_modified_tracked_file(tmp_path: Path) -> None:
    """A modified tracked file stops the script with no tag, even next to the credentials file."""
    repository = make_repository(tmp_path)
    (repository / "gha-creds-test.json").write_text("{}\n")
    (repository / "tracked.txt").write_text("two\n")
    result = run_script(repository, tmp_path)
    assert result.returncode == 1
    assert result.stdout == ""
    assert "uncommitted changes" in result.stderr


def test_push_images_refuses_another_untracked_file(tmp_path: Path) -> None:
    """An untracked file that is not the credentials file still stops the script."""
    repository = make_repository(tmp_path)
    (repository / "stray.txt").write_text("x\n")
    result = run_script(repository, tmp_path)
    assert result.returncode == 1
    assert "uncommitted changes" in result.stderr


def test_push_images_builds_and_pushes_every_service_image_with_its_dockerfile(tmp_path: Path) -> None:
    """The receiver, processor and reprocessor images are each built from their own Dockerfile and pushed under the commit tag."""
    repository = make_repository(tmp_path)
    calls = tmp_path / "docker-calls.txt"
    docker = tmp_path / "bin" / "docker"
    docker.write_text('#!/bin/sh\necho "$*" >> "%s"\n' % calls)
    result = run_script(repository, tmp_path)
    assert result.returncode == 0, result.stderr
    tag = result.stdout.strip()
    lines = calls.read_text().splitlines()
    for service in ("receiver", "processor", "reprocessor"):
        image = "%s/%s:%s" % (REGISTRY, service, tag)
        assert "build --platform linux/amd64 --file %s/Dockerfile --tag %s ." % (service, image) in lines
        assert "push %s" % image in lines
    assert len(lines) == 6
