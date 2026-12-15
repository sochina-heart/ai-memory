"""Who wrote a row: the running service, or a test process.

A test run that reaches a live database is indistinguishable from real traffic
once the row is in. In one production incident the queue held `srv1` / `srv2` / `sum1`,
each showing as "memory not found" and each one a fixture that had escaped the
suite. Deleting them meant guessing from the id shape.

So every queue row carries an origin. The service writes `app`; `tests/conftest`
sets `AI_MEMORY_ORIGIN=test` for the whole session, which makes every write the suite
leaves behind readable, countable, and deletable with one query.

Only these two values exist. An unknown or empty value reads as `app`: a typo in
one developer's shell must not silently mark real memories as test data.
"""

from __future__ import annotations

import os

APP = "app"
TEST = "test"
ALL = (APP, TEST)

_ENV = "AI_MEMORY_ORIGIN"


def current() -> str:
    """Origin for rows being written right now."""
    raw = (os.getenv(_ENV) or "").strip().lower()
    return raw if raw in ALL else APP


def is_test(value: str | None) -> bool:
    return (value or "").strip().lower() == TEST
