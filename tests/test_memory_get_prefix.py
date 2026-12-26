"""memory_get 短 ID 前缀解析：正文交叉引用常用 8 位 UUID 前缀。

只用 `tests/fakes.py` 的 `World` / `FakeQdrant`：不连真 Qdrant，不调嵌入或对话
模型。完整 UUID / 整数 ID 走原路径；十六进制前缀唯一命中才解析，歧义与无命中给
清晰错误，而不是把非法 ID 发给 Qdrant 触发 400 堆栈。
"""

from __future__ import annotations

from app import ai_memory_mcp
from app import ai_memory_runtime as rt
from tests.fakes import World

A = "06a18bae-cfe1-4c87-9d20-23676acdacbc"
B = "06a18bae-1111-4c87-9d20-23676acdacbc"
C = "40adfecc-ec92-4cfb-a88c-15fa37cd4918"


def test_unique_prefix_resolves_to_the_full_id(world: World) -> None:
    world.add(A, "备份目录完整规范")
    world.add(C, "另一条记忆")

    result = ai_memory_mcp.memory_get("06a18bae")

    assert result["ok"] is True
    assert result["found"] is True
    assert result["memory"]["id"] == A
    assert result["memory"]["memory"] == "备份目录完整规范"


def test_dashed_partial_prefix_also_resolves(world: World) -> None:
    world.add(A, "备份目录完整规范")

    result = ai_memory_mcp.memory_get("06a18bae-cfe1")

    assert result["ok"] is True
    assert result["memory"]["id"] == A


def test_ambiguous_prefix_reports_candidates(world: World) -> None:
    world.add(A, "甲")
    world.add(B, "乙")

    result = ai_memory_mcp.memory_get("06a18bae")

    assert result["ok"] is False
    assert "ambiguous" in result["error"]
    assert set(result["candidates"]) == {A, B}


def test_unknown_prefix_is_not_found_without_a_qdrant_call(world: World) -> None:
    world.add(C, "另一条记忆")
    before = world.qdrant.scrolls

    result = ai_memory_mcp.memory_get("deadbeef")

    assert result["ok"] is False
    assert result["error"] == "memory not found"
    # 只做了前缀扫描，没有把非法 ID 交给 retrieve。
    assert world.qdrant.scrolls > before


def test_full_uuid_still_loads_directly(world: World) -> None:
    world.add(A, "备份目录完整规范")

    result = ai_memory_mcp.memory_get(A)

    assert result["ok"] is True
    assert result["memory"]["id"] == A


def test_integer_id_still_loads_directly(world: World) -> None:
    world.add("123", "整数 id 记忆")

    result = ai_memory_mcp.memory_get("123")

    assert result["ok"] is True
    assert result["memory"]["id"] == "123"


def test_legacy_arbitrary_id_keeps_direct_load(world: World) -> None:
    world.add("p1", "旧式假 id")

    result = ai_memory_mcp.memory_get("p1")

    assert result["ok"] is True
    assert result["memory"]["memory"] == "旧式假 id"


def test_numeric_short_id_is_not_treated_as_a_uuid_prefix(world: World) -> None:
    world.add(A, "备份目录完整规范")

    # 纯数字短串不是 UUID 前缀；库里没有该整数 id，应直接 not found。
    result = ai_memory_mcp.memory_get("1234")

    assert result["ok"] is False
    assert result["error"] == "memory not found"


def test_is_uuid_prefix_shape() -> None:
    assert rt.is_uuid_prefix("06a18bae") is True
    assert rt.is_uuid_prefix("06a18bae-cfe1") is True
    assert rt.is_uuid_prefix("06A18BAE") is True
    assert rt.is_uuid_prefix("06a") is False  # 太短
    assert rt.is_uuid_prefix("1234") is False  # 纯数字 → 整数 id
    assert rt.is_uuid_prefix("srv1") is False  # 非十六进制
    assert rt.is_uuid_prefix("topic_card:fact") is False
    assert rt.is_uuid_prefix(A) is False  # 完整 UUID 不是前缀


def test_resolve_id_prefix_unique_and_ambiguous(world: World) -> None:
    world.add(A, "甲")
    world.add(C, "丙")

    resolved, candidates = rt.resolve_id_prefix("06a18bae")
    assert resolved == A
    assert candidates == [A]

    world.add(B, "乙")
    resolved, candidates = rt.resolve_id_prefix("06a18bae")
    assert resolved is None
    assert set(candidates) == {A, B}
