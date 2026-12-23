"""知识全景：按需摘要、引用校验、回退原因、缓存失效与 MCP 只读契约。"""

from __future__ import annotations

import inspect
import json
from typing import Any

import pytest

from app import (
    access_tokens,
    ai_memory_mcp,
    ai_memory_search,
    entity_align,
    memory_digest,
    secret_store,
)
from app import (
    ai_memory_runtime as rt,
)


@pytest.fixture(autouse=True)
def sandbox(monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setattr(memory_digest, "_CACHE", {})
    monkeypatch.setattr(rt, "DIGEST", True)
    monkeypatch.setattr(rt, "DIGEST_TTL", 300.0)
    monkeypatch.setattr(rt, "QDRANT_CLIENT", object())
    monkeypatch.setattr(rt, "_BRIEF_CACHE_EPOCH", rt._BRIEF_CACHE_EPOCH)
    monkeypatch.setattr(
        ai_memory_search,
        "memory_brief",
        lambda project=None, include_global=True: {
            "ok": True,
            "brief": "简报回退",
            "project": project or "",
        },
    )
    monkeypatch.setattr(entity_align, "_fetch_entities", lambda: ([], "图库未启用"))
    yield


def _memories() -> list[dict[str, Any]]:
    return [
        {
            "id": "m1",
            "memory": "决定用 Qdrant 存向量",
            "category": "decision",
            "project": "p1",
            "scope": "project",
        },
        {
            "id": "m2",
            "memory": "Qdrant 端口 6333",
            "category": "fact",
            "project": "p1",
            "scope": "project",
        },
    ]


def _install(
    monkeypatch: pytest.MonkeyPatch,
    *,
    rows: list[dict[str, Any]] | None = None,
    error: str = "",
    response: Any = None,
    entities: list[dict[str, Any]] | None = None,
    graph_note: str = "图库未启用",
    entity_error: bool = False,
) -> dict[str, Any]:
    pages: list[dict[str, Any]] = []
    rows = _memories() if rows is None else rows

    def fake_list(
        *,
        project: str | None,
        limit: int,
        offset: int,
        include_global: bool,
    ) -> dict[str, Any]:
        pages.append(
            {
                "project": project,
                "limit": limit,
                "offset": offset,
                "include_global": include_global,
            }
        )
        if error:
            return {"ok": False, "error": error}
        chunk = rows[offset : offset + limit]
        return {"ok": True, "results": chunk, "total": len(rows)}

    prompts: list[str] = []

    def fake_llm(prompt: str, system: str, *, task: str = "") -> str:
        del system
        prompts.append((prompt, task))
        if isinstance(response, Exception):
            raise response
        if response is not None:
            return response
        return json.dumps(
            {
                "summary": "决定用 Qdrant 并在 6333 提供服务",
                "decisions": [{"text": "使用 Qdrant", "memory_ids": ["m1", "bad"]}],
                "pitfalls": [],
                "environment": [{"text": "端口 6333", "memory_ids": ["m2"]}],
                "entities": [],
            },
            ensure_ascii=False,
        )

    def fake_entities() -> tuple[list[dict[str, Any]], str]:
        if entity_error:
            raise RuntimeError("bolt down")
        return (entities or []), graph_note

    monkeypatch.setattr(ai_memory_search, "memory_list", fake_list)
    monkeypatch.setattr(rt, "_llm_summary", fake_llm)
    monkeypatch.setattr(entity_align, "_fetch_entities", fake_entities)
    return {"pages": pages, "prompts": prompts}


def test_runtime_switches_and_cache_epoch() -> None:
    monkeypatch_before = rt.cache_epoch()
    rt._invalidate_brief_cache()
    assert rt.cache_epoch() == monkeypatch_before + 1

    key = memory_digest._cache_key("p1", True, 80)
    assert key == memory_digest._cache_key("p1", True, 80)
    assert key != memory_digest._cache_key("p2", True, 80)
    assert key != memory_digest._cache_key("p1", False, 80)
    assert key != memory_digest._cache_key("p1", True, 40)
    rt._invalidate_brief_cache()
    assert key != memory_digest._cache_key("p1", True, 80)

    fields = {spec.name: spec for spec in secret_store.KINDS["runtime"].public}
    assert fields["digest"].group == "记忆与检索"
    assert "digest" in rt.SMALL_LLM_TASK_NAMES


def test_disabled_falls_back_to_brief_without_model_or_list(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(rt, "DIGEST", False)
    probes = _install(monkeypatch)
    result = memory_digest.memory_digest(project="p1", include_global=False)
    assert result["ok"] is True
    assert result["brief"] == "简报回退"
    assert result["fallback"] is True
    assert result["digest_reason"] == "digest_disabled"
    assert result["digest"] is None
    assert probes["pages"] == [] and probes["prompts"] == []


@pytest.mark.parametrize(
    ("setup", "reason"),
    [
        ("no_qdrant", "qdrant_unavailable"),
        ("list_error", "memory_list_error"),
        ("too_few", "not_enough_memories"),
        ("model_error", "model_error"),
        ("parse_error", "parse_error"),
        ("no_valid_items", "parse_error"),
    ],
)
def test_fallback_reasons(
    setup: str, reason: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    kwargs: dict[str, Any] = {}
    if setup == "no_qdrant":
        monkeypatch.setattr(rt, "QDRANT_CLIENT", None)
    elif setup == "list_error":
        kwargs["error"] = "qdrant down"
    elif setup == "too_few":
        kwargs["rows"] = _memories()[:1]
    elif setup == "model_error":
        kwargs["response"] = RuntimeError("llm down")
    elif setup == "parse_error":
        kwargs["response"] = "not json"
    elif setup == "no_valid_items":
        kwargs["response"] = json.dumps({"summary": "概括", "decisions": [{"text": "无引用"}]})
    _install(monkeypatch, **kwargs)

    result = memory_digest.memory_digest()
    assert result["fallback"] is True
    assert result["digest_reason"] == reason
    assert result["digest"] is None
    assert result["brief"] == "简报回退"


def test_collect_memories_paginates_and_clamps_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows = [
        {"id": f"m{i}", "memory": f"记忆 {i}", "category": "fact"}
        for i in range(250)
    ]
    probes = _install(monkeypatch, rows=rows)
    collected, error = memory_digest._collect_memories(None, True, 250)
    assert error == ""
    assert len(collected) == 250
    assert probes["pages"][0]["limit"] == 100
    assert probes["pages"][0]["offset"] == 0
    assert probes["pages"][1]["offset"] == 100
    assert all(page["limit"] <= 100 for page in probes["pages"])

    capped, error = memory_digest._collect_memories(None, True, 999)
    assert error == "" and len(capped) == 250
    assert all(page["limit"] <= 100 for page in probes["pages"][2:])
    _install(monkeypatch, error="qdrant down")
    assert memory_digest._collect_memories(None, True, 10) == ([], "qdrant down")


def test_parse_digest_filters_ids_duplicates_secrets_and_caps() -> None:
    raw = "```json\n" + json.dumps(
        {
            "summary": "sk-abcdefghijklmnopqrstuvwxyz123456",
            "decisions": [
                {"text": "决定一", "memory_ids": ["m1", "m1", "m9", 123]},
                {"text": "决定一", "memory_ids": ["m2"]},
                {"text": "邮箱 alice@example.com", "memory_ids": ["m2"]},
                {"text": "无合法 id", "memory_ids": ["m9"]},
                *[{"text": f"决定{i}", "memory_ids": ["m1"]} for i in range(12)],
            ],
            "pitfalls": [],
            "environment": [{"text": "端口 6333", "memory_ids": ["m2"]}],
            "entities": [],
        },
        ensure_ascii=False,
    ) + "\n```"
    parsed = memory_digest._parse_digest(raw, {"m1", "m2"})
    assert parsed is not None
    assert parsed["summary"] == ""
    assert parsed["decisions"][0] == {"text": "决定一", "memory_ids": ["m1"]}
    assert len(parsed["decisions"]) == 5
    assert len(parsed["environment"]) == 1
    many = memory_digest._parse_digest(
        json.dumps(
            {
                "decisions": [
                    {"text": f"决定{i}", "memory_ids": ["m1"]} for i in range(12)
                ]
            },
            ensure_ascii=False,
        ),
        {"m1"},
    )
    assert many is not None and len(many["decisions"]) == 8
    assert memory_digest._parse_digest(json.dumps({"summary": "只有概括"}), {"m1"}) is None


def test_success_payload_prompt_and_sources(monkeypatch: pytest.MonkeyPatch) -> None:
    probes = _install(
        monkeypatch,
        entities=[{"name": "Qdrant", "summary": "向量库"}],
        graph_note="ok",
    )
    result = memory_digest.memory_digest(project="p1", limit=40)
    assert result["ok"] is True
    assert result["fallback"] is False
    assert result["cached"] is False
    assert result["memory_count"] == 2
    assert result["model"] == rt.LLM_MODEL
    assert result["generated_at"] and "elapsed_ms" in result
    assert result["digest"]["decisions"] == [{"text": "使用 Qdrant", "memory_ids": ["m1"]}]
    assert result["digest"]["environment"] == [{"text": "端口 6333", "memory_ids": ["m2"]}]
    assert len(result["sources"]) == 2
    assert set(result["sources"][0]) == {"id", "category", "project", "scope", "text"}
    assert result["graph"] == {"entities": 1, "note": "ok"}
    prompt, task = probes["prompts"][0]
    assert task == "digest"
    assert "m1 | decision | p1 | 决定用 Qdrant 存向量" in prompt
    assert "- Qdrant: 向量库" in prompt
    assert probes["pages"][0]["limit"] == 40


def test_cache_hit_refresh_epoch_invalidation_and_pruning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    probes = _install(monkeypatch)
    first = memory_digest.memory_digest()
    assert first["cached"] is False
    assert len(probes["prompts"]) == 1

    second = memory_digest.memory_digest()
    assert second["cached"] is True
    assert len(probes["prompts"]) == 1

    refreshed = memory_digest.memory_digest(refresh=True)
    assert refreshed["cached"] is False
    assert len(probes["prompts"]) == 2

    rt._invalidate_brief_cache()
    after_epoch = memory_digest.memory_digest()
    assert after_epoch["cached"] is False
    assert len(probes["prompts"]) == 3

    monkeypatch.setattr(memory_digest, "_CACHE_MAX", 2)
    for i in range(4):
        memory_digest._CACHE[f"key{i}"] = (float(i), {"ok": True})
    memory_digest._prune_cache()
    assert len(memory_digest._CACHE) == 2


def test_entity_failure_keeps_digest_and_notes_graph(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    probes = _install(monkeypatch, entity_error=True)
    result = memory_digest.memory_digest()
    assert result["ok"] is True
    assert result["graph"] == {"entities": 0, "note": "图库不可用"}
    assert result["digest"]["decisions"]
    assert "- Qdrant" not in probes["prompts"][0]


def test_mcp_read_token_signature_and_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    tool = ai_memory_mcp.memory_digest
    assert "memory_digest" in access_tokens._READ
    signature = inspect.signature(tool)
    assert list(signature.parameters) == ["project", "include_global", "limit", "refresh"]
    probes = _install(monkeypatch)
    token = access_tokens._CURRENT.set(
        access_tokens.Grant("read", "project", "p1", "t")
    )
    try:
        result = tool()
        assert result["ok"] is True
        assert len(probes["prompts"]) == 1
    finally:
        access_tokens._CURRENT.reset(token)

    monkeypatch.setattr(rt, "missing_runtime_config", lambda: ["llm"])
    assert ai_memory_mcp.memory_digest()["error"] == "service unavailable"
