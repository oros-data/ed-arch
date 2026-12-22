"""Tests for the inspect command, processor/inspect.py."""

import io
import json
import subprocess
import sys
from pathlib import Path

import pytest

from processor import inspect

ROOT = Path(__file__).resolve().parents[2]
PAGE_VIEW_PATH = ROOT / "tests" / "receiver" / "payloads" / "pixel" / "page_view.json"
RECEIVED_AT = "2026-10-22T19:42:20-03:00"


def run(*argv):
    """Run main with argv and return (status, stdout, stderr)."""
    stdout, stderr = io.StringIO(), io.StringIO()
    status = inspect.main(list(argv), stdout, stderr)
    return status, stdout.getvalue(), stderr.getvalue()


def test_prints_the_normalized_events_as_json():
    """The pixel page_view prints one event with its four layers, received_at in UTC and the given project."""
    status, out, err = run("pixel", str(PAGE_VIEW_PATH), "--project", "acme", "--received-at", RECEIVED_AT)
    [event] = json.loads(out)
    assert (status, err) == (0, "")
    assert list(event) == ["event", "event_properties", "user_properties", "identifiers", "event_time_issue"]
    assert event["event"]["name"] == "page_view"
    assert event["event"]["project"] == "acme"
    assert event["event"]["received_at"] == "2026-10-22T22:42:20+00:00"
    assert event["event"]["event_key"] == f"{inspect.INSPECT_RECEIPT_ID}:0"
    assert [row["type"] for row in event["identifiers"]] == ["anon_id", "fbp", "fbc"]


def test_unknown_source_prints_the_unmapped_event_with_a_note():
    """A source without a module prints its unmapped event and names the available sources on stderr."""
    status, out, err = run("../x", str(PAGE_VIEW_PATH), "--received-at", RECEIVED_AT)
    [event] = json.loads(out)
    assert (status, event["event"]["name"]) == (0, "unmapped")
    assert "no platform module for source '../x'" in err
    assert "available sources: pixel" in err


def test_invalid_json_prints_the_unmapped_event_with_a_note(tmp_path):
    """A payload that is not JSON still prints the unmapped event and says why on stderr."""
    path = tmp_path / "broken.json"
    path.write_text("{", encoding="utf-8")
    status, out, err = run("pixel", str(path), "--received-at", RECEIVED_AT)
    assert (status, json.loads(out)[0]["event"]["name"]) == (0, "unmapped")
    assert "is not valid JSON" in err


@pytest.mark.parametrize(
    ("argv", "message"),
    [
        (["pixel", "missing.json"], "cannot read missing.json"),
        (["pixel", str(PAGE_VIEW_PATH), "--received-at", "2026-10-22T22:42:20"], "has no offset"),
        (["pixel", str(PAGE_VIEW_PATH), "--received-at", "yesterday"], "is not an ISO 8601"),
        (["pixel"], "required"),
    ],
)
def test_bad_arguments_exit_with_status_2(argv, message, capsys):
    """A missing file, a naive or unreadable time, or a missing argument is a usage error."""
    with pytest.raises(SystemExit) as raised:
        inspect.main(argv)
    assert raised.value.code == 2
    assert message in capsys.readouterr().err


def test_received_at_defaults_to_now_in_utc():
    """Without --received-at the receipt is received now, in UTC."""
    _, out, _ = run("pixel", str(PAGE_VIEW_PATH))
    assert json.loads(out)[0]["event"]["received_at"].endswith("+00:00")


def test_runs_as_a_module_without_cloud_services():
    """python -m processor.inspect runs from the repository root with no emulator or credentials."""
    result = subprocess.run(
        [sys.executable, "-m", "processor.inspect", "pixel", str(PAGE_VIEW_PATH), "--received-at", RECEIVED_AT],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
        env={"PATH": "/usr/bin:/bin"},
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)[0]["event"]["name"] == "page_view"


def test_imports_no_cloud_client():
    """The inspect command loads neither the Firestore nor the Pub/Sub client."""
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys, processor.inspect; "
            "sys.exit(any(name.startswith('google') for name in sys.modules))",
        ],
        cwd=ROOT,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0
