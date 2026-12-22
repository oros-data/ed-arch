"""What the deploy smoke tests of both clouds send: the pixel page_view fixture, fresh on every run, and the project and source it is sent to."""

import json
import uuid
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PAYLOAD = ROOT / "tests" / "receiver" / "payloads" / "pixel" / "page_view.json"


def project_and_source(secret_name):
    """Return the project and source named by a webhook-token--<project>--<source> secret name."""
    prefix, project, source = secret_name.split("--")
    assert prefix == "webhook-token", "the smoke token secret must be named webhook-token--<project>--<source>, got %s" % secret_name
    return project, source


def fresh_body():
    """Return the pixel page_view fixture with a new event id and the current time, as bytes, so its dedup_key is new on every run."""
    document = json.loads(PAYLOAD.read_text(encoding="utf-8"))
    event_info = document["data"]["event_info"]
    event_info["event_id"] = str(uuid.uuid4())
    event_info["event_time"] = datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    return json.dumps(document).encode("utf-8")
