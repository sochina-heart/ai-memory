"""Cipher vectors and the encrypted profile store. No network, no repo .env."""

from __future__ import annotations

import json
import os
import sqlite3
import stat
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from app import aead_cipher, gm_cipher, gm_cipher_legacy, secret_store
from app.activity import ActivityLog
from app.dashboard import handle, methods_for
from app.gm_cipher import CryptoError


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def _point_store(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> tuple[Path, Path]:
    database = tmp_path / "secrets.sqlite"
    key_file = tmp_path / "secrets.key"
    monkeypatch.setenv("AI_MEMORY_SECRETS_PATH", str(database))
    monkeypatch.setenv("AI_MEMORY_SECRETS_KEY_FILE", str(key_file))
    monkeypatch.delenv("AI_MEMORY_SECRETS_KEY", raising=False)
    return database, key_file


def _write_key(path: Path, text: str = "wrapping-key-for-tests") -> str:
    path.write_text(text + "\n")
    path.chmod(0o600)
    return text


def _request(
    method: str,
    path: str,
    *,
    query: dict[str, str] | None = None,
    body: dict[str, Any] | None = None,
    tmp_path: Any,
) -> tuple[int, dict[str, Any]]:
    journal = ActivityLog(tmp_path, enabled=False)
    return handle(method, path, query or {}, body, journal=journal)


def test_sm3_matches_the_standard_vectors() -> None:
    assert (
        gm_cipher.sm3(b"abc").hex()
        == "66c7f0f462eeedd9d1f2d46bdc10e4e24167c4875cf2f7a2297da02b8f4ba8e0"
    )
    assert (
        gm_cipher.sm3(b"").hex()
        == "1ab21d8355cfa17f8e61194831e81a8f22bec8c728fefb747ed035eb5082aa2b"
    )
    assert (
        gm_cipher.sm3(b"abcd" * 16).hex()
        == "debe9ff92275b8a138604889c18e5a4d6fdb70e5387e5765293dcba39c0c5732"
    )


def test_sm4_round_matches_the_standard_block() -> None:
    key = bytes.fromhex("0123456789abcdeffedcba9876543210")
    plaintext = bytes.fromhex("0123456789abcdeffedcba9876543210")
    ciphertext = gm_cipher._sm4_rounds(key, plaintext, decrypt=False)
    assert ciphertext.hex() == "681edf34d206965e86b3e94f536e4246"
    assert gm_cipher._sm4_rounds(key, ciphertext, decrypt=True) == plaintext


def test_gm_seal_round_trip_rejects_a_bad_key_mac_or_aad() -> None:
    key = b"wrapping-key"
    salt = os.urandom(16)
    aad = b"llm\ndemo\n{}"
    plaintext = b"sk-test-value"
    iv, ciphertext, mac = gm_cipher.seal(key, salt, plaintext, aad)
    assert gm_cipher.open_sealed(key, salt, iv, ciphertext, mac, aad) == plaintext
    with pytest.raises(CryptoError):
        gm_cipher.open_sealed(b"other-key", salt, iv, ciphertext, mac, aad)
    flipped = bytearray(mac)
    flipped[0] ^= 0x01
    with pytest.raises(CryptoError):
        gm_cipher.open_sealed(key, salt, iv, ciphertext, bytes(flipped), aad)
    with pytest.raises(CryptoError):
        gm_cipher.open_sealed(key, salt, iv, ciphertext, mac, aad + b"x")


def test_aead_seal_round_trip_uses_a_fresh_ephemeral_key_and_nonce() -> None:
    key = b"wrapping-key"
    salt = os.urandom(32)
    aad = b"suite\nllm\ndemo\n{}"
    plaintext = b"sk-test-value"
    first = aead_cipher.seal(key, salt, plaintext, aad)
    second = aead_cipher.seal(key, salt, plaintext, aad)
    assert first[0] != second[0]
    assert first[1] != second[1]
    assert aead_cipher.open_sealed(key, salt, *first, aad) == plaintext
    with pytest.raises(CryptoError):
        aead_cipher.open_sealed(b"other-key", salt, *first, aad)
    flipped = bytearray(first[2])
    flipped[0] ^= 0x01
    with pytest.raises(CryptoError):
        aead_cipher.open_sealed(key, salt, first[0], first[1], bytes(flipped), aad)
    with pytest.raises(CryptoError):
        aead_cipher.open_sealed(key, salt, first[0], first[1], first[2], aad + b"x")


def test_new_store_uses_aead_and_hides_the_api_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database, key_file = _point_store(monkeypatch, tmp_path)
    _write_key(key_file)
    store = secret_store.SecretStore.open(database, secret_store.resolve_key())
    try:
        assert store.suite() == "x25519-aes256-gcm-siv"
        store.save(
            "llm",
            "demo",
            {"model": "demo-llm", "base_url": "https://example.test/v1"},
            {"api_key": "sk-test-value"},
            select=True,
        )
        listed = json.dumps(store.list_public("llm"))
        view = store.crypto_view()
        assert "sk-test-value" not in listed
        assert "sk-test-value" not in json.dumps(view)
        assert len(view["public_key"]) == 64
        int(view["public_key"], 16)
    finally:
        store.close()
    assert _mode(database) == 0o600


def test_profile_ids_are_auto_increment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    database, key_file = _point_store(monkeypatch, tmp_path)
    _write_key(key_file)
    store = secret_store.SecretStore.open(database, secret_store.resolve_key())
    try:
        store.save(
            "llm",
            "alpha",
            {"model": "a", "base_url": "https://a.example/v1"},
            {"api_key": "ka"},
            select=True,
        )
        store.save(
            "llm",
            "beta",
            {"model": "b", "base_url": "https://b.example/v1"},
            {"api_key": "kb"},
            select=False,
        )
        rows = {row["name"]: row for row in store.list_public("llm")}
        alpha_id = rows["alpha"]["id"]
        assert alpha_id < rows["beta"]["id"]

        # Re-saving an existing name updates that row instead of consuming a new id.
        store.save(
            "llm",
            "alpha",
            {"model": "a2", "base_url": "https://a.example/v1"},
            {"api_key": ""},
            select=True,
        )
        rows = {row["name"]: row for row in store.list_public("llm")}
        assert rows["alpha"]["id"] == alpha_id

        store.save(
            "llm",
            "gamma",
            {"model": "c", "base_url": "https://c.example/v1"},
            {"api_key": "kc"},
            select=False,
        )
        rows = {row["name"]: row for row in store.list_public("llm")}
        assert rows["gamma"]["id"] > rows["beta"]["id"]
    finally:
        store.close()


def test_delete_marks_the_row_and_save_resurrects_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database, key_file = _point_store(monkeypatch, tmp_path)
    _write_key(key_file)
    store = secret_store.SecretStore.open(database, secret_store.resolve_key())
    try:
        store.save(
            "llm",
            "primary",
            {"model": "a", "base_url": "https://a.example/v1"},
            {"api_key": "ka"},
            select=True,
        )
        store.save(
            "llm",
            "secondary",
            {"model": "b", "base_url": "https://b.example/v1"},
            {"api_key": "kb"},
            select=False,
        )
        primary_id = next(row["id"] for row in store.list_public("llm") if row["name"] == "primary")
        store.select("llm", "secondary")
        store.delete("llm", "primary")

        assert [row["name"] for row in store.list_public("llm")] == ["secondary"]
        assert store.get_profile("llm", "primary") is None
        with pytest.raises(secret_store.SecretError):
            store.select("llm", "primary")
        with sqlite3.connect(database) as connection:
            deleted = connection.execute(
                "SELECT deleted_at FROM profile WHERE kind = 'llm' AND name = 'primary'"
            ).fetchone()
        assert deleted is not None and deleted[0]

        # Re-saving the same name brings the soft-deleted row back under its old id.
        store.save(
            "llm",
            "primary",
            {"model": "a2", "base_url": "https://a.example/v1"},
            {"api_key": "ka2"},
            select=False,
        )
        rows = {row["name"]: row for row in store.list_public("llm")}
        assert rows["primary"]["id"] == primary_id
        with sqlite3.connect(database) as connection:
            restored = connection.execute(
                "SELECT deleted_at FROM profile WHERE kind = 'llm' AND name = 'primary'"
            ).fetchone()
        assert restored == ("",)
    finally:
        store.close()


def test_legacy_profile_table_gains_an_auto_increment_id(tmp_path: Path) -> None:
    database = tmp_path / "secrets.sqlite"
    legacy = sqlite3.connect(database)
    legacy.execute(
        """
        CREATE TABLE profile (
            kind TEXT NOT NULL,
            name TEXT NOT NULL,
            selected INTEGER NOT NULL,
            public_json TEXT NOT NULL,
            iv BLOB NOT NULL,
            ciphertext BLOB NOT NULL,
            mac BLOB NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            PRIMARY KEY (kind, name)
        )
        """
    )
    legacy.execute(
        """
        INSERT INTO profile (
            kind, name, selected, public_json, iv, ciphertext, mac, created_at, updated_at
        ) VALUES (?, ?, 1, ?, ?, ?, ?, ?, ?)
        """,
        ("llm", "legacy", "{}", b"iv", b"ciphertext", b"mac", "2026-01-01", "2026-01-01"),
    )
    legacy.commit()
    legacy.close()

    connection = secret_store._connect(database)
    try:
        schema = connection.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'profile'"
        ).fetchone()[0]
        assert "AUTOINCREMENT" in schema
        assert "deleted_at" in schema
        row = connection.execute("SELECT id, kind, name, suite, deleted_at FROM profile").fetchone()
        assert row["id"] == 1
        assert row["kind"] == "llm"
        assert row["name"] == "legacy"
        assert row["suite"] == "sm4-hmac-sm3"
        assert row["deleted_at"] == ""

        connection.execute(
            """
            INSERT INTO profile (
                kind, name, selected, public_json, suite, salt, iv, ciphertext, mac,
                created_at, updated_at
            ) VALUES ('llm', 'second', 0, '{}', 'sm4-hmac-sm3', X'', X'01', X'02', X'03',
                      '2026-01-01', '2026-01-01')
            """
        )
        ids = [item[0] for item in connection.execute("SELECT id FROM profile ORDER BY id")]
        assert ids == [1, 2]
    finally:
        connection.close()


def test_legacy_sm4_row_opens_and_rotates(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    database, key_file = _point_store(monkeypatch, tmp_path)
    wrapping = _write_key(key_file)
    store = secret_store.SecretStore.open(database, wrapping)
    salt = store._salt
    store.close()

    public = {"model": "demo-llm", "base_url": "https://example.test/v1"}
    payload = json.dumps(
        {"api_key": "sk-test-value"}, separators=(",", ":"), sort_keys=True
    ).encode()
    iv, ciphertext, mac = gm_cipher.seal(
        wrapping.encode(), salt, payload, secret_store._aad("llm", "legacy", public)
    )
    connection = sqlite3.connect(database)
    connection.execute(
        "UPDATE meta SET value = ? WHERE key = 'suite'",
        ("sm4-hmac-sm3",),
    )
    connection.execute(
        """
        INSERT INTO profile (
            kind, name, selected, public_json, suite, salt, iv, ciphertext, mac,
            created_at, updated_at
        ) VALUES (?, ?, 1, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            "llm",
            "legacy",
            secret_store._canonical(public),
            "sm4-hmac-sm3",
            b"",
            iv,
            ciphertext,
            mac,
            "2026-01-01T00:00:00+00:00",
            "2026-01-01T00:00:00+00:00",
        ),
    )
    connection.commit()
    connection.close()

    store = secret_store.SecretStore.open(database, wrapping)
    try:
        opened = store.get_selected("llm")
        assert opened is not None
        assert opened[1]["api_key"] == "sk-test-value"
        store.rotate("x25519-aes256-gcm-siv")
        opened = store.get_selected("llm")
        assert opened is not None
        assert opened[1]["api_key"] == "sk-test-value"
    finally:
        store.close()
    with pytest.raises(secret_store.SecretError):
        secret_store.SecretStore.open(database, wrapping)
    assert wrapping in (key_file.with_name(key_file.name + ".prev")).read_text()


def test_rotate_survives_a_failed_promote(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    database, key_file = _point_store(monkeypatch, tmp_path)
    _write_key(key_file)
    store = secret_store.SecretStore.open(database, secret_store.resolve_key())
    store.save(
        "llm",
        "demo",
        {"model": "demo-llm", "base_url": "https://example.test/v1"},
        {"api_key": "sk-test-value"},
        select=True,
    )
    before = key_file.read_bytes()
    original = secret_store._promote_next

    def _boom() -> None:
        raise OSError("promote failed")

    monkeypatch.setattr(secret_store, "_promote_next", _boom)
    with pytest.raises(OSError):
        store.rotate()
    store.close()
    monkeypatch.setattr(secret_store, "_promote_next", original)

    recovered = secret_store.open_default()
    try:
        opened = recovered.get_selected("llm")
        assert opened is not None
        assert opened[1]["api_key"] == "sk-test-value"
    finally:
        recovered.close()
    assert key_file.read_bytes() != before


def test_rotate_refuses_an_environment_wrapping_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database, key_file = _point_store(monkeypatch, tmp_path)
    wrapping = _write_key(key_file)
    monkeypatch.setenv("AI_MEMORY_SECRETS_KEY", wrapping)
    store = secret_store.SecretStore.open(database, wrapping)
    before = key_file.read_bytes()
    try:
        with pytest.raises(secret_store.SecretError, match="AI_MEMORY_SECRETS_KEY"):
            store.rotate()
    finally:
        store.close()
    assert key_file.read_bytes() == before


def test_maybe_rotate_respects_the_switch_and_the_interval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database, key_file = _point_store(monkeypatch, tmp_path)
    monkeypatch.setenv("AI_MEMORY_SECRETS_ROTATE", "0")
    wrapping = _write_key(key_file)
    store = secret_store.SecretStore.open(database, wrapping)
    store.save(
        "llm",
        "demo",
        {"model": "demo-llm", "base_url": "https://example.test/v1"},
        {"api_key": "sk-test-value"},
        select=True,
    )
    store.close()
    assert secret_store.maybe_rotate() is False

    ago = (datetime.now(UTC) - timedelta(days=2)).isoformat()
    connection = sqlite3.connect(database)
    connection.execute("UPDATE meta SET value = '1' WHERE key = 'rotate_days'")
    connection.execute("UPDATE meta SET value = ? WHERE key = 'rotated_at'", (ago,))
    connection.commit()
    connection.close()
    monkeypatch.setenv("AI_MEMORY_SECRETS_ROTATE", "1")
    monkeypatch.delenv("AI_MEMORY_SECRETS_KEY", raising=False)
    assert secret_store.maybe_rotate() is True
    with pytest.raises(secret_store.SecretError):
        secret_store.SecretStore.open(database, wrapping)


def test_profile_rules_reject_a_url_secret_and_a_second_singleton(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database, key_file = _point_store(monkeypatch, tmp_path)
    wrapping = _write_key(key_file)
    store = secret_store.SecretStore.open(database, wrapping)
    try:
        store.save("cache", "local", {"backend": "sqlite"}, {"url": ""}, select=True)
        with pytest.raises(secret_store.SecretError):
            store.save("cache", "remote", {"backend": "redis"}, {"url": ""}, select=False)
        store.save(
            "qdrant",
            "default",
            {"host": "127.0.0.1", "port": 6333, "collection": "ai-memory-v4"},
            {"api_key": "qd-secret"},
            select=True,
        )
        with pytest.raises(secret_store.SecretError):
            store.save("qdrant", "other", {}, {"api_key": "qd-secret"}, select=False)
        with pytest.raises(secret_store.SecretError):
            store.save(
                "llm",
                "leaky",
                {"model": "demo", "base_url": "https://user:password@example.test/v1"},
                {"api_key": "sk-test-value"},
                select=False,
            )
    finally:
        store.close()


def test_memory_add_stays_closed_without_an_llm(monkeypatch: pytest.MonkeyPatch) -> None:
    from app import ai_memory_mcp

    monkeypatch.setattr("app.ai_memory_runtime.API_KEY", "")
    monkeypatch.setattr("app.ai_memory_runtime.BASE_URL", "")
    result = ai_memory_mcp.memory_add("remember this sentence")
    assert result["ok"] is False
    assert result["error"] == "service unavailable"
    assert "llm" in result["missing"]


def test_dashboard_config_hides_the_secret_and_can_select_another_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _database, key_file = _point_store(monkeypatch, tmp_path)
    _write_key(key_file)
    status, created = _request(
        "POST",
        "/dashboard/config",
        body={
            "kind": "llm",
            "name": "primary",
            "public": {"model": "demo-llm", "base_url": "https://example.test/v1"},
            "secret": {"api_key": "sk-test-value"},
            "select": True,
        },
        tmp_path=tmp_path,
    )
    assert status == 200
    assert "sk-test-value" not in json.dumps(created)

    status, view = _request("GET", "/dashboard/config", tmp_path=tmp_path)
    assert status == 200
    assert "sk-test-value" not in json.dumps(view)
    assert view["crypto"]["suite"]

    status, second = _request(
        "POST",
        "/dashboard/config",
        body={
            "kind": "llm",
            "name": "secondary",
            "public": {"model": "other-llm", "base_url": "https://example.test/v1"},
            "secret": {"api_key": "sk-test-value"},
            "select": False,
        },
        tmp_path=tmp_path,
    )
    assert status == 200
    assert "sk-test-value" not in json.dumps(second)

    status, selected = _request(
        "POST",
        "/dashboard/config/select",
        body={"kind": "llm", "name": "secondary"},
        tmp_path=tmp_path,
    )
    assert status == 200
    profiles = next(item["profiles"] for item in selected["kinds"] if item["kind"] == "llm")
    chosen = {item["name"]: item["selected"] for item in profiles}
    assert chosen["secondary"] is True
    assert chosen["primary"] is False

    status, after_delete = _request(
        "POST",
        "/dashboard/config/delete",
        body={"kind": "llm", "name": "primary"},
        tmp_path=tmp_path,
    )
    assert status == 200
    profiles = next(item["profiles"] for item in after_delete["kinds"] if item["kind"] == "llm")
    assert [item["name"] for item in profiles] == ["secondary"]

    status, blocked = _request(
        "POST",
        "/dashboard/config/delete",
        body={"kind": "llm", "name": "secondary"},
        tmp_path=tmp_path,
    )
    assert status == 400
    assert "默认配置" in blocked["error"]

    status, crypto = _request(
        "POST",
        "/dashboard/config/crypto",
        body={"rotate_days": 0},
        tmp_path=tmp_path,
    )
    assert status == 200
    assert crypto["restart_required"] is False

    assert methods_for("/dashboard/config") == "GET, POST, OPTIONS"
    assert methods_for("/dashboard/config/select") == "POST, OPTIONS"
    assert methods_for("/dashboard/config/delete") == "POST, OPTIONS"
    assert methods_for("/dashboard/config/crypto") == "POST, OPTIONS"

def test_gm_primitives_match_the_legacy_implementation() -> None:
    samples = [b"", b"abc", b"abcd" * 16, "中文".encode(), b"\x00\xff" * 37]
    for data in samples:
        assert gm_cipher.sm3(data) == gm_cipher_legacy.sm3(data)
    for key in (b"", b"k", b"k" * 64, b"k" * 65, b"k" * 130):
        for data in samples:
            assert gm_cipher.hmac_sm3(key, data) == gm_cipher_legacy.hmac_sm3(key, data)
    for wrapping_key, salt in (
        (b"wrapping-key", b"salt-value"),
        (b"w" * 80, b"\x01" * 32),
    ):
        assert gm_cipher.derive_keys(wrapping_key, salt) == gm_cipher_legacy.derive_keys(
            wrapping_key, salt
        )
    key = bytes(range(16))
    block = bytes(range(16, 32))
    for decrypt in (False, True):
        assert gm_cipher._sm4_rounds(key, block, decrypt=decrypt) == (
            gm_cipher_legacy._sm4_rounds(key, block, decrypt=decrypt)
        )


def test_gm_derive_keys_rejects_an_empty_wrapping_key_or_salt() -> None:
    for wrapping_key, salt in ((b"", b"salt"), (b"key", b""), (b"", b"")):
        with pytest.raises(CryptoError) as caught:
            gm_cipher.derive_keys(wrapping_key, salt)
        assert str(caught.value) == "wrapping key is missing"


def test_gm_sm4_rounds_requires_16_byte_key_and_block() -> None:
    for key, block in (
        (b"k" * 15, b"b" * 16),
        (b"k" * 17, b"b" * 16),
        (b"k" * 16, b"b" * 15),
        (b"k" * 16, b"b" * 17),
    ):
        for decrypt in (False, True):
            with pytest.raises(CryptoError) as caught:
                gm_cipher._sm4_rounds(key, block, decrypt=decrypt)
            assert str(caught.value) == "SM4 expects 16-byte blocks"


def test_gm_seal_matches_legacy_with_a_fixed_iv_and_cross_opens(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    iv = bytes(range(16))
    monkeypatch.setattr(os, "urandom", lambda size: iv[:size])
    wrapping_key = b"wrapping-key-for-tests"
    salt = b"0123456789abcdef"
    plaintext = "秘密 payload\nsecond line".encode()
    aad = b"llm\ndemo\n{}"

    native = gm_cipher.seal(wrapping_key, salt, plaintext, aad)
    legacy = gm_cipher_legacy.seal(wrapping_key, salt, plaintext, aad)

    assert native == legacy
    assert native[0] == iv
    assert gm_cipher.open_sealed(wrapping_key, salt, *legacy, aad) == plaintext
    assert gm_cipher_legacy.open_sealed(wrapping_key, salt, *native, aad) == plaintext


def test_gm_open_sealed_rejects_tampered_mac_or_aad_without_plaintext() -> None:
    wrapping_key = b"wrapping-key-for-tests"
    salt = b"0123456789abcdef"
    plaintext = b"sk-test-value"
    aad = b"llm\ndemo\n{}"
    iv, ciphertext, mac = gm_cipher.seal(wrapping_key, salt, plaintext, aad)
    bad_mac = bytearray(mac)
    bad_mac[-1] ^= 0x01

    for tampered in (
        (iv, ciphertext, bytes(bad_mac), aad),
        (iv, ciphertext, mac, aad + b"x"),
    ):
        with pytest.raises(CryptoError) as caught:
            gm_cipher.open_sealed(wrapping_key, salt, *tampered)
        assert str(caught.value) == "record failed the SM3 check"
        assert "sk-test-value" not in str(caught.value)


def test_gm_derived_key_labels_are_stable() -> None:
    wrapping_key = b"wrapping-key-for-tests"
    salt = b"0123456789abcdef"
    material = gm_cipher_legacy.hmac_sm3(salt, wrapping_key)
    expected = (
        gm_cipher_legacy.hmac_sm3(material, b"ai-memory-secrets-v1-enc\x01")[:16],
        gm_cipher_legacy.hmac_sm3(material, b"ai-memory-secrets-v1-mac\x01"),
    )

    assert gm_cipher.derive_keys(wrapping_key, salt) == expected
    assert len(expected[0]) == 16
    assert len(expected[1]) == 32

