"""Send the JSON payloads under tests/receiver/payloads to the receiver.

Each payloads/<platform>/<event>.json file is POSTed to <url>/<project>/<platform>,
so the platform directory name is the source. Each line shows the receipt_id
from the response body and the request_id from its X-Request-ID header, or "-"
when the response has none, so a line can be matched to the receiver log.

Every request carries the sender token in the X-Webhook-Token header: --token,
else $RECEIVER_TOKEN, else the first line of the local secret file
secrets/local/webhook-token--<project>--<platform> that docker compose mounts
into the receiver, else no header (the receiver then answers 401).
"""

import argparse
import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path

DEFAULT_URL = "http://localhost:8000"
URL_ENV_VAR = "RECEIVER_URL"
DEFAULT_PROJECT = "demo"
PROJECT_ENV_VAR = "RECEIVER_PROJECT"
PAYLOADS_DIR = Path(__file__).resolve().parent / "payloads"
LOCAL_SECRETS_DIR = Path(__file__).resolve().parents[2] / "secrets" / "local"
TOKEN_ENV_VAR = "RECEIVER_TOKEN"
TOKEN_HEADER = "X-Webhook-Token"
TIMEOUT_SECONDS = 10
REQUEST_ID_HEADER = "X-Request-ID"
MISSING = "-"


def parse_args(argv):
    """Parse command line arguments."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--url",
        default=os.environ.get(URL_ENV_VAR, DEFAULT_URL),
        help=f"receiver base URL (default: ${URL_ENV_VAR} or {DEFAULT_URL})",
    )
    parser.add_argument(
        "--project",
        default=os.environ.get(PROJECT_ENV_VAR, DEFAULT_PROJECT),
        help=f"project slug in the URL (default: ${PROJECT_ENV_VAR} or {DEFAULT_PROJECT})",
    )
    parser.add_argument(
        "--token",
        default=os.environ.get(TOKEN_ENV_VAR),
        help=f"sender token (default: ${TOKEN_ENV_VAR} or the local secret file of each project and platform)",
    )
    parser.add_argument("--platform", help="send only this platform")
    parser.add_argument("--event", help="send only this event")
    return parser.parse_args(argv)


def find_payloads(platform, event):
    """Return sorted (platform, event, path) tuples matching the filters."""
    found = []
    for path in sorted(PAYLOADS_DIR.glob("*/*.json")):
        if platform and path.parent.name != platform:
            continue
        if event and path.stem != event:
            continue
        found.append((path.parent.name, path.stem, path))
    return found


def endpoint(base_url, project, source):
    """Return the receiver URL for one project and source."""
    return f"{base_url.rstrip('/')}/{project}/{source}"


def local_token(project, source):
    """Return the first token in the local secret file of project and source, or None when there is none."""
    path = LOCAL_SECRETS_DIR / f"webhook-token--{project}--{source}"
    try:
        lines = [line.strip() for line in path.read_text(encoding="utf-8").splitlines()]
    except OSError:
        return None
    lines = [line for line in lines if line]
    return lines[0] if lines else None


def receipt_id_of(raw):
    """Return the receipt_id from a JSON response body, or MISSING when there is none."""
    try:
        value = json.loads(raw)
    except ValueError:
        return MISSING
    return str(value.get("receipt_id") or MISSING) if isinstance(value, dict) else MISSING


def send(url, path, token):
    """POST the file's JSON body to url with token and return (status, ok, receipt_id, request_id)."""
    body = json.dumps(json.loads(path.read_text(encoding="utf-8"))).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if token:
        headers[TOKEN_HEADER] = token
    try:
        request = urllib.request.Request(url, data=body, headers=headers, method="POST")
        with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
            return (
                str(response.status),
                200 <= response.status < 300,
                receipt_id_of(response.read()),
                response.headers.get(REQUEST_ID_HEADER, MISSING),
            )
    except urllib.error.HTTPError as error:
        return str(error.code), False, MISSING, error.headers.get(REQUEST_ID_HEADER, MISSING)
    except (urllib.error.URLError, OSError, ValueError) as error:
        return f"error ({getattr(error, 'reason', error)})", False, MISSING, MISSING


def main(argv=None):
    """Send every selected payload, print one line each, return the exit code."""
    args = parse_args(argv)
    payloads = find_payloads(args.platform, args.event)
    if not payloads:
        print("no payloads found", file=sys.stderr)
        return 1
    failures = 0
    for platform, event, path in payloads:
        token = args.token or local_token(args.project, platform)
        status, ok, receipt_id, request_id = send(
            endpoint(args.url, args.project, platform), path, token
        )
        failures += not ok
        print(
            f"{args.project} {platform} {event} {status} receipt_id={receipt_id} "
            f"request_id={request_id} {'PASS' if ok else 'FAIL'}"
        )
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
