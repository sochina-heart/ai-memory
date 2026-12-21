"""统一 LLM 调用观测：请求/耗时/结果/超时、token、回退、健康接口与任务名。"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from app import ai_diagnostics as diag
from app import ai_memory_background as bg
from app import ai_memory_runtime as rt
from app import metrics, onnx_support, small_llm
from app import store as store_lib

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def clean_metrics(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(metrics, "_llm_requests", {})
    monkeypatch.setattr(metrics, "_llm_duration", {})
    monkeypatch.setattr(metrics, "_llm_tokens", {})
    monkeypatch.setattr(metrics, "_llm_fallbacks", {})
    monkeypatch.setattr(metrics, "_small_llm_requests", {})
    monkeypatch.setattr(metrics, "_small_llm_fallbacks", {})
    monkeypatch.setattr(metrics, "_onnx_requests", {})
    monkeypatch.setattr(metrics, "_onnx_duration", {})
    monkeypatch.setattr(metrics, "_onnx_flagged", {})
    monkeypatch.setattr(small_llm, "_PROVIDER", None)
    monkeypatch.setattr(small_llm, "_RUNNER", onnx_support.BoundedRunner("llm observe test"))
    monkeypatch.setattr(rt, "SMALL_LLM", False)
    yield


class _TextLLM:
    def __init__(self, responses: list[Any]) -> None:
        self.responses = list(responses)
        self.calls: list[tuple[list[dict[str, str]], dict[str, Any] | None]] = []

    def generate_response(
        self,
        messages: list[dict[str, str]],
        *,
        extra: dict[str, Any] | None = None,
    ) -> str:
        self.calls.append((list(messages), extra))
        value = self.responses.pop(0)
        if isinstance(value, BaseException):
            raise value
        return str(value)


class _UsageLLM:
    def __init__(self, responses: list[tuple[str, dict[str, Any]]]) -> None:
        self.responses = list(responses)

    def generate_with_usage(
        self,
        messages: list[dict[str, str]],
        *,
        extra: dict[str, Any] | None = None,
    ) -> tuple[str, dict[str, Any]]:
        del messages, extra
        return self.responses.pop(0)


def test_llm_summary_records_ok_empty_error_timeout_and_reraises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    primary = _TextLLM(["hello", "   ", RuntimeError("boom"), TimeoutError("timed out")])
    monkeypatch.setattr(rt, "memory", SimpleNamespace(llm=primary))
    assert rt._llm_summary("prompt", task="summary") == "hello"
    assert rt._llm_summary("prompt", task="summary") == "   "
    with pytest.raises(RuntimeError):
        rt._llm_summary("prompt", task="summary")
    with pytest.raises(TimeoutError):
        rt._llm_summary("prompt", task="summary")
    assert metrics._llm_requests == {
        ("summary", "ok"): 1,
        ("summary", "empty"): 1,
        ("summary", "error"): 1,
        ("summary", "timeout"): 1,
    }
    duration = metrics._llm_duration["summary"]
    assert duration[1] == 4 and duration[0] >= 0.0
    assert primary.calls[0][0][0]["content"]  # messages untouched
    assert primary.calls[0][1] is None


def test_empty_task_uses_unknown_and_small_model_paths_record_separately(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    primary = _TextLLM(["primary"])
    monkeypatch.setattr(rt, "memory", SimpleNamespace(llm=primary))
    assert rt._llm_summary("prompt") == "primary"
    assert ("unknown", "ok") in metrics._llm_requests

    monkeypatch.setattr(rt, "SMALL_LLM", True)
    monkeypatch.setattr(rt, "SMALL_LLM_RATIO", 1.0)
    monkeypatch.setattr(rt, "SMALL_LLM_TASKS", ("summary",))
    monkeypatch.setattr(rt, "SMALL_LLM_PROVIDER", "openai")
    monkeypatch.setattr(rt, "SMALL_LLM_MODEL", "small-model")
    monkeypatch.setattr(rt, "SMALL_LLM_DIR", "")
    monkeypatch.setattr(rt, "SMALL_LLM_TIMEOUT_MS", 5000)
    monkeypatch.setattr(rt, "SMALL_LLM_FALLBACK", True)
    monkeypatch.setattr(rt, "SMALL_LLM_MAX_TOKENS", 128)

    class Provider:
        def __init__(self, answers: list[str]) -> None:
            self.answers = list(answers)

        def generate(self, messages: list[dict[str, str]], *, max_tokens: int) -> str:
            del messages, max_tokens
            return self.answers.pop(0)

    provider = Provider(["small result", ""])
    monkeypatch.setattr(small_llm, "get_provider", lambda: provider)
    primary.responses = ["primary after fallback"]
    with metrics._lock:
        metrics._llm_requests.clear()
        metrics._llm_duration.clear()
    assert rt._llm_summary("prompt", task="summary") == "small result"
    assert metrics._llm_requests == {}
    assert metrics._small_llm_requests == {("summary", "ok"): 1}

    assert rt._llm_summary("prompt", task="summary") == "primary after fallback"
    assert metrics._small_llm_requests[("summary", "empty")] == 1
    assert metrics._small_llm_fallbacks["summary"] == 1
    assert metrics._llm_fallbacks == {("summary", "small_llm"): 1}
    assert metrics._llm_requests == {("summary", "ok"): 1}
    text = metrics.render()
    assert 'ai_memory_small_llm_requests_total{task="summary",outcome="empty"} 1' in text
    assert 'ai_memory_small_llm_fallbacks_total{task="summary"} 1' in text
    assert 'ai_memory_llm_fallbacks_total{task="summary",reason="small_llm"} 1' in text
    assert 'ai_memory_llm_requests_total{task="summary",outcome="ok"} 1' in text


def test_openai_compat_usage_tokens_and_metrics_rendering(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payloads = [
        {
            "choices": [{"message": {"content": "answer"}}],
            "usage": {"prompt_tokens": 3, "completion_tokens": 4, "total_tokens": 7},
        },
        {
            "choices": [{"message": {"content": "two"}}],
            "usage": {"input_tokens": 5, "output_tokens": 6},
        },
        {"choices": [{"message": {"content": "three"}}]},
    ]

    def fake_post(
        url: str, api_key: str, body: dict[str, Any], *, timeout: float
    ) -> dict[str, Any]:
        del url, api_key, body, timeout
        return payloads.pop(0)

    monkeypatch.setattr(store_lib, "_post_json", fake_post)
    client = store_lib.OpenAICompatLLM(base_url="https://llm.example/v1", api_key="k", model="m")
    text, usage = client.generate_with_usage([{"role": "user", "content": "q"}])
    assert text == "answer"
    assert usage == {"prompt_tokens": 3, "completion_tokens": 4, "total_tokens": 7}
    assert client.generate_response([{"role": "user", "content": "q"}]) == "two"

    rt.SMALL_LLM = False
    monkeypatch.setattr(rt, "memory", SimpleNamespace(llm=client))
    # Third response has no usage, so no token series is emitted for that task.
    assert rt._llm_summary("q", task="answer") == "three"
    assert metrics._llm_tokens == {}
    assert "ai_memory_llm_tokens_total{" not in metrics.render()

    monkeypatch.setattr(
        rt,
        "memory",
        SimpleNamespace(
            llm=_UsageLLM(
                [
                    ("ok", {"prompt_tokens": 3, "completion_tokens": 4}),
                    ("ok2", {"input_tokens": 5, "output_tokens": 6, "total_tokens": 20}),
                ]
            )
        ),
    )
    assert rt._llm_summary("q", task="answer") == "ok"
    assert rt._llm_summary("q", task="answer") == "ok2"
    assert metrics._llm_tokens == {
        ("answer", "prompt"): 8,
        ("answer", "completion"): 10,
        ("answer", "total"): 27,
    }
    text = metrics.render()
    assert 'ai_memory_llm_tokens_total{task="answer",kind="prompt"} 8' in text
    assert 'ai_memory_llm_tokens_total{task="answer",kind="completion"} 10' in text
    assert 'ai_memory_llm_tokens_total{task="answer",kind="total"} 27' in text


def test_task_names_on_diag_and_background_callers() -> None:
    llm = _TextLLM(["ok", RuntimeError("down")])
    assert diag.chat(llm, "sys", "prompt") == "ok"
    assert metrics._llm_requests == {("diagnostic", "ok"): 1}
    with pytest.raises(RuntimeError):
        diag.chat(llm, "sys", "prompt")
    assert metrics._llm_requests[("diagnostic", "error")] == 1

    llm.responses = ["explicit"]
    assert diag.chat(llm, "sys", "prompt", task="answer") == "explicit"
    assert metrics._llm_requests[("answer", "ok")] == 1

    expected = {
        "app/eval_answer.py": ['task="answer"', 'task="answer_judge"'],
        "app/conflict_review.py": ['task="conflict_review"'],
        "app/gap_clusters.py": ['task="gap_cluster"'],
        "app/dedupe_review.py": ['task="dedupe_review"'],
        "scripts/eval-recall.py": ['task="eval_generate"'],
    }
    for relative, markers in expected.items():
        source = (ROOT / relative).read_text(encoding="utf-8")
        for marker in markers:
            assert marker in source, f"{relative} missing {marker}"


def test_metrics_labels_truncate_to_32_and_render_sorted() -> None:
    long_task = "t" * 40
    long_outcome = "o" * 40
    long_reason = "r" * 40
    metrics.record_llm_request(long_task, long_outcome, 10.0)
    metrics.record_llm_request("zeta", "ok", 10.0)
    metrics.record_llm_request("alpha", "ok", 10.0)
    metrics.record_llm_tokens(long_task, prompt_tokens=1)
    metrics.record_llm_fallback(long_task, long_reason)
    text = metrics.render()
    short = "t" * 32
    assert f'ai_memory_llm_requests_total{{task="{short}",outcome="{"o" * 32}"}} 1' in text
    assert f'ai_memory_llm_tokens_total{{task="{short}",kind="prompt"}} 1' in text
    assert f'ai_memory_llm_fallbacks_total{{task="{short}",reason="{"r" * 32}"}} 1' in text
    assert 'ai_memory_llm_duration_seconds_count{task="t' in text
    assert text.index('ai_memory_llm_requests_total{task="alpha"') < text.index(
        'ai_memory_llm_requests_total{task="zeta"'
    )
    assert long_task not in text


def test_llm_snapshot_in_memory_health_and_read_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    metrics.record_llm_request("answer", "ok", 12.0)
    metrics.record_llm_request("answer", "error", 8.0)
    metrics.record_llm_request("answer", "ok", 4.0)
    metrics.record_llm_tokens("answer", prompt_tokens=10, completion_tokens=5, total_tokens=15)
    metrics.record_llm_fallback("answer", "small_llm")
    snapshot = metrics.llm_snapshot()
    assert snapshot["requests"] == {"answer": {"ok": 2, "error": 1}}
    duration = snapshot["duration_ms"]["answer"]
    assert duration["count"] == 3
    assert duration["total_ms"] == pytest.approx(24.0)
    assert duration["avg_ms"] == pytest.approx(8.0)
    assert snapshot["tokens"] == {"answer": {"prompt": 10, "completion": 5, "total": 15}}
    assert snapshot["fallbacks"] == {"answer": {"small_llm": 1}}

    monkeypatch.setattr(rt, "QDRANT_CLIENT", None)
    health = bg.memory_health()
    assert health["ok"] is True
    assert health["llm"] == snapshot

    def fail() -> dict[str, Any]:
        raise RuntimeError("boom")

    monkeypatch.setattr(metrics, "llm_snapshot", fail)
    assert bg._llm_observe_status() == {"error": "status_unavailable"}
    fallback = bg.memory_health()
    assert fallback["ok"] is True
    assert fallback["llm"] == {"error": "status_unavailable"}


def test_llm_summary_forwards_options_and_falls_back_on_type_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[tuple[list[dict[str, str]], dict[str, Any] | None]] = []

    class OptionsLLM:
        def generate_response(
            self,
            messages: list[dict[str, str]],
            *,
            extra: dict[str, Any] | None = None,
        ) -> str:
            seen.append((list(messages), extra))
            return "ok"

    monkeypatch.setattr(rt, "memory", SimpleNamespace(llm=OptionsLLM()))
    assert rt._llm_summary("prompt", task="summary", options={"temperature": 0.2}) == "ok"
    assert seen[-1][1] == {"temperature": 0.2}

    class NoExtraLLM:
        def generate_response(self, messages: list[dict[str, str]]) -> str:
            assert messages and messages[-1]["content"] == "prompt"
            return "fallback-ok"

    monkeypatch.setattr(rt, "memory", SimpleNamespace(llm=NoExtraLLM()))
    assert rt._llm_summary("prompt", task="summary", options={"temperature": 0.2}) == "fallback-ok"
