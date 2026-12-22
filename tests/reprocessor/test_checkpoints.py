"""Tests for the reprocessor's checkpoint stores in reprocessor/checkpoints.py, with fake clients.

tests/reprocessor/test_republish_emulators.py runs both adapters against the
Firestore emulator and moto.
"""

from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from google.api_core import exceptions

from reprocessor import checkpoints

MOMENT = datetime(2026, 11, 5, 12, 0, 0, 7, tzinfo=UTC)
POSITION = (MOMENT, "r-1")


def test_selection_name_and_checkpoint_id_are_stable_and_distinct():
    """A selection's name says what it selects, and its checkpoint_id is a fixed digest a Firestore field accepts."""
    name = checkpoints.selection_name("failed", "acme", None, MOMENT, None)
    assert name == "status=failed project=acme source=* received_from=2026-11-05T12:00:00.000007Z received_to=- error_types=*"
    identifier = checkpoints.checkpoint_id(name)
    assert identifier == checkpoints.checkpoint_id(name)
    assert identifier.startswith("selection_") and len(identifier) == len("selection_") + 32
    assert identifier != checkpoints.checkpoint_id(checkpoints.selection_name("failed", "acme", None, None, None))


def fake_document(calls, stored=None, missing=False):
    """Return a fake Firestore client factory whose one document records its calls."""
    state = {"missing": missing}

    def get(field_paths, timeout):
        """Record the read and return the stored dict."""
        calls.append(("get", field_paths, timeout))
        return SimpleNamespace(exists=stored is not None, to_dict=lambda: stored)

    def update(fields, timeout):
        """Record the update, raising NotFound while the document is missing."""
        calls.append(("update", fields, timeout))
        if state["missing"]:
            raise exceptions.NotFound("no document")

    def create(fields, timeout):
        """Record the create and make the document exist."""
        calls.append(("create", fields, timeout))
        state["missing"] = False

    document = SimpleNamespace(get=get, update=update, create=create)

    def factory(project):
        """Return a client whose collection gives the document."""
        calls.append(("client", project))
        return SimpleNamespace(collection=lambda name: SimpleNamespace(document=lambda document_id: (calls.append(("document", name, document_id)), document)[1]))

    return factory


def firestore_store(calls, **fake):
    """Return the Firestore checkpoint store of document c/d over the fake client."""
    environ = {"FIRESTORE_PROJECT_ID": "p", "FIRESTORE_CHECKPOINT_DOCUMENT": "c/d", "FIRESTORE_TIMEOUT_SECONDS": "3"}
    return checkpoints.firestore_checkpoint_store(environ, client_factory=fake_document(calls, **fake))


def test_firestore_reads_one_entry_of_the_map():
    """read asks only for the entry of its checkpoint_id and returns its position as a UTC datetime and a receipt_id."""
    calls = []
    stored = {"checkpoints": {"selection_x": {"received_at": "2026-11-05T12:00:00.000007Z", "receipt_id": "r-1"}}}
    assert firestore_store(calls, stored=stored).read("selection_x") == POSITION
    assert ("get", ["checkpoints.selection_x"], 3.0) in calls
    assert ("document", "c", "d") in calls
    assert firestore_store([], stored={"checkpoints": {}}).read("selection_x") is None
    assert firestore_store([]).read("selection_x") is None


def test_firestore_write_and_clear_update_one_entry():
    """write sets the entry with the position, the selection and updated_at; clear deletes the entry."""
    calls = []
    store = firestore_store(calls)
    store.write("selection_x", POSITION, "name", MOMENT)
    store.clear("selection_x")
    updates = [call[1] for call in calls if call[0] == "update"]
    assert updates == [
        {
            "checkpoints.selection_x": {
                "received_at": "2026-11-05T12:00:00.000007Z",
                "receipt_id": "r-1",
                "selection": "name",
                "updated_at": MOMENT,
            }
        },
        {"checkpoints.selection_x": checkpoints.firestore.DELETE_FIELD},
    ]
    assert not [call for call in calls if call[0] == "create"]


def test_firestore_creates_a_missing_document_once_then_updates():
    """Against an emulator without the document, the first write creates it empty and then updates it."""
    calls = []
    firestore_store(calls, missing=True).write("selection_x", POSITION, "name", MOMENT)
    assert [call[0] for call in calls if call[0] in ("update", "create")] == ["update", "create", "update"]


def test_firestore_document_path_must_have_two_parts():
    """FIRESTORE_CHECKPOINT_DOCUMENT names one document, collection/document."""
    with pytest.raises(ValueError, match="FIRESTORE_CHECKPOINT_DOCUMENT"):
        checkpoints.firestore_checkpoint_store({"FIRESTORE_CHECKPOINT_DOCUMENT": "only"})


def dynamodb_store(calls, item=None):
    """Return the DynamoDB checkpoint store of table k over a recording client."""

    def method(name):
        """Return a method recording its call."""

        def call(**arguments):
            """Record the call and return the configured item for get_item."""
            calls.append((name, arguments))
            return {"Item": item} if name == "get_item" and item is not None else {}

        return call

    client = SimpleNamespace(get_item=method("get_item"), update_item=method("update_item"), delete_item=method("delete_item"))
    return checkpoints.dynamodb_checkpoint_store(
        {"AWS_REGION": "test-region-1", "DYNAMODB_CHECKPOINT_TABLE": "k"},
        client_factory=lambda service, environ, timeout: client,
    )


def test_dynamodb_reads_strongly_consistent_and_writes_and_deletes_one_item():
    """read is a consistent GetItem, write an UpdateItem keeping created_at, clear a DeleteItem, all on checkpoint_id."""
    calls = []
    item = {"checkpoint_id": {"S": "selection_x"}, "received_at": {"S": "2026-11-05T12:00:00.000007Z"}, "receipt_id": {"S": "r-1"}}
    store = dynamodb_store(calls, item=item)
    assert store.read("selection_x") == POSITION
    store.write("selection_x", POSITION, "name", MOMENT)
    store.clear("selection_x")
    (get, read), (update, written), (delete, deleted) = calls
    assert (get, read) == ("get_item", {"TableName": "k", "Key": {"checkpoint_id": {"S": "selection_x"}}, "ConsistentRead": True})
    assert update == "update_item"
    assert "#created = if_not_exists(#created, :updated)" in written["UpdateExpression"]
    assert written["ExpressionAttributeValues"][":received"] == {"S": "2026-11-05T12:00:00.000007Z"}
    assert (delete, deleted) == ("delete_item", {"TableName": "k", "Key": {"checkpoint_id": {"S": "selection_x"}}})
    assert dynamodb_store([]).read("selection_x") is None


@pytest.mark.parametrize("store, expected", [("firestore", "Firestore document"), ("dynamodb", "DynamoDB table")])
def test_backend_follows_the_receipt_store(store, expected):
    """RECEIPT_STORE chooses the checkpoint backend too."""
    built = checkpoints.checkpoint_store_from_environment({"RECEIPT_STORE": store, "AWS_REGION": "test-region-1"})
    assert built.location.startswith(expected)
