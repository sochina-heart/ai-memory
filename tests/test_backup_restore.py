"""四类单一恢复计划与统一恢复：预校验、顺序、回退与失败即停。"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest

from app import ai_memory_background as bg
from app import ai_memory_runtime as rt
from app import backup as backup_lib
from app import graphiti_backup, qdrant_backup, state_backup

NAMES = {
    "memory": "dev-20270101T040000Z.tar.gz",
    "qdrant": "dev-qdrant-20270101T040000Z.snapshot.gz",
    "state": "dev-state-20270101T040000Z.tar.gz",
    "graphiti": "dev-graphiti-20270101T040000Z.tar",
}


def _patch_restore_deps(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    events: list[str],
    *,
    stopped: bool = True,
    fail: str = "",
) -> dict[str, Any]:
    monkeypatch.setenv(
        "AI_MEMORY_BACKUP_RESTORE_SERVICE_STOPPED", "1" if stopped else ""
    )
    monkeypatch.setenv("AI_MEMORY_GRAPHITI_BACKUP_HOST", "dev.example")
    settings = backup_lib.load_settings(
        {"AI_MEMORY_BACKUP_PREFIX": "dev"},
        directory=str(tmp_path / "backups"),
    )
    monkeypatch.setattr(rt, "BACKUP", settings)
    monkeypatch.setattr(rt, "COLLECTION", "dev_collection")
    monkeypatch.setattr(bg, "_memory_restore_name", lambda name="": name or NAMES["memory"])
    monkeypatch.setattr(
        bg,
        "_qdrant_backup_config",
        lambda: qdrant_backup.QdrantBackupConfig(
            "http://127.0.0.1:9", "", "dev_collection"
        ),
    )
    monkeypatch.setattr(bg, "_graphiti_backup_store", lambda: None)
    monkeypatch.setattr(bg, "_state_backup_store", lambda: None)
    monkeypatch.setattr(bg, "_state_backup_paths", lambda: None)

    class _Store:
        def available(self) -> list[str]:
            return [] if fail == "no-qdrant" else [NAMES["qdrant"]]

    monkeypatch.setattr(bg, "_qdrant_backup_store", lambda: _Store())
    monkeypatch.setattr(
        bg,
        "schedule_state",
        type("S", (), {"record": staticmethod(lambda *a, **k: events.append("record"))})(),
    )

    def plan(kind: str, kwargs: dict[str, Any]) -> dict[str, Any]:
        confirm = bool(kwargs.get("confirm", False))
        target = fail.removesuffix("-apply")
        if target == kind and (confirm or not fail.endswith("-apply")):
            raise backup_lib.BackupError(f"test {kind} restore failed")
        if (
            kind in {"qdrant", "state"}
            and confirm
            and not (
                kwargs.get("service_stopped")
                or os.getenv("AI_MEMORY_BACKUP_RESTORE_SERVICE_STOPPED") == "1"
            )
        ):
            raise backup_lib.BackupError(
                f"{kind} restore requires the ai-memory service to be stopped"
            )
        events.append(f"{kind}:{'apply' if confirm else 'plan'}")
        return {
            "ok": True,
            "dry_run": not confirm,
            "kind": kind,
            "name": kwargs.get("name") or NAMES[kind],
            "service_stopped": kwargs.get("service_stopped"),
            "artifact": str(kwargs.get("artifact") or ""),
        }

    monkeypatch.setattr(
        qdrant_backup,
        "restore_snapshot_backup",
        lambda settings, config, store, **kw: plan("qdrant", kw),
    )
    monkeypatch.setattr(
        state_backup,
        "restore_state_backup",
        lambda settings, store, paths, **kw: plan("state", kw),
    )
    monkeypatch.setattr(
        graphiti_backup,
        "restore_graphiti_backup",
        lambda settings, store, config, **kw: plan("graphiti", kw),
    )
    monkeypatch.setattr(
        bg,
        "memory_restore",
        lambda name: {"ok": True, "name": name, "restored": 2},
    )
    return {"events": events, "settings": settings}


def test_single_restore_plans_all_four_kinds(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    events: list[str] = []
    _patch_restore_deps(monkeypatch, tmp_path, events)

    for kind in ("memory", "qdrant", "state", "graphiti"):
        result = bg.memory_backup_restore(kind, confirm=False)
        assert result["ok"] is True
        assert result["dry_run"] is True
        assert result["kind"] == kind
        assert result["name"] == NAMES[kind]
    assert events == ["qdrant:plan", "state:plan", "graphiti:plan"]

    unknown = bg.memory_backup_restore("unknown", confirm=False)
    assert unknown["ok"] is False
    assert "backup restore kind must be" in unknown["error"]


def test_single_restore_gate_and_apply_for_each_kind(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    events: list[str] = []
    _patch_restore_deps(monkeypatch, tmp_path, events, stopped=False)

    for kind in ("qdrant", "state"):
        blocked = bg.memory_backup_restore(kind, confirm=True)
        assert blocked["ok"] is False
        assert "ai-memory service to be stopped" in blocked["error"]
    assert events == []

    monkeypatch.setenv("AI_MEMORY_BACKUP_RESTORE_SERVICE_STOPPED", "1")
    for kind in ("memory", "qdrant", "state", "graphiti"):
        result = bg.memory_backup_restore(kind, confirm=True)
        assert result["ok"] is True
        assert result["dry_run"] is False
        assert result["name"] == NAMES[kind]
    assert "qdrant:apply" in events
    assert "state:apply" in events
    assert "graphiti:apply" in events


def test_unified_restore_stages_all_artifacts_before_any_write(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    events: list[str] = []
    deps = _patch_restore_deps(monkeypatch, tmp_path, events)
    staged: dict[str, dict[str, str]] = {}

    def fake_stage(steps, settings, root):
        del settings
        events.append("stage")
        for step in steps:
            kind = step["kind"]
            staged[kind] = {"artifact": str(root / kind / "plain"), "name": step["name"]}
        return staged

    monkeypatch.setattr(bg, "_stage_restore_artifacts", fake_stage)
    monkeypatch.setattr(bg, "_reload_restore_runtime", lambda: events.append("reload"))

    dry = bg.memory_backup_restore_all(confirm=False)
    assert dry["ok"] is True
    assert dry["dry_run"] is True
    assert [step["kind"] for step in dry["steps"]] == ["state", "qdrant", "graphiti"]
    assert events == ["state:plan", "qdrant:plan", "graphiti:plan"]

    events.clear()
    result = bg.memory_backup_restore_all(confirm=True)

    assert result["ok"] is True
    assert result["completed"] == ["state", "qdrant", "graphiti"]
    assert events == [
        "state:plan",
        "qdrant:plan",
        "graphiti:plan",
        "stage",
        "state:apply",
        "reload",
        "qdrant:apply",
        "graphiti:apply",
        "record",
    ]
    assert result["results"]["state"]["artifact"] == staged["state"]["artifact"]
    assert result["results"]["qdrant"]["artifact"] == staged["qdrant"]["artifact"]
    assert result["results"]["graphiti"]["artifact"] == staged["graphiti"]["artifact"]
    assert Path(deps["settings"].directory) in Path(result["staging"]).parents


def test_unified_restore_precheck_failure_writes_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    events: list[str] = []
    _patch_restore_deps(monkeypatch, tmp_path, events)

    def broken_stage(steps, settings, root):
        del steps, settings, root
        events.append("stage-failed")
        raise backup_lib.BackupError("checksum mismatch")

    monkeypatch.setattr(bg, "_stage_restore_artifacts", broken_stage)
    result = bg.memory_backup_restore_all(confirm=True)

    assert result["ok"] is False
    assert "checksum mismatch" in result["error"]
    assert not any(":apply" in event for event in events)


def test_unified_restore_uses_memory_fallback_when_qdrant_absent(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    events: list[str] = []
    _patch_restore_deps(monkeypatch, tmp_path, events, fail="no-qdrant")
    real_restore_one = bg._restore_one

    def selective_restore_one(kind, name="", *, confirm):
        if kind == "qdrant":
            raise backup_lib.BackupError("no qdrant backup artifact")
        return real_restore_one(kind, name, confirm=confirm)

    monkeypatch.setattr(bg, "_restore_one", selective_restore_one)
    monkeypatch.setattr(
        bg,
        "_stage_restore_artifacts",
        lambda steps, settings, root: {
            step["kind"]: {
                "artifact": str(root / step["kind"] / "plain"),
                "name": step["name"],
                "raw": b"test archive",
                "local": str(root / step["kind"] / step["name"]),
            }
            for step in steps
        },
    )
    monkeypatch.setattr(bg, "_reload_restore_runtime", lambda: events.append("reload"))
    monkeypatch.setattr(rt, "_open_qdrant", lambda: events.append("open-qdrant"))
    monkeypatch.setattr(
        bg,
        "_restore_memory_archive",
        lambda *a, **kw: events.append("memory-apply") or {"ok": True},
    )

    result = bg.memory_backup_restore_all(confirm=True)

    assert result["ok"] is True
    assert result["order"] == ["state", "qdrant", "memory-fallback", "graphiti"]
    assert result["steps"][1]["fallback_reason"] == "no qdrant backup artifact"
    assert result["completed"] == ["state", "memory", "graphiti"]
    assert "memory-apply" in events
    assert "qdrant:apply" not in events
    assert events.index("state:apply") < events.index("reload")
    assert events.index("reload") < events.index("open-qdrant")
    assert events.index("open-qdrant") < events.index("memory-apply")
    assert events.index("memory-apply") < events.index("graphiti:apply")


def test_unified_restore_stops_on_first_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    events: list[str] = []
    _patch_restore_deps(monkeypatch, tmp_path, events, fail="qdrant-apply")
    monkeypatch.setattr(
        bg,
        "_stage_restore_artifacts",
        lambda steps, settings, root: {
            step["kind"]: {
                "artifact": str(root / step["kind"] / "plain"),
                "name": step["name"],
                "raw": b"test archive",
                "local": str(root / step["kind"] / step["name"]),
            }
            for step in steps
        },
    )
    monkeypatch.setattr(bg, "_reload_restore_runtime", lambda: events.append("reload"))
    records: list[tuple[Any, ...]] = []
    monkeypatch.setattr(
        bg.schedule_state, "record", lambda *a, **kw: records.append((a, kw))
    )

    result = bg.memory_backup_restore_all(confirm=True)

    assert result["ok"] is False
    assert "unified restore stopped after state: test qdrant restore failed" in result["error"]
    assert "graphiti:apply" not in events
    assert records
    assert records[0][0][1].startswith("统一恢复停止：已完成 state")
    assert records[0][1]["ok"] is False


def test_unified_restore_requires_service_stopped(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    events: list[str] = []
    _patch_restore_deps(monkeypatch, tmp_path, events, stopped=False)
    monkeypatch.setattr(
        bg, "_stage_restore_artifacts", lambda *a, **kw: events.append("stage") or {}
    )

    result = bg.memory_backup_restore_all(confirm=True)

    assert result["ok"] is False
    assert "unified restore requires the ai-memory service to be stopped" in result["error"]
    assert "stage" not in events
    assert not any(":apply" in event for event in events)
