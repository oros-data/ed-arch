"""Identifier types: their names, whether each is hard, and how a value is normalized.

A hard identifier (email, phone, cpf, anon_id) means the same person whenever
two records share its value; a soft one (fbp, fbc, gclid, ip) only suggests it.
is_hard here is only the initial value: the processor inserts a missing type
with it, and the database row, changed only through db/identifier_types.py,
decides afterwards.
Each IdentifierType carries its normalizer, which returns the canonical text
of a raw value, or None when the value is not usable for that type; returning
None is the validation, so a value that is not an identifier is dropped
instead of stored. Normalization never lowercases a case-sensitive value such
as fbc, so the value can be sent back to the platform it came from: email is
lowercased, phone reduced to digits, cpf reduced to its 11 digits and
checked (not all the same digit, both check digits correct), fbp and fbc must have Meta's
fb.<subdomain index>.<creation time>.<value> form, ip must be an IPv4 or IPv6
address and is written in its canonical form, and anon_id and gclid are
trimmed text.

A type can also be one value per person (one_per_person), such as cpf, the
Brazilian national document number: a person has one value of it, so two different values mean
two people. Any number of values of the other types (two phones, two emails)
can belong to one person. The flag only matters for a hard type; the processor
uses it to detect a contradiction when resolving users (processor/users.py).
cpf is the one type of the list that is.

anon_id is hard, because a visitor with only an anonymous id still gets a
user and comes back to it, and it is never one per person: a person who clears
their browser gets a new anonymous id, and a user may hold several.

IDENTIFIER_TYPES is the closed list of types; normalize_identifier raises
ValueError for any other name, since a type outside the list is a programming
error and not a data problem.
"""

import ipaddress
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any

EMAIL_PATTERN = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
PHONE_MIN_DIGITS = 8
PHONE_MAX_DIGITS = 15
CPF_DIGITS = 11
META_COOKIE_PATTERN = re.compile(r"^fb\.\d+\.\d+\.\S+$")


@dataclass(frozen=True)
class IdentifierType:
    """One identifier type: its name, its initial hardness, the normalizer of its values and whether a person has only one value."""

    name: str
    is_hard: bool
    normalize: Callable[[Any], str | None]
    one_per_person: bool = False


def normalize_email(value: Any) -> str | None:
    """Return the trimmed, lowercased email, or None when it does not look like one."""
    if not isinstance(value, str):
        return None
    email = value.strip().lower()
    return email if EMAIL_PATTERN.match(email) else None


def normalize_phone(value: Any) -> str | None:
    """Return the phone as digits, keeping a leading +, or None when it has too few or too many digits."""
    if isinstance(value, int) and not isinstance(value, bool):
        value = str(value)
    if not isinstance(value, str):
        return None
    text = value.strip()
    digits = "".join(character for character in text if character.isdigit())
    if not PHONE_MIN_DIGITS <= len(digits) <= PHONE_MAX_DIGITS:
        return None
    return f"+{digits}" if text.startswith("+") else digits


def cpf_check_digit(digits: str) -> int:
    """Return the CPF check digit that follows the given leading digits."""
    total = sum(int(digit) * weight for digit, weight in zip(digits, range(len(digits) + 1, 1, -1)))
    return (total * 10 % 11) % 10


def normalize_cpf(value: Any) -> str | None:
    """Return the CPF as its 11 digits, or None when it is not 11 digits, repeats one digit or has a wrong check digit."""
    if not isinstance(value, str):
        return None
    digits = "".join(character for character in value if character.isdigit())
    if len(digits) != CPF_DIGITS or len(set(digits)) == 1:
        return None
    first = cpf_check_digit(digits[:9])
    second = cpf_check_digit(digits[:9] + str(first))
    return digits if digits[9:] == f"{first}{second}" else None


def normalize_plain(value: Any) -> str | None:
    """Return a string or number as trimmed text, or None when empty or of another type."""
    if isinstance(value, bool) or not isinstance(value, str | int | float):
        return None
    text = str(value).strip()
    return text or None


def normalize_meta_cookie(value: Any) -> str | None:
    """Return a trimmed fbp or fbc value, or None when it is not fb.<subdomain index>.<creation time>.<value>.

    The case is kept: Meta rejects an fbc whose click id was lowercased.
    """
    text = normalize_plain(value)
    return text if text and META_COOKIE_PATTERN.match(text) else None


def normalize_ip(value: Any) -> str | None:
    """Return an IPv4 or IPv6 address in its canonical text form, or None when it is not one."""
    text = normalize_plain(value)
    try:
        return str(ipaddress.ip_address(text)) if text else None
    except ValueError:
        return None


IDENTIFIER_TYPES: Mapping[str, IdentifierType] = MappingProxyType(
    {
        item.name: item
        for item in (
            IdentifierType("email", True, normalize_email),
            IdentifierType("phone", True, normalize_phone),
            IdentifierType("cpf", True, normalize_cpf, one_per_person=True),
            IdentifierType("anon_id", True, normalize_plain),
            IdentifierType("fbp", False, normalize_meta_cookie),
            IdentifierType("fbc", False, normalize_meta_cookie),
            IdentifierType("gclid", False, normalize_plain),
            IdentifierType("ip", False, normalize_ip),
        )
    }
)


def identifier_type(name: str) -> IdentifierType:
    """Return the identifier type called name, raising ValueError when there is none."""
    try:
        return IDENTIFIER_TYPES[name]
    except KeyError:
        raise ValueError(
            f"unknown identifier type {name!r}; known types are {', '.join(IDENTIFIER_TYPES)}"
        ) from None


def normalize_identifier(name: str, value: Any) -> str | None:
    """Return the normalized value of an identifier of type name, or None when it is not usable."""
    return identifier_type(name).normalize(value)
