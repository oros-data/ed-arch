"""Reading and checking the environment settings of the cloud adapters."""

from collections.abc import Mapping


def non_negative_float(environ: Mapping[str, str], name: str, default: str) -> float:
    """Return the environment variable name (default when unset) as a finite number of at least 0, raising ValueError otherwise."""
    text = environ.get(name, default)
    try:
        value = float(text)
    except ValueError as error:
        raise ValueError(f"{name}={text!r} is not a number; set a number of at least 0") from error
    if not 0 <= value < float("inf"):
        raise ValueError(f"{name}={text!r} must be a finite number of at least 0")
    return value


def whole_number(environ: Mapping[str, str], name: str, default: str, minimum: int, maximum: int) -> int:
    """Return the environment variable name (default when unset) as a whole number from minimum to maximum, raising ValueError otherwise."""
    text = environ.get(name, default)
    try:
        value = int(text)
    except ValueError as error:
        raise ValueError(
            f"{name}={text!r} is not a whole number; set one from {minimum} to {maximum}"
        ) from error
    if not minimum <= value <= maximum:
        raise ValueError(f"{name}={text!r} must be from {minimum} to {maximum}")
    return value


def required(environ: Mapping[str, str], name: str, meaning: str) -> str:
    """Return the environment variable name, raising ValueError that says what it holds when it is unset or empty."""
    value = environ.get(name, "")
    if not value:
        raise ValueError(f"{name} is not set; set it to {meaning}")
    return value
