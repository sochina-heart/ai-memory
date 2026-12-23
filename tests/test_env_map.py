"""配置前缀对照：字段到环境变量映射、当前来源/值、预留别名与页面契约。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from app import dashboard, env_map, secret_store
from app.activity import ActivityLog


def _journal(tmp_path: Path) -> ActivityLog:
    return ActivityLog(tmp_path, enabled=False)


@pytest.fixture(autouse=True)
def isolated(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("AI_MEMORY_SECRETS_PATH", str(tmp_path / "secrets.sqlite"))
    monkeypatch.setenv("AI_MEMORY_SECRETS_KEY_FILE", str(tmp_path / "secrets.key"))
    monkeypatch.setenv("AI_MEMORY_SECRETS_OVERLAY", "1")
    monkeypatch.delenv("AI_MEMORY_SECRETS_KEY", raising=False)
    for key in (
        "AI_MEMORY_TAG_SUGGEST",
        "AI_MEMORY_TAG_SUGGEST_LIMIT",
        "AI_MEMORY_PII_REDACT",
        "AI_MEMORY_ENTITY_ALIGN",
        "AI_MEMORY_PII_SUGGEST",
        "XMEM_PII_REDACT",
    ):
        monkeypatch.delenv(key, raising=False)


def _field(view: dict[str, Any], kind: str, name: str, *, secret: bool = False) -> dict[str, Any]:
    entry = next(item for item in view["kinds"] if item["kind"] == kind)
    return next(
        field for field in entry["fields"] if field["name"] == name and field["secret"] is secret
    )


def test_build_view_reports_profile_value_source_and_reserved_aliases(tmp_path: Path) -> None:
    key = "wrapping-key-for-tests"
    (tmp_path / "secrets.key").write_text(key + "\n", encoding="utf-8")
    store = secret_store.SecretStore.open(tmp_path / "secrets.sqlite", key)
    try:
        store.save("runtime", "default", {"tag_suggest": True, "pii_redact": True}, {}, select=True)
        store.save(
            "llm",
            "default",
            {"model": "m", "base_url": "http://127.0.0.1:1"},
            {"api_key": "sk-secret-value"},
            select=True,
        )
    finally:
        store.close()

    view = env_map.build_view()

    assert view["ok"] is True
    assert view["prefix"] == "AI_MEMORY_"
    assert view["alias_prefixes"] == []
    assert view["alias_enabled"] is False
    assert view["count"] > 10
    tag = _field(view, "runtime", "tag_suggest")
    assert tag["env"] == "AI_MEMORY_TAG_SUGGEST"
    assert tag["source"] == "profile"
    assert tag["value"] is True
    assert tag["aliases"] == []
    pii = _field(view, "runtime", "pii_redact")
    assert pii["env"] == "AI_MEMORY_PII_REDACT"
    assert pii["source"] == "profile"
    assert pii["value"] is True
    limit = _field(view, "runtime", "tag_suggest_limit")
    assert limit["env"] == "AI_MEMORY_TAG_SUGGEST_LIMIT"
    assert limit["source"] == "default"
    assert limit["value"] is None
    model = _field(view, "llm", "model")
    assert model["value"] == "m"
    api_key = _field(view, "llm", "api_key", secret=True)
    assert api_key["env"] == "AI_MEMORY_API_KEY"
    assert api_key["secret"] is True
    assert api_key["value"] is None
    assert api_key["configured"] is True
    assert "sk-secret-value" not in json.dumps(view)


def test_build_view_reads_process_env_and_coerces_types(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AI_MEMORY_TAG_SUGGEST", "1")
    monkeypatch.setenv("AI_MEMORY_TAG_SUGGEST_LIMIT", "42")

    view = env_map.build_view()

    assert view["key_ready"] is False
    tag = _field(view, "runtime", "tag_suggest")
    assert (tag["source"], tag["value"]) == ("env", True)
    limit = _field(view, "runtime", "tag_suggest_limit")
    assert (limit["source"], limit["value"]) == ("env", 42)
    assert isinstance(limit["value"], int)
    pii = _field(view, "runtime", "pii_redact")
    assert pii["source"] == "default"


def test_alias_layer_reports_candidate_envs_when_configured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(env_map, "ALIAS_PREFIXES", ("XMEM_",))
    monkeypatch.setenv("XMEM_PII_REDACT", "true")
    assert env_map.env_aliases("AI_MEMORY_PII_REDACT") == ["XMEM_PII_REDACT"]
    assert env_map.env_aliases("") == []
    assert env_map.env_aliases("OTHER_KEY") == ["XMEM_OTHER_KEY"]

    view = env_map.build_view()

    assert view["alias_prefixes"] == ["XMEM_"]
    assert view["alias_enabled"] is True
    pii = _field(view, "runtime", "pii_redact")
    assert pii["aliases"] == [{"env": "XMEM_PII_REDACT", "configured": True}]
    other = _field(view, "runtime", "tag_suggest")
    assert other["aliases"] == [{"env": "XMEM_TAG_SUGGEST", "configured": False}]


def test_dashboard_env_map_route_and_methods(tmp_path: Path) -> None:
    assert dashboard.methods_for("/dashboard/config/env-map") == "GET, OPTIONS"
    status, payload = dashboard.handle(
        "GET", "/dashboard/config/env-map", {}, None, journal=_journal(tmp_path)
    )
    assert status == 200
    assert payload["ok"] is True
    assert payload["prefix"] == "AI_MEMORY_"
    tag = _field(payload, "runtime", "tag_suggest")
    assert tag["env"] == "AI_MEMORY_TAG_SUGGEST"
    assert payload["alias_enabled"] is False


def test_env_map_page_contract() -> None:
    root = Path(__file__).resolve().parents[1]
    settings = (root / "web" / "src" / "pages" / "SystemSettingsPage.tsx").read_text(
        encoding="utf-8"
    )
    page = (root / "web" / "src" / "pages" / "EnvMapPage.tsx").read_text(encoding="utf-8")
    api = (root / "web" / "src" / "api.ts").read_text(encoding="utf-8")

    assert "{ value: 'envmap', label: '配置前缀' }," in settings
    assert "{tab === 'envmap' ? <EnvMapPage /> : null}" in settings
    assert "loadEnvMap" in page
    for text in ("配置前缀对照", "兼容别名", "当前来源", "当前值", "环境变量", "页面字段"):
        assert text in page
    assert "/dashboard/config/env-map" in api
