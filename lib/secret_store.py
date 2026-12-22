"""Secret store interface shared by every service that reads secrets.

A secret reader is a plain function that takes a secret id and returns the
value of its current version as bytes, or None when the store holds no such
secret (or its current version is disabled). It raises when the store itself
cannot be read, so a caller can tell "this secret does not exist" from "the
store is unavailable" and must never treat an exception as a missing secret.

Secret ids follow the Secret Manager rules (SECRET_ID_PATTERN: 1 to 255
letters, digits, "_" or "-"), so the same id names the secret in every store.
This module holds the interface and the store-independent pieces only:
file_secret_reader, the local store that reads one file per secret from a
directory (the stand-in for Secret Manager in docker compose, and the layout of
a Cloud Run secret volume), and cached_secret_reader, which wraps any reader in
a bounded time-based cache. Readers for a cloud store need that store's client
library and live in the service that uses them (the receiver's
receiver/gcp_secret_manager.py), since lib/ uses only the standard library.
"""

import re
import time
from collections.abc import Callable
from functools import lru_cache
from pathlib import Path

SECRET_ID_PATTERN = re.compile(r"[A-Za-z0-9_-]{1,255}")

SecretReader = Callable[[str], bytes | None]


def check_secret_id(secret_id: str) -> str:
    """Return secret_id unchanged, raising ValueError when it does not match SECRET_ID_PATTERN."""
    if not isinstance(secret_id, str) or not SECRET_ID_PATTERN.fullmatch(secret_id):
        raise ValueError(
            f"secret id must be 1 to 255 letters, digits, '_' or '-', got {secret_id!r}"
        )
    return secret_id


def file_secret_reader(directory: str | Path) -> SecretReader:
    """Return a reader of the file named after each secret id in directory, raising ValueError if it is not a directory."""
    root = Path(directory)
    if not root.is_dir():
        raise ValueError(f"secret directory {root} does not exist or is not a directory")

    def read(secret_id: str) -> bytes | None:
        """Return the contents of directory/secret_id, or None when that file does not exist."""
        try:
            return (root / check_secret_id(secret_id)).read_bytes()
        except FileNotFoundError:
            return None

    return read


def cached_secret_reader(
    reader: SecretReader, ttl_seconds: float, max_entries: int = 1024
) -> SecretReader:
    """Return reader with each answer, including None, kept for up to ttl_seconds in a bounded LRU cache.

    Missing secrets are cached too, so requests naming secrets that do not
    exist cannot turn into one store call each. A raised error is never
    cached: the next call asks the store again. A secret created, changed or
    removed in the store is therefore seen at most ttl_seconds later.
    """
    if ttl_seconds <= 0:
        raise ValueError(f"ttl_seconds must be positive, got {ttl_seconds!r}")

    @lru_cache(maxsize=max_entries)
    def read_in_window(secret_id: str, window: int) -> bytes | None:
        """Return reader(secret_id) for one ttl window; the window only keys the cache."""
        return reader(secret_id)

    def read(secret_id: str) -> bytes | None:
        """Return the cached value of secret_id for the current ttl window."""
        return read_in_window(check_secret_id(secret_id), int(time.monotonic() // ttl_seconds))

    return read
