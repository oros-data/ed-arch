"""Shared fixtures for the processor tests: a receipt document as the receiver stores it."""

import json
from datetime import UTC, datetime

import pytest

RECEIPT_ID = "4f0c2d8e-6f7a-4c1b-9a51-0d7b9c2e1f00"
RECEIVED_AT = datetime(2026, 10, 22, 22, 42, 20, tzinfo=UTC)


def build_receipt(body, source="pixel"):
    """Return a receipt document for source with body serialized to text unless it already is text."""
    return {
        "receipt_id": RECEIPT_ID,
        "project": "acme",
        "source": source,
        "received_at": RECEIVED_AT,
        "body": body if isinstance(body, str) else json.dumps(body),
        "dedup_key": "ab" * 32,
        "status": "received",
    }


@pytest.fixture
def make_receipt():
    """Return the receipt builder; every receipt has receipt_id RECEIPT_ID and received_at RECEIVED_AT."""
    return build_receipt
