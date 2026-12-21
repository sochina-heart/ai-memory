"""memory_brief 压缩：触发条件、结构保留、回退、缓存与指标。"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

import pytest

from app import ai_memory_runtime as rt
from app import brief_compress, metrics, onnx_support, secret_store
from tests.fakes import World


@pytest.fixture(autouse=True)
def isolated(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(brief_compress, "_RUNNER", onnx_support.BoundedRunner("test brief"))
    brief_compress.clear_cache()
    monkeypatch.setattr(metrics, "_brief_requests", {})
    monkeypatch.setattr(metrics, "_brief_duration", [0.0, 0.0])
    monkeypatch.setattr(metrics, "_brief_cache", {"hit": 0, "miss": 0})
    monkeypatch.setattr(metrics, "_brief_items", 0)
    monkeypatch.setattr(rt, "BRIEF_COMPRESS", True)
    monkeypatch.setattr(rt, "BRIEF_COMPRESS_CACHE_TTL", 0.0)
    monkeypatch.setattr(rt, "BRIEF_COMPRESS_TIMEOUT_MS", 500)
    monkeypatch.setattr(rt, "BRIEF_COMPRESS_MAX_TOKENS", 4096)
    monkeypatch.setattr(rt, "LLM_MODEL", "model-x")


def _body(**items: Any) -> dict[str, Any]:
    memories = [{"id": key, "memory": value, "category": "fact"} for key, value in items.items()]
    return {"ok": True, "memories": memories, "core": [{"id": "c1", "memory": "core text"}]}


def test_compress_off_and_under_budget_skip_module_and_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    called: list[str] = []

    def ask(prompt: str, **kwargs: Any) -> str:
        called.append(prompt)
        return '{"items": []}'

    monkeypatch.setattr(rt, "_llm_summary", ask)
    monkeypatch.setattr(rt, "BRIEF_COMPRESS", False)
    body = _body(m1="x" * 1000)
    assert brief_compress.apply(body, 1) is body
    assert called == []

    monkeypatch.setattr(rt, "BRIEF_COMPRESS", True)
    short = _body(m1="short")
    result = brief_compress.apply(short, 100)
    assert result is short and "compressed" not in result
    assert called == []
    assert metrics._brief_cache == {"hit": 0, "miss": 0}
    assert metrics._brief_requests == {}


def test_memory_brief_off_does_not_call_compression(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app import ai_memory_search

    world.add("m1", "brief memory text", score=0.9)
    monkeypatch.setattr(rt, "BRIEF_COMPRESS", False)
    monkeypatch.setattr(rt, "BRIEF_CACHE_TTL", 0.0)
    monkeypatch.setattr(brief_compress, "apply", lambda *a, **k: _boom())
    result = ai_memory_search.memory_brief(limit=5, max_tokens=100)
    assert result["ok"] is True and "compressed" not in result
    assert "truncated" in result and "omitted" in result


def _boom() -> Any:
    raise AssertionError("compression module should not be called")


def test_valid_compression_keeps_core_order_and_marks_shorter_items(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[dict[str, Any]] = []

    def ask(prompt: str, **kwargs: Any) -> str:
        calls.append(kwargs)
        return json.dumps(
            {
                "items": [
                    {"id": "m1", "summary": "short m1"},
                    {"id": "m2", "summary": "x" * 100},
                    {"id": "ghost", "summary": "ghost"},
                ]
            }
        )

    monkeypatch.setattr(rt, "_llm_summary", ask)
    body = _body(m1="".join(["long"] * 20), m2="keep me")
    body["core"] = [{"id": "c1", "memory": "core text", "reason": "core_pinned"}]
    body["memories"][0]["confidence"] = 0.8
    result = brief_compress.apply(body, 1)
    assert result["compressed"] is True
    assert [item["id"] for item in result["memories"]] == ["m1", "m2"]
    first = result["memories"][0]
    assert first["memory"] == "short m1"
    assert first["compressed"] is True
    assert first["compressed_from_chars"] == len(body["memories"][0]["memory"])
    assert first["confidence"] == 0.8
    assert result["memories"][1] == body["memories"][1]
    assert result["core"] == body["core"]
    assert result["core"] is body["core"]
    assert calls and calls[0]["task"] == "brief_compress"
    assert calls[0]["options"]["enable_thinking"] is False
    assert metrics._brief_requests == {"ok": 1}
    assert metrics._brief_items == 1
    assert metrics._brief_duration[1] == 1
    assert metrics._brief_cache == {"hit": 0, "miss": 0}


@pytest.mark.parametrize(
    "answer",
    [
        "not json",
        '{"nope": 1}',
        '{"items": [{"id": "m1", "summary": "   "}]}',
        '{"items": [{"id": "ghost", "summary": "short"}]}',
    ],
)
def test_invalid_answers_fall_back_to_original_entries(
    monkeypatch: pytest.MonkeyPatch, answer: str
) -> None:
    monkeypatch.setattr(rt, "_llm_summary", lambda prompt, **kwargs: answer)
    body = _body(m1="x" * 200)
    result = brief_compress.apply(body, 1)
    assert result is body
    assert "compressed" not in result
    assert metrics._brief_items == 0


def test_timeout_and_exception_fall_back_and_rule_budget_cuts(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app import ai_memory_search

    monkeypatch.setattr(rt, "BRIEF_COMPRESS_TIMEOUT_MS", 20)
    monkeypatch.setattr(rt, "_llm_summary", lambda p, **k: time.sleep(0.2) or "x")
    body = _body(m1="x" * 200)
    assert brief_compress.apply(body, 1) is body
    assert metrics._brief_requests == {"timeout": 1}

    monkeypatch.setattr(brief_compress, "_RUNNER", onnx_support.BoundedRunner("test brief error"))

    def fail(*args: Any, **kwargs: Any) -> str:
        raise RuntimeError("boom")

    monkeypatch.setattr(rt, "_llm_summary", fail)
    assert brief_compress.apply(body, 1) is body
    assert metrics._brief_requests["error"] == 1

    brief_compress.clear_cache()
    world.add("m1", "very long memory " * 30, score=0.9)
    monkeypatch.setattr(rt, "BRIEF_COMPRESS_TIMEOUT_MS", 500)
    monkeypatch.setattr(rt, "BRIEF_CACHE_TTL", 0.0)
    result = ai_memory_search.memory_brief(limit=1, max_tokens=1)
    assert result["ok"] is True and result["elapsed_ms"] >= 0
    assert result["truncated"] is True and result["omitted"] >= 0


def test_cache_key_hit_ttl_zero_and_eviction(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    def ask(prompt: str, **kwargs: Any) -> str:
        calls.append(prompt)
        return '{"items": [{"id": "m1", "summary": "short"}]}'

    monkeypatch.setattr(rt, "_llm_summary", ask)
    monkeypatch.setattr(rt, "BRIEF_COMPRESS_CACHE_TTL", 60.0)
    body = _body(m1="long original text " * 3)
    first = brief_compress.apply(body, 1)
    second = brief_compress.apply(body, 1)
    assert first["memories"][0]["memory"] == second["memories"][0]["memory"] == "short"
    assert len(calls) == 1
    assert metrics._brief_cache == {"hit": 1, "miss": 1}
    digest = brief_compress._digest([{"id": "m1", "memory": "a"}], 1)
    assert digest == brief_compress._digest([{"id": "m1", "memory": "a"}], 1)
    assert digest != brief_compress._digest([{"id": "m1", "memory": "a"}], 2)
    assert digest != brief_compress._digest([{"id": "m1", "memory": "b"}], 1)
    monkeypatch.setattr(rt, "LLM_MODEL", "other-model")
    assert digest != brief_compress._digest([{"id": "m1", "memory": "a"}], 1)
    monkeypatch.setattr(rt, "LLM_MODEL", "model-x")
    brief_compress.clear_cache()
    monkeypatch.setattr(rt, "BRIEF_COMPRESS_CACHE_TTL", 0.0)
    brief_compress.apply(body, 1)
    brief_compress.apply(body, 1)
    assert len(calls) == 3
    assert metrics._brief_cache == {"hit": 1, "miss": 1}

    brief_compress.clear_cache()
    monkeypatch.setattr(rt, "BRIEF_COMPRESS_CACHE_TTL", 60.0)
    clock = iter(range(1, 400))
    monkeypatch.setattr(brief_compress.time, "monotonic", lambda: next(clock))
    for index in range(257):
        brief_compress._cache_put(f"k{index}", {"m": "v"})
    assert len(brief_compress._CACHE) == 256
    assert "k0" not in brief_compress._CACHE and "k256" in brief_compress._CACHE


def test_no_shorter_and_metrics_render_and_runtime_switch_validation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(
        rt, "_llm_summary", lambda p, **k: '{"items": [{"id": "m1", "summary": "x" * 500}]}'
    )
    body = _body(m1="short")
    monkeypatch.setattr(rt, "BRIEF_COMPRESS", True)
    monkeypatch.setattr(rt, "BRIEF_COMPRESS_CACHE_TTL", 0.0)
    # Force model call despite short total by using a tighter budget than the text.
    assert brief_compress.apply(body, 0) is body
    assert metrics._brief_items == 0
    for outcome in ("ok", "fallback", "busy", "timeout", "error"):
        metrics.record_brief_compress(outcome, 1.0)
    metrics.record_brief_compress_cache(True)
    metrics.record_brief_compressed_items(2)
    text = metrics.render()
    for outcome in ("ok", "fallback", "busy", "timeout", "error"):
        assert f'ai_memory_brief_compress_requests_total{{outcome="{outcome}"}}' in text
    assert 'ai_memory_brief_compress_cache_total{result="hit"} 1' in text
    assert "ai_memory_brief_compress_duration_seconds_sum" in text
    assert "ai_memory_brief_compressed_items_total 2" in text

    monkeypatch.setenv("AI_MEMORY_SECRETS_OVERLAY", "1")
    saved_env = dict(os.environ)
    saved_globals = {name: value for name, value in vars(rt).items() if name.isupper()}
    try:
        database = tmp_path / "secrets.sqlite"
        key_file = tmp_path / "secrets.key"
        monkeypatch.setenv("AI_MEMORY_SECRETS_PATH", str(database))
        monkeypatch.setenv("AI_MEMORY_SECRETS_KEY_FILE", str(key_file))
        monkeypatch.delenv("AI_MEMORY_SECRETS_KEY", raising=False)
        key_file.write_text("wrapping-key-for-tests\n", encoding="utf-8")
        key_file.chmod(0o600)
        views = {
            f["name"]: f
            for f in secret_store.field_views(
                "runtime",
                ["brief_compress", "brief_compress_timeout_ms", "brief_compress_cache_ttl"],
            )
        }
        assert views["brief_compress_cache_ttl"]["low"] == 0.0
        store = secret_store.SecretStore.open(database, "wrapping-key-for-tests")
        try:
            with pytest.raises(secret_store.SecretError):
                store.save("runtime", "default", {"brief_compress_cache_ttl": -1}, {}, select=True)
            store.save(
                "runtime",
                "default",
                {
                    "brief_compress": True,
                    "brief_compress_timeout_ms": 2000,
                    "brief_compress_cache_ttl": 0.0,
                },
                {},
                select=True,
            )
        finally:
            store.close()
        from app import ai_memory_background as bg

        applied, error = bg.apply_live_config("runtime")
        assert applied is True and error is None
        assert rt.BRIEF_COMPRESS is True and rt.BRIEF_COMPRESS_TIMEOUT_MS == 2000
        assert rt.BRIEF_COMPRESS_CACHE_TTL == 0.0
    finally:
        os.environ.clear()
        os.environ.update(saved_env)
        for name, value in saved_globals.items():
            setattr(rt, name, value)
