"""Coverage for the MCP tools in `app.ai_memory_mcp` — 导出与导入.

Split from `tests/test_ai_memory_mcp.py`; see sibling `test_ai_memory_*.py` modules.
"""

from __future__ import annotations

import gzip
import json
import sys
from dataclasses import replace
from types import SimpleNamespace
from typing import Any

import pytest

from app import ai_memory_background, ai_memory_mcp, ai_memory_runtime, backup_history
from tests.fakes import World, _patch_hub

# --- export / import -------------------------------------------------------


def test_export_writes_payloads_without_vectors(
    world: World, tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.add("p1", "qdrant listens on 6333", score=0.9, category="fact")
    _patch_hub(monkeypatch, "ROOT", tmp_path)

    result = ai_memory_mcp.memory_export("dump.json.gz")

    target = tmp_path / "data" / "exports" / "dump.json.gz"
    assert result["ok"] is True
    assert result["count"] == 1
    assert result["path"] == str(target)
    document = json.loads(gzip.decompress(target.read_bytes()).decode())
    assert document["collection"] == ai_memory_runtime.COLLECTION
    assert document["points"] == [{"id": "p1", "payload": world.points["p1"]}]
    assert "vector" not in document["points"][0]


def test_export_rejects_paths_outside_data_exports(
    world: World, tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_hub(monkeypatch, "ROOT", tmp_path)
    world.add("p1", "qdrant listens on 6333")

    absolute = ai_memory_mcp.memory_export(str(tmp_path / "dump.json.gz"))
    escaped = ai_memory_mcp.memory_export("../dump.json.gz")

    assert absolute["ok"] is False
    assert escaped["ok"] is False
    assert "data/exports" in absolute["error"]
    assert not (tmp_path / "dump.json.gz").exists()


def test_export_requires_qdrant(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_hub(monkeypatch, "QDRANT_CLIENT", None)
    assert ai_memory_mcp.memory_export()["error"] == "export requires Qdrant"


def test_import_creates_the_collection_and_reembeds(
    world: World, tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_hub(monkeypatch, "ROOT", tmp_path)
    source = tmp_path / "data" / "exports" / "dump.json.gz"
    source.parent.mkdir(parents=True)
    document = {
        "version": 1,
        "collection": "old",
        "points": [
            {"id": "a1", "payload": {"user_id": "global", "data": "first fact"}},
            {"id": "a2", "payload": {"user_id": "global", "data": "second fact"}},
        ],
    }
    source.write_bytes(gzip.compress(json.dumps(document).encode()))

    result = ai_memory_mcp.memory_import("dump.json.gz")

    assert result["ok"] is True
    assert result["imported"] == 2
    assert result["failed"] == 0
    assert world.qdrant.created == [ai_memory_runtime.COLLECTION]
    assert world.qdrant.payload_indexes == [
        "scope_id",
        "user_id",
        "hash",
        "norm_hash",
        "kind",
        "category",
        "tags",
        "workflow_review",
        "superseded_by",
        "expiration_date",
        "evolved_on",
    ]
    assert world.vectors["a1"] == [0.01] * ai_memory_runtime.EMBED_DIMS
    assert world.points["a1"]["data"] == "first fact"
    assert ("upsert", True) in world.waits


def test_import_rejects_a_missing_file(
    world: World, tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_hub(monkeypatch, "ROOT", tmp_path)
    result = ai_memory_mcp.memory_import("nope.json.gz")
    assert result["ok"] is False
    assert result["error"] == "export file not found"


def test_import_rejects_an_expanding_gzip(
    world: World, tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_hub(monkeypatch, "ROOT", tmp_path)
    monkeypatch.setattr(ai_memory_background, "MAX_EXPORT_BYTES", 64)
    source = tmp_path / "data" / "exports" / "bomb.json.gz"
    source.parent.mkdir(parents=True)
    inflated = b'{"points":[{"id":"a","payload":{"data":"' + b"x" * 200 + b'"}}]}'
    source.write_bytes(gzip.compress(inflated))

    result = ai_memory_mcp.memory_import("bomb.json.gz")

    assert result["ok"] is False
    assert "too" in result["error"]


def test_restore_replays_the_graph_snapshot(world: World, monkeypatch, tmp_path) -> None:
    blob = ai_memory_mcp.backup_lib.build_archive(
        [],
        None,
        created_at="2026-11-29T00:00:00+00:00",
        graph={"nodes": [{"labels": ["Memory"], "props": {"id": "m1"}}], "relationships": []},
    )
    (tmp_path / "ai-memory-20261129T000000Z.tar.gz").write_bytes(blob)
    _patch_hub(
        monkeypatch,
        "BACKUP",
        replace(ai_memory_runtime.BACKUP, directory=str(tmp_path), target=""),
    )

    result = ai_memory_mcp.memory_restore()

    assert result["ok"] is True
    assert result["graph_nodes"] == 1
    assert result["graph_relationships"] == 0
    assert world.graph.restored[0]["nodes"][0]["props"]["id"] == "m1"


def test_backup_seals_the_archive_when_a_key_is_set(
    world: World, tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.add("p1", "qdrant listens on 6333")
    _patch_hub(
        monkeypatch,
        "BACKUP",
        replace(ai_memory_runtime.BACKUP, directory=str(tmp_path), target="", key="backup-secret"),
    )
    _patch_hub(monkeypatch, "BACKUP_STATE", tmp_path / "backup-state.json")
    _patch_hub(monkeypatch, "BACKUP_HISTORY_DB", tmp_path / "ai-memory.sqlite")

    result = ai_memory_mcp.memory_backup()

    assert result["ok"] is True
    raw = next(tmp_path.glob("*.tar.gz")).read_bytes()
    assert not raw.startswith(b"\x1f\x8b")
    memories = ai_memory_mcp.backup_lib.archive_memories(raw, key="backup-secret")
    assert memories[0]["payload"]["data"] == "qdrant listens on 6333"


def test_restore_with_the_wrong_key_writes_nothing(world: World, monkeypatch, tmp_path) -> None:
    plain = ai_memory_mcp.backup_lib.build_archive(
        [{"id": "m1", "payload": {"data": "用中文回复"}}],
        None,
        created_at="2026-11-29T00:00:00+00:00",
        graph={"nodes": [{"labels": ["Memory"], "props": {"id": "m1"}}], "relationships": []},
    )
    sealed = ai_memory_mcp.backup_lib.seal_archive(plain, "right-secret")
    (tmp_path / "ai-memory-20261129T000000Z.tar.gz").write_bytes(sealed)
    _patch_hub(
        monkeypatch,
        "BACKUP",
        replace(ai_memory_runtime.BACKUP, directory=str(tmp_path), target="", key="wrong-secret"),
    )

    result = ai_memory_mcp.memory_restore()

    assert result["ok"] is False
    assert "wrong" in result["error"]
    assert world.graph.restored == []
    assert world.points == {}


def test_remote_backup_without_a_key_writes_nothing(
    world: World, tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.add("p1", "qdrant listens on 6333")
    _patch_hub(
        monkeypatch,
        "BACKUP",
        replace(
            ai_memory_runtime.BACKUP,
            directory=str(tmp_path),
            target="s3",
            s3_endpoint="https://s3.example",
            s3_bucket="mem",
            s3_access_key="ak",
            s3_secret_key="sk",
            key="",
        ),
    )
    _patch_hub(monkeypatch, "BACKUP_HISTORY_DB", tmp_path / "ai-memory.sqlite")

    result = ai_memory_mcp.memory_backup()

    assert result["ok"] is False
    assert "AI_MEMORY_BACKUP_KEY" in result["error"]
    assert list(tmp_path.glob("*.tar.gz")) == []
    rows = backup_history.listing(tmp_path / "ai-memory.sqlite")["records"]
    assert rows[0]["ok"] is False
    assert "AI_MEMORY_BACKUP_KEY" in rows[0]["error"]


def test_backup_scroll_does_not_hold_the_write_lock(
    world: World, tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.add("p1", "qdrant listens on 6333")
    _patch_hub(
        monkeypatch,
        "BACKUP",
        replace(ai_memory_runtime.BACKUP, directory=str(tmp_path), target=""),
    )
    _patch_hub(monkeypatch, "BACKUP_STATE", tmp_path / "backup-state.json")
    _patch_hub(monkeypatch, "BACKUP_HISTORY_DB", tmp_path / "ai-memory.sqlite")
    original = ai_memory_runtime._scroll_collection

    def scroll_while_unlocked() -> list[Any]:
        assert ai_memory_runtime.WRITE_LOCK.acquire(timeout=0)
        ai_memory_runtime.WRITE_LOCK.release()
        return original()

    monkeypatch.setattr(ai_memory_runtime, "_scroll_collection", scroll_while_unlocked)

    result = ai_memory_mcp.memory_backup()

    assert result["ok"] is True
    assert result["count"] == 1


def test_memory_backup_writes_history(
    world: World, tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.add("p1", "qdrant listens on 6333")
    _patch_hub(
        monkeypatch,
        "BACKUP",
        replace(ai_memory_runtime.BACKUP, directory=str(tmp_path), target=""),
    )
    _patch_hub(monkeypatch, "BACKUP_STATE", tmp_path / "backup-state.json")
    database = tmp_path / "ai-memory.sqlite"
    _patch_hub(monkeypatch, "BACKUP_HISTORY_DB", database)

    result = ai_memory_mcp.memory_backup()

    assert result["ok"] is True
    listing = backup_history.listing(database)
    assert listing["pagination"]["total"] == 1
    row = listing["records"][0]
    assert row["ok"] is True
    assert row["reason"] == "manual"
    assert row["name"] == result["name"]
    assert row["count"] == 1
    detail = backup_history.detail(database, row["id"])
    assert detail is not None
    assert detail["local"] == result["local"]


def test_redis_distill_queue_sets_a_socket_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    recorded: dict[str, Any] = {}

    class FakeRedis:
        @staticmethod
        def from_url(url: str, **kwargs: Any) -> FakeRedis:
            recorded["url"] = url
            recorded.update(kwargs)
            return FakeRedis()

        def ping(self) -> bool:
            return True

    monkeypatch.setitem(sys.modules, "redis", SimpleNamespace(Redis=FakeRedis))
    monkeypatch.setenv("AI_MEMORY_DISTILL_BACKEND", "redis")
    monkeypatch.setenv("AI_MEMORY_REDIS_URL", "redis://127.0.0.1:6379/0")
    previous = ai_memory_runtime._DISTILL_QUEUE
    try:
        ai_memory_background._configure_distill_queue()
    finally:
        ai_memory_runtime._DISTILL_QUEUE = previous

    assert recorded["socket_connect_timeout"] == 2
    assert recorded["socket_timeout"] == ai_memory_background._REDIS_SOCKET_TIMEOUT
    assert recorded["socket_timeout"] > 20


def test_nats_distill_queue_reads_the_startup_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorded: dict[str, Any] = {}

    class FakeNats:
        def publish(self, payload: bytes) -> bool:
            del payload
            return True

        def fetch(self, timeout: float) -> bytes | None:
            del timeout
            return None

        def depth(self) -> int:
            return 0

    def fake_connect(url: str, **kwargs: Any) -> FakeNats:
        recorded["url"] = url
        recorded.update(kwargs)
        return FakeNats()

    monkeypatch.setattr("app.distill_nats.connect", fake_connect)
    monkeypatch.setenv("AI_MEMORY_DISTILL_BACKEND", "nats")
    monkeypatch.setenv("AI_MEMORY_NATS_URL", "nats://ai-memory:secret@127.0.0.1:4222")
    monkeypatch.setenv("AI_MEMORY_NATS_STREAM", "stream-a")
    monkeypatch.setenv("AI_MEMORY_NATS_SUBJECT", "ai-memory.subject")
    monkeypatch.setenv("AI_MEMORY_NATS_DURABLE", "durable-a")
    previous = ai_memory_runtime._DISTILL_QUEUE
    try:
        ai_memory_background._configure_distill_queue()
        assert ai_memory_runtime._DISTILL_QUEUE.name == "nats"
    finally:
        ai_memory_runtime._DISTILL_QUEUE = previous

    assert recorded["url"] == "nats://ai-memory:secret@127.0.0.1:4222"
    assert recorded["stream"] == "stream-a"
    assert recorded["subject"] == "ai-memory.subject"
    assert recorded["durable"] == "durable-a"
    assert recorded["request_timeout"] == ai_memory_background._REDIS_SOCKET_TIMEOUT
    assert recorded["request_timeout"] > 20
    assert recorded["max_msgs"] == 256


def test_add_kind_fact_is_not_queued_but_an_episode_is(world: World) -> None:
    fact = ai_memory_mcp.memory_add("Qdrant 现在走局域网，不再走 外部代理", kind="fact")
    episode = ai_memory_mcp.memory_add("备份文件统一放到 服务器 共享存储上面")

    assert fact["ok"] is True
    assert episode["ok"] is True
    assert world.distilled == [("global", episode["ids"][0])]


def test_backfill_skips_a_workflow_and_takes_the_plain_episode(world: World) -> None:
    world.add(
        "wf",
        "部署：先 rsync，再 uv sync，最后 systemctl restart",
        kind="episode",
        category="workflow",
    )
    world.add("ep", "Qdrant 现在走局域网，不再走 外部代理", kind="episode")

    assert not ai_memory_background._is_distill_episode(world.points["wf"])
    assert ai_memory_background._backfill_ids(10) == [("global", "ep")]


def test_distill_group_stamps_non_episode_points_without_calling_the_model(
    world: World,
) -> None:
    world.add(
        "wf",
        "部署：先 rsync，再 uv sync，最后 systemctl restart",
        kind="episode",
        category="workflow",
    )
    world.add("doc", "文档里的一段说明文字", kind="episode", source="document")
    world.add("priv", "工资是月结", kind="episode", sensitivity="private")
    world.add(
        "old",
        "旧的部署说明",
        kind="episode",
        superseded_by="new",
        invalid_at="2020-01-01T00:00:00+00:00",
    )
    world.add("fact", "Qdrant 现在走局域网", kind="fact", source="distilled_fact")
    world.memory.llm.responses = ["FACT fact 不应该被抽出来"]

    counts = ai_memory_mcp._distill_group("global", ["wf", "doc", "priv", "old", "fact"])

    assert counts == {"facts": 0, "links": 0, "promoted": 0}
    assert world.memory.llm.calls == []
    for memory_id in ("wf", "doc", "priv", "old"):
        assert world.points[memory_id]["distilled_on"]
    assert "distilled_on" not in world.points["fact"]
