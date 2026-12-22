"""Tests for the operator CLI ops/create_client.py and the source catalog migration, against the compose Postgres.

Each test runs on the throwaway database of tests/db/conftest.py (DATABASE_URL
points at it), with the file secret store in a temporary directory; the
token written there is read back through the receiver's own store reader,
so the CLI and the receiver agree on the secret id and format. The CLI's
logging setup is replaced by a no-op so caplog sees its lines.
"""

import logging

import pytest
from alembic import command
from sqlalchemy import create_engine, delete, select, text, update

import auth
from db.models import projects, sources
from ops import create_client
from ops.token_stores import TokenStore

SECRET_ID = "webhook-token--acme--pixel"


@pytest.fixture(autouse=True)
def keep_test_logging(monkeypatch):
    """Keep pytest's log capture: the CLI's configure_logging would replace the root handlers of the whole test run."""
    monkeypatch.setattr(create_client, "configure_logging", lambda service: None)


def run(capsys, *argv):
    """Run the CLI with argv and return its exit code and standard output."""
    code = create_client.main(list(argv))
    return code, capsys.readouterr().out


def register(capsys, secrets_dir, *extra, project="acme", source="pixel"):
    """Run the CLI registering project and source with the file store in secrets_dir."""
    return run(
        capsys,
        "--project", project, "--source", source, "--secret-store", "file", "--secrets-dir", str(secrets_dir), *extra,
    )


def project_rows(engine):
    """Return (slug, name, is_active) of every project."""
    with engine.begin() as connection:
        return connection.execute(select(projects.c.slug, projects.c.name, projects.c.is_active)).all()


def printed_token(output):
    """Return the token printed between the marker lines of output, or None when there is none."""
    lines = output.splitlines()
    if create_client.TOKEN_BEGIN not in lines:
        return None
    return lines[lines.index(create_client.TOKEN_BEGIN) + 1]


def receiver_tokens(secrets_dir, secret_id=SECRET_ID):
    """Return the tokens the receiver accepts for secret_id in the file store secrets_dir."""
    value = auth.store_reader({"SECRET_STORE": "file", "SECRETS_DIR": str(secrets_dir)})(secret_id)
    return None if value is None else auth.accepted_tokens(value)


def test_migration_seeds_the_pixel_source(engine):
    """After upgrade head the source catalog holds the pixel."""
    with engine.begin() as connection:
        assert connection.execute(select(sources.c.slug, sources.c.name, sources.c.type)).all() == [
            ("pixel", "Pixel", "pixel")
        ]


def test_seed_keeps_an_existing_row_and_its_downgrade_removes_only_its_own(alembic_config, test_url):
    """A pixel the processor created before the seed is kept as it is and survives the downgrade; a seeded one is removed."""
    command.upgrade(alembic_config, "0006")
    engine = create_engine(test_url)
    try:
        with engine.begin() as connection:
            connection.execute(text("INSERT INTO sources (slug, name, type) VALUES ('pixel', 'pixel', 'unknown')"))
        command.upgrade(alembic_config, "head")
        with engine.begin() as connection:
            assert connection.execute(select(sources.c.name, sources.c.type)).all() == [("pixel", "unknown")]
        command.downgrade(alembic_config, "0006")
        with engine.begin() as connection:
            assert connection.execute(select(sources.c.name, sources.c.type)).all() == [("pixel", "unknown")]
            connection.execute(delete(sources))
        command.upgrade(alembic_config, "head")
        command.downgrade(alembic_config, "0006")
        with engine.begin() as connection:
            assert connection.execute(select(sources.c.slug)).all() == []
    finally:
        engine.dispose()


def test_check_reads_the_database_and_writes_nothing(engine, capsys):
    """--check prints who it is, the UTC time zone, the revision, the project count and the source slugs."""
    code, output = run(capsys, "--check")
    assert code == 0
    fields = dict(item.split("=", 1) for item in output.split())
    assert fields["timezone"] == "UTC"
    assert fields["revision"] == "0007"
    assert fields["projects"] == "0"
    assert fields["sources"] == "pixel"
    assert project_rows(engine) == []


def test_check_fails_clearly_when_the_database_is_unreachable(monkeypatch, capsys, caplog):
    """An unreachable database exits 1 with a line saying what to check."""
    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://nobody:nothing@127.0.0.1:1/none")
    code, output = run(capsys, "--check")
    assert code == 1
    assert output == ""
    assert "check DATABASE_URL" in caplog.text


def test_register_creates_the_project_and_a_token_the_receiver_accepts(engine, tmp_path, capsys, caplog):
    """The project row is created and the new token, printed once between markers, is what the receiver accepts."""
    caplog.set_level(logging.DEBUG)
    code, output = register(capsys, tmp_path, "--project-name", "Acme Inc")
    assert code == 0
    token = printed_token(output)
    assert token and len(token) >= 43
    assert receiver_tokens(tmp_path) == [token.encode()]
    assert project_rows(engine) == [("acme", "Acme Inc", True)]
    assert "project=acme created" in output
    assert token not in caplog.text


def test_register_is_idempotent_and_never_replaces_or_prints_a_token(engine, tmp_path, capsys):
    """A second run finds the project and the token, changes neither and prints no token."""
    register(capsys, tmp_path)
    first = receiver_tokens(tmp_path)
    code, output = register(capsys, tmp_path)
    assert code == 0
    assert printed_token(output) is None
    assert "project=acme exists" in output and "already holds a token, left unchanged" in output
    assert receiver_tokens(tmp_path) == first
    assert project_rows(engine) == [("acme", "acme", True)]


def test_existing_project_gets_a_token_for_another_source(engine, tmp_path, capsys):
    """A project already registered gets a token for a second source in its own secret."""
    with engine.begin() as connection:
        connection.execute(text("INSERT INTO sources (slug, name, type) VALUES ('crm-x', 'CRM X', 'crm')"))
    register(capsys, tmp_path)
    code, output = register(capsys, tmp_path, source="crm-x")
    assert code == 0
    assert "project=acme exists" in output
    assert receiver_tokens(tmp_path, "webhook-token--acme--crm-x") == [printed_token(output).encode()]


def test_dry_run_writes_nothing(engine, tmp_path, capsys):
    """--dry-run says what it would create and leaves the database and the store untouched."""
    code, output = register(capsys, tmp_path, "--dry-run")
    assert code == 0
    assert "dry run, nothing written" in output and "would-create" in output
    assert printed_token(output) is None
    assert project_rows(engine) == []
    assert list(tmp_path.iterdir()) == []


def test_no_print_token_writes_the_token_without_showing_it(engine, tmp_path, capsys):
    """--no-print-token stores the token and prints only how to read it."""
    code, output = register(capsys, tmp_path, "--no-print-token")
    assert code == 0
    assert printed_token(output) is None
    assert receiver_tokens(tmp_path) and receiver_tokens(tmp_path)[0].decode() not in output


def test_unknown_source_fails_listing_the_existing_ones(engine, tmp_path, capsys, caplog):
    """A source that no migration created fails, names the existing sources and writes nothing."""
    code, output = register(capsys, tmp_path, source="nope")
    assert code == 1
    assert output == ""
    assert "source 'nope' does not exist" in caplog.text and "Existing sources: pixel" in caplog.text
    assert project_rows(engine) == []
    assert list(tmp_path.iterdir()) == []


def test_inactive_project_is_refused(engine, tmp_path, capsys, caplog):
    """An inactive project is neither reactivated nor given a token."""
    register(capsys, tmp_path, "--no-print-token")
    (tmp_path / SECRET_ID).unlink()
    with engine.begin() as connection:
        connection.execute(update(projects).values(is_active=False))
    code, _ = register(capsys, tmp_path)
    assert code == 1
    assert "inactive" in caplog.text
    assert list(tmp_path.iterdir()) == []


def test_secret_store_failure_rolls_the_project_back(engine, tmp_path, capsys, caplog, monkeypatch):
    """When the store refuses the write, the project insert is rolled back and the error says what to check."""

    def refusing(secret_id, value):
        """Refuse every write, as a store without create permission does."""
        raise PermissionError("denied")

    monkeypatch.setattr(
        create_client,
        "token_store",
        lambda arguments, environ: TokenStore("file", lambda secret_id: False, refusing, lambda secret_id: "-"),
    )
    code, output = register(capsys, tmp_path)
    assert code == 1
    assert output == ""
    assert "database rolled back" in caplog.text and SECRET_ID in caplog.text
    assert project_rows(engine) == []


@pytest.mark.parametrize(
    "argv, message",
    [
        ([], "--project, --source, --secret-store required"),
        (["--check", "--project", "acme"], "--check takes no other flag"),
        (["--project", "Acme", "--source", "pixel", "--secret-store", "file"], "is not a slug"),
        (["--project", "a--b", "--source", "pixel", "--secret-store", "file"], "is not a slug"),
        (["--project", "acme", "--source", "pixel", "--secret-store", "file"], "needs --secrets-dir"),
        (
            ["--project", "acme", "--source", "pixel", "--secret-store", "gcp-secret-manager", "--gcp-project", "p"],
            "needs --gcp-location",
        ),
    ],
)
def test_bad_arguments_exit_2_naming_the_problem(argv, message, capsys):
    """Missing or invalid flags exit 2 before anything connects, naming the flag."""
    with pytest.raises(SystemExit) as stopped:
        create_client.main(argv)
    assert stopped.value.code == 2
    assert message in capsys.readouterr().err


def test_aws_store_needs_a_region(monkeypatch, capsys):
    """No AWS region is assumed: without --aws-region or AWS_REGION the command exits 2."""
    monkeypatch.delenv("AWS_REGION", raising=False)
    with pytest.raises(SystemExit):
        create_client.main(["--project", "acme", "--source", "pixel", "--secret-store", "aws-secrets-manager"])
    assert "needs --aws-region" in capsys.readouterr().err
