"""CLI 审核：审核列表、单条/批量决定、diff 与终端逐条循环。"""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from app import ai_memory_runtime as rt
from app import ai_memory_search as search
from app import ai_memory_write, review_api, review_queue
from tests.fakes import World

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location(
    "ai_memory_cli_review", ROOT / "cli" / "ai-memory.py"
)
assert _spec and _spec.loader
cli = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cli)


@pytest.fixture()
def review_db(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    database = tmp_path / "history.sqlite"
    monkeypatch.setattr(rt, "BACKUP_HISTORY_DB", database)
    return database


def _enqueue(
    database: Path,
    memory_id: str,
    *,
    tool: str = "distill",
    project: str = "ai-memory",
) -> None:
    assert (
        review_queue.enqueue(
            database,
            tool=tool,
            memory_id=memory_id,
            user_id="global",
            project=project,
        )
        is not None
    )


def test_review_list_defaults_to_pending_returns_excerpt_and_validates_limit(
    review_db: Path, world: World
) -> None:
    world.add("m1", "已采纳的正文")
    world.add("m2", "待审的正文")
    world.add("m3", "长" * 300)
    _enqueue(review_db, "m1", tool="evolve")
    _enqueue(review_db, "m2", tool="distill", project="ai-memory")
    _enqueue(review_db, "m3", tool="absorb")
    review_queue.set_status(review_db, "m1", "accepted")

    result = review_api.memory_review_list()
    assert result["ok"] is True
    ids = [row["memory_id"] for row in result["records"]]
    assert "m1" not in ids
    assert set(ids) == {"m2", "m3"}
    row = next(item for item in result["records"] if item["memory_id"] == "m2")
    assert row["status"] == "pending"
    assert row["tool"] == "distill"
    assert row["project"] == "ai-memory"
    assert isinstance(row["id"], int)
    assert row["excerpt"] == "待审的正文"
    long_row = next(item for item in result["records"] if item["memory_id"] == "m3")
    assert len(long_row["excerpt"]) == 160
    assert long_row["excerpt"].endswith("…")

    for bad in (0, 51, "x"):
        invalid = review_api.memory_review_list(limit=bad)  # type: ignore[arg-type]
        assert invalid["ok"] is False and "limit" in invalid["error"]


def test_review_list_one_get_failure_leaves_excerpt_empty_for_that_row(
    review_db: Path, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.add("m1", "第一条正文")
    world.add("m2", "第二条正文")
    _enqueue(review_db, "m1")
    _enqueue(review_db, "m2")
    original = search.memory_get

    def flaky(memory_id: str) -> dict[str, Any]:
        if memory_id == "m1":
            return {"ok": False, "error": "boom"}
        return original(memory_id)

    monkeypatch.setattr(search, "memory_get", flaky)
    result = review_api.memory_review_list()
    assert result["ok"] is True
    by_id = {row["memory_id"]: row for row in result["records"]}
    assert by_id["m1"]["excerpt"] == ""
    assert by_id["m1"]["active"] is False
    assert by_id["m2"]["excerpt"] == "第二条正文"


def test_review_decide_single_accept_clears_staging_and_repeat_is_unchanged(
    review_db: Path, world: World
) -> None:
    added = ai_memory_write.memory_add(
        "待审事实一", provenance_writer="hook", provenance_confidence=0.5
    )
    memory_id = added["added"][0]["id"]
    _enqueue(review_db, memory_id, tool="absorb")
    assert "staging" in world.points[memory_id]

    first = review_api.memory_review_decide("accept", memory_id=memory_id)
    assert first["ok"] is True
    assert first["status"] == "accepted"
    assert first["verdict"] == "useful"
    assert "results" not in first
    assert "staging" not in world.points[memory_id]
    assert world.points[memory_id]["provenance_confidence"] >= 0.6

    repeated = review_api.memory_review_decide("accept", memory_id=memory_id)
    assert repeated["ok"] is True
    assert repeated["status"] == "accepted"
    assert repeated.get("unchanged") is True
    assert "staging" not in world.points[memory_id]


def test_review_decide_single_reject_records_wrong_without_deleting_and_repeat_no_count(
    review_db: Path, world: World
) -> None:
    added = ai_memory_write.memory_add("待审事实二", provenance_writer="user")
    memory_id = added["added"][0]["id"]
    _enqueue(review_db, memory_id, tool="distill")

    first = review_api.memory_review_decide("reject", memory_id=memory_id)
    assert first["ok"] is True and first["status"] == "rejected"
    assert first["verdict"] == "wrong"
    assert memory_id in world.points
    assert "invalid_at" not in world.points[memory_id]
    assert "staging" not in world.points[memory_id]
    count = world.points[memory_id].get("reject_count")
    assert count == 1

    repeated = review_api.memory_review_decide("reject", memory_id=memory_id)
    assert repeated["ok"] is True and repeated.get("unchanged") is True
    assert world.points[memory_id].get("reject_count") == count


def test_review_decide_one_id_via_list_is_single_and_many_is_batch(
    review_db: Path, world: World
) -> None:
    ids = []
    for index in range(2):
        added = ai_memory_write.memory_add(
            f"批量事实 {index}", provenance_writer="hook", provenance_confidence=0.5
        )
        point_id = added["added"][0]["id"]
        _enqueue(review_db, point_id, tool="absorb")
        ids.append(point_id)

    single = review_api.memory_review_decide("accept", memory_ids=[ids[0]])
    assert "results" not in single and single["status"] == "accepted"
    batch = review_api.memory_review_decide("accept", memory_ids=ids)
    assert batch["ok"] is True
    assert batch["total"] == 2
    assert batch["succeeded"] == 1 and batch["skipped"] == 1
    assert len(batch["results"]) == 2
    assert all("staging" not in world.points[point_id] for point_id in ids)


def test_review_decide_validation_does_not_change_queue(
    review_db: Path, world: World
) -> None:
    added = ai_memory_write.memory_add("保持不变", provenance_writer="user")
    memory_id = added["added"][0]["id"]
    _enqueue(review_db, memory_id)

    no_id = review_api.memory_review_decide("accept")
    assert no_id["ok"] is False and "memory_id" in no_id["error"]
    bad_decision = review_api.memory_review_decide("maybe", memory_id=memory_id)
    assert bad_decision["ok"] is False and "decision" in bad_decision["error"]
    bad_batch = review_api.memory_review_decide("maybe", memory_ids=[memory_id])
    assert bad_batch["ok"] is False and "decision" in bad_batch["error"]
    row = review_queue.get(review_db, memory_id)
    assert row is not None and row["status"] == "pending"


class _CliCalls:
    def __init__(self, responses: dict[str, Any]) -> None:
        self.responses = responses
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def __call__(self, cfg: dict[str, Any], tool: str, args: dict[str, Any]) -> tuple[Any, float]:
        del cfg
        self.calls.append((tool, dict(args)))
        response = self.responses.get(tool, {"ok": True})
        if callable(response):
            response = response(args)
        return response, 1.0


def test_cli_review_list_and_diff_output(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    calls = _CliCalls(
        {
            "memory_review_list": {
                "ok": True,
                "records": [
                    {
                        "memory_id": "m1",
                        "status": "pending",
                        "tool": "distill",
                        "project": "ai-memory",
                        "excerpt": "摘录正文",
                    }
                ],
            },
            "memory_history": {
                "ok": True,
                "active_id": "v2",
                "versions": [
                    {
                        "id": "v1",
                        "memory": "旧内容",
                        "created_at": "2026-01-01T00:00:00Z",
                        "invalid_at": "2026-02-01T00:00:00Z",
                    },
                    {
                        "id": "v2",
                        "memory": "新内容",
                        "created_at": "2026-02-01T00:00:00Z",
                    },
                ],
            },
        }
    )
    monkeypatch.setattr(cli, "load_config", lambda: {})
    monkeypatch.setattr(cli, "_call", calls)

    assert cli.main(["review", "list"]) == cli.EXIT_OK
    out = capsys.readouterr().out
    assert calls.calls[0] == (
        "memory_review_list",
        {"status": "pending", "limit": 20},
    )
    assert "m1" in out and "pending" in out and "摘录正文" in out

    assert (
        cli.main(
            ["review", "list", "--status", "accepted", "--limit", "5", "--project", "p"]
        )
        == 0
    )
    assert calls.calls[1][1] == {"status": "accepted", "limit": 5, "project": "p"}

    assert cli.main(["review", "diff", "m1"]) == 0
    out = capsys.readouterr().out
    assert calls.calls[2] == ("memory_history", {"memory_id": "m1"})
    assert out.index("v1") < out.index("v2")
    assert "旧内容" in out and "新内容" in out
    assert "当前" in out and "失效 2026-02-01" in out


def test_cli_review_approve_reject_multiple_and_edit_only_updates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _CliCalls(
        {
            "memory_review_decide": {
                "ok": True,
                "total": 2,
                "succeeded": 2,
                "skipped": 0,
                "failed": 0,
                "results": [],
            },
            "memory_update": {"ok": True},
        }
    )
    monkeypatch.setattr(cli, "load_config", lambda: {})
    monkeypatch.setattr(cli, "_call", calls)

    assert cli.main(["review", "approve", "m1", "m2"]) == 0
    assert calls.calls[-1] == (
        "memory_review_decide",
        {"memory_ids": ["m1", "m2"], "decision": "accept"},
    )

    assert cli.main(["review", "reject", "m1", "m2"]) == 0
    assert calls.calls[-1] == (
        "memory_review_decide",
        {"memory_ids": ["m1", "m2"], "decision": "reject"},
    )

    before = len(calls.calls)
    assert cli.main(["review", "edit", "m1", "改后的", "正文"]) == 0
    assert calls.calls[before:] == [
        ("memory_update", {"memory_id": "m1", "text": "改后的 正文"})
    ]


def test_cli_review_without_subcommand_requires_tty(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(cli, "load_config", lambda: {})
    monkeypatch.setattr(cli.sys, "stdin", SimpleNamespace(isatty=lambda: False))

    code = cli.main(["review"])
    assert code == 2
    err = capsys.readouterr().err
    assert "review list" in err or "子命令" in err


def test_cli_review_tui_actions_and_batch_accept_current_page(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows = {
        "records": [
            {
                "memory_id": "m1",
                "status": "pending",
                "tool": "distill",
                "project": "p",
                "excerpt": "one",
            },
            {
                "memory_id": "m2",
                "status": "pending",
                "tool": "evolve",
                "project": "p",
                "excerpt": "two",
            },
        ]
    }
    responses: dict[str, Any] = {
        "memory_review_list": rows,
        "memory_history": {
            "ok": True,
            "active_id": "m1",
            "versions": [{"id": "m1", "memory": "one", "created_at": "2026-01-01T00:00:00Z"}],
        },
        "memory_update": {"ok": True},
        "memory_review_decide": lambda args: (
            {
                "ok": True,
                "total": len(args["memory_ids"]),
                "succeeded": len(args["memory_ids"]),
                "skipped": 0,
                "failed": 0,
                "results": [],
            }
            if "memory_ids" in args
            else {"ok": True, "memory_id": args["memory_id"], "status": "accepted"}
        ),
    }
    calls = _CliCalls(responses)
    script = iter(["a 1", "r 2", "d 1", "e 1 新正文", "A", "q"])
    monkeypatch.setattr(cli, "load_config", lambda: {})
    monkeypatch.setattr(cli, "_call", calls)
    monkeypatch.setattr(cli.sys, "stdin", SimpleNamespace(isatty=lambda: True))
    monkeypatch.setattr("builtins.input", lambda prompt="": next(script))

    assert cli.main(["review"]) == 0

    tools = [(tool, args) for tool, args in calls.calls if tool != "memory_review_list"]
    assert tools == [
        ("memory_review_decide", {"memory_id": "m1", "decision": "accept"}),
        ("memory_review_decide", {"memory_id": "m2", "decision": "reject"}),
        ("memory_history", {"memory_id": "m1"}),
        ("memory_update", {"memory_id": "m1", "text": "新正文"}),
        ("memory_review_decide", {"memory_ids": ["m1", "m2"], "decision": "accept"}),
    ]
