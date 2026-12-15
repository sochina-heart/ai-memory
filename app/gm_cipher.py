"""SM4 encryption and SM3 integrity for the local secrets store.

SM3 derives the keys and authenticates each record. SM4 carries the bytes.
The wrapping key never enters SQLite. A wrong key or a swapped record fails
the SM3 check and yields nothing.
"""

from __future__ import annotations

import hmac
import os

_SM4_SBOX = bytes.fromhex(
    "d690e9fecce13db716b614c228fb2c05"
    "2b679a762abe04c3aa44132649860699"
    "9c4250f491ef987a33540b43edcfac62"
    "e4b31ca9c908e89580df94fa758f3fa6"
    "4707a7fcf37317ba83593c19e6854fa8"
    "686b81b27164da8bf8eb0f4b70569d35"
    "1e240e5e6358d1a225227c3b01217887"
    "d40046579fd327524c3602e7a0c4c89e"
    "eabf8ad240c738b5a3f7f2cef96115a1"
    "e0ae5da49b341a55ad933230f58cb1e3"
    "1df6e22e8266ca60c02923ab0d534e6f"
    "d5db3745defd8e2f03ff6a726d6c5b51"
    "8d1baf92bbddbc7f11d95c411f105ad8"
    "0ac13188a5cd7bbd2d74d012b8e5b4b0"
    "8969974a0c96777e65b9f109c56ec684"
    "18f07dec3adc4d2079ee5f3ed7cb3948"
)
_SM4_FK = (0xA3B1BAC6, 0x56AA3350, 0x677D9197, 0xB27022DC)
_SM4_CK = tuple(
    ((4 * i) * 7 & 0xFF) << 24
    | ((4 * i + 1) * 7 & 0xFF) << 16
    | ((4 * i + 2) * 7 & 0xFF) << 8
    | ((4 * i + 3) * 7 & 0xFF)
    for i in range(32)
)
_SM3_IV = (
    0x7380166F,
    0x4914B2B9,
    0x172442D7,
    0xDA8A0600,
    0xA96F30BC,
    0x163138AA,
    0xE38DEE4D,
    0xB0FB0E4E,
)


class CryptoError(Exception):
    """The record cannot be opened. Callers must not include key material."""


def _rotl(value: int, bits: int) -> int:
    value &= 0xFFFFFFFF
    return ((value << bits) | (value >> (32 - bits))) & 0xFFFFFFFF


def _sm4_tau(word: int) -> int:
    return (
        _SM4_SBOX[(word >> 24) & 0xFF] << 24
        | _SM4_SBOX[(word >> 16) & 0xFF] << 16
        | _SM4_SBOX[(word >> 8) & 0xFF] << 8
        | _SM4_SBOX[word & 0xFF]
    )


def _sm4_l(word: int) -> int:
    return word ^ _rotl(word, 2) ^ _rotl(word, 10) ^ _rotl(word, 18) ^ _rotl(word, 24)


def _sm4_lp(word: int) -> int:
    return word ^ _rotl(word, 13) ^ _rotl(word, 23)


def _sm4_rounds(key: bytes, block: bytes, *, decrypt: bool) -> bytes:
    if len(key) != 16 or len(block) != 16:
        raise CryptoError("SM4 expects 16-byte blocks")
    master = [int.from_bytes(key[index : index + 4], "big") for index in range(0, 16, 4)]
    schedule = [master[index] ^ _SM4_FK[index] for index in range(4)]
    round_keys: list[int] = []
    for index in range(32):
        mixed = schedule[index + 1] ^ schedule[index + 2] ^ schedule[index + 3] ^ _SM4_CK[index]
        schedule.append(schedule[index] ^ _sm4_lp(_sm4_tau(mixed)))
        round_keys.append(schedule[-1])
    if decrypt:
        round_keys.reverse()
    words = [int.from_bytes(block[index : index + 4], "big") for index in range(0, 16, 4)]
    for index in range(32):
        mixed = words[index + 1] ^ words[index + 2] ^ words[index + 3] ^ round_keys[index]
        words.append(words[index] ^ _sm4_l(_sm4_tau(mixed)))
    return b"".join(words[index].to_bytes(4, "big") for index in range(35, 31, -1))


def _pkcs7_pad(data: bytes) -> bytes:
    pad = 16 - (len(data) % 16)
    return data + bytes([pad]) * pad


def _pkcs7_unpad(data: bytes) -> bytes:
    if not data or len(data) % 16:
        raise CryptoError("ciphertext length is invalid")
    pad = data[-1]
    if pad < 1 or pad > 16 or data[-pad:] != bytes([pad]) * pad:
        raise CryptoError("ciphertext padding is invalid")
    return data[:-pad]


def _sm4_cbc(key: bytes, iv: bytes, data: bytes, *, decrypt: bool) -> bytes:
    if len(iv) != 16:
        raise CryptoError("SM4 IV must be 16 bytes")
    if len(data) % 16:
        raise CryptoError("SM4 CBC length is invalid")
    out = bytearray()
    previous = iv
    for offset in range(0, len(data), 16):
        block = data[offset : offset + 16]
        if decrypt:
            opened = _sm4_rounds(key, block, decrypt=True)
            plain = bytes(left ^ right for left, right in zip(opened, previous, strict=True))
            out.extend(plain)
            previous = block
        else:
            mixed = bytes(left ^ right for left, right in zip(block, previous, strict=True))
            previous = _sm4_rounds(key, mixed, decrypt=False)
            out.extend(previous)
    return bytes(out)


def _sm3_p0(word: int) -> int:
    return word ^ _rotl(word, 9) ^ _rotl(word, 17)


def _sm3_p1(word: int) -> int:
    return word ^ _rotl(word, 15) ^ _rotl(word, 23)


def _sm3_ff(index: int, left: int, mid: int, right: int) -> int:
    if index < 16:
        return left ^ mid ^ right
    return (left & mid) | (left & right) | (mid & right)


def _sm3_gg(index: int, left: int, mid: int, right: int) -> int:
    if index < 16:
        return left ^ mid ^ right
    return (left & mid) | ((~left & 0xFFFFFFFF) & right)


def _sm3_compress(state: tuple[int, ...], block: bytes) -> tuple[int, ...]:
    words = [int.from_bytes(block[index : index + 4], "big") for index in range(0, 64, 4)]
    for index in range(16, 68):
        words.append(
            _sm3_p1(words[index - 16] ^ words[index - 9] ^ _rotl(words[index - 3], 15))
            ^ _rotl(words[index - 13], 7)
            ^ words[index - 6]
        )
    mixed = [words[index] ^ words[index + 4] for index in range(64)]
    a, b, c, d, e, f, g, h = state
    for index in range(64):
        constant = 0x79CC4519 if index < 16 else 0x7A879D8A
        ss1 = _rotl((_rotl(a, 12) + e + _rotl(constant, index % 32)) & 0xFFFFFFFF, 7)
        ss2 = ss1 ^ _rotl(a, 12)
        tt1 = (_sm3_ff(index, a, b, c) + d + ss2 + mixed[index]) & 0xFFFFFFFF
        tt2 = (_sm3_gg(index, e, f, g) + h + ss1 + words[index]) & 0xFFFFFFFF
        d, c, b, a = c, _rotl(b, 9), a, tt1
        h, g, f, e = g, _rotl(f, 19), e, _sm3_p0(tt2)
    folded = (a, b, c, d, e, f, g, h)
    return tuple((left ^ right) & 0xFFFFFFFF for left, right in zip(state, folded, strict=True))


def sm3(data: bytes) -> bytes:
    """Hash data with SM3."""
    bit_length = len(data) * 8
    padded = data + b"\x80"
    padded += b"\x00" * ((56 - len(padded) % 64) % 64)
    padded += bit_length.to_bytes(8, "big")
    state = _SM3_IV
    for offset in range(0, len(padded), 64):
        state = _sm3_compress(state, padded[offset : offset + 64])
    return b"".join(word.to_bytes(4, "big") for word in state)


def hmac_sm3(key: bytes, data: bytes) -> bytes:
    """Keyed SM3, used both to derive keys and to seal a record."""
    if len(key) > 64:
        key = sm3(key)
    key = key.ljust(64, b"\x00")
    inner = bytes(byte ^ 0x36 for byte in key)
    outer = bytes(byte ^ 0x5C for byte in key)
    return sm3(outer + sm3(inner + data))


def derive_keys(wrapping_key: bytes, salt: bytes) -> tuple[bytes, bytes]:
    """Split one wrapping key into an SM4 key and an SM3 MAC key."""
    if not wrapping_key or not salt:
        raise CryptoError("wrapping key is missing")
    material = hmac_sm3(salt, wrapping_key)
    # 加密域分隔标签：属于密文格式的一部分，改标签必须配套重加密迁移。
    encrypt_key = hmac_sm3(material, b"ai-memory-secrets-v1-enc\x01")[:16]
    mac_key = hmac_sm3(material, b"ai-memory-secrets-v1-mac\x01")
    return encrypt_key, mac_key


def seal(
    wrapping_key: bytes, salt: bytes, plaintext: bytes, aad: bytes
) -> tuple[bytes, bytes, bytes]:
    """Encrypt with SM4-CBC and cover the result with HMAC-SM3."""
    encrypt_key, mac_key = derive_keys(wrapping_key, salt)
    iv = os.urandom(16)
    ciphertext = _sm4_cbc(encrypt_key, iv, _pkcs7_pad(plaintext), decrypt=False)
    mac = hmac_sm3(mac_key, aad + iv + ciphertext)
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
    encrypt_key, mac_key = derive_keys(wrapping_key, salt)
    expected = hmac_sm3(mac_key, aad + iv + ciphertext)
    if not hmac.compare_digest(expected, mac):
        raise CryptoError("record failed the SM3 check")
    return _pkcs7_unpad(_sm4_cbc(encrypt_key, iv, ciphertext, decrypt=True))
