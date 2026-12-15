"""Qdrant 和 Neo4j 的连接参数整条存在配置库里，不再依赖 .env。"""

from __future__ import annotations

from pathlib import Path

import pytest

from app import migrate_secrets, secret_store


def _store(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> secret_store.SecretStore:
    database = tmp_path / "secrets.sqlite"
    key_file = tmp_path / "secrets.key"
    monkeypatch.setenv("AI_MEMORY_SECRETS_PATH", str(database))
    monkeypatch.setenv("AI_MEMORY_SECRETS_KEY_FILE", str(key_file))
    monkeypatch.delenv("AI_MEMORY_SECRETS_KEY", raising=False)
    key_file.write_text("wrapping-key-for-tests\n")
    key_file.chmod(0o600)
    return secret_store.SecretStore.open(database, "wrapping-key-for-tests")


def test_qdrant_exports_every_connection_field(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    store = _store(monkeypatch, tmp_path)
    try:
        store.save(
            "qdrant",
            "default",
            {
                "host": "192.0.2.10",
                "port": 6333,
                "grpc_port": 6334,
                "https": True,
                "ca": "certs/qdrant-ca.pem",
                "prefer_grpc": False,
                "tls_verify_hostname": False,
                "collection": "ai-memory-v4",
            },
            {"api_key": "qd-secret"},
            select=True,
        )
        env = store.export_environ()
    finally:
        store.close()
    assert env["AI_MEMORY_QDRANT_HOST"] == "192.0.2.10"
    assert env["AI_MEMORY_QDRANT_PORT"] == "6333"
    assert env["AI_MEMORY_QDRANT_GRPC_PORT"] == "6334"
    assert env["AI_MEMORY_QDRANT_HTTPS"] == "true"
    assert env["AI_MEMORY_QDRANT_CA"] == "certs/qdrant-ca.pem"
    assert env["AI_MEMORY_QDRANT_PREFER_GRPC"] == "false"
    assert env["AI_MEMORY_QDRANT_TLS_VERIFY_HOSTNAME"] == "false"
    assert env["AI_MEMORY_COLLECTION"] == "ai-memory-v4"
    assert env["AI_MEMORY_QDRANT_API_KEY"] == "qd-secret"


def test_qdrant_omits_optional_fields_left_empty(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    store = _store(monkeypatch, tmp_path)
    try:
        store.save(
            "qdrant",
            "default",
            {"host": "127.0.0.1", "port": 6333, "collection": "ai-memory"},
            {"api_key": "qd-secret"},
            select=True,
        )
        env = store.export_environ()
    finally:
        store.close()
    assert "AI_MEMORY_QDRANT_CA" not in env
    assert env["AI_MEMORY_QDRANT_HTTPS"] == "true"
    assert env["AI_MEMORY_QDRANT_GRPC_PORT"] == "6334"


def test_qdrant_rejects_text_where_a_port_belongs(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    store = _store(monkeypatch, tmp_path)
    try:
        with pytest.raises(secret_store.SecretError):
            store.save(
                "qdrant",
                "default",
                {"host": "127.0.0.1", "port": "http", "collection": "ai-memory"},
                {"api_key": "qd-secret"},
                select=True,
            )
    finally:
        store.close()


def test_neo4j_without_a_uri_needs_no_password(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    store = _store(monkeypatch, tmp_path)
    try:
        store.save("neo4j", "default", {}, {}, select=False)
        env = store.export_environ()
    finally:
        store.close()
    assert "AI_MEMORY_NEO4J_URI" not in env
    assert "AI_MEMORY_NEO4J_USER" not in env


def test_retired_neo4j_profile_never_exports_connection_environ(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    store = _store(monkeypatch, tmp_path)
    try:
        store.save(
            "neo4j",
            "default",
            {"uri": "bolt+ssc://127.0.0.1:7687", "user": "neo4j", "database": "neo4j"},
            {"password": "graph-secret"},
            select=True,
        )
        env = store.export_environ()
        # 只改地址、不重填密码：沿用已存的密码
        store.save(
            "neo4j",
            "default",
            {"uri": "bolt+ssc://10.0.0.5:7687", "user": "neo4j", "database": "neo4j"},
            {},
            select=True,
        )
        kept = store.export_environ()
        # 档案按原值保存，改地址不重填密码时仍沿用已存的密文。
        saved = store.list_public("neo4j")
    finally:
        store.close()
    for exported in (env, kept):
        assert "AI_MEMORY_NEO4J_URI" not in exported
        assert "AI_MEMORY_NEO4J_USER" not in exported
        assert "AI_MEMORY_NEO4J_DATABASE" not in exported
        assert "AI_MEMORY_NEO4J_PASSWORD" not in exported
    assert saved[0]["public"]["uri"] == "bolt+ssc://10.0.0.5:7687"


def test_a_new_neo4j_profile_needs_a_password(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    store = _store(monkeypatch, tmp_path)
    try:
        with pytest.raises(secret_store.SecretError):
            store.save(
                "neo4j",
                "fresh",
                {"uri": "bolt+ssc://127.0.0.1:7687"},
                {},
                select=False,
            )
    finally:
        store.close()


def test_update_public_keeps_the_secret_and_the_default(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    store = _store(monkeypatch, tmp_path)
    try:
        store.save(
            "qdrant",
            "default",
            {"host": "127.0.0.1", "port": 6333, "collection": "ai-memory"},
            {"api_key": "qd-secret"},
            select=True,
        )
        store.update_public(
            "qdrant", "default", {"host": "192.0.2.10", "port": 6333, "collection": "ai-memory-v4"}
        )
        env = store.export_environ()
        rows = store.list_public("qdrant")
    finally:
        store.close()
    assert env["AI_MEMORY_QDRANT_HOST"] == "192.0.2.10"
    assert env["AI_MEMORY_COLLECTION"] == "ai-memory-v4"
    assert env["AI_MEMORY_QDRANT_API_KEY"] == "qd-secret"
    assert [(row["name"], row["selected"]) for row in rows] == [("default", 1)]


def test_migration_lifts_the_whole_qdrant_and_neo4j_block() -> None:
    env = {
        "AI_MEMORY_QDRANT_API_KEY": "qd-secret",
        "AI_MEMORY_QDRANT_HOST": "192.0.2.10",
        "AI_MEMORY_QDRANT_PORT": "6333",
        "AI_MEMORY_QDRANT_GRPC_PORT": "6334",
        "AI_MEMORY_QDRANT_HTTPS": "true",
        "AI_MEMORY_QDRANT_CA": "certs/qdrant-ca.pem",
        "AI_MEMORY_QDRANT_PREFER_GRPC": "false",
        "AI_MEMORY_QDRANT_TLS_VERIFY_HOSTNAME": "false",
        "AI_MEMORY_COLLECTION": "ai-memory-v4",
        "AI_MEMORY_NEO4J_URI": "bolt+ssc://127.0.0.1:7687",
        "AI_MEMORY_NEO4J_USER": "neo4j",
        "AI_MEMORY_NEO4J_PASSWORD": "graph-secret",
        "AI_MEMORY_NEO4J_DATABASE": "neo4j",
    }
    drafts = {item[0]: item for item in migrate_secrets.drafts_from_env(env)}
    qdrant = drafts["qdrant"]
    assert qdrant[2]["host"] == "192.0.2.10"
    assert qdrant[2]["collection"] == "ai-memory-v4"
    assert qdrant[2]["prefer_grpc"] is False
    assert qdrant[3] == {"api_key": "qd-secret"}
    assert "AI_MEMORY_QDRANT_HOST" in qdrant[4]
    assert "AI_MEMORY_COLLECTION" in qdrant[4]

    neo4j = drafts["neo4j"]
    assert neo4j[2] == {
        "uri": "bolt+ssc://127.0.0.1:7687",
        "user": "neo4j",
        "database": "neo4j",
    }
    assert neo4j[4] >= {
        "AI_MEMORY_NEO4J_URI",
        "AI_MEMORY_NEO4J_PASSWORD",
        "AI_MEMORY_NEO4J_DATABASE",
    }


def test_migration_leaves_neo4j_alone_when_the_uri_is_empty() -> None:
    drafts = [item for item in migrate_secrets.drafts_from_env({"AI_MEMORY_NEO4J_PASSWORD": "x"})]
    assert all(item[0] != "neo4j" for item in drafts)


def test_app_profile_exports_all_runtime_settings(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    store = _store(monkeypatch, tmp_path)
    try:
        store.save(
            "app",
            "default",
            {
                "host": "192.0.2.10",
                "port": 8765,
                "log_dir": "/srv/ai-memory/logs",
                "tls_cert": "/srv/ai-memory/certs/ai-memory-server.crt",
                "tls_key": "/srv/ai-memory/certs/ai-memory-server.key",
                "telemetry": False,
                "backup_keep": 7,
                "backup_at": "01:00",
                "allowed_hosts": "192.0.2.10:8765,example.test:443",
                "allowed_origins": "https://example.test:443",
                "guard_dir": "/srv/guard/model-int8",
            },
            {},
            select=True,
        )
        env = store.export_environ()
    finally:
        store.close()
    assert "AI_MEMORY_CHROMA_PATH" not in env
    assert "AI_MEMORY_HISTORY_DB" not in env
    assert env["AI_MEMORY_HOST"] == "192.0.2.10"
    assert env["AI_MEMORY_PORT"] == "8765"
    assert env["AI_MEMORY_LOG_DIR"] == "/srv/ai-memory/logs"
    assert env["AI_MEMORY_TLS_CERT"] == "/srv/ai-memory/certs/ai-memory-server.crt"
    assert env["AI_MEMORY_TLS_KEY"] == "/srv/ai-memory/certs/ai-memory-server.key"
    assert env["AI_MEMORY_TELEMETRY"] == "false"
    assert env["AI_MEMORY_BACKUP_KEEP"] == "7"
    assert env["AI_MEMORY_BACKUP_AT"] == "01:00"
    assert env["AI_MEMORY_ALLOWED_HOSTS"] == "192.0.2.10:8765,example.test:443"
    assert env["AI_MEMORY_ALLOWED_ORIGINS"] == "https://example.test:443"
    assert env["AI_MEMORY_GUARD_DIR"] == "/srv/guard/model-int8"


def test_app_fields_validate_and_skip_empty_values(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    store = _store(monkeypatch, tmp_path)
    try:
        store.save("app", "default", {"host": "127.0.0.1", "port": 8765}, {}, select=True)
        env = store.export_environ()
        assert "AI_MEMORY_TLS_CERT" not in env
        with pytest.raises(secret_store.SecretError):
            store.save("app", "default", {"port": "http"}, {}, select=True)
        with pytest.raises(secret_store.SecretError):
            store.save("app", "default", {"backup_at": "25:00"}, {}, select=True)
    finally:
        store.close()


def test_migration_lifts_the_whole_app_block() -> None:
    env = {
        "AI_MEMORY_CHROMA_PATH": "/srv/ai-memory/data/chroma",
        "AI_MEMORY_HISTORY_DB": "/srv/ai-memory/data/history.db",
        "AI_MEMORY_HOST": "192.0.2.10",
        "AI_MEMORY_PORT": "8765",
        "AI_MEMORY_LOG_DIR": "/srv/ai-memory/logs",
        "AI_MEMORY_TLS_CERT": "/srv/ai-memory/certs/ai-memory-server.crt",
        "AI_MEMORY_TLS_KEY": "/srv/ai-memory/certs/ai-memory-server.key",
        "AI_MEMORY_TELEMETRY": "false",
        "AI_MEMORY_BACKUP_KEEP": "7",
        "AI_MEMORY_BACKUP_AT": "01:00",
        "AI_MEMORY_ALLOWED_HOSTS": "192.0.2.10:8765,example.test:443",
        "AI_MEMORY_ALLOWED_ORIGINS": "https://example.test:443",
        "AI_MEMORY_GUARD_DIR": "/srv/guard/model-int8",
    }
    drafts = {item[0]: item for item in migrate_secrets.drafts_from_env(env)}
    app = drafts["app"]
    assert app[1] == "default"
    assert app[2] == {
        "host": "192.0.2.10",
        "port": 8765,
        "log_dir": "/srv/ai-memory/logs",
        "tls_cert": "/srv/ai-memory/certs/ai-memory-server.crt",
        "tls_key": "/srv/ai-memory/certs/ai-memory-server.key",
        "telemetry": False,
        "backup_keep": 7,
        "backup_at": "01:00",
        "allowed_hosts": "192.0.2.10:8765,example.test:443",
        "allowed_origins": "https://example.test:443",
        "guard_dir": "/srv/guard/model-int8",
    }
    assert app[3] == {}
    assert app[4] == set(env) - {"AI_MEMORY_CHROMA_PATH", "AI_MEMORY_HISTORY_DB"}


def test_catalog_marks_only_the_projection_kind_deprecated(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("AI_MEMORY_SECRETS_PATH", str(tmp_path / "missing.sqlite"))
    monkeypatch.setenv("AI_MEMORY_SECRETS_KEY_FILE", str(tmp_path / "missing.key"))
    monkeypatch.delenv("AI_MEMORY_SECRETS_KEY", raising=False)

    kinds = {item["kind"]: item for item in secret_store.catalog()["kinds"]}

    assert kinds["neo4j"]["label"] == "Neo4j 投影（已弃用）"
    assert kinds["neo4j"]["deprecated"] is True
    assert kinds["graphiti"]["label"] == "Graphiti"
    assert "deprecated" not in kinds["graphiti"]
    assert "deprecated" not in kinds["qdrant"]


def test_catalog_exposes_the_queue_names_as_optional_fields(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("AI_MEMORY_SECRETS_PATH", str(tmp_path / "missing.sqlite"))
    monkeypatch.setenv("AI_MEMORY_SECRETS_KEY_FILE", str(tmp_path / "missing.key"))
    monkeypatch.delenv("AI_MEMORY_SECRETS_KEY", raising=False)

    kinds = {item["kind"]: item for item in secret_store.catalog()["kinds"]}
    fields = kinds["queue"]["public_fields"]

    assert [field["name"] for field in fields] == [
        "backend",
        "stream",
        "subject",
        "durable",
    ]
    assert [field.get("optional", False) for field in fields] == [False, True, True, True]


def test_queue_names_left_empty_fall_back_to_the_documented_defaults(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    store = _store(monkeypatch, tmp_path)
    try:
        store.save(
            "queue",
            "default",
            {"backend": "nats", "stream": "", "subject": "", "durable": ""},
            {"url": "nats://127.0.0.1:4222"},
            select=True,
        )
        public, _secret = store.get_selected("queue")
    finally:
        store.close()

    assert public["stream"] == "ai-memory-distill"
    assert public["subject"] == "ai-memory.distill"
    assert public["durable"] == "ai-memory-distill"


def test_custom_queue_names_are_exported_as_environment(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    store = _store(monkeypatch, tmp_path)
    try:
        store.save(
            "queue",
            "default",
            {"backend": "nats", "stream": "s-a", "subject": "ai-memory.a", "durable": "d-a"},
            {"url": "nats://127.0.0.1:4222"},
            select=True,
        )
        env = store.export_environ()
    finally:
        store.close()

    assert env["AI_MEMORY_NATS_STREAM"] == "s-a"
    assert env["AI_MEMORY_NATS_SUBJECT"] == "ai-memory.a"
    assert env["AI_MEMORY_NATS_DURABLE"] == "d-a"


def test_memory_backend_still_exports_the_queue_names(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    store = _store(monkeypatch, tmp_path)
    try:
        store.save(
            "queue",
            "default",
            {"backend": "memory", "stream": "s-m", "subject": "ai-memory.m", "durable": "d-m"},
            {},
            select=True,
        )
        env = store.export_environ()
    finally:
        store.close()

    assert env["AI_MEMORY_DISTILL_BACKEND"] == "memory"
    assert env["AI_MEMORY_NATS_STREAM"] == "s-m"
    assert env["AI_MEMORY_NATS_SUBJECT"] == "ai-memory.m"
    assert env["AI_MEMORY_NATS_DURABLE"] == "d-m"


def test_no_queue_profile_exports_no_nats_names(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    store = _store(monkeypatch, tmp_path)
    try:
        store.save(
            "qdrant",
            "default",
            {"host": "127.0.0.1", "port": 6333, "collection": "ai-memory"},
            {"api_key": "test-key"},
            select=True,
        )
        env = store.export_environ()
    finally:
        store.close()

    assert not [key for key in env if key.startswith("AI_MEMORY_NATS_")]


def test_queue_rejects_an_unknown_public_field(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    store = _store(monkeypatch, tmp_path)
    try:
        with pytest.raises(secret_store.SecretError, match="不能保存 surprise"):
            store.save(
                "queue",
                "default",
                {"backend": "memory", "surprise": "x"},
                {},
                select=True,
            )
    finally:
        store.close()
