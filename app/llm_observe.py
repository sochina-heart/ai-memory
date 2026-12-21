"""Unified timing, failure, fallback, and token observation for background LLM calls.

The local small model already has its own counters. This wrapper covers every
other background call (runtime summary tasks and diagnostic helpers) without
changing routing, retries, or timeout behavior.
"""

from __future__ import annotations

import socket
import time
from collections.abc import Mapping, Sequence
from typing import Any

from app import ai_memory_runtime as rt


def _is_timeout(exc: BaseException) -> bool:
    if isinstance(exc, (TimeoutError, socket.timeout)):
        return True
    name = type(exc).__name__.lower()
    if "timeout" in name:
        return True
    return "timed out" in str(exc).lower() or "timeout" in str(exc).lower()


def _usage_tokens(usage: Any) -> tuple[int, int, int]:
    if not isinstance(usage, Mapping):
        return (0, 0, 0)
    prompt = usage.get("prompt_tokens", usage.get("input_tokens"))
    completion = usage.get("completion_tokens", usage.get("output_tokens"))
    total = usage.get("total_tokens")

    def number(value: Any) -> int:
        try:
            return max(0, int(value or 0))
        except (TypeError, ValueError):
            return 0

    prompt_n = number(prompt)
    completion_n = number(completion)
    total_n = number(total)
    if total_n <= 0 and (prompt_n or completion_n):
        total_n = prompt_n + completion_n
    return prompt_n, completion_n, total_n


def _text(raw: Any) -> str:
    if isinstance(raw, str):
        return raw
    if isinstance(raw, Mapping):
        for key in ("content", "text"):
            value = raw.get(key)
            if isinstance(value, str):
                return value
    return str(raw or "")


def _record(task: str, outcome: str, elapsed_ms: float, usage: Any = None) -> None:
    try:
        from app import metrics

        metrics.record_llm_request(task, outcome, elapsed_ms)
        prompt_n, completion_n, total_n = _usage_tokens(usage)
        if prompt_n or completion_n or total_n:
            metrics.record_llm_tokens(
                task,
                prompt_tokens=prompt_n,
                completion_tokens=completion_n,
                total_tokens=total_n,
            )
    except Exception:
        rt.logger.debug("llm observation record failed", exc_info=True)


def record_fallback(task: str, reason: str = "small_llm") -> None:
    try:
        from app import metrics

        metrics.record_llm_fallback(task, reason)
    except Exception:
        rt.logger.debug("llm fallback observation failed", exc_info=True)


def invoke(
    llm: Any,
    messages: Sequence[dict[str, str]],
    *,
    task: str,
    options: Mapping[str, Any] | None = None,
) -> str:
    """Call one LLM, record timing/outcome/usage, and re-raise failures untouched."""
    started = time.perf_counter()
    usage: Any = None
    try:
        if hasattr(llm, "generate_with_usage") and callable(llm.generate_with_usage):
            raw, usage = llm.generate_with_usage(
                messages=list(messages), extra=dict(options) if options else None
            )
        else:
            generate = llm.generate_response
            if options:
                try:
                    raw = generate(messages=list(messages), extra=dict(options))
                except TypeError:
                    raw = generate(messages=list(messages))
            else:
                raw = generate(messages=list(messages))
    except Exception as exc:
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        _record(task, "timeout" if _is_timeout(exc) else "error", elapsed_ms)
        raise
    elapsed_ms = (time.perf_counter() - started) * 1000.0
    if usage is None and isinstance(raw, Mapping):
        usage = raw.get("usage")
    text = _text(raw)
    _record(task, "ok" if text.strip() else "empty", elapsed_ms, usage)
    return text
