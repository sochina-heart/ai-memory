"""页面上的 IP 名单、告警/审计 webhook 与访问令牌轮换。

只验证「保存即生效」这条链路：配置库规范化并导出环境变量，运行时的门禁对象
接住新值。不真的发 webhook，也不留后台线程。
"""

from __future__ import annotations

import ipaddress
import queue
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from app import ai_memory_runtime as rt
from app import metrics, secret_store
from app.http_limits import IPFilterMiddleware


def _store(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> secret_store.SecretStore:
    database = tmp_path / "secrets.sqlite"
    key_file = tmp_path / "secrets.key"
    monkeypatch.setenv("AI_MEMORY_SECRETS_PATH", str(database))
    monkeypatch.setenv("AI_MEMORY_SECRETS_KEY_FILE", str(key_file))
    monkeypatch.delenv("AI_MEMORY_SECRETS_KEY", raising=False)
    key_file.write_text("wrapping-key-for-tests\n")
    key_file.chmod(0o600)
    return secret_store.SecretStore.open(database, "wrapping-key-for-tests")


def _catalog_kind(kind: str) -> dict[str, Any]:
    return {item["kind"]: item for item in secret_store.catalog()["kinds"]}[kind]


def test_app_saves_and_exports_the_ip_lists(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    store = _store(monkeypatch, tmp_path)
    try:
        store.save(
            "app",
            "default",
            {"ip_allowlist": "10.0.0.0/8", "ip_denylist": "10.1.2.3/32"},
            {},
            select=True,
        )
        public, _secret = store.get_selected("app")
        env = store.export_environ()
    finally:
        store.close()

    assert public["ip_allowlist"] == "10.0.0.0/8"
    assert public["ip_denylist"] == "10.1.2.3/32"
    assert env["AI_MEMORY_IP_ALLOWLIST"] == "10.0.0.0/8"
    assert env["AI_MEMORY_IP_DENYLIST"] == "10.1.2.3/32"


def test_saved_networks_are_normalised_before_they_are_stored(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    store = _store(monkeypatch, tmp_path)
    try:
        store.save(
            "app",
            "default",
            {"ip_allowlist": " 10.0.0.0/8 , 192.168.0.0/16 ", "ip_denylist": "10.1.2.3"},
            {},
            select=True,
        )
        public, _secret = store.get_selected("app")
        env = store.export_environ()
    finally:
        store.close()

    assert public["ip_allowlist"] == "10.0.0.0/8,192.168.0.0/16"
    assert public["ip_denylist"] == "10.1.2.3/32"
    assert env["AI_MEMORY_IP_ALLOWLIST"] == "10.0.0.0/8,192.168.0.0/16"
    assert env["AI_MEMORY_IP_DENYLIST"] == "10.1.2.3/32"


def test_app_refuses_a_malformed_network_and_names_the_setting(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    store = _store(monkeypatch, tmp_path)
    try:
        with pytest.raises(secret_store.SecretError, match="AI_MEMORY_IP_ALLOWLIST"):
            store.save("app", "default", {"ip_allowlist": "not-an-ip"}, {}, select=True)
        with pytest.raises(secret_store.SecretError, match="AI_MEMORY_IP_DENYLIST"):
            store.save("app", "default", {"ip_denylist": "not-an-ip"}, {}, select=True)
        assert store.get_selected("app") is None
    finally:
        store.close()


def test_loopback_stays_reachable_under_an_allow_list() -> None:
    gate = IPFilterMiddleware(
        lambda scope, receive, send: None, allow="10.0.0.0/8", deny="10.1.2.3/32"
    )

    # 白名单不包含回环，但回环仍放行，否则本机改错名单就再也进不来。
    loopback = ipaddress.ip_address("127.0.0.1")
    assert not any(loopback in network for network in gate.allow)
    assert gate.blocked_reason("127.0.0.1") is None
    assert gate.blocked_reason("::1") is None
    # The rest of the filter still applies.
    assert gate.blocked_reason("10.1.2.4") is None
    assert gate.blocked_reason("10.1.2.3") == "ip_denied"
    assert gate.blocked_reason("203.0.113.9") == "ip_not_allowed"


def test_an_explicit_deny_entry_blocks_loopback() -> None:
    gate = IPFilterMiddleware(lambda scope, receive, send: None, deny="127.0.0.1/32")

    assert gate.blocked_reason("127.0.0.1") == "ip_denied"
    assert gate.blocked_reason("127.0.0.2") is None


def test_replace_swaps_networks_and_bad_input_keeps_the_old_lists() -> None:
    gate = IPFilterMiddleware(lambda scope, receive, send: None, allow="10.0.0.0/8")
    assert gate.blocked_reason("10.1.2.3") is None

    gate.replace("192.0.2.0/24", "")
    assert gate.blocked_reason("10.1.2.3") == "ip_not_allowed"
    assert gate.blocked_reason("192.0.2.5") is None

    with pytest.raises(ValueError):
        gate.replace("not-an-ip", "")
    # The refused argument left the previous lists in place.
    assert gate.blocked_reason("192.0.2.5") is None
    assert gate.blocked_reason("10.1.2.3") == "ip_not_allowed"


def test_alert_profile_exports_the_url_the_threshold_and_the_secret(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    store = _store(monkeypatch, tmp_path)
    try:
        store.save(
            "alert",
            "default",
            {"webhook_url": "https://alerts.example/hook", "search_ms": 1000},
            {"webhook_secret": "alert-signing-secret"},
            select=True,
        )
        env = store.export_environ()
        listed = store.list_public("alert")
    finally:
        store.close()

    assert env["AI_MEMORY_ALERT_WEBHOOK_URL"] == "https://alerts.example/hook"
    assert env["AI_MEMORY_ALERT_SEARCH_MS"] == "1000"
    assert env["AI_MEMORY_ALERT_WEBHOOK_SECRET"] == "alert-signing-secret"
    assert listed[0]["public"]["webhook_url"] == "https://alerts.example/hook"
    assert "alert-signing-secret" not in str(listed[0]["public"])

    # catalog() 给页面的是同样的公开视图，签名密钥不能混进去。
    catalog = _catalog_kind("alert")
    for row in catalog["profiles"]:
        assert "alert-signing-secret" not in str(row["public"])
    assert {field["name"] for field in catalog["public_fields"]} >= {"webhook_url", "search_ms"}


def test_alert_refuses_a_webhook_that_is_not_http(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    store = _store(monkeypatch, tmp_path)
    try:
        with pytest.raises(secret_store.SecretError):
            store.save(
                "alert",
                "default",
                {"webhook_url": "ftp://alerts.example/hook"},
                {},
                select=True,
            )
        assert store.get_selected("alert") is None
    finally:
        store.close()


def _alerter_without_a_thread(url: str) -> metrics._Alerter:
    """An _Alerter with no worker thread: submit() queues, nothing is POSTed."""
    alerter = object.__new__(metrics._Alerter)
    alerter._url = url
    alerter.display_url = "https://alerts.example"
    alerter._secret = b""
    alerter._queue = queue.Queue(maxsize=32)
    alerter._next = {}
    alerter._cooldown = 900.0
    alerter.search_ms = 5000
    alerter.abstain_min = 20
    alerter.abstain_ratio = 0.5
    alerter.queue_depth = 100
    return alerter


def test_metrics_reload_applies_search_ms_and_an_empty_url_mutes_submits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    alerter = _alerter_without_a_thread("https://alerts.example/hook")
    monkeypatch.setattr(metrics, "_alerter", alerter)
    monkeypatch.setenv("AI_MEMORY_ALERT_WEBHOOK_URL", "https://alerts.example/hook")
    monkeypatch.setenv("AI_MEMORY_ALERT_SEARCH_MS", "1000")

    assert metrics.reload() == "https://alerts.example"
    assert alerter.search_ms == 1000
    # Same object: reload reconfigured the running alerter instead of starting one.
    assert metrics._alerter is alerter

    monkeypatch.setenv("AI_MEMORY_ALERT_WEBHOOK_URL", "")
    assert metrics.reload() == ""
    assert alerter._url == ""
    alerter.submit("search_slow", severity="warning", value=9999, threshold=1000)
    assert alerter._queue.empty()


def test_audit_profile_exports_the_url_and_the_secret(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    store = _store(monkeypatch, tmp_path)
    try:
        store.save(
            "audit",
            "default",
            {"webhook_url": "https://audit.example/events"},
            {"webhook_secret": "audit-signing-secret"},
            select=True,
        )
        env = store.export_environ()
    finally:
        store.close()

    assert env["AI_MEMORY_AUDIT_WEBHOOK_URL"] == "https://audit.example/events"
    assert env["AI_MEMORY_AUDIT_WEBHOOK_SECRET"] == "audit-signing-secret"


class _FakeWebhook:
    """Stands in for AuditWebhook: records the sink calls, opens no socket."""

    def __init__(self, url: str, *, secret: str = "") -> None:
        self.url = url
        self.secret = secret
        self.display_url = "https://audit.example"
        self.events: list[dict[str, Any]] = []
        self.closed = False

    def submit(self, event: Any) -> bool:
        self.events.append(dict(event))
        return True

    def close(self, timeout: float = 2.0) -> None:
        del timeout
        self.closed = True


def test_reload_audit_webhook_moves_the_sink_and_clears_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    opened: list[_FakeWebhook] = []

    def open_webhook(url: str, *, secret: str = "") -> _FakeWebhook | None:
        if not url.strip():
            return None
        webhook = _FakeWebhook(url.strip(), secret=secret.strip())
        opened.append(webhook)
        return webhook

    monkeypatch.setattr(rt.audit_webhook_lib, "open_webhook", open_webhook)
    previous = _FakeWebhook("https://old-audit.example")
    monkeypatch.setattr(rt, "AUDIT_WEBHOOK", previous)
    monkeypatch.setattr(rt.ACTIVITY, "sink", previous.submit)

    monkeypatch.setenv("AI_MEMORY_AUDIT_WEBHOOK_URL", "https://audit.example/events")
    monkeypatch.setenv("AI_MEMORY_AUDIT_WEBHOOK_SECRET", "audit-signing-secret")

    assert rt.reload_audit_webhook() == "https://audit.example"
    installed = opened[-1]
    assert installed.secret == "audit-signing-secret"
    assert rt.AUDIT_WEBHOOK is installed
    assert rt.ACTIVITY.sink == installed.submit
    assert previous.closed is True

    monkeypatch.setenv("AI_MEMORY_AUDIT_WEBHOOK_URL", "")
    monkeypatch.setenv("AI_MEMORY_AUDIT_WEBHOOK_SECRET", "")

    assert rt.reload_audit_webhook() == ""
    assert rt.AUDIT_WEBHOOK is None
    assert rt.ACTIVITY.sink is None
    assert installed.closed is True


def test_token_rotation_keeps_the_previous_token_for_the_grace_window(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    store = _store(monkeypatch, tmp_path)
    try:
        store.save("access", "default", {}, {"token": "old-token"}, select=True)
        before = datetime.now(UTC)
        store.save(
            "access",
            "default",
            {"grace_hours": 2},
            {"token": "new-token"},
            select=True,
        )
        after = datetime.now(UTC)
        public, secret = store.get_selected("access")
    finally:
        store.close()

    assert secret["token"] == "new-token"
    assert secret["previous_token"] == "old-token"
    until = datetime.fromisoformat(public["previous_until"])
    assert before + timedelta(hours=2) - timedelta(seconds=5) <= until
    assert until <= after + timedelta(hours=2) + timedelta(seconds=5)

    # 旧令牌存在隐藏字段里：页面拿得到截止时间，拿不到令牌本身。
    access = _catalog_kind("access")
    assert "previous_token" not in {field["name"] for field in access["secret_fields"]}
    assert "previous_until" in {field["name"] for field in access["public_fields"]}


def test_resaving_the_same_token_keeps_the_previous_deadline(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    store = _store(monkeypatch, tmp_path)
    try:
        store.save("access", "default", {}, {"token": "old-token"}, select=True)
        store.save("access", "default", {"grace_hours": 2}, {"token": "new-token"}, select=True)
        first_public, _ = store.get_selected("access")

        store.save("access", "default", {}, {"token": "new-token"}, select=True)
        second_public, second_secret = store.get_selected("access")
    finally:
        store.close()

    assert second_secret["previous_token"] == "old-token"
    assert second_public["previous_until"] == first_public["previous_until"]


def test_rotation_without_grace_hours_uses_a_day(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    store = _store(monkeypatch, tmp_path)
    try:
        store.save("access", "default", {}, {"token": "old-token"}, select=True)
        before = datetime.now(UTC)
        store.save("access", "default", {}, {"token": "new-token"}, select=True)
        after = datetime.now(UTC)
        public, secret = store.get_selected("access")
    finally:
        store.close()

    assert public["grace_hours"] == 24
    assert secret["previous_token"] == "old-token"
    until = datetime.fromisoformat(public["previous_until"])
    assert before + timedelta(hours=24) - timedelta(seconds=5) <= until
    assert until <= after + timedelta(hours=24) + timedelta(seconds=5)


def test_access_profile_exports_the_rotation_environ(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    store = _store(monkeypatch, tmp_path)
    try:
        store.save("access", "default", {}, {"token": "old-token"}, select=True)
        store.save("access", "default", {"grace_hours": 2}, {"token": "new-token"}, select=True)
        env = store.export_environ()
        public, _secret = store.get_selected("access")
    finally:
        store.close()

    assert env["AI_MEMORY_ACCESS_TOKEN"] == "new-token"
    assert env["AI_MEMORY_PREVIOUS_TOKEN"] == "old-token"
    assert env["AI_MEMORY_PREVIOUS_TOKEN_UNTIL"] == public["previous_until"]
