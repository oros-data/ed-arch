"""Tests for the shared identifier types in lib/domain/identifiers.py."""

import pytest

from lib.domain import identifiers


def test_identifier_types_and_hardness():
    """Email, phone, cpf and anon_id are hard; fbp, fbc, gclid and ip are soft identifiers."""
    assert {name: item.is_hard for name, item in identifiers.IDENTIFIER_TYPES.items()} == {
        "email": True,
        "phone": True,
        "cpf": True,
        "anon_id": True,
        "fbp": False,
        "fbc": False,
        "gclid": False,
        "ip": False,
    }


def test_only_cpf_is_one_per_person():
    """cpf is the one type of the list with one_per_person; the others default to False."""
    assert {name for name, item in identifiers.IDENTIFIER_TYPES.items() if item.one_per_person} == {"cpf"}


def test_anon_id_is_hard_and_multi_value():
    """anon_id is hard, so a visitor gets a user, and never one per person."""
    assert identifiers.IDENTIFIER_TYPES["anon_id"].is_hard is True
    assert identifiers.IDENTIFIER_TYPES["anon_id"].one_per_person is False


def test_identifier_types_are_read_only():
    """The shared list of identifier types cannot be changed at runtime."""
    with pytest.raises(TypeError):
        identifiers.IDENTIFIER_TYPES["cookie"] = identifiers.IDENTIFIER_TYPES["fbp"]


@pytest.mark.parametrize(
    ("identifier_type", "value", "expected"),
    [
        ("email", " A@B.CO ", "a@b.co"),
        ("email", "no-at-sign", None),
        ("email", "Maria.Silva+Promo@Example.com", "maria.silva+promo@example.com"),
        ("email", None, None),
        ("phone", "11 98765-4321", "11987654321"),
        ("phone", "+55 (11) 98765-4321", "+5511987654321"),
        ("phone", "+1 555-010-0199", "+15550100199"),
        ("phone", "(11) 98765.4321", "11987654321"),
        ("phone", 5511987654321, "5511987654321"),
        ("phone", "123", None),
        ("phone", "+1234567890123456", None),
        ("phone", True, None),
        ("cpf", "529.982.247-25", "52998224725"),
        ("cpf", " 11144477735 ", "11144477735"),
        ("cpf", "529.982.247-24", None),
        ("cpf", "111.111.111-11", None),
        ("cpf", "5299822472", None),
        ("cpf", "529982247250", None),
        ("cpf", 52998224725, None),
        ("fbp", "", None),
        ("fbp", True, None),
        ("fbc", " fb.1.1700000000000.AbC ", "fb.1.1700000000000.AbC"),
        ("fbc", "fb.1.1700000000000.TESTCLID.SYNTHETIC", "fb.1.1700000000000.TESTCLID.SYNTHETIC"),
        ("fbc", "TESTCLID", None),
        ("fbp", "fb.1.1700000000000.1000000001", "fb.1.1700000000000.1000000001"),
        ("fbp", "fb.x.1700000000000.1000000001", None),
        ("fbp", "fb.1.1700000000000.", None),
        ("ip", " 203.0.113.7 ", "203.0.113.7"),
        ("ip", "2001:DB8:0:0::1", "2001:db8::1"),
        ("ip", "203.0.113.300", None),
        ("ip", "unknown", None),
        ("anon_id", {"nested": 1}, None),
        ("gclid", 12345, "12345"),
    ],
)
def test_normalize_identifier(identifier_type, value, expected):
    """Each type returns its canonical value or None for an unusable one.

    Email is trimmed and lowercased, phone reduced to digits, fbp and fbc keep
    their case but need the fb.<n>.<time>.<value> form, and ip is canonical.
    """
    assert identifiers.normalize_identifier(identifier_type, value) == expected


def test_unknown_identifier_type_is_refused():
    """A type outside the shared list is a programming error, refused with the known types named."""
    with pytest.raises(ValueError, match="unknown identifier type 'cookie'; known types are email"):
        identifiers.normalize_identifier("cookie", "x")
