"""Sender authentication against a running receiver and its local secret store.

The receiver in docker compose reads its tokens from the files mounted from
RECEIVER_SECRETS_DIR (default secrets/local), the local stand-in for Secret
Manager. These tests never store a receipt: an accepted token is proven with a
body that is not JSON, which passes authentication and then answers 400. They
run only when RECEIVER_URL names the receiver to test (for example
http://localhost:8000), so a suite run never reaches a receiver it was not
pointed at.
"""

import os
import urllib.error
import urllib.request
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
URL = os.environ.get("RECEIVER_URL", "").rstrip("/")
SECRETS_DIR = ROOT / (os.environ.get("RECEIVER_SECRETS_DIR") or "secrets/local")
TOKEN_HEADER = "X-Webhook-Token"

pytestmark = pytest.mark.skipif(not URL, reason="RECEIVER_URL is not set")


def post_status(path, token):
    """POST a body that is not JSON to path with token and return the status, skipping when nothing listens."""
    headers = {} if token is None else {TOKEN_HEADER: token}
    request = urllib.request.Request(f"{URL}{path}", data=b"not json", headers=headers, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status
    except urllib.error.HTTPError as error:
        return error.code
    except (urllib.error.URLError, OSError) as error:
        pytest.fail(f"receiver unreachable at RECEIVER_URL={URL}: {error}; run `docker compose up -d --build --wait`")


def local_token():
    """Return the first token of the local demo/pixel secret file."""
    lines = (SECRETS_DIR / "webhook-token--demo--pixel").read_text(encoding="utf-8").splitlines()
    return next(line.strip() for line in lines if line.strip())


@pytest.mark.parametrize(
    ("path", "token"),
    [("/demo/pixel", None), ("/demo/pixel", "wrong-token"), ("/no-such-project/pixel", "wrong-token")],
)
def test_stack_rejects_unauthenticated_sender(path, token):
    """Without the right token, or for a project and source without a secret, the receiver answers 401."""
    assert post_status(path, token) == 401


def test_stack_accepts_the_local_token():
    """The token from the local secret file passes authentication, so the bad body then answers 400."""
    assert post_status("/demo/pixel", local_token()) == 400
