"""Golden tests: every platform's payload fixtures normalize to exactly their expected JSON.

Each platform module processor/sources/<source>.py has a folder
tests/processor/sources/<source>/ with payloads/<case>.json, anonymized request
bodies, and expected/<case>.json, the exact output of
python -m processor.inspect <source> payloads/<case>.json --project acme
--received-at 2026-10-22T22:42:20Z. A changed output fails here until the
expected file is regenerated with that command and the difference reviewed.
"""

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from processor.inspect import inspect_payload
from processor.sources import SOURCES

ROOT = Path(__file__).resolve().parent
PROJECT = "acme"
RECEIVED_AT = datetime(2026, 10, 22, 22, 42, 20, tzinfo=UTC)
CASES = sorted(
    (folder.name, payload)
    for folder in ROOT.iterdir()
    if folder.is_dir() and (folder / "payloads").is_dir()
    for payload in (folder / "payloads").glob("*.json")
)


@pytest.mark.parametrize(("source", "payload"), CASES, ids=[f"{source}/{path.stem}" for source, path in CASES])
def test_payload_normalizes_to_its_golden_output(source, payload):
    """The normalized events of each payload equal its expected JSON exactly."""
    expected = payload.parent.parent / "expected" / payload.name
    assert expected.is_file(), f"missing {expected}; generate it with python -m processor.inspect"
    actual = inspect_payload(source, PROJECT, payload.read_text(encoding="utf-8"), RECEIVED_AT)
    assert json.loads(actual) == json.loads(expected.read_text(encoding="utf-8"))


def test_every_platform_has_golden_cases():
    """Each discovered platform module has at least one payload with its expected output, and no stray folder."""
    assert {source for source, _ in CASES} == set(SOURCES)


def test_every_expected_file_has_a_payload():
    """An expected file without its payload is a leftover and is refused."""
    for folder in {payload.parent.parent for _, payload in CASES}:
        assert {path.name for path in (folder / "expected").glob("*.json")} == {
            path.name for path in (folder / "payloads").glob("*.json")
        }
