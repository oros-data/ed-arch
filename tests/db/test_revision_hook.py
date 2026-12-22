"""End-to-end test of plain `alembic revision --autogenerate` numbering new revisions.

Runs on a throwaway database (see tests/db/conftest.py) against a copy of the
migrations directory in tmp_path, so migrations/versions is never written to.
"""

import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def copied_config(alembic_config, tmp_path):
    """Return the Alembic config pointed at a throwaway copy of the migrations directory."""
    location = tmp_path / "migrations"
    shutil.copytree(ROOT / "migrations", location, ignore=shutil.ignore_patterns("__pycache__"))
    config = Config(str(ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(location))
    command.upgrade(config, "head")
    return config


def test_plain_autogenerate_uses_next_sequential_id(copied_config):
    """Without --rev-id the new revision is the next id after head, revises head and is named after its id."""
    directory = ScriptDirectory.from_config(copied_config)
    head = directory.get_current_head()
    expected = f"{int(head) + 1:04d}"
    script = command.revision(copied_config, message="x", autogenerate=True)
    assert script.revision == expected
    assert script.down_revision == head
    assert Path(script.path).name == f"{expected}_x.py"
    assert ScriptDirectory.from_config(copied_config).get_current_head() == expected


def test_explicit_rev_id_is_kept(copied_config):
    """A --rev-id passed on the command line overrides the sequential numbering."""
    copied_config.cmd_opts = SimpleNamespace(rev_id="custom")
    script = command.revision(copied_config, message="x", autogenerate=True, rev_id="custom")
    assert script.revision == "custom"
    assert Path(script.path).name == "custom_x.py"
