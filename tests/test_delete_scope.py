"""按项目删除：连带缓存、图边和内存队列；不碰备份和嵌入缓存。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from app import ai_memory_background, ai_memory_write, dashboard, policy
from app import ai_memory_runtime as rt
from app.activity import ActivityLog
from tests.fakes import World

PROJECT = "aimemory"
USER = policy.project_user_id(PROJECT)
OTHER = policy.project_user_id("otherproject")


@pytest.fixture()
def scope(monkeypatch: pytest.MonkeyPatch) -> None:
    ref = policy.ProjectRef(key=PROJECT, label=PROJECT, kind="name")

    def resolve(value: str | None) -> tuple[policy.ProjectRef | None, str | None]:
        if value == PROJECT:
            return ref, None
        return None, None

    monkeypatch.setattr(policy, "resolve_project", resolve)


def test_deletes_project_points_and_core_slot_but_not_other_project(
    scope: None, world: World
) -> None:
    world.add("m1", "普通记忆", user_id=USER, core=True)
    world.add("m2", "另一条", user_id=USER)
    world.add("other1", "另一个项目", user_id=OTHER)

    result = ai_memory_write.memory_delete_scope(PROJECT)

    assert result["ok"] is True
    assert result["count"] == 2
    assert result["project"] == PROJECT
    assert set(world.memory.delete_calls) == {"m1", "m2"}
    assert "m1" not in world.points
    assert "m2" not in world.points
    assert "other1" in world.points


def test_global_and_bad_project_delete_nothing(
    scope: None, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.add("m1", "普通记忆", user_id=USER)

    for value in ("", "global", None):
        result = ai_memory_write.memory_delete_scope(value)  # type: ignore[arg-type]
        assert result["ok"] is False
        assert result["error"] == "cannot delete global"
        assert result["count"] == 0
    assert world.memory.delete_calls == []

    monkeypatch.setattr(policy, "resolve_project", lambda value: (None, "bad project"))
    result = ai_memory_write.memory_delete_scope(PROJECT)
    assert result["error"] == "bad project"
    assert result["count"] == 0
    assert world.memory.delete_calls == []


def test_each_deleted_id_leaves_cache_and_reaches_graph(
    scope: None, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.add("m1", "a", user_id=USER)
    world.add("m2", "b", user_id=USER)
    removed: list[str] = []
    original_remove = rt.HYBRID_CACHE.remove
    monkeypatch.setattr(
        rt.HYBRID_CACHE,
        "remove",
        lambda memory_id: (removed.append(memory_id), original_remove(memory_id)),
    )

    result = ai_memory_write.memory_delete_scope(PROJECT)

    assert result["ok"] is True
    assert set(removed) == {"m1", "m2"}
    assert set(world.graph.deleted) == {"m1", "m2"}

    world.add("g1", "c", user_id=USER)
    world.add("g2", "d", user_id=USER)

    def broken_delete(memory_id: str) -> None:
        if memory_id == "g1":
            raise RuntimeError("graph is down")
        world.graph.deleted.append(memory_id)

    monkeypatch.setattr(world.graph, "delete", broken_delete)
    result = ai_memory_write.memory_delete_scope(PROJECT)
    assert result["ok"] is True
    assert result["count"] == 2
    assert "g1" not in world.points
    assert "g2" not in world.points


def test_qdrant_failure_stops_and_keeps_later_points(
    scope: None, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.add("m1", "a", user_id=USER)
    world.add("m2", "b", user_id=USER)
    world.add("m3", "c", user_id=USER)

    original_delete = world.memory.delete

    def failing_delete(*, memory_id: str) -> Any:
        if memory_id == "m2":
            raise RuntimeError("qdrant is down")
        return original_delete(memory_id=memory_id)

    monkeypatch.setattr(world.memory, "delete", failing_delete)

    result = ai_memory_write.memory_delete_scope(PROJECT)

    assert result["ok"] is False
    assert result["error"] == "delete failed"
    assert result["count"] == 1
    assert "m1" not in world.points
    assert "m2" in world.points
    assert "m3" in world.points


def test_embed_cache_clear_is_never_called(
    scope: None, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    class _Cache:
        def __init__(self) -> None:
            self.clears = 0

        def clear(self) -> None:
            self.clears += 1

    cache = _Cache()
    monkeypatch.setattr(rt, "EMBED_CACHE", cache)
    world.add("m1", "a", user_id=USER)

    result = ai_memory_write.memory_delete_scope(PROJECT)

    assert result["ok"] is True
    assert cache.clears == 0


def test_backup_files_are_untouched(
    scope: None, world: World, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    backups = tmp_path / "backups"
    backups.mkdir()
    snapshot = backups / "snapshot.json"
    snapshot.write_text("{}", encoding="utf-8")
    monkeypatch.setenv("AI_MEMORY_BACKUP_DIR", str(backups))
    world.add("m1", "普通记忆", user_id=USER)

    ai_memory_write.memory_delete_scope(PROJECT)

    assert snapshot.is_file()


def test_dashboard_response_has_no_memory_text(scope: None, world: World, tmp_path: Path) -> None:
    world.add("m1", "SENSITIVE_MEMORY_BODY", user_id=USER)

    status, payload = dashboard.handle(
        "POST",
        "/dashboard/tools/memory_delete_scope",
        {},
        {"project": PROJECT},
        journal=ActivityLog(tmp_path, enabled=False),
    )

    assert status == 200
    assert set(payload) <= {"ok", "count", "error", "project", "elapsed_ms"}
    assert payload["ok"] is True
    assert "error" not in payload
    assert "SENSITIVE_MEMORY_BODY" not in repr(payload)


def test_memory_queue_discards_ids_but_external_queue_is_untouched(
    scope: None, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    class _Queue:
        def __init__(self, name: str) -> None:
            self.name = name
            self.discarded: list[str] | None = None
            self.cleared = 0

        def discard(self, ids: list[str]) -> None:
            self.discarded = list(ids)

        def clear(self) -> None:
            self.cleared += 1

    queue = _Queue("memory")
    monkeypatch.setattr(rt, "_DISTILL_QUEUE", queue)
    world.add("m1", "a", user_id=USER)
    world.add("m2", "b", user_id=USER)
    world.add("other", "c", user_id=OTHER)

    result = ai_memory_write.memory_delete_scope(PROJECT)

    assert result["ok"] is True
    assert set(queue.discarded or []) == {"m1", "m2"}
    assert queue.cleared == 0

    external = _Queue("nats")
    monkeypatch.setattr(rt, "_DISTILL_QUEUE", external)
    world.add("m3", "d", user_id=USER)
    result = ai_memory_write.memory_delete_scope(PROJECT)
    assert result["ok"] is True
    assert external.discarded is None
    assert external.cleared == 0


def test_distill_group_skips_an_already_deleted_id(scope: None, world: World) -> None:
    """载入不到的 id 直接跳过，后面的 id 照常处理，不重试也不抛错。"""
    world.add("gone", "已经删掉的原文", user_id=USER)
    world.add("alive", "还在队列里的原文", user_id=USER)
    world.points.pop("gone")

    counts = ai_memory_background._distill_group(USER, ["gone", "alive"])

    assert set(counts) == {"facts", "links", "promoted"}
    assert any(
        "还在队列里的原文" in " ".join(message["content"] for message in call)
        for call in world.memory.llm.calls
    )
