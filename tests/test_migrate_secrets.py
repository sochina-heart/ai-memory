"""Move fake dotenv secrets into a temp store. Never touch the repo .env."""

from __future__ import annotations

import stat
from pathlib import Path

import pytest

from app import migrate_secrets
from app.env import remove_env_file_keys
from app.secret_store import SecretStore

_DOTENV = """\
# keep this comment
AI_MEMORY_API_KEY=sk-test-value
AI_MEMORY_BASE_URL=https://example.test/v1
AI_MEMORY_LLM_MODEL=demo-llm
AI_MEMORY_EMBED_MODEL=demo-embed
AI_MEMORY_EMBED_DIMS=32
AI_MEMORY_QDRANT_API_KEY=qd-secret
AI_MEMORY_REDIS_URL=redis://:secretpass@127.0.0.1:6379/0
AI_MEMORY_DISTILL_BACKEND=redis
"""


def _point(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> tuple[Path, Path]:
    database = tmp_path / "secrets.sqlite"
    key_file = tmp_path / "secrets.key"
    monkeypatch.setenv("AI_MEMORY_SECRETS_PATH", str(database))
    monkeypatch.setenv("AI_MEMORY_SECRETS_KEY_FILE", str(key_file))
    monkeypatch.delenv("AI_MEMORY_SECRETS_KEY", raising=False)
    return database, key_file


def test_migrate_lifts_secrets_and_is_idempotent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    database, key_file = _point(monkeypatch, tmp_path)
    env_file = tmp_path / ".env"
    env_file.write_text(_DOTENV)

    assert migrate_secrets.main(["--env", str(env_file)]) == 0
    text = env_file.read_text()
    # Every key that fed a stored profile must leave the dotenv, not just secrets.
    for key in (
        "AI_MEMORY_API_KEY",
        "AI_MEMORY_BASE_URL",
        "AI_MEMORY_LLM_MODEL",
        "AI_MEMORY_EMBED_MODEL",
        "AI_MEMORY_EMBED_DIMS",
        "AI_MEMORY_QDRANT_API_KEY",
        "AI_MEMORY_REDIS_URL",
    ):
        assert key + "=" not in text
    assert "AI_MEMORY_DISTILL_BACKEND=redis" in text
    assert "# keep this comment" in text
    captured = capsys.readouterr()
    assert "sk-test-value" not in captured.out
    assert stat.S_IMODE(key_file.stat().st_mode) == 0o600
    assert "AI_MEMORY_SECRETS_KEY=" not in key_file.read_text()

    store = SecretStore.open(database, key_file.read_text().strip())
    try:
        llm = store.get_selected("llm")
        embedding = store.get_selected("embedding")
        assert llm is not None and llm[1]["api_key"] == "sk-test-value"
        assert embedding is not None and embedding[0]["dims"] == 32
    finally:
        store.close()

    assert migrate_secrets.main(["--env", str(env_file)]) == 0


_APP_DOTENV = """\
AI_MEMORY_API_KEY=sk-test-value
AI_MEMORY_BASE_URL=https://example.test/v1
AI_MEMORY_LLM_MODEL=demo-llm
AI_MEMORY_EMBED_MODEL=demo-embed
AI_MEMORY_EMBED_DIMS=32
AI_MEMORY_CHROMA_PATH=/srv/ai-memory/data/chroma
AI_MEMORY_HISTORY_DB=/srv/ai-memory/data/history.db
AI_MEMORY_HOST=192.0.2.10
AI_MEMORY_PORT=8765
AI_MEMORY_LOG_DIR=/srv/ai-memory/logs
AI_MEMORY_TLS_CERT=/srv/ai-memory/certs/ai-memory-server.crt
AI_MEMORY_TLS_KEY=/srv/ai-memory/certs/ai-memory-server.key
AI_MEMORY_TELEMETRY=false
AI_MEMORY_BACKUP_KEEP=7
AI_MEMORY_BACKUP_AT=01:00
AI_MEMORY_ALLOWED_HOSTS=192.0.2.10:8765,example.test:443
AI_MEMORY_ALLOWED_ORIGINS=https://example.test:443
AI_MEMORY_GUARD_DIR=/srv/guard/model-int8
"""


def test_migrate_lifts_app_settings_without_a_secret(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    database, key_file = _point(monkeypatch, tmp_path)
    env_file = tmp_path / ".env"
    env_file.write_text(_APP_DOTENV)

    assert migrate_secrets.main(["--env", str(env_file)]) == 0
    text = env_file.read_text()
    for key in (
        "AI_MEMORY_CHROMA_PATH",
        "AI_MEMORY_HISTORY_DB",
        "AI_MEMORY_HOST",
        "AI_MEMORY_PORT",
        "AI_MEMORY_LOG_DIR",
        "AI_MEMORY_TLS_CERT",
        "AI_MEMORY_TLS_KEY",
        "AI_MEMORY_TELEMETRY",
        "AI_MEMORY_BACKUP_KEEP",
        "AI_MEMORY_BACKUP_AT",
        "AI_MEMORY_ALLOWED_HOSTS",
        "AI_MEMORY_ALLOWED_ORIGINS",
        "AI_MEMORY_GUARD_DIR",
    ):
        assert key + "=" not in text
    capsys.readouterr()

    store = SecretStore.open(database, key_file.read_text().strip())
    try:
        app = store.get_selected("app")
        assert app is not None
        assert app[0]["host"] == "192.0.2.10"
        assert app[0]["port"] == 8765
        assert app[0]["telemetry"] is False
        assert "chroma_path" not in app[0]
        assert "history_db" not in app[0]
        env = store.export_environ()
        assert "AI_MEMORY_CHROMA_PATH" not in env
        assert "AI_MEMORY_HISTORY_DB" not in env
        assert env["AI_MEMORY_HOST"] == "192.0.2.10"
        assert env["AI_MEMORY_PORT"] == "8765"
        assert env["AI_MEMORY_TELEMETRY"] == "false"
        assert env["AI_MEMORY_BACKUP_AT"] == "01:00"
    finally:
        store.close()


def test_dry_run_writes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    database, _key_file = _point(monkeypatch, tmp_path)
    env_file = tmp_path / ".env"
    env_file.write_text(_DOTENV)
    before = env_file.read_text()
    assert migrate_secrets.main(["--env", str(env_file), "--dry-run"]) == 0
    assert env_file.read_text() == before
    assert not database.exists()
    capsys.readouterr()


def test_missing_llm_leaves_the_dotenv_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    database, _key_file = _point(monkeypatch, tmp_path)
    env_file = tmp_path / ".env"
    env_file.write_text("# untouched\nOTHER_LLM_MODEL=demo-llm\n")
    before = env_file.read_text()
    assert migrate_secrets.main(["--env", str(env_file)]) == 1
    assert env_file.read_text() == before
    assert not database.exists()
    capsys.readouterr()


def test_inline_key_conflicts_with_an_existing_key_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _database, key_file = _point(monkeypatch, tmp_path)
    key_file.write_text("existing-key\n")
    key_file.chmod(0o600)
    env_file = tmp_path / ".env"
    env_file.write_text("AI_MEMORY_SECRETS_KEY=another-value\nOTHER_API_KEY=demo\n")
    assert migrate_secrets.main(["--env", str(env_file)]) == 2
    assert "AI_MEMORY_SECRETS_KEY" in env_file.read_text()
    capsys.readouterr()


def test_remove_env_file_keys_drops_only_the_named_keys(tmp_path: Path) -> None:
    path = tmp_path / ".env"
    path.write_text("AI_MEMORY_API_KEY=sk-test-value\nOTHER_LLM_MODEL=demo-llm\n# note\n")
    removed = remove_env_file_keys(path, {"AI_MEMORY_API_KEY"})
    text = path.read_text()
    assert removed == ["AI_MEMORY_API_KEY"]
    assert "AI_MEMORY_API_KEY" not in text
    assert "OTHER_LLM_MODEL=demo-llm" in text
    assert "# note" in text
