"""Seal a secrets record with the strategy stored beside it.

`x25519-aes256-gcm-siv` is the default for a new store. A store that already
has rows keeps SM4 until the operator switches.
"""

from __future__ import annotations

from app import aead_cipher, gm_cipher

SM4 = "sm4-hmac-sm3"
AEAD = "x25519-aes256-gcm-siv"
NEW_STORE = AEAD

_DETAILS: dict[str, tuple[str, str]] = {
    AEAD: (
        "X25519 + AES-256-GCM-SIV",
        "推荐。包装密钥经 HKDF 变成 X25519 私钥，临时公钥再派生一次 AES-256 密钥。",
    ),
    SM4: (
        "SM4-CBC + HMAC-SM3",
        "国密。包装密钥分成加密密钥和校验密钥。这种策略没有单独的公私钥。",
    ),
}


def known(suite: str) -> bool:
    return suite in _DETAILS


def describe() -> list[dict[str, str]]:
    return [
        {"id": suite, "label": label, "detail": detail}
        for suite, (label, detail) in _DETAILS.items()
    ]


def seal(
    suite: str, wrapping_key: bytes, store_salt: bytes, plaintext: bytes, aad: bytes
) -> tuple[bytes, bytes, bytes, bytes]:
    """Return the record salt, nonce, ciphertext, and MAC (empty for AEAD)."""
    if suite == SM4:
        nonce, ciphertext, mac = gm_cipher.seal(wrapping_key, store_salt, plaintext, aad)
        return b"", nonce, ciphertext, mac
    if suite == AEAD:
        record_salt, nonce, ciphertext = aead_cipher.seal(wrapping_key, store_salt, plaintext, aad)
        return record_salt, nonce, ciphertext, b""
    raise gm_cipher.CryptoError("unknown suite")


def open_record(
    suite: str,
    wrapping_key: bytes,
    store_salt: bytes,
    record_salt: bytes,
    nonce: bytes,
    ciphertext: bytes,
    mac: bytes,
    aad: bytes,
) -> bytes:
    if suite == SM4:
        return gm_cipher.open_sealed(wrapping_key, store_salt, nonce, ciphertext, mac, aad)
    if suite == AEAD:
        return aead_cipher.open_sealed(
            wrapping_key, store_salt, record_salt, nonce, ciphertext, aad
        )
    raise gm_cipher.CryptoError("unknown suite")


def public_key(suite: str, wrapping_key: bytes, store_salt: bytes) -> str:
    if suite != AEAD:
        return ""
    return aead_cipher.recipient_public(wrapping_key, store_salt).hex()
