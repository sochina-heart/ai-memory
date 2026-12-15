"""How the suite marks the data it writes.

Two marks, because they answer different questions:

* **Process mark** — `tests/conftest.py` sets `AI_MEMORY_ORIGIN=test`, and
  `app/review_queue.enqueue` stamps that value into the row's `origin` column.
  Every queue row written by a test run is therefore distinguishable from real
  traffic with one `WHERE origin = 'test'`, even when the fixture that was
  supposed to redirect the write had already failed.
* **User mark** — new tests build user ids with `test_user()`, so they read as
  `test:alice` rather than `alice`. Qdrant payloads carry the id too, which is
  what makes a stray point findable there.

Older tests still say `global` / `alice`: they run inside the fake world and
never reach a database, so rewriting them would buy nothing. The process mark
covers them the moment they do.

`scripts/purge_test_data.py` understands both.
"""

from __future__ import annotations

TEST_ORIGIN = "test"
TEST_USER_PREFIX = "test:"


def test_user(name: str = "global") -> str:
    """`alice` -> `test:alice`. Idempotent, so a helper can be nested."""
    cleaned = (name or "global").strip() or "global"
    if cleaned.startswith(TEST_USER_PREFIX):
        return cleaned
    return TEST_USER_PREFIX + cleaned


def is_test_user(user_id: str | None) -> bool:
    return (user_id or "").strip().startswith(TEST_USER_PREFIX)
