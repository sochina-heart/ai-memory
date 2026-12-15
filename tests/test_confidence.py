"""O3 置信度进入写入与排序：纯函数、写入、读路径与反馈。"""

from __future__ import annotations

import inspect

import pytest

from app import ai_memory_background, ai_memory_mcp, ai_memory_runtime, consolidate, policy
from tests.fakes import World

# 事实本身是原文里的整句（14 个紧凑字符，两端都在句子边界上）。
# 原文里「重启Redis」连着写、模型输出又加了空格：去掉空格能对上整句
# （grounded_in 成立），但归一化后不是原文字串，所以只算一次命中、
# 不乘 0.85，落在 0.51 并进 staging。原文比事实长 40 个紧凑字符以上，不算回声。
FACT = "重启 Redis 之前先导出快照"
LOW_EPISODE = (
    "重启Redis之前先导出快照，上次缓存丢失以后定了这条流程，"
    "所有生产环境都这么执行，新同事入职时也会被提醒一次。"
)
# 空格写法和事实一致：归一化后就是子串，单条原文即 0.6，不进 staging。
HIGH_EPISODE = (
    "重启 Redis 之前先导出快照，确认 6380 端口恢复以后再继续操作，"
    "否则要回滚到上一份备份文件，并且通知当天值班的同学。"
)
# 换了措辞：事实不在原文里连续出现，grounded_in 不成立，凑不出第二次命中。
FUZZY_EPISODE = "重启 Redis 之前，先导出一份快照再动手"
FUZZY_OTHER = "每次重启 Redis 之前，务必先导出一份快照再动手"
# 另一个整句引用：12 个紧凑字符，原文比它长 40 个以上，单条原文 0.6，不进 staging。
BACKUP_FACT = "备份统一走 服务器 共享存储"
BACKUP_EPISODE = (
    "团队提醒：备份统一走 服务器 共享存储，因为上次磁盘写满以后恢复花了两天，"
    "所以现在所有备份都放 服务器，本地只留最近三天的增量。"
)
# 事实是原文字串（两端在冒号和句末上）：纯函数里不乘 0.85。原文太短，蒸馏会被回声丢掉。
QUOTED_EPISODE = "团队提醒：重启 Redis 之前先导出快照"
# 每条原文都比「always prefer tabs」长 40 个紧凑字符以上，不算回声。
PREF_EPISODE = "always prefer tabs, never spaces, in every file we touch in this repository."
PREF_OTHER = (
    "always prefer tabs, the whole team agreed on it during the 2026 formatting cleanup, "
    "and CI enforces it."
)


def _distill(world: World, episode_ids: list[str], line: str) -> dict[str, int]:
    world.memory.llm.responses = [line]
    return ai_memory_mcp._distill_group("global", episode_ids)


def _facts(world: World) -> dict[str, dict[str, object]]:
    return {
        point_id: dict(payload)
        for point_id, payload in world.points.items()
        if payload.get("kind") == "fact"
    }


def _staged_point(world: World, point_id: str, text: str, **extra: object) -> str:
    payload = {
        "kind": "fact",
        "category": "fact",
        "source": "distilled_fact",
        "staging": True,
        "provenance_confidence": 0.51,
        "episode_id": "ep1",
    }
    payload.update(extra)
    return world.add(point_id, text, score=0.9, **payload)


# --- 置信度纯函数 -----------------------------------------------------------


def test_one_grounded_source_fact_scores_0_51_and_is_staged(world: World) -> None:
    assert consolidate.fact_confidence(FACT, [LOW_EPISODE], "fact") == 0.51

    world.add("ep1", LOW_EPISODE, kind="episode", category="fact")
    _distill(world, ["ep1"], f"FACT fact {FACT}")

    fact = _facts(world)["srv1"]
    assert fact["data"] == FACT
    assert fact["provenance_confidence"] == 0.51
    assert fact["staging"] is True


def test_distill_of_a_non_substring_fact_stores_nothing(world: World) -> None:
    # 换了措辞、对不上整句的原文，抽出来的事实不会落库。
    world.add("ep1", FUZZY_EPISODE, kind="episode", category="fact")
    _distill(world, ["ep1"], f"FACT fact {FACT}")

    assert _facts(world) == {}
    assert world.memory.add_calls == []


def test_two_source_preference_scores_1_0_without_staging(world: World) -> None:
    sources = [PREF_EPISODE, PREF_OTHER]
    assert consolidate.fact_confidence("always prefer tabs", sources, "preference") == 1.0

    world.add("ep1", PREF_EPISODE, kind="episode", category="preference")
    world.add("ep2", PREF_OTHER, kind="episode", category="preference")
    _distill(world, ["ep1", "ep2"], "FACT preference always prefer tabs")

    fact = _facts(world)["srv1"]
    assert fact["provenance_confidence"] == 1.0
    assert "staging" not in fact


def test_confidence_multiplier_skips_preferences_and_quoted_facts() -> None:
    # 类别是 preference：即使只有一条原文也不乘 0.85。
    assert consolidate.fact_confidence(FACT, [LOW_EPISODE], "preference") == 0.6
    # 非 preference，但归一化后的事实是原文子串：不乘。
    assert consolidate.fact_confidence(FACT, [QUOTED_EPISODE], "fact") == 0.6
    # 两者都不满足：乘 0.85。
    assert consolidate.fact_confidence(FACT, [LOW_EPISODE], "fact") == 0.51


def test_two_non_substring_sources_still_score_0_51() -> None:
    # 两句都不含完整事实，grounded_in 不成立，凑不出第二次命中。
    assert consolidate.grounded_in(FACT, [FUZZY_EPISODE]) is False
    assert consolidate.grounded_in(FACT, [FUZZY_OTHER]) is False
    assert consolidate.fact_confidence(FACT, [FUZZY_EPISODE, FUZZY_OTHER], "fact") == 0.51
    assert consolidate.fact_confidence(FACT, [FUZZY_EPISODE], "preference") == 0.6


def test_confidence_stays_in_the_unit_interval_with_three_decimals() -> None:
    cases = [
        (FACT, [LOW_EPISODE], "fact"),
        (FACT, [FUZZY_EPISODE, FUZZY_OTHER], "fact"),
        (FACT, [LOW_EPISODE], "preference"),
        (FACT, [QUOTED_EPISODE], "decision"),
        (FACT, [HIGH_EPISODE, BACKUP_EPISODE], "fact"),
    ]
    for text, sources, category in cases:
        score = consolidate.fact_confidence(text, sources, category)
        assert 0.0 <= score <= 1.0
        assert score == round(score, 3)


def test_plan_still_drops_command_and_path_lines() -> None:
    lines = "FACT fact git status\nFACT fact /srv/data/app.db"
    sources = ["git status", "/srv/data/app.db"]

    assert consolidate.plan([], consolidate.parse_lines(lines), sources=sources) == []


# --- 写入（_store_fact）-----------------------------------------------------


def test_new_fact_payload_records_confidence_and_episode_id(world: World) -> None:
    world.add("ep1", LOW_EPISODE, kind="episode", category="fact")
    _distill(world, ["ep1"], f"FACT fact {FACT}")

    fact = _facts(world)["srv1"]
    assert fact["provenance_confidence"] == 0.51
    assert fact["episode_id"] == "ep1"
    assert "grounded_in" not in fact

    # 0.51 的点在 staging，检索看不见；第二次独立复现晋升后才用 grounded_in 解释命中。
    world.add("ep2", HIGH_EPISODE, kind="episode", category="fact")
    _distill(world, ["ep2"], f"FACT fact {FACT}")
    assert "staging" not in world.points["srv1"]
    world.scores["srv1"] = 0.9

    found = ai_memory_mcp.memory_search(FACT, mode="semantic", include_private=True)
    hit = next(item for item in found["results"] if item["id"] == "srv1")
    assert hit["grounded_in"] == "ep1"


def test_staging_follows_the_0_6_threshold(world: World) -> None:
    world.add("ep1", LOW_EPISODE, kind="episode", category="fact")
    _distill(world, ["ep1"], f"FACT fact {FACT}")
    world.add("ep2", BACKUP_EPISODE, kind="episode", category="fact")
    _distill(world, ["ep2"], f"FACT fact {BACKUP_FACT}")

    facts = {payload["data"]: payload for payload in _facts(world).values()}
    low = facts[FACT]
    high = facts[BACKUP_FACT]
    assert low["provenance_confidence"] == 0.51
    assert low["staging"] is True
    assert high["provenance_confidence"] == 0.6
    assert "staging" not in high


def test_second_episode_promotes_the_fact_without_a_new_point(world: World) -> None:
    world.add("ep1", LOW_EPISODE, kind="episode", category="fact")
    _distill(world, ["ep1"], f"FACT fact {FACT}")
    staged = _facts(world)["srv1"]
    assert staged["staging"] is True
    assert staged["provenance_confidence"] == 0.51
    adds = len(world.memory.add_calls)

    world.add("ep2", HIGH_EPISODE, kind="episode", category="fact")
    counts = _distill(world, ["ep2"], f"FACT fact {FACT}")

    assert counts["facts"] == 0
    assert len(world.memory.add_calls) == adds
    assert list(_facts(world)) == ["srv1"]
    promoted = world.points["srv1"]
    assert promoted["data"] == FACT
    assert "staging" not in promoted
    assert promoted["provenance_confidence"] == 0.6


def test_commands_paths_documents_core_and_summaries_never_stage(world: World) -> None:
    command = consolidate.Action("add", "fact", "git status")
    path = consolidate.Action("add", "fact", "/srv/data/app.db")

    assert (
        ai_memory_background._store_fact(
            "global", "global", None, command, "ep1", sources=["git status"]
        )
        == ""
    )
    assert (
        ai_memory_background._store_fact(
            "global", "global", None, path, "ep1", sources=["/srv/data/app.db"]
        )
        == ""
    )
    assert world.memory.add_calls == []

    assert policy.staging_excluded({"core": True, "category": "fact", "data": "部署目标"}) is True
    assert policy.staging_excluded({"source": "document", "category": "fact", "data": "文档块"})
    assert policy.staging_excluded(
        {"source": "daily_summary", "category": "summary", "data": "日终"}
    )
    assert (
        policy.staging_excluded({"source": "distilled_fact", "category": "fact", "data": FACT})
        is False
    )


# --- 读路径 ----------------------------------------------------------------


def test_staged_fact_stays_out_of_brief_search_and_bm25(world: World) -> None:
    _staged_point(world, "staged", FACT)
    world.add("active", "Qdrant 走局域网")

    brief = ai_memory_mcp.memory_brief()
    dense = ai_memory_mcp.memory_search(FACT, mode="semantic")
    keyword = ai_memory_mcp.memory_search(FACT, mode="keyword")

    assert "staged" not in [item["id"] for item in brief["memories"]]
    assert "staged" not in [item["id"] for item in dense["results"]]
    assert "staged" not in [item["id"] for item in keyword["results"]]
    assert keyword["note"] == "bm25_no_match"


def test_memory_get_still_returns_a_staged_point(world: World) -> None:
    _staged_point(world, "staged", FACT)

    found = ai_memory_mcp.memory_get("staged")

    assert found["ok"] is True
    assert found["found"] is True
    assert found["memory"]["staging"] is True
    assert found["memory"]["confidence"] == 0.51


def test_memory_list_hides_staged_unless_asked(world: World) -> None:
    _staged_point(world, "staged", FACT)
    world.add("active", "Qdrant 走局域网", category="fact")

    default = ai_memory_mcp.memory_list()
    shown = ai_memory_mcp.memory_list(include_staged=True)

    assert [item["id"] for item in default["results"]] == ["active"]
    assert "staged" in [item["id"] for item in shown["results"]]
    parameter = inspect.signature(ai_memory_mcp.memory_list).parameters["include_staged"]
    assert parameter.default is False
    assert not [name for name in dir(ai_memory_mcp) if "staged" in name]


def test_quality_factor_multiplies_confidence_before_the_clamp() -> None:
    payload = {"category": "fact", "kind": "fact"}
    assert policy.quality_factor(payload) == 1.1

    lowered = policy.quality_factor({**payload, "provenance_confidence": 0.51})

    # 先乘 0.85 + 0.15 * 0.51，再夹到 [0.85, 1.25]。
    assert lowered == pytest.approx(1.1 * (0.85 + 0.15 * 0.51))
    assert 0.85 <= lowered < 1.25
    # 乘完仍夹在 [0.85, 1.25]：高基础分被夹到 1.25，低置信度被夹到 0.85。
    high = {"category": "decision", "kind": "fact", "access_count": 10}
    assert policy.quality_factor({**high, "provenance_confidence": 0.0}) == 1.25
    low = {"category": "fact", "kind": "episode", "reject_count": 100}
    assert policy.quality_factor({**low, "provenance_confidence": 0.0}) == 0.85


def test_legacy_point_without_confidence_keeps_its_score() -> None:
    legacy = {"category": "fact", "kind": "fact", "access_count": 3, "reject_count": 1}
    score = policy.quality_factor(legacy)
    assert 0.85 < score < 1.25
    assert score == policy.quality_factor({**legacy, "provenance_confidence": 1.0})
    assert policy.quality_factor({**legacy, "provenance_confidence": 0.51}) == pytest.approx(
        score * (0.85 + 0.15 * 0.51)
    )


def test_annotation_fields_carry_confidence_once() -> None:
    fields = ai_memory_runtime._annotation_fields({"provenance_confidence": 0.51})
    assert fields == {"provenance_confidence": 0.51}
    assert "provenance_confidence" not in ai_memory_runtime._annotation_fields({})

    item = ai_memory_runtime._payload_item(
        "p1", None, {"data": FACT, "provenance_confidence": 0.51}, "global"
    )
    assert [key for key in item if key == "provenance_confidence"] == ["provenance_confidence"]
    assert item["provenance_confidence"] == 0.51


def test_search_and_brief_expose_confidence_and_grounded_in(world: World) -> None:
    world.add(
        "conf",
        "Qdrant 走局域网",
        score=0.9,
        provenance_confidence=0.51,
        episode_id="ep1",
        category="fact",
    )
    world.add("plain", "备份目标是 服务器", score=0.8, category="fact")
    ai_memory_runtime._BRIEF_CACHE.clear()

    searched = ai_memory_mcp.memory_search("Qdrant 局域网 服务器", mode="semantic")
    hits = {item["id"]: item for item in searched["results"]}
    assert hits["conf"]["confidence"] == 0.51
    assert hits["conf"]["grounded_in"] == "ep1"
    assert hits["plain"]["confidence"] is None
    assert "grounded_in" not in hits["plain"]

    brief = ai_memory_mcp.memory_brief()
    memories = {item["id"]: item for item in brief["memories"]}
    assert memories["conf"]["confidence"] == 0.51
    assert memories["conf"]["grounded_in"] == "ep1"
    assert memories["plain"]["confidence"] is None
    assert "grounded_in" not in memories["plain"]


# --- 反馈 ------------------------------------------------------------------


def test_feedback_useful_clears_staging_and_lifts_confidence(world: World) -> None:
    _staged_point(world, "staged", FACT)

    result = ai_memory_mcp.memory_feedback("staged", verdict="useful")

    assert result["ok"] is True
    assert result["cite_count"] == 1
    point = world.points["staged"]
    assert "staging" not in point
    assert point["provenance_confidence"] == 0.6
    assert point["cite_count"] == 1

    # 已有更高置信度时只清 staging，不把分数拉回 0.6。
    world.add("high", "备份目标是 服务器", staging=True, provenance_confidence=0.9)
    ai_memory_mcp.memory_feedback("high", verdict="useful")
    assert "staging" not in world.points["high"]
    assert world.points["high"]["provenance_confidence"] == 0.9


def test_feedback_wrong_twice_stages_an_ordinary_fact(world: World) -> None:
    world.add("plain", FACT, category="fact", kind="fact", episode_id="ep1")

    first = ai_memory_mcp.memory_feedback("plain", verdict="wrong")
    second = ai_memory_mcp.memory_feedback("plain", verdict="wrong")

    assert (first["reject_count"], second["reject_count"]) == (1, 2)
    point = world.points["plain"]
    assert point["reject_count"] == 2
    assert point["staging"] is True
    assert "invalid_at" not in point
    assert "plain" in world.points


def test_feedback_wrong_never_stages_core_documents_or_summaries(world: World) -> None:
    world.add("core", "部署目标是 服务器", core=True, category="fact", kind="fact", slot="who")
    world.add("doc", "文档里的一段说明", source="document", category="fact", kind="fact")
    world.add("daily", "今天改了两处配置", source="daily_summary", category="summary", kind="fact")

    for point_id in ("core", "doc", "daily"):
        ai_memory_mcp.memory_feedback(point_id, verdict="wrong")
        ai_memory_mcp.memory_feedback(point_id, verdict="wrong")

        point = world.points[point_id]
        assert point["reject_count"] == 2
        assert "staging" not in point


# --- 与 O2 的边界 -----------------------------------------------------------


def test_confidence_is_computed_in_the_background_store_path(world: World) -> None:
    added = ai_memory_mcp.memory_add(LOW_EPISODE)

    assert added["ok"] is True
    new_id = added["ids"][0]
    assert world.distilled == [("global", new_id)]
    assert "provenance_confidence" not in world.points[new_id]
    assert _facts(world) == {}

    _distill(world, [new_id], f"FACT fact {FACT}")

    fact = next(payload for payload in _facts(world).values() if payload["data"] == FACT)
    assert fact["provenance_confidence"] == 0.51
    assert fact["episode_id"] == new_id


def test_staging_filter_runs_before_any_brief_folding(world: World) -> None:
    _staged_point(world, "staged", FACT)
    world.add("active", "Qdrant 走局域网", score=0.9, category="fact", kind="fact")
    ai_memory_runtime._BRIEF_CACHE.clear()

    brief = ai_memory_mcp.memory_brief()
    listed = ai_memory_mcp.memory_list(include_staged=True)

    # staging 点在构建 brief 池时就被丢掉，不会进入排序/折叠；列表里仍可读到。
    assert [item["id"] for item in brief["memories"]] == ["active"]
    assert brief["total"] == 1
    assert {"staged", "active"} <= {item["id"] for item in listed["results"]}
    assert "folded_ids" not in brief
    assert "canonical_key" not in brief


def test_store_fact_normalizes_confidence_to_the_unit_interval(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert policy.normalize_confidence(0.51) == 0.51
    monkeypatch.setattr(consolidate, "fact_confidence", lambda *_args, **_kwargs: 1.4)
    action = consolidate.Action("add", "fact", FACT)

    with pytest.raises(ValueError, match="between 0 and 1"):
        ai_memory_background._store_fact(
            "global", "global", None, action, "ep1", sources=[LOW_EPISODE]
        )

    assert world.memory.add_calls == []
