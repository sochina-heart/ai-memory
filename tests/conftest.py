"""Environment defaults for the test session.

`app.ai_memory_mcp` reads its settings at import time. These values exist only so the
module can be imported; no test opens a socket, because the client itself is
built lazily and every test injects fakes. `setdefault` keeps a developer's
real `.env` from leaking into assertions. The secrets store is left unread so a
local `data/secrets.sqlite` cannot replace these fixtures.
"""

from __future__ import annotations

import logging
import os
import tempfile
from pathlib import Path

import pytest

os.environ["AI_MEMORY_SECRETS_OVERLAY"] = "0"
os.environ["AI_MEMORY_SECRETS_ROTATE"] = "0"
# Keep the code-seeded dictionary table out of the developer's data/ directory.
os.environ.setdefault(
    "AI_MEMORY_DICTIONARY_DB",
    str(Path(tempfile.mkdtemp(prefix="ai-memory-dict-")) / "dictionary.sqlite"),
)
os.environ.setdefault("AI_MEMORY_API_KEY", "test-key")
os.environ.setdefault("AI_MEMORY_BASE_URL", "http://127.0.0.1:9")
os.environ.setdefault("AI_MEMORY_EMBED_API_KEY", "test-key")
os.environ.setdefault("AI_MEMORY_EMBED_BASE_URL", "http://127.0.0.1:9")
# The activity journal writes under data/ unless this is off. Force it off so a
# developer shell or .env cannot drop request rows into the repo during tests.
os.environ["AI_MEMORY_ACTIVITY"] = "0"
# Every row the suite writes is stamped `test` (see app/data_origin.py), so a
# leftover in a live database can be found and removed instead of guessed at.
# Set after the operator env is read: a real .env must not override this.
os.environ["AI_MEMORY_ORIGIN"] = "test"
# The suite injects a silent guard so `both` does not require ONNX weights.
os.environ["AI_MEMORY_SECRET_POLICY"] = "both"
os.environ["AI_MEMORY_GUARD_DIR"] = ""
# An operator .env may point Graphiti at its own Bolt port. Keep that out of
# the suite; load_dotenv will not override a value that is already set.
os.environ.setdefault("AI_MEMORY_GRAPHITI_URI", "")

# Shared World / dual-patch fixture for MCP and eval tests.
pytest_plugins = ["tests.fakes", "tests.doc_fakes"]


_LIVE_DATA = Path(__file__).resolve().parent.parent / "data"
_LIVE_BEFORE: dict[str, tuple[int, int]] = {}


def _live_databases() -> dict[str, tuple[int, int]]:
    """Size and mtime of every SQLite file in the repo's data/ directory."""
    found: dict[str, tuple[int, int]] = {}
    if not _LIVE_DATA.is_dir():
        return found
    for path in _LIVE_DATA.glob("*.sqlite*"):
        try:
            status = path.stat()
        except OSError:
            continue
        found[path.name] = (status.st_size, status.st_mtime_ns)
    return found


@pytest.fixture(autouse=True)
def isolated_history_db(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """队列、运行记录和文档历史共用一个 SQLite。

    不隔离的话，任何走到 `review_queue.enqueue` 的用例都会往跑测试那台机器的
    活库里插行 —— 2026-12-13 就在 服务器 上留下过 `srv1` / `srv2` / `sum1` 三条
    假记忆，页面上显示成「memory not found」且点不动。autouse 先于其它夹具执行，
    自己指定这个库的用例仍可覆盖。
    """
    monkeypatch.setattr("app.ai_memory_runtime.BACKUP_HISTORY_DB", tmp_path / "history.sqlite")


@pytest.fixture(autouse=True)
def live_database_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    """测试进程不许打开仓库 `data/` 下的 SQLite。

    隔离靠夹具，兜底靠这道墙：夹具里挂的是 tmp_path，可一旦哪个用例显式传了
    活库路径（或者某个新模块自己拼了默认路径），行就又落到真实数据里。与其等
    页面上出现一条点不动的记录，不如让它在测试里当场报错。
    """
    from app import audit_log

    original = audit_log.connect
    root = _LIVE_DATA.resolve()

    def guarded(path: Path | str):
        try:
            target = Path(path).resolve()
        except (OSError, RuntimeError):
            return original(path)
        if target == root or root in target.parents:
            raise AssertionError(
                f"test tried to open the live database at {target}; "
                "point the fixture at tmp_path instead"
            )
        return original(path)

    monkeypatch.setattr(audit_log, "connect", guarded)


_INTEGRATION_ENABLED = os.getenv("AI_MEMORY_INTEGRATION", "").strip().lower() in {
    "1",
    "true",
    "yes",
}


def pytest_configure(config) -> None:  # noqa: ANN001
    """Keep production rotating logs out of the test run; stderr handlers stay."""
    _LIVE_BEFORE.update(_live_databases())
    config.addinivalue_line(
        "markers",
        "integration: live Qdrant tests against a dedicated *_test collection",
    )
    from app import ai_memory_runtime

    class _SilentGuard:
        def detect(self, text: str) -> list:
            del text
            return []

    ai_memory_runtime.GUARD = _SilentGuard()
    logger = ai_memory_runtime.logger
    for handler in list(logger.handlers):
        if isinstance(handler, logging.FileHandler):
            logger.removeHandler(handler)
            handler.close()


def pytest_terminal_summary(terminalreporter, exitstatus, config) -> None:  # noqa: ANN001
    """Show the retrieval ruler even when pytest captures the test's stdout."""
    del exitstatus, config

    after = _live_databases()
    touched = sorted(name for name, stamp in after.items() if _LIVE_BEFORE.get(name) != stamp)
    if touched:
        terminalreporter.write_sep("!", "live database touched during this run")
        for name in touched:
            terminalreporter.write_line(f"  {_LIVE_DATA / name}")
        terminalreporter.write_line(
            "  测试进程不该写活库。若不是本机服务同时在跑，用 "
            "`python scripts/purge_test_data.py` 查一遍。"
        )

    from tests import eval_retrieval

    table = eval_retrieval.LAST_TABLE
    if not table:
        return
    terminalreporter.write_sep("-", "retrieval eval")
    for line in table.splitlines():
        terminalreporter.write_line(line)


def pytest_ignore_collect(collection_path: Path, config) -> bool:  # noqa: ANN001
    """Keep 服务器 integration tests out of the default suite."""
    del config
    if _INTEGRATION_ENABLED:
        return False
    return "integration" in Path(collection_path).parts
