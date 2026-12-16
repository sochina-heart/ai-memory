"""Failure streaks for the live graph.

Three consecutive failures open a 30 second window. The Graphiti HTTP client
used by the graph page stops calling while that window is open. Search still
calls Graphiti; it only shares the open flag so `/metrics` can see the streak.
The retired projection breaker stays on ``MemoryGraph``.
"""

from __future__ import annotations

import threading
import time

_FAILURES = 3
_COOLDOWN_S = 30.0


class Breaker:
    def __init__(self, *, failures: int = _FAILURES, cooldown: float = _COOLDOWN_S) -> None:
        self._need = max(1, failures)
        self._cooldown = max(0.0, cooldown)
        self._failures = 0
        self._open_until = 0.0
        self._lock = threading.Lock()

    def open(self) -> bool:
        with self._lock:
            return time.monotonic() < self._open_until

    def fail(self) -> bool:
        """Count one failure. True when this call is the one that opens the window."""
        with self._lock:
            self._failures += 1
            now = time.monotonic()
            if self._failures >= self._need and now >= self._open_until:
                self._open_until = now + self._cooldown
                return True
            return False

    def ok(self) -> None:
        with self._lock:
            self._failures = 0
            self._open_until = 0.0


http = Breaker()
search = Breaker()


def graphiti_open() -> bool:
    return http.open() or search.open()
