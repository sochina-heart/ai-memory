"""Coverage for the MCP tools in `app.ai_memory_mcp` — 备份调度.

Split from `tests/test_ai_memory_mcp.py`; see sibling `test_ai_memory_*.py` modules.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from app import ai_memory_background, ai_memory_mcp, ai_memory_runtime, http_limits, policy
from tests.fakes import World, _patch_hub

NOW = datetime(2026, 11, 29, 21, 30, tzinfo=UTC)

SLOT = datetime(2026, 11, 30, 1, 0, tzinfo=UTC)


class _StopAfterOneWait:
    def __init__(self) -> None:
        self.delays: list[float] = []

    def wait(self, delay: float) -> bool:
        self.delays.append(delay)
        return True


# --- backup schedule -------------------------------------------------------


def test_backup_action_is_first_run_without_state() -> None:
    assert ai_memory_mcp.next_backup_action(NOW, None, SLOT, False) == "first"


def test_backup_action_runs_daily_at_the_slot() -> None:
    assert ai_memory_mcp.next_backup_action(NOW, NOW - timedelta(hours=5), NOW, False) == "daily"


def test_backup_action_catches_up_after_24_hours() -> None:
    assert (
        ai_memory_mcp.next_backup_action(NOW, NOW - timedelta(hours=25), SLOT, False) == "catch-up"
    )


def test_backup_action_does_not_retry_a_skipped_catch_up() -> None:
    assert ai_memory_mcp.next_backup_action(NOW, NOW - timedelta(hours=25), SLOT, True) == "idle"


def test_backup_action_is_idle_before_24_hours() -> None:
    assert ai_memory_mcp.next_backup_action(NOW, NOW - timedelta(hours=23), SLOT, False) == "idle"


def test_backup_action_overdue_beats_everything() -> None:
    last = NOW - timedelta(hours=49)
    assert ai_memory_mcp.next_backup_action(NOW, last, NOW, False) == "overdue"
    assert ai_memory_mcp.next_backup_action(NOW, last, SLOT, True) == "overdue"


def test_backup_loop_exits_when_nothing_is_scheduled(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_hub(monkeypatch, "BACKUP_AT", None)
    _patch_hub(monkeypatch, "BACKUP", replace(ai_memory_runtime.BACKUP, interval=0))
    ai_memory_mcp._backup_loop()  # returns at once; a regression would spin here forever


def test_backup_loop_skips_catch_up_when_load_is_high(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_hub(monkeypatch, "BACKUP_AT", (1, 0))
    _patch_hub(monkeypatch, "_BACKUP_STOP", _StopAfterOneWait())
    _patch_hub(monkeypatch, "_last_backup_at", lambda: datetime.now(UTC) - timedelta(hours=25))
    _patch_hub(monkeypatch, "_next_slot", lambda now: now + timedelta(hours=3))
    monkeypatch.setattr(ai_memory_mcp.resources, "load_allows", lambda *args, **kwargs: False)
    ran: list[str] = []
    _patch_hub(monkeypatch, "_scheduled_backup", lambda reason: ran.append(reason) or True)

    ai_memory_mcp._backup_loop()

    assert ran == []


def test_backup_loop_runs_the_daily_slot_without_probing_load(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_hub(monkeypatch, "BACKUP_AT", (1, 0))
    _patch_hub(monkeypatch, "_BACKUP_STOP", _StopAfterOneWait())
    _patch_hub(monkeypatch, "_last_backup_at", lambda: datetime.now(UTC) - timedelta(hours=5))
    _patch_hub(monkeypatch, "_next_slot", lambda now: now - timedelta(seconds=1))
    probes: list[float] = []
    monkeypatch.setattr(
        ai_memory_mcp.resources, "load_allows", lambda *args, **kwargs: probes.append(1.0) or False
    )
    ran: list[str] = []
    _patch_hub(monkeypatch, "_scheduled_backup", lambda reason: ran.append(reason) or True)

    ai_memory_mcp._backup_loop()

    assert ran == ["daily"]
    assert probes == []


def test_backup_loop_waits_retry_window_after_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stopper = _StopAfterOneWait()
    _patch_hub(monkeypatch, "BACKUP_AT", (1, 0))
    _patch_hub(monkeypatch, "BACKUP_RETRY", 900.0)
    _patch_hub(monkeypatch, "BACKUP_TICK", 300.0)
    _patch_hub(monkeypatch, "_BACKUP_STOP", stopper)
    _patch_hub(monkeypatch, "_last_backup_at", lambda: datetime.now(UTC) - timedelta(hours=5))
    _patch_hub(monkeypatch, "_next_slot", lambda now: now - timedelta(seconds=1))
    _patch_hub(monkeypatch, "_scheduled_backup", lambda reason: False)

    ai_memory_mcp._backup_loop()

    assert stopper.delays
    assert min(stopper.delays) >= 60.0
    assert 1.0 not in stopper.delays


def test_backup_loop_advances_slot_after_overdue_success(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stopper = _StopAfterOneWait()
    slots: list[datetime] = []
    ran: list[str] = []

    def next_slot(now: datetime) -> datetime:
        slot = now + timedelta(hours=20)
        slots.append(slot)
        return slot

    _patch_hub(monkeypatch, "BACKUP_AT", (1, 0))
    _patch_hub(monkeypatch, "BACKUP_TICK", 300.0)
    _patch_hub(monkeypatch, "_BACKUP_STOP", stopper)
    _patch_hub(monkeypatch, "_last_backup_at", lambda: datetime.now(UTC) - timedelta(hours=49))
    _patch_hub(monkeypatch, "_next_slot", next_slot)
    _patch_hub(monkeypatch, "_scheduled_backup", lambda reason: ran.append(reason) or True)

    ai_memory_mcp._backup_loop()

    assert ran == ["overdue"]
    assert slots  # success path always advances the daily slot
    assert stopper.delays[0] > 1.0


def test_build_asgi_app_refuses_start_when_transport_security_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def streamable_http_app(
        *,
        stateless_http: bool = True,
        transport_security: object = None,
    ) -> str:
        del stateless_http, transport_security
        raise TypeError("sdk rejected kwargs")

    monkeypatch.setattr(
        ai_memory_background,
        "mcp",
        SimpleNamespace(streamable_http_app=streamable_http_app, settings=None),
    )
    monkeypatch.setattr(ai_memory_background, "_mcp_transport_security", lambda: object())

    with pytest.raises(RuntimeError, match="transport_security"):
        ai_memory_background._build_asgi_app()


def test_build_asgi_app_no_unbound_local_when_stateless_kw_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[dict[str, object]] = []

    def streamable_http_app() -> dict[str, bool]:
        seen.append({})
        return {"inner": True}

    monkeypatch.setattr(
        ai_memory_background,
        "mcp",
        SimpleNamespace(streamable_http_app=streamable_http_app, settings=None),
    )
    monkeypatch.setattr(ai_memory_background, "_mcp_transport_security", lambda: None)

    app = ai_memory_background._build_asgi_app()

    assert seen == [{}]
    assert app is not None


def test_build_asgi_app_wraps_ip_filter_when_configured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        ai_memory_background,
        "mcp",
        SimpleNamespace(streamable_http_app=lambda: {"inner": True}, settings=None),
    )
    monkeypatch.setattr(ai_memory_background, "_mcp_transport_security", lambda: None)
    monkeypatch.setattr(ai_memory_runtime, "IP_ALLOWLIST", "10.0.0.0/8")
    monkeypatch.setattr(ai_memory_runtime, "IP_DENYLIST", "")

    app = ai_memory_background._build_asgi_app()

    assert isinstance(app, http_limits.IPFilterMiddleware)
    assert app.blocked_reason("10.1.2.3") is None
    assert app.blocked_reason("203.0.113.9") == "ip_not_allowed"


def test_mcp_transport_security_defaults_exclude_hardcoded_public_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_hub(monkeypatch, "HOST", "192.0.2.10")
    _patch_hub(monkeypatch, "PORT", 8765)
    monkeypatch.delenv("AI_MEMORY_ALLOWED_HOSTS", raising=False)
    monkeypatch.delenv("AI_MEMORY_ALLOWED_ORIGINS", raising=False)
    monkeypatch.setattr(ai_memory_background.socket, "gethostname", lambda: "Z423-BADK")

    security = ai_memory_background._mcp_transport_security()

    assert security is not None
    assert "192.0.2.10:8765" in security.allowed_hosts
    assert "Z423-BADK:8765" in security.allowed_hosts
    assert "203.0.113.9:443" not in security.allowed_hosts
    assert any(origin.startswith("https://") for origin in security.allowed_origins)
    assert any(origin.startswith("http://") for origin in security.allowed_origins)


def test_migrate_does_not_fold_against_hidden_target(world: World) -> None:
    source = policy.project_user_id("old-project")
    target = policy.project_user_id("new-project")
    world.add(
        "dup-hidden",
        "same text",
        user_id=target,
        superseded_by="newer",
        invalid_at="2026-01-01T00:00:00+00:00",
    )
    world.add("active", "same text", user_id=source)

    result = ai_memory_mcp.memory_migrate_project("old-project", "new-project")

    assert result["ok"] is True
    assert result["folded"] == 0
    assert result["moved"] == 1
    assert "active" in world.points
    assert world.points["active"]["scope_id"] == target
