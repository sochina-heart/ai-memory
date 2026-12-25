"""记忆标签：归一化、写入、检索/列表过滤、更新、索引与接口透传。"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

from app import ai_memory_background, ai_memory_mcp, ai_memory_search, dashboard, policy
from app import ai_memory_runtime as rt
from tests.fakes import World

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("ai_memory_cli", ROOT / "cli" / "ai-memory.py")
assert _spec and _spec.loader
cli = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cli)

PROJECT = "ai-memory"


def _user() -> str:
    return policy.project_user_id(PROJECT)


def _seed(world: World) -> None:
    user = _user()
    world.add("p1", "deploy runbook alpha", user_id=user, score=0.9, tags=["ops", "deploy"])
    world.add("p2", "deploy runbook beta", user_id=user, score=0.88, tags=["ops"])
    world.add("p3", "deploy runbook gamma", user_id=user, score=0.86)


# --- 归一化 ----------------------------------------------------------------


def test_optional_tags_normalizes_input() -> None:
    assert rt._optional_tags("Ops") == (["ops"], None)
    assert rt._optional_tags(["A", " a ", ""]) == (["a"], None)
    assert rt._optional_tags(["ops", "deploy"]) == (["ops", "deploy"], None)
    assert rt._optional_tags([]) == (None, None)
    assert rt._optional_tags(None) == (None, None)


def test_optional_tags_rejects_bad_shapes() -> None:
    assert rt._optional_tags({"a": 1})[0] is None
    assert "list of strings" in (rt._optional_tags([1])[1] or "")
    assert "too long" in (rt._optional_tags(["x" * 33])[1] or "")
    assert "too many" in (rt._optional_tags([f"t{i}" for i in range(13)])[1] or "")


# --- 写入 ------------------------------------------------------------------


def test_memory_add_stores_normalized_tags(world: World) -> None:
    result = ai_memory_mcp.memory_add(
        "deploy runbook for the memory service", project=PROJECT, tags=["Ops", " deploy "]
    )

    assert result["ok"] is True
    assert world.memory.add_calls[0]["metadata"]["tags"] == ["ops", "deploy"]


def test_memory_add_without_tags_omits_the_key(world: World) -> None:
    ai_memory_mcp.memory_add("plain memory without labels", project=PROJECT)

    assert "tags" not in world.memory.add_calls[0]["metadata"]


def test_memory_add_rejects_bad_tags_without_writing(world: World) -> None:
    result = ai_memory_mcp.memory_add("bad tags", project=PROJECT, tags=["x" * 33])

    assert result["ok"] is False
    assert "too long" in result["error"]
    assert world.memory.add_calls == []


def test_payload_item_exposes_tags_only_when_present() -> None:
    tagged = rt._payload_item("p1", 1.0, {"data": "x", "tags": ["ops"]}, "global")
    plain = rt._payload_item("p2", 1.0, {"data": "y"}, "global")

    assert tagged["tags"] == ["ops"]
    assert "tags" not in plain


def test_payload_index_covers_tags() -> None:
    assert "tags" in ai_memory_background._PAYLOAD_INDEX_FIELDS


# --- 检索过滤 --------------------------------------------------------------


def test_semantic_search_requires_every_tag(world: World) -> None:
    _seed(world)

    page = ai_memory_search.memory_search(
        "deploy runbook", project=PROJECT, limit=5, mode="semantic", tags=["ops"]
    )
    both = ai_memory_search.memory_search(
        "deploy runbook", project=PROJECT, limit=5, mode="semantic", tags=["ops", "deploy"]
    )

    assert [item["id"] for item in page["results"]] == ["p1", "p2"]
    assert [item["id"] for item in both["results"]] == ["p1"]
    assert both["results"][0]["tags"] == ["ops", "deploy"]


def test_hybrid_search_filters_tags_before_ranking(world: World) -> None:
    _seed(world)

    page = ai_memory_search.memory_search(
        "deploy runbook", project=PROJECT, limit=5, mode="hybrid", tags=["ops"]
    )

    assert [item["id"] for item in page["results"]] == ["p1", "p2"]


def test_keyword_search_returns_tag_no_match_note(world: World) -> None:
    _seed(world)

    page = ai_memory_search.memory_search(
        "deploy runbook", project=PROJECT, limit=5, mode="keyword", tags=["missing"]
    )

    assert page["results"] == []
    assert page["note"] == "tag_no_match"


def test_list_filters_tags_before_paging(world: World) -> None:
    _seed(world)

    page = ai_memory_search.memory_list(project=PROJECT, tags=["ops"], limit=10)
    first = ai_memory_search.memory_list(project=PROJECT, tags=["ops"], limit=1)
    second = ai_memory_search.memory_list(project=PROJECT, tags=["ops"], limit=1, offset=1)

    assert page["total"] == 2
    assert {item["id"] for item in page["results"]} == {"p1", "p2"}
    assert first["total"] == 2 and len(first["results"]) == 1
    assert second["total"] == 2 and len(second["results"]) == 1
    assert first["results"][0]["id"] != second["results"][0]["id"]


def test_list_filters_keyword_before_paging(world: World) -> None:
    _seed(world)

    page = ai_memory_search.memory_list(project=PROJECT, keyword="ALPHA", limit=10)
    both = ai_memory_search.memory_list(
        project=PROJECT, keyword=" runbook ", tags=["ops"], limit=10
    )
    missing = ai_memory_search.memory_list(project=PROJECT, keyword="missing-text", limit=10)

    assert page["total"] == 1
    assert [item["id"] for item in page["results"]] == ["p1"]
    assert page["keyword"] == "ALPHA"
    assert both["total"] == 2
    assert both["keyword"] == "runbook"
    assert {item["id"] for item in both["results"]} == {"p1", "p2"}
    assert missing["total"] == 0 and missing["results"] == []


# --- 修改 ------------------------------------------------------------------


def test_update_replaces_and_clears_tags(world: World) -> None:
    added = ai_memory_mcp.memory_add("tagged memory body", project=PROJECT, tags=["old"])
    memory_id = added["ids"][0]

    replaced = ai_memory_mcp.memory_update(memory_id, tags=["New"])
    cleared = ai_memory_mcp.memory_update(memory_id, tags=[])

    assert replaced["ok"] is True
    assert world.memory.update_calls[-2]["metadata"]["tags"] == ["new"]
    assert cleared["ok"] is True
    assert world.memory.update_calls[-1]["metadata"]["tags"] == []


def test_update_without_tags_keeps_them(world: World) -> None:
    added = ai_memory_mcp.memory_add("keeps labels", project=PROJECT, tags=["ops"])
    memory_id = added["ids"][0]

    ai_memory_mcp.memory_update(memory_id, text="keeps labels, edited")

    assert "tags" not in world.memory.update_calls[-1]["metadata"]


# --- 接口透传 --------------------------------------------------------------


def test_dashboard_memories_forwards_tags(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict = {}

    def fake_list(**kwargs: object) -> dict:
        captured.update(kwargs)
        return {"ok": True, "results": [], "total": 0}

    monkeypatch.setattr(dashboard, "memory_list", fake_list)

    status, payload = dashboard._memories({"tags": "ops, deploy"})

    assert status == 200
    assert payload["ok"] is True
    assert captured["tags"] == ["ops", "deploy"]


def test_dashboard_memories_forwards_keyword(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict = {}

    def fake_list(**kwargs: object) -> dict:
        captured.update(kwargs)
        return {"ok": True, "results": [], "total": 0}

    monkeypatch.setattr(dashboard, "memory_list", fake_list)

    status, payload = dashboard._memories({"keyword": "  runbook  "})

    assert status == 200
    assert payload["ok"] is True
    assert captured["keyword"] == "runbook"


def _capture_cli(monkeypatch: pytest.MonkeyPatch, payload: dict) -> list[tuple[str, dict]]:
    calls: list[tuple[str, dict]] = []

    def fake_call(_cfg: dict, tool: str, arguments: dict) -> tuple[dict, float]:
        calls.append((tool, arguments))
        return payload, 0.0

    monkeypatch.setattr(cli, "load_config", lambda: {})
    monkeypatch.setattr(cli, "_call", fake_call)
    return calls


def test_cli_add_and_search_pass_tags(monkeypatch: pytest.MonkeyPatch) -> None:
    add_calls = _capture_cli(monkeypatch, {"ok": True, "ids": ["m1"]})
    assert cli.main(["add", "hello", "--tag", "ops", "--tag", "deploy"]) == 0

    search_calls = _capture_cli(monkeypatch, {"ok": True, "results": []})
    assert cli.main(["search", "hello", "--tag", "ops"]) == 0

    assert add_calls[0][1]["tags"] == ["ops", "deploy"]
    assert search_calls[0][1]["tags"] == ["ops"]


def test_cli_update_can_clear_tags(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _capture_cli(monkeypatch, {"ok": True, "id": "m1"})

    assert cli.main(["update", "m1", "new text", "--clear-tags"]) == 0
    assert calls[0][1]["tags"] == []


def test_cli_update_omits_tags_when_not_given(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _capture_cli(monkeypatch, {"ok": True, "id": "m1"})

    assert cli.main(["update", "m1", "new text"]) == 0
    assert "tags" not in calls[0][1]
    assert json.dumps(calls[0][1])  # 请求体仍是可序列化的普通字典
