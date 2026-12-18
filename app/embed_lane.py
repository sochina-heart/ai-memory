"""One in-flight call to the local embedding server.

Foreground requests (search, memory_add, memory_update, core slots) cut in
front of background extraction. The lane covers only the embedding HTTP call.
A remote LLM call must not hold it. An in-flight call finishes; the next
background call waits.
"""

from __future__ import annotations

import contextvars
import logging
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager

logger = logging.getLogger("ai-memory-mcp")

_LANE: contextvars.ContextVar[str] = contextvars.ContextVar("embed_lane", default="foreground")
_condition = threading.Condition(threading.Lock())
_owner: int | None = None
_depth = 0
_foreground_waiters = 0


def use_background() -> None:
    """Mark this thread's embeds as background. Request threads stay foreground."""
    _LANE.set("background")


def current() -> str:
    """Lane this thread will take when the caller does not pass one."""
    return _priority(None)


def foreground_waiting() -> bool:
    with _condition:
        return _foreground_waiters > 0


def pause_for_foreground(stop: threading.Event, interval: float = 0.05) -> bool:
    """Sleep while a foreground embed is queued. True means the loop should stop."""
    while foreground_waiting():
        if stop.is_set() or stop.wait(interval):
            return True
    return stop.is_set()


def _priority(priority: str | None) -> str:
    chosen = priority or _LANE.get()
    if chosen not in {"foreground", "background"}:
        return "foreground"
    return chosen


def _acquire(priority: str) -> tuple[bool, float]:
    """Take the lane. The first value is True when this thread did not already hold it."""
    global _owner, _depth, _foreground_waiters
    me = threading.get_ident()
    started = time.perf_counter()
    with _condition:
        if _owner == me:
            _depth += 1
            return False, 0.0
        waiting = priority == "foreground"
        if waiting:
            _foreground_waiters += 1
        try:
            while _owner is not None or (not waiting and _foreground_waiters > 0):
                _condition.wait()
        finally:
            if waiting:
                _foreground_waiters -= 1
        _owner = me
        _depth = 1
    return True, (time.perf_counter() - started) * 1000.0


def _release() -> None:
    global _owner, _depth
    me = threading.get_ident()
    with _condition:
        if _owner != me:
            return
        _depth -= 1
        if _depth == 0:
            _owner = None
            _condition.notify_all()


@contextmanager
def hold(priority: str | None = None) -> Iterator[None]:
    """Hold the lane around one embedding HTTP call, or a same-thread batch of them."""
    chosen = _priority(priority)
    outermost, wait_ms = _acquire(chosen)
    started = time.perf_counter()
    try:
        yield
    finally:
        call_ms = (time.perf_counter() - started) * 1000.0
        _release()
        if outermost:
            logger.info(
                "embed lane=%s wait_ms=%.1f call_ms=%.1f",
                chosen,
                wait_ms,
                call_ms,
            )
