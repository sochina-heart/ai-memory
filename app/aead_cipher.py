"""X25519 sealed records with AES-256-GCM-SIV.

The wrapping key stays outside SQLite. HKDF-SHA256 turns it into an X25519
private key, and a fresh ephemeral key does a second HKDF into the AES key.
AES-256-GCM-SIV (RFC 8452) keeps a repeated nonce from revealing the plaintext.
The nonce and the ephemeral public key are new on every seal; they are not a
setting that rotates on a clock.
"""

from __future__ import annotations

import os

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric.x25519 import (
    X25519PrivateKey,
    X25519PublicKey,
)
from cryptography.hazmat.primitives.ciphers.aead import AESGCMSIV
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from app.gm_cipher import CryptoError

# 加密域分隔标签：属于密文格式的一部分。旧库已通过重加密迁移到这两个标签，
# 以后改标签必须配套做密文重加密迁移，不能只改常量。
_INFO_PRIVATE = b"ai-memory-secrets-x25519-v1"
_INFO_AEAD = b"ai-memory-secrets-aes256-gcm-siv-v1"


def _hkdf(material: bytes, salt: bytes, info: bytes) -> bytes:
    if not material or len(salt) < 16:
        raise CryptoError("wrapping key is missing")
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=salt, info=info).derive(material)


def recipient_private(wrapping_key: bytes, store_salt: bytes) -> bytes:
    """First derivation: wrapping key + store salt → X25519 private key."""
    return _hkdf(wrapping_key, store_salt, _INFO_PRIVATE)


def recipient_public(wrapping_key: bytes, store_salt: bytes) -> bytes:
    private = X25519PrivateKey.from_private_bytes(recipient_private(wrapping_key, store_salt))
    return private.public_key().public_bytes_raw()


def seal(
    wrapping_key: bytes, store_salt: bytes, plaintext: bytes, aad: bytes
) -> tuple[bytes, bytes, bytes]:
    """Return the ephemeral public key, the nonce, and the ciphertext."""
    recipient = X25519PublicKey.from_public_bytes(recipient_public(wrapping_key, store_salt))
    ephemeral = X25519PrivateKey.generate()
    ephemeral_public = ephemeral.public_key().public_bytes_raw()
    shared = ephemeral.exchange(recipient)
    nonce = os.urandom(12)
    ciphertext = AESGCMSIV(_hkdf(shared, ephemeral_public, _INFO_AEAD)).encrypt(
        nonce, plaintext, aad
    )
    return ephemeral_public, nonce, ciphertext


def open_sealed(
    wrapping_key: bytes,
    store_salt: bytes,
    ephemeral_public: bytes,
    nonce: bytes,
    ciphertext: bytes,
    aad: bytes,
) -> bytes:
    """Return the plaintext, or raise when the key or the tag does not match."""
    if len(ephemeral_public) != 32 or len(nonce) != 12:
        raise CryptoError("record failed the AEAD check")
    try:
        private = X25519PrivateKey.from_private_bytes(recipient_private(wrapping_key, store_salt))
        shared = private.exchange(X25519PublicKey.from_public_bytes(ephemeral_public))
        return AESGCMSIV(_hkdf(shared, ephemeral_public, _INFO_AEAD)).decrypt(
            nonce, ciphertext, aad
        )
    except (InvalidTag, ValueError) as exc:
        raise CryptoError("record failed the AEAD check") from exc
