"""Checks infra/gcp/deploy/verify_secrets.sh and infra/aws/deploy/verify_secrets.sh, which stop a deploy whose secrets lack a value.

Each script runs against a stub gcloud or aws command that reports a value
only for the secrets named in STUB_PRESENT. A missing secret must fail the run
and name the command that adds its value and the section of the docs that
says how each value is made, and that section must exist.
"""

import os
import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
STUB_GCLOUD = """#!/bin/sh
case ",$STUB_PRESENT," in
  *",$4,"*) printf 'projects/example-project/secrets/%s/versions/1\\n' "$4" ;;
esac
"""
STUB_AWS = """#!/bin/sh
case ",$STUB_PRESENT," in
  *",$4,"*) printf '1\\n' ;;
  *) printf '0\\n' ;;
esac
"""
ARN = "arn:aws:secretsmanager:xx-test-1:123456789012:secret:%s"
CLOUDS = {
    "gcp": {
        "cli": "gcloud",
        "stub": STUB_GCLOUD,
        "variable": "REQUIRED_SECRET_IDS",
        "secret": "%s",
        "environment": {"PROJECT_ID": "example-project"},
        "present": "has an enabled version",
        "add": "gcloud secrets versions add %s --project example-project --data-file=-",
    },
    "aws": {
        "cli": "aws",
        "stub": STUB_AWS,
        "variable": "REQUIRED_SECRET_ARNS",
        "secret": ARN,
        "environment": {"AWS_REGION": "xx-test-1"},
        "present": "has a current version",
        "add": "aws secretsmanager put-secret-value --secret-id %s --region xx-test-1 --secret-string file:///dev/stdin",
    },
}
SECRETS = ["identifier_encryption_keyring", "identifier_blind_index_keyring", "webhook-token--smoke--pixel"]
DOCS_POINTER = re.compile(r'\(see (docs/[a-z-]+\.md) "([^"]+)"\)$')


def verify(tmp_path: Path, cloud: str, present: list[str]) -> subprocess.CompletedProcess[str]:
    """Run the cloud's verify_secrets.sh over SECRETS, with a stub CLI first on PATH that reports a value only for present."""
    settings = CLOUDS[cloud]
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    stub = bin_dir / settings["cli"]
    stub.write_text(settings["stub"])
    stub.chmod(0o755)
    secrets = [settings["secret"] % name for name in SECRETS]
    environment = {
        "PATH": "%s:%s" % (bin_dir, os.environ["PATH"]),
        "STUB_PRESENT": ",".join(settings["secret"] % name for name in present),
        settings["variable"]: ",".join(secrets),
        **settings["environment"],
    }
    return subprocess.run(
        [str(ROOT / "infra" / cloud / "deploy" / "verify_secrets.sh")],
        env=environment,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )


def headings(path: Path) -> set[str]:
    """Return the text of every Markdown heading in path."""
    return {match.group(1) for match in re.finditer(r"^#+ (.+)$", path.read_text(), re.MULTILINE)}


@pytest.mark.parametrize("cloud", sorted(CLOUDS))
def test_passes_when_every_secret_has_a_value(tmp_path: Path, cloud: str) -> None:
    """With a value for every required secret the run goes on, naming each secret as checked."""
    result = verify(tmp_path, cloud, SECRETS)
    assert result.returncode == 0, result.stderr
    assert result.stderr == ""
    assert result.stdout.count(CLOUDS[cloud]["present"]) == len(SECRETS)


@pytest.mark.parametrize("cloud", sorted(CLOUDS))
def test_fails_naming_each_missing_secret_its_command_and_an_existing_docs_section(tmp_path: Path, cloud: str) -> None:
    """A secret with no value fails the run with one line naming the command that adds it and a docs section that exists."""
    settings = CLOUDS[cloud]
    result = verify(tmp_path, cloud, SECRETS[:1])
    assert result.returncode == 1
    assert "%s %s" % (settings["secret"] % SECRETS[0], settings["present"]) in result.stdout
    lines = result.stderr.splitlines()
    assert len(lines) == 2, result.stderr
    for name, line in zip(SECRETS[1:], lines):
        assert settings["add"] % (settings["secret"] % name) in line
        pointer = DOCS_POINTER.search(line)
        assert pointer is not None, "the message names no docs section: %s" % line
        document, section = pointer.groups()
        assert (ROOT / document).is_file(), "%s does not exist" % document
        assert section in headings(ROOT / document), '%s has no section "%s"' % (document, section)
