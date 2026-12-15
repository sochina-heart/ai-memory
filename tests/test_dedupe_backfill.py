"""存量去重：近重候选对、候选表、合并/驳回、报告（2026-12-15 待生成清单）。

用临时 SQLite 和 fake world，不连真 Qdrant，不调模型。
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

import pytest

from app import ai_memory_runtime as rt
from app import dedupe_backfill, dedupe_candidates

Vec = list[float]


def _point(
    point_id: str,
    text: str,
    *,
    user_id: str = "test:alice",
    at: str = "2026-01-01T00:00:00+00:00",
    vector: Vec | None = None,
) -> dict[str, Any]:
    return {
        "id": point_id,
        "user_id": user_id,
        "vector": vector if vector is not None else [0.1, 0.2],
        "text": text,
        "updated_at": at,
        "project": "",
    }


def _match(
    point_id: str,
    text: str,
    *,
    cosine: float = 0.9,
    at: str = "2026-01-01T00:00:00+00:00",
) -> dict[str, Any]:
    return {"id": point_id, "memory": text, "cosine": cosine, "updated_at": at}


# --- 一、近重候选对 -------------------------------------------------------


def test_mutual_neighbors_emit_one_pair_with_this_neighbor_cosine() -> None:
    p1 = _point("a", "alpha", vector=[1.0, 0.0])
    p2 = _point("b", "beta", vector=[0.9, 0.1])
    calls: list[tuple[str, Vec, str]] = []

    def neighbors(user_id: str, vector: Vec, exclude_id: str) -> list[dict[str, Any]] | None:
        calls.append((user_id, vector, exclude_id))
        if exclude_id == "a":
            return [_match("b", "beta", cosine=0.92)]
        return [_match("a", "alpha", cosine=0.77)]

    pairs, failures = dedupe_backfill.candidate_pairs([p1, p2], neighbors)
    assert failures == 0
    assert len(pairs) == 1
    pair = pairs[0]
    assert pair["left_id"] == "a" and pair["right_id"] == "b"
    # 余弦取这次邻居结果里的值（a 先处理，取 0.92 而不是反向的 0.77）。
    assert pair["cosine"] == pytest.approx(0.92)
    # 邻居查询只收到当前点的 user_id 和排除的自身 id。
    assert [call[2] for call in calls] == ["a", "b"]
    assert all(call[0] == "test:alice" for call in calls)


def test_neighbor_failure_counts_and_creates_no_pair() -> None:
    pairs, failures = dedupe_backfill.candidate_pairs([_point("a", "alpha")], lambda *_args: None)
    assert pairs == []
    assert failures == 1


def test_contains_relation_keeps_the_longer_text() -> None:
    short = _point("a", "hello world", at="2026-02-01T00:00:00+00:00")
    long = _point("b", "hello world and more", at="2026-01-01T00:00:00+00:00")

    def neighbors(_uid: str, _vec: Vec, exclude_id: str) -> list[dict[str, Any]] | None:
        if exclude_id == "a":
            return [_match("b", "hello world and more")]
        return [_match("a", "hello world")]

    pairs, _ = dedupe_backfill.candidate_pairs([short, long], neighbors)
    assert len(pairs) == 1
    assert pairs[0]["relation"] == "contains"
    assert pairs[0]["suggested_keep"] == "b"  # 长句那条


def test_near_relation_keeps_newer_then_left_id_on_tie() -> None:
    def run(left_at: str, right_at: str) -> dict[str, Any]:
        left = _point("a", "alpha", at=left_at)
        right = _point("b", "beta", at=right_at)

        def neighbors(_uid: str, _vec: Vec, exclude_id: str) -> list[dict[str, Any]] | None:
            if exclude_id == "a":
                return [_match("b", "beta", at=right_at)]
            return [_match("a", "alpha", at=left_at)]

        pairs, _ = dedupe_backfill.candidate_pairs([left, right], neighbors)
        return pairs[0]

    newer = run("2026-01-01T00:00:00+00:00", "2026-03-01T00:00:00+00:00")
    assert newer["relation"] == "near"
    assert newer["suggested_keep"] == "b"  # updated_at 较新

    tied = run("2026-01-01T00:00:00+00:00", "2026-01-01T00:00:00+00:00")
    assert tied["suggested_keep"] == "a"  # 时间相同取 left_id


def test_other_user_ids_never_pair() -> None:
    seen: list[str] = []

    def neighbors(user_id: str, _vec: Vec, _exclude_id: str) -> list[dict[str, Any]] | None:
        seen.append(user_id)
        return [_match("b", "beta", at="2026-01-01T00:00:00+00:00")]

    alice = _point("a", "alpha", user_id="test:alice")
    bob = _point("b", "beta", user_id="test:bob")
    dedupe_backfill.candidate_pairs([alice, bob], neighbors)
    # 查询用的是当前点自己的 user_id；两点不会跨 scope 配对。
    assert seen == ["test:alice", "test:bob"]


@pytest.mark.parametrize(
    "broken",
    [
        {"id": ""},
        {"user_id": ""},
        {"vector": []},
        {"vector": "not-a-vector"},
    ],
)
def test_points_missing_id_user_or_vector_are_skipped(broken: dict[str, Any]) -> None:
    point = _point("a", "alpha")
    point.update(broken)
    called: list[Any] = []

    def neighbors(*args: Any) -> list[dict[str, Any]] | None:
        called.append(args)
        return []

    pairs, failures = dedupe_backfill.candidate_pairs([point], neighbors)
    assert pairs == [] and failures == 0
    assert called == []


# --- 二、候选表 -----------------------------------------------------------


@pytest.fixture()
def db(tmp_path: Path) -> Path:
    return tmp_path / "dedupe.sqlite"


def _pair(**overrides: Any) -> dict[str, Any]:
    values: dict[str, Any] = {
        "left_id": "a",
        "right_id": "b",
        "suggested_keep": "a",
        "relation": "near",
        "cosine": 0.8,
        "user_id": "test:alice",
        "project": "repo",
    }
    values.update(overrides)
    return values


def test_upsert_writes_pending_and_drops_invalid_pairs(db: Path) -> None:
    good = _pair()
    bad = [
        _pair(left_id="b", right_id="a"),  # left 不小于 right
        _pair(left_id="a", right_id="b", suggested_keep="c"),  # keep 不在两点里
        _pair(left_id="a", right_id="b", relation="bogus"),  # relation 非法
        _pair(left_id="c", right_id="d", cosine=1.2),  # 余弦越界
    ]
    written = dedupe_candidates.upsert(db, [good, *bad])
    assert written == 1
    row = dedupe_candidates.get(db, 1)
    assert row is not None and row["status"] == "pending"
    assert row["left_id"] == "a" and row["right_id"] == "b"
    assert dedupe_candidates.listing(db)["pagination"]["total"] == 1


def test_upsert_refreshes_pending_but_leaves_closed_rows(db: Path) -> None:
    assert dedupe_candidates.upsert(db, [_pair(cosine=0.5)]) == 1
    assert dedupe_candidates.set_status(db, 1, "merged")

    # 已 merged 的行不动。
    assert dedupe_candidates.upsert(db, [_pair(cosine=0.99, relation="contains")]) == 0
    row = dedupe_candidates.get(db, 1)
    assert row is not None and row["cosine"] == pytest.approx(0.5)

    # 另一对 pending 再 upsert 时更新余弦/关系/建议保留，状态仍 pending。
    assert dedupe_candidates.upsert(db, [_pair(left_id="c", right_id="d", suggested_keep="c")]) == 1
    assert (
        dedupe_candidates.upsert(
            db,
            [
                _pair(
                    left_id="c",
                    right_id="d",
                    cosine=0.7,
                    relation="contains",
                    suggested_keep="d",
                )
            ],
        )
        == 1
    )
    rows = [row for row in dedupe_candidates.listing(db)["records"] if row["left_id"] == "c"]
    assert len(rows) == 1
    refreshed = dedupe_candidates.get(db, rows[0]["id"])
    assert refreshed is not None
    assert refreshed["status"] == "pending"
    assert refreshed["cosine"] == pytest.approx(0.7)
    assert refreshed["relation"] == "contains"
    assert refreshed["suggested_keep"] == "d"


def test_listing_orders_by_updated_at_and_filters_status(db: Path) -> None:
    dedupe_candidates.upsert(db, [_pair(left_id="a", right_id="b")])
    dedupe_candidates.upsert(db, [_pair(left_id="c", right_id="d", suggested_keep="c")])
    dedupe_candidates.set_status(db, 1, "dismissed")

    pending = dedupe_candidates.listing(db, status="pending")
    assert [row["id"] for row in pending["records"]] == [2]
    all_rows = dedupe_candidates.listing(db, page_size=1)
    assert all_rows["records"][0]["id"] == 2  # updated_at 新的在前
    assert all_rows["pagination"]["has_next"] is True


def test_listing_read_failure_returns_empty_page(db: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def broken_connect(_path: Path) -> Any:
        raise sqlite3.OperationalError("db gone")

    monkeypatch.setattr("app.audit_log.connect", broken_connect)
    page = dedupe_candidates.listing(db)
    assert page["records"] == []
    assert page["pagination"]["total"] == 0


def test_set_status_only_moves_pending_to_closed(db: Path) -> None:
    dedupe_candidates.upsert(db, [_pair()])
    assert dedupe_candidates.set_status(db, 1, "pending") is False
    assert dedupe_candidates.set_status(db, 999, "merged") is False
    assert dedupe_candidates.set_status(db, 1, "dismissed") is True
    assert dedupe_candidates.set_status(db, 1, "merged") is False  # 不再是 pending
    row = dedupe_candidates.get(db, 1)
    assert row is not None and row["status"] == "dismissed"


# --- 三、合并与驳回 -------------------------------------------------------


@pytest.fixture()
def pair_row(world: Any, db: Path, monkeypatch: pytest.MonkeyPatch) -> int:
    monkeypatch.setattr(rt, "BACKUP_HISTORY_DB", db)
    world.add("keep", "keep text", user_id="test:alice")
    world.add("drop", "drop text", user_id="test:alice")
    dedupe_candidates.upsert(db, [_pair(left_id="drop", right_id="keep", suggested_keep="keep")])
    return int(dedupe_candidates.listing(db)["records"][0]["id"])


def test_merge_hides_one_side_and_marks_candidate(pair_row: int, world: Any) -> None:
    result = dedupe_backfill.merge(pair_row, "keep")
    assert result["ok"] is True
    assert result["keep_id"] == "keep" and result["drop_id"] == "drop"
    drop = world.points["drop"]
    assert drop["superseded_by"] == "keep"
    assert drop["invalid_at"] and drop["valid_to"]
    assert world.points["keep"].get("supersedes") == "drop"
    row = dedupe_candidates.get(rt.BACKUP_HISTORY_DB, pair_row)
    assert row is not None and row["status"] == "merged"


@pytest.mark.parametrize(
    ("keep", "status"),
    [
        ("not-in-pair", "pending"),
        ("keep", "merged"),
    ],
)
def test_merge_rejects_bad_keep_or_closed_candidate(
    pair_row: int, world: Any, keep: str, status: str
) -> None:
    if status == "merged":
        dedupe_candidates.set_status(rt.BACKUP_HISTORY_DB, pair_row, "merged")
    result = dedupe_backfill.merge(pair_row, keep)
    assert result["ok"] is False
    assert "superseded_by" not in world.points["drop"]


def test_merge_rejects_missing_side_without_writing(pair_row: int, world: Any) -> None:
    world.points.pop("drop")
    result = dedupe_backfill.merge(pair_row, "keep")
    assert result["ok"] is False
    assert world.waits == []


@pytest.mark.parametrize("flag", [{"protected": True}, {"core": True}])
def test_merge_refuses_protected_or_core_drop(
    pair_row: int, world: Any, flag: dict[str, Any]
) -> None:
    world.points["drop"].update(flag)
    result = dedupe_backfill.merge(pair_row, "keep")
    assert result["ok"] is False
    assert "invalid_at" not in world.points["drop"]


def test_merge_success_despite_graph_supersede_failure(
    pair_row: int, world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(**_kwargs: Any) -> None:
        raise RuntimeError("graph down")

    monkeypatch.setattr(world.graph, "supersede", boom)
    result = dedupe_backfill.merge(pair_row, "keep")
    assert result["ok"] is True


def test_already_superseded_to_keep_only_closes_candidate(pair_row: int, world: Any) -> None:
    world.points["drop"].update({"superseded_by": "keep", "invalid_at": "earlier"})
    waits_before = list(world.waits)
    result = dedupe_backfill.merge(pair_row, "keep")
    assert result["ok"] is True
    assert result["invalid_at"] == "earlier"
    assert world.waits == waits_before  # 不再写 payload
    row = dedupe_candidates.get(rt.BACKUP_HISTORY_DB, pair_row)
    assert row is not None and row["status"] == "merged"


def test_already_superseded_to_other_id_fails(pair_row: int, world: Any) -> None:
    world.points["drop"]["superseded_by"] = "someone-else"
    result = dedupe_backfill.merge(pair_row, "keep")
    assert result["ok"] is False


def test_dismiss_only_closes_candidate(pair_row: int, world: Any) -> None:
    result = dedupe_backfill.dismiss(pair_row)
    assert result["ok"] is True and result["status"] == "dismissed"
    assert world.waits == []
    assert "superseded_by" not in world.points["drop"]


# --- run：报告与写库开关 --------------------------------------------------


def test_run_respects_write_rows_and_always_writes_report(
    db: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rt, "BACKUP_HISTORY_DB", db)
    monkeypatch.setattr(
        dedupe_backfill,
        "scan",
        lambda **_kw: {
            "ok": True,
            "examined": 2,
            "failures": 0,
            "pairs": [_pair()],
        },
    )
    wrote: list[int] = []
    reports: list[Path] = []
    monkeypatch.setattr(
        dedupe_candidates,
        "upsert",
        lambda _path, pairs, **_kw: wrote.append(len(pairs)) or len(pairs),
    )
    monkeypatch.setattr(
        dedupe_backfill,
        "write_report",
        lambda _pairs, _meta, directory: reports.append(directory) or directory / "r.md",
    )

    dry = dedupe_backfill.run(write_rows=False, directory=tmp_path)
    assert dry["ok"] is True and dry["dry_run"] is True and dry["stored"] == 0
    assert wrote == []

    live = dedupe_backfill.run(write_rows=True, directory=tmp_path)
    assert live["dry_run"] is False and live["stored"] == 1
    assert wrote == [1]
    assert reports == [tmp_path, tmp_path]
