"""服务端 memory_cli_bootstrap：只读本机 CLI 文件，不连生产记忆服务。"""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

import pytest

from app import access_tokens, ai_memory_mcp, cli_bootstrap
from app import ai_memory_runtime as rt

ROOT = Path(__file__).resolve().parents[1]
CLI_FILE = ROOT / "cli" / "ai-memory.py"


def _write_cli(path: Path, version: str | None, body: str = "print('cli')\n") -> Path:
    if version is None:
        path.write_text(body, encoding="utf-8")
    else:
        path.write_text(f'CLI_VERSION = "{version}"\n{body}', encoding="utf-8")
    return path


@pytest.fixture()
def token_db(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    database = tmp_path / "history.sqlite"
    monkeypatch.setattr(rt, "BACKUP_HISTORY_DB", database)
    access_tokens.clear_grant()
    yield database
    access_tokens.clear_grant()


def _grant(token: str) -> None:
    access_tokens.clear_grant()
    assert access_tokens.accept_credential(token.encode("utf-8")) is True


def test_bootstrap_default_omits_body(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AI_MEMORY_CLI_PATH", raising=False)
    payload = cli_bootstrap.memory_cli_bootstrap()
    raw = CLI_FILE.read_bytes()

    assert payload["ok"] is True
    assert payload["version"] == "2027.01.01.2"
    assert payload["sha256"] == hashlib.sha256(raw).hexdigest()
    assert "body" not in payload


def test_bootstrap_include_body_matches_file_and_hash(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("AI_MEMORY_CLI_PATH", raising=False)
    payload = cli_bootstrap.memory_cli_bootstrap(include_body=True)
    text = CLI_FILE.read_text(encoding="utf-8")

    assert payload["ok"] is True
    assert payload["body"] == text
    assert payload["sha256"] == hashlib.sha256(text.encode("utf-8")).hexdigest()
    assert payload["version"] == "2027.01.01.2"


def test_bootstrap_mcp_tool_default_omits_body(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AI_MEMORY_CLI_PATH", raising=False)
    payload = ai_memory_mcp.memory_cli_bootstrap()

    assert payload["ok"] is True
    assert "body" not in payload
    assert payload["sha256"] == hashlib.sha256(CLI_FILE.read_bytes()).hexdigest()


@pytest.mark.parametrize(
    ("setup", "needle"),
    [
        ("missing", "missing"),
        ("empty", "empty"),
        ("invalid", "invalid"),
    ],
)
def test_bootstrap_rejects_missing_empty_or_invalid_version(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, setup: str, needle: str
) -> None:
    path = tmp_path / "ai-memory.py"
    if setup == "empty":
        path.write_text("   \n", encoding="utf-8")
    elif setup == "invalid":
        _write_cli(path, "not-a-version")
    monkeypatch.setenv("AI_MEMORY_CLI_PATH", str(path))

    payload = cli_bootstrap.memory_cli_bootstrap(include_body=True)

    assert payload["ok"] is False
    assert needle in str(payload["error"])
    assert "body" not in payload


@pytest.mark.parametrize("role", ["read", "write"])
def test_scoped_tokens_cannot_call_cli_bootstrap(token_db: Path, role: str) -> None:
    created: dict[str, Any] = access_tokens.memory_token_create(role=role, scope="all")
    _grant(created["token"])

    result = ai_memory_mcp.memory_cli_bootstrap()

    assert result["ok"] is False
    assert result["error"] == "forbidden"
