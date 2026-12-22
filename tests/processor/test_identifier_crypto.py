"""Tests for the identifier encryption and blind index in processor/identifier_crypto.py.

The golden vectors pin the stored formats: a change to either one would make
existing rows unmatchable or unreadable, so it must be deliberate (a new key
version or a re-index), never a side effect.
"""

import hashlib
import hmac
import uuid
from types import MappingProxyType

import pytest

from processor import identifier_crypto as crypto
from processor.keys import IdentifierKeys, Keyring

PROJECT = uuid.UUID("0b8d7c6e-1f2a-4b3c-9d4e-5f6a7b8c9d0e")
OTHER_PROJECT = uuid.UUID("1c9e8d7f-2a3b-4c4d-8e5f-6a7b8c9d0e1f")
EMAIL = "ana@example.com"
ENCRYPTION = Keyring("identifier_encryption_keyring", 1, MappingProxyType({1: bytes(range(32))}))
BLIND_INDEX = Keyring("identifier_blind_index_keyring", 1, MappingProxyType({1: bytes(range(32, 64))}))
KEYS = IdentifierKeys(encryption=ENCRYPTION, blind_index=BLIND_INDEX)
GOLDEN_BIDX = "55dc31885030101cdccf0ca27f2c7be20ff74f17b79fa1ea7374d9a30cbe7837"
GOLDEN_ENC = "0000000000000000000000006fd2d49ed054e2d078c4cc1b7b43fc5a15e66f173bc27c48a7ea2bfc4ae912"


def test_blind_index_golden_vector_and_format():
    """The blind index is HMAC-SHA256 over context, project, type, key version and value joined by NUL bytes."""
    digest = crypto.blind_index(BLIND_INDEX, PROJECT, "email", EMAIL)
    message = b"\x00".join(
        [b"ed-arch identifier blind index v1", str(PROJECT).encode(), b"email", b"1", EMAIL.encode()]
    )
    assert digest == hmac.new(bytes(range(32, 64)), message, hashlib.sha256).digest()
    assert digest.hex() == GOLDEN_BIDX
    assert digest != hashlib.sha256(EMAIL.encode()).digest()


def test_blind_index_matches_equal_values_only_within_project_and_type():
    """Equal values give equal blind indexes; another value, type, project or key gives another one."""
    reference = crypto.blind_index(BLIND_INDEX, PROJECT, "email", EMAIL)
    assert crypto.blind_index(BLIND_INDEX, PROJECT, "email", EMAIL) == reference
    other_key = Keyring("b", 1, MappingProxyType({1: bytes(32)}))
    assert len(
        {
            reference,
            crypto.blind_index(BLIND_INDEX, PROJECT, "email", "bia@example.com"),
            crypto.blind_index(BLIND_INDEX, PROJECT, "anon_id", EMAIL),
            crypto.blind_index(BLIND_INDEX, OTHER_PROJECT, "email", EMAIL),
            crypto.blind_index(other_key, PROJECT, "email", EMAIL),
        }
    ) == 5


def test_encryption_golden_vector():
    """With a fixed nonce the ciphertext is the nonce followed by AES-256-GCM of the value and its tag."""
    sealed = crypto.encrypt_identifier(ENCRYPTION, PROJECT, "email", EMAIL, nonce=bytes(12))
    assert sealed.hex() == GOLDEN_ENC
    assert crypto.decrypt_identifier(ENCRYPTION, 1, PROJECT, "email", bytes.fromhex(GOLDEN_ENC)) == EMAIL


def test_seal_round_trips_with_fresh_nonces():
    """seal_identifier encrypts with a fresh nonce each time, and both ciphertexts decrypt to the value."""
    first = crypto.seal_identifier(KEYS, PROJECT, "phone", "+12025550123")
    second = crypto.seal_identifier(KEYS, PROJECT, "phone", "+12025550123")
    assert first.value_bidx == second.value_bidx
    assert first.value_enc != second.value_enc
    assert (first.bidx_key_version, first.enc_key_version) == (1, 1)
    for sealed in (first, second):
        assert b"+12025550123" not in sealed.value_enc
        assert crypto.decrypt_identifier(ENCRYPTION, 1, PROJECT, "phone", sealed.value_enc) == "+12025550123"


@pytest.mark.parametrize(
    ("project", "kind", "tamper"),
    [(OTHER_PROJECT, "email", False), (PROJECT, "anon_id", False), (PROJECT, "email", True)],
)
def test_ciphertext_is_bound_to_project_and_type(project, kind, tamper):
    """A ciphertext read as another project's or type's, or altered, fails instead of giving a wrong value."""
    sealed = bytearray(crypto.encrypt_identifier(ENCRYPTION, PROJECT, "email", EMAIL))
    if tamper:
        sealed[-1] ^= 1
    with pytest.raises(ValueError, match="failed authentication"):
        crypto.decrypt_identifier(ENCRYPTION, 1, project, kind, bytes(sealed))


def test_old_key_versions_still_decrypt_after_rotation():
    """After a new encryption key becomes active, values sealed under the old version still decrypt."""
    old = crypto.encrypt_identifier(ENCRYPTION, PROJECT, "email", EMAIL)
    rotated = Keyring(ENCRYPTION.name, 2, MappingProxyType({1: bytes(range(32)), 2: bytes(range(96, 128))}))
    assert crypto.decrypt_identifier(rotated, 1, PROJECT, "email", old) == EMAIL
    new = crypto.encrypt_identifier(rotated, PROJECT, "email", EMAIL)
    assert crypto.decrypt_identifier(rotated, 2, PROJECT, "email", new) == EMAIL
    with pytest.raises(ValueError):
        crypto.decrypt_identifier(rotated, 1, PROJECT, "email", new)


def test_unknown_key_version_names_the_ring():
    """Reading a value whose key version is no longer in the ring says which ring and version are missing."""
    with pytest.raises(LookupError, match="identifier_encryption_keyring has no version 7"):
        crypto.decrypt_identifier(ENCRYPTION, 7, PROJECT, "email", bytes(40))
