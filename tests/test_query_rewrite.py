"""查询改写：解析、触发、回退、多查询合并与离线消融脚本。"""

from __future__ import annotations

import importlib.util
import os
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from app import ai_memory_runtime as rt
from app import ai_memory_search as search_mod
from app import onnx_support, query_rewrite
from tests.doc_fakes import screen_result


@pytest.fixture(autouse=True)
def isolated(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(query_rewrite, "_RUNNER", onnx_support.BoundedRunner("test rewrite"))
    monkeypatch.setattr(rt, "screen_secret", lambda text, tool: screen_result("allow", text))


def test_rewrite_screens_query_and_reject_skips_model(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[tuple[str, str]] = []
    asked: list[str] = []

    def screen(text: str, tool: str) -> Any:
        seen.append((text, tool))
        return screen_result("reject" if "secret" in text else "redact", "safe query")

    monkeypatch.setattr(rt, "screen_secret", screen)
    monkeypatch.setattr(
        query_rewrite, "_ask_llm", lambda q, m, c: asked.append(q) or "first\nsecond"
    )
    assert query_rewrite.rewrite_queries("") is None
    assert query_rewrite.rewrite_queries("contains secret") is None
    assert asked == []
    result = query_rewrite.rewrite_queries("raw query")
    assert result is not None and result.mode == "rewrite"
    assert result.queries == ("first",)
    assert seen == [("contains secret", "memory_search"), ("raw query", "memory_search")]
    assert asked == ["safe query"]
    invalid = query_rewrite.rewrite_queries("raw query", mode="bogus")
    assert invalid is not None and invalid.mode == "rewrite"


def test_rewrite_strategy_parsing_fences_hyde_and_multi(monkeypatch: pytest.MonkeyPatch) -> None:
    responses = iter(
        [
            '```\n"quoted line"\nsecond line\n```',
            "h1\n  h2" + "字" * 2000,
            '["one", "one", "two", "three", "four"]',
            "1. alpha\n- beta\n* gamma\n- delta\n- epsilon",
            "",
            "   ",
        ]
    )
    monkeypatch.setattr(query_rewrite, "_ask_llm", lambda q, m, c: next(responses))
    assert query_rewrite.rewrite_queries("q", mode="rewrite").queries == ("quoted line",)
    hyde = query_rewrite.rewrite_queries("q", mode="hyde")
    assert hyde is not None and len(hyde.queries[0]) == 1200
    assert "\n" not in hyde.queries[0]
    multi = query_rewrite.rewrite_queries("q", mode="multi", count=2)
    assert multi is not None and multi.queries == ("one", "two")
    fallback = query_rewrite.rewrite_queries("q", mode="multi", count=3)
    assert fallback is not None and fallback.queries == ("alpha", "beta", "gamma")
    assert query_rewrite.rewrite_queries("q") is None
    assert query_rewrite.rewrite_queries("q", mode="hyde") is None


def _install_core(monkeypatch: pytest.MonkeyPatch, responses: dict[str, Any]) -> list[str]:
    calls: list[str] = []

    def fake_core(query: str, **kwargs: Any) -> dict[str, Any]:
        calls.append(query)
        payload = responses.get(query)
        if isinstance(payload, Exception):
            raise payload
        if callable(payload):
            payload = payload()
        if not isinstance(payload, dict):
            payload = {"ok": True, "query": query, "results": [], "mode": "hybrid", "count": 0}
        started = time.perf_counter()
        timing = search_mod._SearchTiming()
        token = search_mod._SEARCH_TIMING.set(timing)
        try:
            return search_mod._finish_search(dict(payload), started, "memory_search", ())
        finally:
            search_mod._SEARCH_TIMING.reset(token)

    monkeypatch.setattr(search_mod, "_memory_search_core", fake_core)
    return calls


def test_default_off_keeps_structure_and_normal_hit_does_not_rewrite(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = {
        "ok": True,
        "query": "orig",
        "mode": "hybrid",
        "count": 1,
        "results": [{"id": "m1", "memory": "hit"}],
    }
    _install_core(monkeypatch, {"orig": payload})
    monkeypatch.setattr(rt, "QUERY_REWRITE", False)
    called: list[str] = []
    monkeypatch.setattr(
        search_mod,
        "query_rewrite",
        SimpleNamespace(rewrite_queries=lambda *a, **k: called.append("x") or None),
        raising=False,
    )
    result = search_mod.memory_search("orig")
    assert result["ok"] is True and result["query"] == "orig"
    assert result["results"][0]["id"] == "m1"
    assert "elapsed_ms" in result and "rewrite" not in result
    assert called == []

    monkeypatch.setattr(rt, "QUERY_REWRITE", True)
    monkeypatch.setattr(query_rewrite, "rewrite_queries", lambda *a, **k: _boom())
    normal = search_mod.memory_search("orig")
    assert "rewrite" not in normal
    assert search_mod._rewrite_triggered({"ok": True, "results": [], "note": "no_relevant_match"})
    assert search_mod._rewrite_triggered({"ok": True, "results": [], "note": ""})
    assert not search_mod._rewrite_triggered(
        {"ok": True, "results": [{"id": "a"}], "mode": "semantic", "count": 1, "score": 0.9}
    )


def _boom() -> Any:
    raise AssertionError("rewrite should not be called")


def test_rewrite_success_returns_child_and_logs_rewrite_ms(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _install_core(
        monkeypatch,
        {
            "orig": {
                "ok": True,
                "query": "orig",
                "mode": "hybrid",
                "count": 0,
                "results": [],
                "note": "no_relevant_match",
            },
            "better": {
                "ok": True,
                "query": "better",
                "mode": "hybrid",
                "count": 1,
                "results": [{"id": "m1", "memory": "hit"}],
            },
        },
    )
    monkeypatch.setattr(rt, "QUERY_REWRITE", True)
    monkeypatch.setattr(
        query_rewrite,
        "rewrite_queries",
        lambda *a, **k: query_rewrite.RewriteResult("rewrite", ("better",), 3.0),
    )
    activity: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(
        rt, "ACTIVITY", SimpleNamespace(record=lambda label, p: activity.append((label, dict(p))))
    )
    token = rt.QUIET_READ.set(True)
    try:
        with caplog.at_level("INFO", logger="ai-memory-mcp"):
            result = search_mod.memory_search("orig")
    finally:
        rt.QUIET_READ.reset(token)
    assert result["query"] == "orig"
    assert result["results"][0]["id"] == "m1"
    assert result["rewrite"]["applied"] is True
    assert result["rewrite"]["mode"] == "rewrite"
    assert result["rewrite"]["queries"] == ["better"]
    assert "memory_search timing" in caplog.text and "rewrite_ms=" in caplog.text
    assert len(activity) == 1


def test_rewrite_failure_keeps_original_result_and_marks_not_applied(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original = {
        "ok": True,
        "query": "orig",
        "mode": "hybrid",
        "count": 1,
        "results": [{"id": "m1", "memory": "hit"}],
        "note": "no_relevant_match",
    }
    _install_core(
        monkeypatch, {"orig": original, "better": {"ok": True, "results": [], "count": 0}}
    )
    monkeypatch.setattr(rt, "QUERY_REWRITE", True)
    monkeypatch.setattr(query_rewrite, "rewrite_queries", lambda *a, **k: None)
    result = search_mod.memory_search("orig")
    assert result["results"] == original["results"]
    assert result["rewrite"]["applied"] is False
    assert result["rewrite"]["reason"] == "unavailable"
    assert "elapsed_ms" in result["rewrite"]

    monkeypatch.setattr(
        query_rewrite,
        "rewrite_queries",
        lambda *a, **k: query_rewrite.RewriteResult("rewrite", ("better",), 1.0),
    )
    no_child = search_mod.memory_search("orig")
    assert no_child["results"] == original["results"]
    assert no_child["rewrite"]["applied"] is False
    assert no_child["rewrite"]["queries"] == ["better"]


def test_hyde_and_multi_modes_use_generated_queries_and_rrf_merge(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_core(
        monkeypatch,
        {
            "orig": {
                "ok": True,
                "query": "orig",
                "mode": "hybrid",
                "count": 1,
                "results": [{"id": "m1", "memory": "a"}],
                "note": "no_relevant_match",
                "related": ["x"],
            },
            "hypo": {
                "ok": True,
                "query": "hypo",
                "mode": "hybrid",
                "count": 1,
                "results": [{"id": "m2", "memory": "b"}],
            },
            "v1": {
                "ok": True,
                "query": "v1",
                "mode": "hybrid",
                "count": 2,
                "results": [{"id": "m1", "memory": "a"}, {"id": "m2", "memory": "b"}],
            },
            "v2": {
                "ok": True,
                "query": "v2",
                "mode": "hybrid",
                "count": 1,
                "results": [{"id": "m2", "memory": "b"}],
            },
        },
    )
    monkeypatch.setattr(rt, "QUERY_REWRITE", True)
    monkeypatch.setattr(
        query_rewrite,
        "rewrite_queries",
        lambda q, *a, **k: query_rewrite.RewriteResult("hyde", ("hypo",), 1.0),
    )

    hyde = search_mod.memory_search("orig")
    assert hyde["results"][0]["id"] == "m2" and hyde["query"] == "orig"
    assert hyde["rewrite"]["mode"] == "hyde" and hyde["rewrite"]["applied"] is True

    def rewrite_multi(q: str, **kwargs: Any) -> Any:
        return query_rewrite.RewriteResult("multi", ("v1", "v2"), 1.0)

    monkeypatch.setattr(query_rewrite, "rewrite_queries", rewrite_multi)
    multi = search_mod.memory_search("orig", limit=2, max_tokens=1)
    assert multi["query"] == "orig"
    assert multi["results"][0]["id"] == "m1"
    assert "related" not in multi
    assert "truncated" in multi and "omitted" in multi
    assert multi["rewrite"]["queries"] == ["v1", "v2"]


def test_busy_rewrite_falls_back_original_and_secret_request_not_logged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_core(
        monkeypatch,
        {
            "orig": {
                "ok": True,
                "query": "orig",
                "mode": "hybrid",
                "count": 0,
                "results": [],
                "note": "no_relevant_match",
            }
        },
    )
    monkeypatch.setattr(rt, "QUERY_REWRITE", True)
    started = threading.Event()
    release = threading.Event()

    def slow_ask(query: str, mode: str, count: int) -> str:
        started.set()
        release.wait(2)
        return "RAW-RESPONSE-SENTINEL"

    monkeypatch.setattr(query_rewrite, "_ask_llm", slow_ask)
    thread = threading.Thread(target=lambda: query_rewrite.rewrite_queries("orig"))
    thread.start()
    assert started.wait(1)
    before = time.perf_counter()
    result = search_mod.memory_search("orig")
    assert time.perf_counter() - before < 0.3
    assert result["rewrite"]["applied"] is False
    assert result["query"] == "orig"
    assert "RAW-RESPONSE-SENTINEL" not in repr(result)
    release.set()
    thread.join(2)
    monkeypatch.setattr(rt, "screen_secret", lambda text, tool: screen_result("reject", ""))
    assert query_rewrite.rewrite_queries("secret query") is None


def test_eval_rewrite_script_cli_arguments_and_failures(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    root = Path(__file__).resolve().parents[1]
    spec = importlib.util.spec_from_file_location(
        "eval_rewrite_script", root / "scripts/eval-rewrite.py"
    )
    assert spec and spec.loader
    script = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(script)
    captured: dict[str, Any] = {}
    monkeypatch.setattr(script.rt, "load_secret_guard", lambda: None)

    def fake_run(questions: Path, **kwargs: Any) -> dict[str, Any]:
        captured["questions"] = questions
        captured.update(kwargs)
        return {
            "ok": True,
            "report": str(tmp_path / "r.json"),
            "summary": {
                "queries": 1,
                "baseline": {"recall_at_5": 1.0, "top1": 1.0},
                "modes": {
                    "hyde": {
                        "recall_at_5": 1.0,
                        "recall_delta": 0.0,
                        "top1": 1.0,
                        "top1_delta": 0.0,
                        "latency_p50_ms": 1.0,
                        "abstain_returned": 0,
                        "abstain_queries": 1,
                        "rewrite_fallbacks": 0,
                    }
                },
            },
        }

    monkeypatch.setattr(script.rewrite_eval, "run", fake_run)
    assert (
        script.main(
            ["--questions", str(tmp_path / "q.json"), "--modes", "hyde,bogus", "--top-k", "99"]
        )
        == 0
    )
    assert captured["questions"] == tmp_path / "q.json"
    assert captured["modes"] == ["hyde"] and captured["top_k"] == 20
    assert script.main(["--questions", str(tmp_path / "q.json"), "--modes", "bogus"]) == 1
    monkeypatch.setattr(
        script.rewrite_eval, "run", lambda *a, **k: {"ok": False, "error": "没有可用题面"}
    )
    assert script.main(["--questions", str(tmp_path / "missing.json")]) == 1


def test_runtime_rewrite_fields_validation_hot_reload_and_mode_fallback(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    from app import ai_memory_background as bg
    from app import secret_store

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
        assert rt.parse_rewrite_eval_modes("hyde,rewrite,hyde") == ("hyde", "rewrite")
        with caplog.at_level("WARNING", logger="ai-memory-mcp"):
            assert rt.parse_rewrite_eval_modes("bogus") == ("rewrite", "hyde", "multi")
        assert "AI_MEMORY_REWRITE_EVAL_MODES" in caplog.text
        fields = [
            "query_rewrite",
            "query_rewrite_mode",
            "query_rewrite_count",
            "query_rewrite_timeout_ms",
        ]
        views = {f["name"]: f for f in secret_store.field_views("runtime", fields)}
        assert views["query_rewrite_mode"]["choices"] == ["rewrite", "hyde", "multi"]
        store = secret_store.SecretStore.open(database, "wrapping-key-for-tests")
        try:
            with pytest.raises(secret_store.SecretError):
                store.save("runtime", "default", {"query_rewrite_mode": "bogus"}, {}, select=True)
            with pytest.raises(secret_store.SecretError):
                store.save("runtime", "default", {"query_rewrite_timeout_ms": 50}, {}, select=True)
            store.save(
                "runtime",
                "default",
                {
                    "query_rewrite": True,
                    "query_rewrite_mode": "hyde",
                    "query_rewrite_count": 4,
                    "query_rewrite_timeout_ms": 2500,
                },
                {},
                select=True,
            )
        finally:
            store.close()
        applied, error = bg.apply_live_config("runtime")
        assert applied is True and error is None
        assert rt.QUERY_REWRITE is True and rt.QUERY_REWRITE_MODE == "hyde"
        assert rt.QUERY_REWRITE_COUNT == 4 and rt.QUERY_REWRITE_TIMEOUT_MS == 2500
    finally:
        os.environ.clear()
        os.environ.update(saved_env)
        for name, value in saved_globals.items():
            setattr(rt, name, value)
