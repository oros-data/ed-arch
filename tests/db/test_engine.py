"""db.engine.database_engine login modes, with no database, network or AWS call.

boto3's session is replaced by a stub whose client numbers every token, so the
tests see what each new connection receives through the do_connect event.
"""

import itertools
import sys

from unittest.mock import MagicMock

import boto3
import psycopg
import pytest

from db.engine import RDS_CA_BUNDLE, database_engine

IAM_URL = "postgresql+psycopg://app@db.example.com:5432/edarch"
IAM_ENVIRON = {"DATABASE_AUTH": "aws-iam", "AWS_REGION": "us-east-1"}


class StubClient:
    """Stand-in for the boto3 rds client: every token is numbered."""

    def __init__(self):
        self.counter = itertools.count(1)

    def generate_db_auth_token(self, **arguments):
        """Return token-N, N rising with every call."""
        return f"token-{next(self.counter)}"


class StubSession:
    """Stand-in for boto3.session.Session holding fake credentials."""

    credentials = object()

    def get_credentials(self):
        """Return the fake credentials, or None when a test removes them."""
        return self.credentials

    def client(self, service, region_name):
        """Return a numbering rds client."""
        return StubClient()


@pytest.fixture
def stub_boto3(monkeypatch):
    """Replace boto3.session.Session with StubSession."""
    monkeypatch.setattr(boto3.session, "Session", StubSession)
    monkeypatch.setattr(StubSession, "credentials", object())


def connect_params(engine, monkeypatch):
    """Open a new connection with psycopg.connect captured and return the keyword arguments it received."""
    received = {}

    def fake_connect(*args, **kwargs):
        """Record the connect arguments and return a stand-in connection."""
        received.update(kwargs)
        return MagicMock()

    monkeypatch.setattr(psycopg, "connect", fake_connect)
    monkeypatch.setattr(engine.dialect, "initialize", lambda connection: None)
    engine.pool.dispose()
    engine.raw_connection()
    return received


def test_each_new_connection_gets_a_fresh_token(stub_boto3, monkeypatch):
    """Two connections get two different tokens as their password."""
    engine = database_engine(IAM_URL, environ=IAM_ENVIRON)
    assert connect_params(engine, monkeypatch)["password"] == "token-1"
    assert connect_params(engine, monkeypatch)["password"] == "token-2"


def test_default_tls_verifies_against_the_bundled_ca(stub_boto3, monkeypatch):
    """sslmode is verify-full and sslrootcert the bundled RDS file unless the URL says otherwise."""
    engine = database_engine(IAM_URL, environ=IAM_ENVIRON)
    arguments = connect_params(engine, monkeypatch)
    assert arguments["sslmode"] == "verify-full"
    assert arguments["sslrootcert"] == str(RDS_CA_BUNDLE)
    assert RDS_CA_BUNDLE.is_file()


def test_url_may_choose_another_encrypted_mode_and_root_cert(stub_boto3):
    """An explicit encrypted sslmode and sslrootcert in the URL are kept."""
    url = IAM_URL + "?sslmode=verify-ca&sslrootcert=/tmp/ca.pem"
    engine = database_engine(url, environ=IAM_ENVIRON)
    assert engine.url.query["sslrootcert"] == "/tmp/ca.pem"
    assert engine.url.query["sslmode"] == "verify-ca"


def test_password_in_the_url_is_rejected(stub_boto3):
    """aws-iam refuses a URL that carries a password."""
    with pytest.raises(ValueError, match="no password"):
        database_engine("postgresql+psycopg://app:secret@db.example.com/edarch", environ=IAM_ENVIRON)


@pytest.mark.parametrize("sslmode", ["disable", "allow", "prefer"])
def test_plain_text_sslmode_is_rejected(stub_boto3, sslmode):
    """aws-iam refuses an sslmode that would send the token in clear."""
    with pytest.raises(ValueError, match="sslmode"):
        database_engine(f"{IAM_URL}?sslmode={sslmode}", environ=IAM_ENVIRON)


def test_missing_region_is_rejected(stub_boto3):
    """aws-iam without AWS_REGION or AWS_DEFAULT_REGION fails when the engine is made."""
    with pytest.raises(ValueError, match="AWS_REGION"):
        database_engine(IAM_URL, environ={"DATABASE_AUTH": "aws-iam"})


def test_missing_credentials_are_rejected(stub_boto3, monkeypatch):
    """aws-iam without AWS credentials fails when the engine is made."""
    monkeypatch.setattr(StubSession, "credentials", None)
    with pytest.raises(RuntimeError, match="credentials"):
        database_engine(IAM_URL, environ=IAM_ENVIRON)


def test_unknown_database_auth_is_rejected():
    """A DATABASE_AUTH that is neither url nor aws-iam raises ValueError."""
    with pytest.raises(ValueError, match="DATABASE_AUTH"):
        database_engine(IAM_URL, environ={"DATABASE_AUTH": "magic"})


def test_url_mode_injects_no_password_and_skips_boto3(monkeypatch):
    """url mode leaves the URL's password alone, adds no token and never imports boto3."""
    monkeypatch.delitem(sys.modules, "boto3", raising=False)
    monkeypatch.delitem(sys.modules, "boto3.session", raising=False)
    engine = database_engine("postgresql+psycopg://u:pw@db.example.com/edarch", environ={})
    assert connect_params(engine, monkeypatch)["password"] == "pw"
    assert "boto3" not in sys.modules
