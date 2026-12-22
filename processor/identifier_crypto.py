"""Protect identifier values: reversible AES-GCM encryption plus a keyed blind index.

An identifier value (an email, a phone, a cookie) is never stored in
plaintext. seal_identifier returns what the identifiers table stores:

- value_bidx: HMAC-SHA256 under the blind-index key of the project id, the
  identifier type and the normalized value, so equal values in one project
  give equal bytes and can be matched with an index, while nobody without the
  key can compute or test a value (a plain sha256 of an email or a phone could
  be reversed by guessing). Including the project keeps the same person from
  being linkable across projects.
- value_enc: the AES-256-GCM encryption of the normalized value under the
  encryption key, a fresh 12-byte nonce followed by the ciphertext and tag.
  The project id, the type and the key version are bound as associated data,
  so a ciphertext copied to another row or type fails to decrypt instead of
  revealing a wrong value. decrypt_identifier recovers the value, which is
  needed to send email and WhatsApp messages and to re-index after a
  normalization or key change.

Each part carries the version of the key that made it. New values always use
the active version of each ring (see processor/keys.py); matching compares
blind indexes of the active version, so rotating the blind-index key needs the
stored rows re-indexed, which decrypting value_enc makes possible.
"""

import hashlib
import hmac
import os
import uuid
from dataclasses import dataclass

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from processor.keys import IdentifierKeys, Keyring

NONCE_BYTES = 12
SEPARATOR = b"\x00"
BLIND_INDEX_CONTEXT = b"ed-arch identifier blind index v1"
ENCRYPTION_CONTEXT = b"ed-arch identifier encryption v1"


@dataclass(frozen=True)
class SealedIdentifier:
    """What the identifiers table stores for one value: its blind index and ciphertext with their key versions."""

    value_bidx: bytes
    bidx_key_version: int
    value_enc: bytes
    enc_key_version: int


def key_for(ring: Keyring, version: int) -> bytes:
    """Return the key of the given version, raising LookupError naming the ring when it is not known."""
    try:
        return ring.keys[version]
    except KeyError:
        raise LookupError(
            f"key ring {ring.name} has no version {version}; add it back to the ring to read values it protected"
        ) from None


def bound_context(prefix: bytes, project_id: uuid.UUID, identifier_type: str, version: int) -> bytes:
    """Return the bytes that tie a blind index or ciphertext to its purpose, project, type and key version."""
    return SEPARATOR.join(
        (prefix, str(project_id).encode("ascii"), identifier_type.encode("utf-8"), str(version).encode("ascii"))
    )


def blind_index(ring: Keyring, project_id: uuid.UUID, identifier_type: str, value: str, version: int | None = None) -> bytes:
    """Return the 32-byte blind index of a normalized value with the given key version, the active one by default."""
    version = ring.active if version is None else version
    message = bound_context(BLIND_INDEX_CONTEXT, project_id, identifier_type, version) + SEPARATOR + value.encode("utf-8")
    return hmac.new(key_for(ring, version), message, hashlib.sha256).digest()


def encrypt_identifier(
    ring: Keyring, project_id: uuid.UUID, identifier_type: str, value: str, nonce: bytes | None = None
) -> bytes:
    """Return the nonce followed by the AES-GCM ciphertext of a normalized value under the active key."""
    nonce = os.urandom(NONCE_BYTES) if nonce is None else nonce
    associated = bound_context(ENCRYPTION_CONTEXT, project_id, identifier_type, ring.active)
    return nonce + AESGCM(key_for(ring, ring.active)).encrypt(nonce, value.encode("utf-8"), associated)


def decrypt_identifier(ring: Keyring, version: int, project_id: uuid.UUID, identifier_type: str, value_enc: bytes) -> str:
    """Return the normalized value of a stored ciphertext, raising ValueError when it does not belong to this project and type or was altered."""
    associated = bound_context(ENCRYPTION_CONTEXT, project_id, identifier_type, version)
    nonce, ciphertext = value_enc[:NONCE_BYTES], value_enc[NONCE_BYTES:]
    try:
        return AESGCM(key_for(ring, version)).decrypt(nonce, ciphertext, associated).decode("utf-8")
    except InvalidTag:
        raise ValueError(
            f"identifier ciphertext failed authentication with key ring {ring.name} version {version}: "
            "it was altered, or belongs to another project, type or key"
        ) from None


def seal_identifier(keys: IdentifierKeys, project_id: uuid.UUID, identifier_type: str, value: str) -> SealedIdentifier:
    """Return the blind index and ciphertext of a normalized value under the active keys."""
    return SealedIdentifier(
        value_bidx=blind_index(keys.blind_index, project_id, identifier_type, value),
        bidx_key_version=keys.blind_index.active,
        value_enc=encrypt_identifier(keys.encryption, project_id, identifier_type, value),
        enc_key_version=keys.encryption.active,
    )
