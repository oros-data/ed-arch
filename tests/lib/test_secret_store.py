"""Tests for the secret store interface in lib/secret_store.py."""

import pytest

from lib import secret_store
from lib.secret_store import cached_secret_reader, check_secret_id, file_secret_reader


@pytest.mark.parametrize("secret_id", ["a", "webhook-token--acme--pixel", "A_b-9", "x" * 255])
def test_accepts_secret_manager_ids(secret_id):
    """Ids of 1 to 255 letters, digits, '_' or '-' are valid."""
    assert check_secret_id(secret_id) == secret_id


@pytest.mark.parametrize("secret_id", ["", "x" * 256, "../etc/passwd", "a/b", "a.b", "a b", "a\n", None])
def test_rejects_invalid_secret_ids(secret_id):
    """Empty, too long, path-like or otherwise invalid ids raise ValueError."""
    with pytest.raises(ValueError, match="secret id"):
        check_secret_id(secret_id)


def test_file_reader_returns_file_bytes_or_none(tmp_path):
    """The file reader returns the bytes of the file named after the id, or None when it is missing."""
    (tmp_path / "present").write_bytes(b"value\n")
    read = file_secret_reader(tmp_path)
    assert read("present") == b"value\n"
    assert read("missing") is None


def test_file_reader_refuses_ids_that_escape_the_directory(tmp_path):
    """An id that is not a valid secret id is refused before touching the file system."""
    (tmp_path / "store").mkdir()
    (tmp_path / "outside").write_bytes(b"secret")
    read = file_secret_reader(tmp_path / "store")
    with pytest.raises(ValueError):
        read("../outside")


def test_file_reader_needs_an_existing_directory(tmp_path):
    """A directory that does not exist is refused when the reader is built."""
    with pytest.raises(ValueError, match="does not exist"):
        file_secret_reader(tmp_path / "missing")


def test_file_reader_raises_when_a_secret_cannot_be_read(tmp_path):
    """A secret path that exists but is not a readable file raises instead of reading as missing."""
    (tmp_path / "folder").mkdir()
    with pytest.raises(OSError):
        file_secret_reader(tmp_path)("folder")


def counting_reader(values, calls, error=None):
    """Return a reader over values that records each call and raises error when one is set."""

    def read(secret_id):
        """Record the call and return values.get(secret_id), or raise error."""
        calls.append(secret_id)
        if error is not None:
            raise error
        return values.get(secret_id)

    return read


@pytest.fixture
def clock(monkeypatch):
    """Replace time.monotonic in lib.secret_store with a settable clock and return its state."""
    now = {"value": 1000.0}
    monkeypatch.setattr(secret_store.time, "monotonic", lambda: now["value"])
    return now


def test_cache_keeps_values_and_missing_secrets_for_the_ttl(clock):
    """Values and None are both served from the cache until the ttl window ends."""
    calls = []
    read = cached_secret_reader(counting_reader({"a": b"1"}, calls), ttl_seconds=60)
    assert [read("a"), read("a"), read("b"), read("b")] == [b"1", b"1", None, None]
    assert calls == ["a", "b"]
    clock["value"] += 60
    assert read("a") == b"1"
    assert calls == ["a", "b", "a"]


def test_cache_never_keeps_errors(clock):
    """A failed read is not cached: the next call asks the store again."""
    calls = []
    read = cached_secret_reader(counting_reader({}, calls, error=OSError("down")), ttl_seconds=60)
    for _ in range(2):
        with pytest.raises(OSError):
            read("a")
    assert calls == ["a", "a"]


def test_cache_is_bounded(clock):
    """Past max_entries the least recently used answer is evicted and read again."""
    calls = []
    read = cached_secret_reader(counting_reader({}, calls), ttl_seconds=60, max_entries=2)
    for secret_id in ("a", "b", "c", "a"):
        read(secret_id)
    assert calls == ["a", "b", "c", "a"]


def test_cache_validates_ids_and_ttl():
    """An invalid id is refused before the store is asked, and the ttl must be positive."""
    calls = []
    read = cached_secret_reader(counting_reader({}, calls), ttl_seconds=60)
    with pytest.raises(ValueError):
        read("a/b")
    assert calls == []
    with pytest.raises(ValueError, match="ttl_seconds"):
        cached_secret_reader(counting_reader({}, calls), ttl_seconds=0)
