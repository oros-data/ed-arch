"""Thread-safe lazy creation shared by the cloud adapters."""

from collections.abc import Callable
from threading import Lock
from typing import TypeVar

T = TypeVar("T")


def lazily(factory: Callable[[], T]) -> Callable[[], T]:
    """Return a function that calls factory on its first call, under a lock, and returns that same value on every call.

    A factory that raises is not remembered, so the next call tries again.
    """
    lock = Lock()
    created: list[T] = []

    def get() -> T:
        """Return the created value, creating it first when no call has yet."""
        with lock:
            if not created:
                created.append(factory())
            return created[0]

    return get
