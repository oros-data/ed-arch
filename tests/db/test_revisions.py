"""Sequential revision ids: the next-id function and a guard over migrations/versions.

These tests read the migration files only and need no database.
"""

import re
from pathlib import Path

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory

from db.revisions import next_revision_id

ROOT = Path(__file__).resolve().parents[2]


def script_directory():
    """Return the project's Alembic script directory, resolved from the repository root."""
    config = Config(str(ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(ROOT / "migrations"))
    return ScriptDirectory.from_config(config)


def test_next_revision_id_starts_at_0001_on_empty_history():
    """With no migrations yet the first id is 0001."""
    assert next_revision_id(None) == "0001"


@pytest.mark.parametrize(("head", "expected"), [("0001", "0002"), ("0002", "0003"), ("0099", "0100")])
def test_next_revision_id_follows_head(head, expected):
    """The next id is the head plus one, zero padded to four digits."""
    assert next_revision_id(head) == expected


@pytest.mark.parametrize("head", ["5f77fa3d67c9", "abcd", "002", "00003", ("0002", "0003")])
def test_next_revision_id_refuses_non_sequential_head(head):
    """A head that is not a four digit id is refused with an error naming it."""
    with pytest.raises(ValueError, match="four digit revision id"):
        next_revision_id(head)


def test_next_revision_id_refuses_exhausted_numbering():
    """There is no four digit id after 9999."""
    with pytest.raises(ValueError, match="exhausted"):
        next_revision_id("9999")


def test_revision_ids_are_four_digits():
    """Every revision in migrations/versions has a four digit id."""
    revisions = [script.revision for script in script_directory().walk_revisions()]
    assert revisions
    assert [revision for revision in revisions if not re.fullmatch(r"[0-9]{4}", revision)] == []


def test_revision_ids_are_consecutive_from_0001():
    """The ids run 0001, 0002, ... with no gaps or duplicates, each revising the one before it."""
    scripts = sorted(script_directory().walk_revisions(), key=lambda script: script.revision)
    assert len(scripts) == len(list((ROOT / "migrations" / "versions").glob("*.py")))
    assert [script.revision for script in scripts] == [f"{number:04d}" for number in range(1, len(scripts) + 1)]
    assert [script.down_revision for script in scripts] == [None] + [script.revision for script in scripts[:-1]]


def test_revision_history_has_one_head():
    """The history is linear: exactly one head, the highest id."""
    directory = script_directory()
    revisions = [script.revision for script in directory.walk_revisions()]
    assert directory.get_heads() == [max(revisions)]


def test_revision_files_are_named_after_their_id():
    """Each migration file name starts with its revision id."""
    assert [
        script.path for script in script_directory().walk_revisions()
        if not Path(script.path).name.startswith(f"{script.revision}_")
    ] == []
