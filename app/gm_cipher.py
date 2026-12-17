"""SM4 encryption and SM3 integrity for the local secrets store.

SM3 derives the keys and authenticates each record. SM4 carries the bytes.
The arithmetic runs in the in-process extension ``ai_memory_gm``. The old
Python bodies are in ``app.gm_cipher_legacy`` and are obsolete. A wrong key
or a swapped record fails the SM3 check and yields nothing.
"""

from __future__ import annotations

import os

try:
    from ai_memory_gm import (
        derive_keys as _derive_keys,
    )
    from ai_memory_gm import (
        hmac_sm3 as _hmac_sm3,
    )
    from ai_memory_gm import (
        open_sealed as _open_sealed,
    )
    from ai_memory_gm import (
        seal as _seal,
    )
    from ai_memory_gm import (
        sm3 as _sm3,
    )
    from ai_memory_gm import (
        sm4_block as _sm4_block,
    )
except ImportError as exc:  # pragma: no cover
    raise ImportError(
        "ai_memory_gm is missing. Build it with the project venv: "
        "maturin develop --release --manifest-path native/ai_memory_gm/Cargo.toml"
    ) from exc


class CryptoError(Exception):
    """The record cannot be opened. Callers must not include key material."""


def _crypto(exc: Exception) -> CryptoError:
    return CryptoError(str(exc))


def sm3(data: bytes) -> bytes:
    """Hash data with SM3."""
    return _sm3(data)


def hmac_sm3(key: bytes, data: bytes) -> bytes:
    """Keyed SM3, used both to derive keys and to seal a record."""
    return _hmac_sm3(key, data)


def derive_keys(wrapping_key: bytes, salt: bytes) -> tuple[bytes, bytes]:
    """Split one wrapping key into an SM4 key and an SM3 MAC key."""
    try:
        return _derive_keys(wrapping_key, salt)
    except ValueError as exc:
        raise _crypto(exc) from exc


def _sm4_rounds(key: bytes, block: bytes, *, decrypt: bool) -> bytes:
    try:
        return _sm4_block(key, block, decrypt)
    except ValueError as exc:
        raise _crypto(exc) from exc


def seal(
    wrapping_key: bytes, salt: bytes, plaintext: bytes, aad: bytes
) -> tuple[bytes, bytes, bytes]:
    """Encrypt with SM4-CBC and cover the result with HMAC-SM3."""
    iv = os.urandom(16)
    try:
        ciphertext, mac = _seal(wrapping_key, salt, plaintext, aad, iv)
    except ValueError as exc:
        raise _crypto(exc) from exc
    return iv, ciphertext, mac


def open_sealed(
    wrapping_key: bytes,
    salt: bytes,
    iv: bytes,
    ciphertext: bytes,
    mac: bytes,
    aad: bytes,
) -> bytes:
    """Return the plaintext, or raise when the SM3 check fails."""
    try:
        return _open_sealed(wrapping_key, salt, iv, ciphertext, mac, aad)
    except ValueError as exc:
        raise _crypto(exc) from exc
