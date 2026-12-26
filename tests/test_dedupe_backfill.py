"""存量去重：近重候选对、候选表、合并/驳回、报告（2026-12-15 待生成清单）。

用临时 SQLite 和 fake world，不连真 Qdrant，不调模型。
"""

from __future__ import annotations

import sqlite3
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from app import (
    ai_memory_mcp,
    dedupe_backfill,
    dedupe_candidates,
    schedule_plan,
    schedule_state,
    scheduler,
)
from app import ai_memory_runtime as rt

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


# --- 扫描存量近重与回填 ----------------------------------------------------

_ROOT = Path(__file__).resolve().parents[1]
_SCAN_DEFAULTS: dict[str, Any] = {
    "running": False,
    "dry_run": True,
    "examined": 0,
    "failures": 0,
    "pairs": 0,
    "stored": 0,
    "report": "",
    "error": "",
    "truncated": False,
    "can_store": False,
    "project": "",
}


@pytest.fixture(autouse=True)
def _reset_scan_globals(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(dedupe_backfill, "_BUSY", False)
    monkeypatch.setattr(dedupe_backfill, "_THREAD", None)
    monkeypatch.setattr(dedupe_backfill, "_LAST_PAIRS", [])
    monkeypatch.setattr(dedupe_backfill, "_LAST", dict(_SCAN_DEFAULTS))
    monkeypatch.setattr(dedupe_backfill, "_NEXT", 0.0)


def _qdrant_point(point_id: str, payload: dict[str, Any], vector: Vec | None = None) -> Any:
    from types import SimpleNamespace

    return SimpleNamespace(
        id=point_id,
        payload=payload,
        vector=[0.1, 0.2] if vector is None else vector,
    )


def _scroll_payload(text: str, **extra: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "user_id": "test:alice",
        "data": text,
        "updated_at": "2026-01-01T00:00:00+00:00",
        "category": "fact",
    }
    payload.update(extra)
    return payload


def _scroll_points(points: list[Any], calls: list[tuple[int, Any]] | None = None):
    def scroll(**kwargs: Any) -> tuple[list[Any], Any]:
        limit = int(kwargs.get("limit") or 10)
        offset = kwargs.get("offset")
        if calls is not None:
            calls.append((limit, offset))
        start = int(offset or 0)
        page = points[start : start + limit]
        following = start + limit if start + limit < len(points) else None
        return page, following

    return scroll


def _no_neighbors(*_args: Any, **_kwargs: Any) -> list[dict[str, Any]]:
    return []


def _match_for(point: dict[str, Any], cosine: float = 0.9) -> dict[str, Any]:
    return {
        "id": point["id"],
        "memory": point["text"],
        "cosine": cosine,
        "updated_at": point.get("updated_at", ""),
        "project": point.get("project", ""),
        "core": bool(point.get("core")),
        "protected": bool(point.get("protected")),
        "source": point.get("source", ""),
        "category": point.get("category", ""),
        "slot": point.get("slot", ""),
    }


def _paired_neighbors(left: dict[str, Any], right: dict[str, Any]):
    def neighbors(_user_id: str, _vector: Vec, exclude_id: str) -> list[dict[str, Any]]:
        if exclude_id == left["id"]:
            return [_match_for(right)]
        if exclude_id == right["id"]:
            return [_match_for(left)]
        return []

    return neighbors


@pytest.mark.parametrize("limit", [None, 0, -5])
def test_scan_without_limit_walks_every_page_past_two_hundred(
    world: Any, monkeypatch: pytest.MonkeyPatch, limit: int | None
) -> None:
    points = [
        _qdrant_point(f"p{index:03d}", _scroll_payload(f"visible memory {index}"))
        for index in range(205)
    ]
    calls: list[tuple[int, Any]] = []
    monkeypatch.setattr(world.qdrant, "scroll", _scroll_points(points, calls))
    monkeypatch.setattr(dedupe_backfill.write, "near_matches", _no_neighbors)

    result = dedupe_backfill.scan(limit=limit)

    assert result["ok"] is True
    assert result["examined"] == 205
    assert result["truncated"] is False
    assert len(calls) == 4
    assert calls[-1][1] == 192


def test_scan_marks_truncated_when_visible_points_exceed_the_cap(
    world: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(dedupe_backfill, "_HARD_CAP", 2)
    points = [
        _qdrant_point(f"p{index}", _scroll_payload(f"visible memory {index}")) for index in range(3)
    ]
    monkeypatch.setattr(world.qdrant, "scroll", _scroll_points(points))
    monkeypatch.setattr(dedupe_backfill.write, "near_matches", _no_neighbors)

    result = dedupe_backfill.run(write_rows=False, directory=tmp_path)

    assert result["ok"] is True
    assert result["examined"] == 2
    assert result["truncated"] is True
    report = Path(result["report"])
    assert report.is_file()
    assert "没有扫完整库" in report.read_text(encoding="utf-8")


def test_hidden_points_are_not_examined_or_paired(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    visible = _qdrant_point("p1", _scroll_payload("visible text"))
    hidden = _qdrant_point("p2", _scroll_payload("hidden text", superseded_by="p1"))
    monkeypatch.setattr(world.qdrant, "scroll", _scroll_points([visible, hidden]))
    seen: list[str] = []

    def neighbors(
        _user_id: str, _vector: Vec, *, exclude_id: str = "", **_kwargs: Any
    ) -> list[dict[str, Any]]:
        seen.append(exclude_id)
        return []

    monkeypatch.setattr(dedupe_backfill.write, "near_matches", neighbors)
    result = dedupe_backfill.scan(limit=None)

    assert result["ok"] is True
    assert result["examined"] == 1
    assert result["pairs"] == []
    assert seen == ["p1"]


def test_scan_asks_near_matches_for_32_neighbors_and_write_keeps_8(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    point = _qdrant_point("p1", _scroll_payload("visible text"))
    original_scroll = world.qdrant.scroll
    monkeypatch.setattr(world.qdrant, "scroll", _scroll_points([point]))
    seen_scan: list[dict[str, Any]] = []

    def capture(
        user_ids: Any,
        vector: Any,
        *,
        exclude_id: str = "",
        threshold: float | None = None,
        limit: int = 8,
    ) -> list[dict[str, Any]]:
        seen_scan.append({"limit": limit, "exclude_id": exclude_id})
        return []

    monkeypatch.setattr(dedupe_backfill.write, "near_matches", capture)
    assert dedupe_backfill.scan(limit=None)["ok"] is True
    assert seen_scan == [{"limit": 32, "exclude_id": "p1"}]

    seen_write: list[int] = []

    def capture_write(
        user_ids: Any,
        vector: Any,
        *,
        exclude_id: str = "",
        threshold: float | None = None,
        limit: int = 8,
    ) -> list[dict[str, Any]]:
        seen_write.append(limit)
        return []

    monkeypatch.setattr(dedupe_backfill.write, "near_matches", capture_write)
    monkeypatch.setattr(world.qdrant, "scroll", original_scroll)
    added = ai_memory_mcp.memory_add("write path neighbor check")
    assert added["ok"] is True
    assert seen_write == [8]


def test_core_slot_is_suggested_keep_over_a_longer_newer_fact() -> None:
    core = _point("a", "identity text", at="2026-01-01T00:00:00+00:00")
    core.update({"core": True, "slot": "who"})
    fact = _point(
        "b",
        "identity text with a much longer newer detail",
        at="2026-06-01T00:00:00+00:00",
    )

    pairs, _ = dedupe_backfill.candidate_pairs([core, fact], _paired_neighbors(core, fact))

    assert len(pairs) == 1
    pair = pairs[0]
    assert pair["relation"] == "contains"
    assert pair["suggested_keep"] == "a"
    assert pair["left_core"] is True and pair["right_core"] is False


def test_protected_memory_is_suggested_keep_over_a_longer_newer_memory() -> None:
    protected = _point("a", "pinned note", at="2026-01-01T00:00:00+00:00")
    protected["protected"] = True
    ordinary = _point(
        "b",
        "pinned note with a much longer newer detail",
        at="2026-06-01T00:00:00+00:00",
    )

    pairs, _ = dedupe_backfill.candidate_pairs(
        [protected, ordinary], _paired_neighbors(protected, ordinary)
    )

    assert len(pairs) == 1
    pair = pairs[0]
    assert pair["suggested_keep"] == "a"
    assert pair["left_protected"] is True and pair["right_protected"] is False


def test_plain_pairs_keep_longer_text_for_contains_and_newer_time_for_near() -> None:
    short = _point("a", "hello world", at="2026-02-01T00:00:00+00:00")
    long = _point("b", "hello world and more", at="2026-01-01T00:00:00+00:00")
    contains_pair = dedupe_backfill.candidate_pairs([short, long], _paired_neighbors(short, long))[
        0
    ][0]
    assert contains_pair["relation"] == "contains"
    assert contains_pair["suggested_keep"] == "b"
    assert not contains_pair["left_core"] and not contains_pair["right_core"]
    assert not contains_pair["left_protected"] and not contains_pair["right_protected"]

    older = _point("c", "alpha fact", at="2026-01-01T00:00:00+00:00")
    newer = _point("d", "alpha different", at="2026-03-01T00:00:00+00:00")
    near_pair = dedupe_backfill.candidate_pairs([older, newer], _paired_neighbors(older, newer))[0][
        0
    ]
    assert near_pair["relation"] == "near"
    assert near_pair["suggested_keep"] == "d"
    assert not near_pair["left_core"] and not near_pair["right_core"]
    assert not near_pair["left_protected"] and not near_pair["right_protected"]


def test_report_markdown_lists_layer_labels_for_both_sides(tmp_path: Path) -> None:
    core = _point("a", "shared identity", at="2026-01-01T00:00:00+00:00")
    core.update({"core": True, "slot": "who"})
    summary = _point("b", "shared identity today", at="2026-02-01T00:00:00+00:00")
    summary.update({"source": "daily_summary", "category": "summary"})
    fact = _point("c", "distilled line", at="2026-01-01T00:00:00+00:00")
    fact.update({"source": "distilled_fact", "category": "fact"})
    plain = _point("d", "distilled line plus", at="2026-02-01T00:00:00+00:00")
    mapping = {"a": summary, "b": core, "c": plain, "d": fact}

    def neighbors(_user_id: str, _vector: Vec, exclude_id: str) -> list[dict[str, Any]]:
        other = mapping.get(exclude_id)
        return [_match_for(other)] if other is not None else []

    pairs, _ = dedupe_backfill.candidate_pairs([core, summary, fact, plain], neighbors)
    report = dedupe_backfill.write_report(
        pairs,
        {
            "examined": 4,
            "failures": 0,
            "dry_run": True,
            "project": "",
            "truncated": False,
        },
        tmp_path,
    )

    assert report is not None and report.is_file()
    markdown = report.read_text(encoding="utf-8")
    assert "核心/who" in markdown
    assert "日终摘要" in markdown
    assert "蒸馏事实" in markdown


def test_run_writes_report_without_rows_and_write_rows_inserts_pending(
    db: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rt, "BACKUP_HISTORY_DB", db)
    monkeypatch.setattr(
        dedupe_backfill,
        "scan",
        lambda **_kwargs: {
            "ok": True,
            "examined": 2,
            "failures": 0,
            "pairs": [_pair()],
            "truncated": False,
        },
    )

    dry = dedupe_backfill.run(write_rows=False, directory=tmp_path)

    assert dry["ok"] is True and dry["dry_run"] is True and dry["stored"] == 0
    assert dedupe_candidates.listing(db)["pagination"]["total"] == 0
    assert Path(dry["report"]).is_file()

    live = dedupe_backfill.run(write_rows=True, directory=tmp_path)

    assert live["ok"] is True and live["dry_run"] is False and live["stored"] == 1
    rows = dedupe_candidates.listing(db)["records"]
    assert len(rows) == 1 and rows[0]["status"] == "pending"


def _join_scan() -> None:
    thread = dedupe_backfill._THREAD
    assert thread is not None
    thread.join(10.0)
    assert not thread.is_alive(), "后台扫描线程没有在超时前结束"


def test_start_scans_dry_run_in_background_and_refuses_a_second_start(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    entered, release = threading.Event(), threading.Event()
    calls: list[dict[str, Any]] = []

    def slow_scan(**kwargs: Any) -> dict[str, Any]:
        calls.append(kwargs)
        entered.set()
        assert release.wait(10.0), "测试没有放行后台扫描"
        return {"ok": True, "examined": 1, "failures": 0, "pairs": [], "truncated": False}

    monkeypatch.setattr(dedupe_backfill, "scan", slow_scan)
    try:
        started = dedupe_backfill.start(project="repo", limit=5)
        assert started["ok"] is True
        assert started["scan"]["running"] is True
        assert entered.wait(5.0)
        assert not release.is_set()
        busy = dedupe_backfill.start()
        assert busy["ok"] is False and "扫描进行中" in busy["error"]
    finally:
        release.set()
        _join_scan()

    assert calls == [{"project": "repo", "limit": 5}]
    view = dedupe_backfill.snapshot()
    assert view["running"] is False
    assert view["dry_run"] is True
    assert view["examined"] == 1 and view["pairs"] == 0
    assert view["error"] == "" and view["can_store"] is False


def test_dry_run_allows_store_last_without_touching_qdrant(
    world: Any, db: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rt, "BACKUP_HISTORY_DB", db)
    world.add("a", "first body", user_id="test:alice")
    world.add("b", "second body", user_id="test:alice")
    monkeypatch.setattr(
        dedupe_backfill,
        "scan",
        lambda **_kwargs: {
            "ok": True,
            "examined": 2,
            "failures": 0,
            "pairs": [_pair()],
            "truncated": False,
        },
    )
    before_points = {key: dict(value) for key, value in world.points.items()}
    before_waits = list(world.waits)

    dry = dedupe_backfill.run(write_rows=False, directory=tmp_path)

    assert dry["ok"] is True and dry["dry_run"] is True and dry["stored"] == 0
    assert dedupe_backfill.snapshot()["can_store"] is True
    assert dedupe_candidates.listing(db)["pagination"]["total"] == 0

    stored = dedupe_backfill.store_last()

    assert stored["ok"] is True and stored["stored"] == 1 and stored["pairs"] == 1
    rows = dedupe_candidates.listing(db)["records"]
    assert len(rows) == 1 and rows[0]["status"] == "pending"
    assert world.points == before_points
    assert world.waits == before_waits
    after = dedupe_backfill.snapshot()
    assert after["can_store"] is False and after["stored"] == 1
    assert after["dry_run"] is False


def test_store_last_without_a_successful_dry_run_fails_and_keeps_rows(
    db: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rt, "BACKUP_HISTORY_DB", db)

    failed = dedupe_backfill.store_last()

    assert failed["ok"] is False
    assert dedupe_candidates.listing(db)["pagination"]["total"] == 0

    monkeypatch.setattr(
        dedupe_backfill,
        "scan",
        lambda **_kwargs: {
            "ok": True,
            "examined": 2,
            "failures": 0,
            "pairs": [_pair()],
            "truncated": False,
        },
    )
    live = dedupe_backfill.run(write_rows=True, directory=tmp_path)
    assert live["stored"] == 1

    after = dedupe_backfill.store_last()

    assert after["ok"] is False
    assert dedupe_candidates.listing(db)["pagination"]["total"] == 1


def test_dedupe_panel_exposes_scan_store_and_layer_locks() -> None:
    review_page = (_ROOT / "web" / "src" / "pages" / "ReviewQueuePage.tsx").read_text(
        encoding="utf-8"
    )
    panel = (_ROOT / "web" / "src" / "components" / "DedupePanel.tsx").read_text(encoding="utf-8")

    assert "{ value: 'dedupe', label: '可合并' }," in review_page
    assert "扫描存量" in panel
    assert "写入候选表" in panel
    assert "disabled={scanning || !scan.can_store}" in panel
    assert "function layerLabel(" in panel
    assert "核心/${slot}" in panel
    assert "日终摘要" in panel
    assert "蒸馏事实" in panel
    assert "<Tag>{layer}</Tag>" in panel
    assert "return Boolean(memory?.core || memory?.protected)" in panel
    assert "dropBlocked={locked(right)}" in panel
    assert "dropBlocked={locked(left)}" in panel
    assert "disabled={busy || missing || dropBlocked}" in panel
    assert "另一条是核心槽或受保护记忆，不能合并掉。" in panel
    assert "只生成建议，不会自动合并" in panel


# --- 四、定时一轮：写报告、写候选、自动合并 -------------------------------


def _scan_pairs(*pairs: dict[str, Any]) -> Any:
    def fake_scan(**_kwargs: Any) -> dict[str, Any]:
        return {
            "ok": True,
            "examined": len(pairs),
            "failures": 0,
            "pairs": list(pairs),
            "truncated": False,
        }

    return fake_scan


def _clock(monkeypatch: pytest.MonkeyPatch) -> dict[str, float]:
    now = {"now": 0.0}
    monkeypatch.setattr(
        dedupe_backfill,
        "time",
        SimpleNamespace(monotonic=lambda: now["now"]),
    )
    return now


def test_scheduled_pass_writes_report_rows_and_leaves_closed_rows_alone(
    world: Any, db: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rt, "BACKUP_HISTORY_DB", db)
    monkeypatch.setattr(dedupe_backfill, "scan", _scan_pairs(_pair()))

    first = dedupe_backfill.scheduled_pass()

    assert first["ok"] is True
    assert first["dry_run"] is False
    assert first["stored"] == 1
    assert Path(first["report"]).is_file()
    rows = dedupe_candidates.listing(db)["records"]
    assert len(rows) == 1 and rows[0]["status"] == "pending"
    assert dedupe_backfill.scanning() is False

    assert dedupe_candidates.set_status(db, int(rows[0]["id"]), "merged")

    second = dedupe_backfill.scheduled_pass()

    assert second["ok"] is True and second["stored"] == 0
    assert dedupe_candidates.get(db, int(rows[0]["id"]))["status"] == "merged"
    assert dedupe_candidates.listing(db)["pagination"]["total"] == 1


def test_scheduled_pass_refreshes_pending_and_leaves_dismissed_rows_alone(
    world: Any, db: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rt, "BACKUP_HISTORY_DB", db)
    monkeypatch.setattr(rt, "DEDUPE_AUTO_MERGE", False)
    monkeypatch.setattr(
        dedupe_backfill,
        "scan",
        _scan_pairs(
            _pair(left_id="a", right_id="b", suggested_keep="a", cosine=0.5),
            _pair(left_id="c", right_id="d", suggested_keep="c", cosine=0.6),
        ),
    )
    assert dedupe_backfill.scheduled_pass()["stored"] == 2
    rows = {
        (row["left_id"], row["right_id"]): row for row in dedupe_candidates.listing(db)["records"]
    }
    assert dedupe_candidates.set_status(db, int(rows[("c", "d")]["id"]), "dismissed")

    monkeypatch.setattr(
        dedupe_backfill,
        "scan",
        _scan_pairs(
            _pair(left_id="a", right_id="b", suggested_keep="a", cosine=0.9, relation="contains"),
            _pair(left_id="c", right_id="d", suggested_keep="c", cosine=0.9, relation="contains"),
        ),
    )
    second = dedupe_backfill.scheduled_pass()

    assert second["ok"] is True and second["stored"] == 1
    refreshed = dedupe_candidates.get(db, int(rows[("a", "b")]["id"]))
    assert refreshed is not None
    assert refreshed["status"] == "pending"
    assert refreshed["cosine"] == pytest.approx(0.9)
    assert refreshed["relation"] == "contains"
    closed = dedupe_candidates.get(db, int(rows[("c", "d")]["id"]))
    assert closed is not None
    assert closed["status"] == "dismissed"
    assert closed["cosine"] == pytest.approx(0.6)
    assert closed["relation"] == "near"


def test_scheduled_pass_refuses_while_another_scan_holds_the_slot(
    world: Any, db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rt, "BACKUP_HISTORY_DB", db)
    monkeypatch.setattr(dedupe_backfill, "_BUSY", True)
    called: list[bool] = []
    monkeypatch.setattr(
        dedupe_backfill, "run", lambda **_kwargs: called.append(True) or {"ok": True}
    )

    result = dedupe_backfill.scheduled_pass()

    assert result == {"ok": False, "error": "扫描进行中"}
    assert called == []
    assert dedupe_backfill.scanning() is True


def test_scheduled_pass_requires_qdrant(db: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rt, "BACKUP_HISTORY_DB", db)
    monkeypatch.setattr(rt, "QDRANT_CLIENT", None)

    result = dedupe_backfill.scheduled_pass()

    assert result == {"ok": False, "error": "dedupe scan requires Qdrant"}
    assert dedupe_backfill.scanning() is False


def test_auto_merge_off_leaves_contains_pairs_pending(
    world: Any, db: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rt, "BACKUP_HISTORY_DB", db)
    monkeypatch.setattr(rt, "DEDUPE_AUTO_MERGE", False)
    world.add("a", "hello world", user_id="test:alice")
    world.add("b", "hello world and more", user_id="test:alice")
    pair = _pair(left_id="a", right_id="b", suggested_keep="b", relation="contains")
    monkeypatch.setattr(dedupe_backfill, "scan", _scan_pairs(pair))

    result = dedupe_backfill.scheduled_pass()

    assert result["ok"] is True
    assert result["auto_merge"] is False
    assert result["merged"] == 0
    assert "superseded_by" not in world.points["a"]
    assert "superseded_by" not in world.points["b"]
    assert rt._is_hidden(world.points["a"]) is False
    assert rt._is_hidden(world.points["b"]) is False
    assert dedupe_candidates.listing(db)["records"][0]["status"] == "pending"
    ok, text, _stats = dedupe_backfill.pass_outcome(result)
    assert ok is True
    assert "自动合并" not in text


def test_auto_merge_on_hides_the_shorter_contains_side(
    world: Any, db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rt, "BACKUP_HISTORY_DB", db)
    world.add("a", "hello world", user_id="test:alice")
    world.add("b", "hello world and more", user_id="test:alice")
    dedupe_candidates.upsert(
        db, [_pair(left_id="a", right_id="b", suggested_keep="b", relation="contains")]
    )

    applied = dedupe_backfill.auto_merge_pending()

    assert applied == {"merged": 1, "skipped": 0, "failed": 0}
    dropped = world.points["a"]
    assert dropped["superseded_by"] == "b"
    assert dropped["invalid_at"]
    assert "superseded_by" not in world.points["b"]
    assert "invalid_at" not in world.points["b"]
    assert set(world.points) == {"a", "b"}
    assert rt._is_hidden(dropped) is True
    assert rt._is_hidden(world.points["b"]) is False
    assert dedupe_candidates.listing(db)["records"][0]["status"] == "merged"


@pytest.mark.parametrize(
    ("relation", "extra"),
    [
        ("near", {}),
        ("contains", {"left_extra": {"core": True}}),
        ("contains", {"right_extra": {"core": True}}),
        ("contains", {"left_extra": {"protected": True}}),
        ("contains", {"right_extra": {"protected": True}}),
    ],
)
def test_auto_merge_leaves_near_core_and_protected_pairs_pending(
    world: Any,
    db: Path,
    monkeypatch: pytest.MonkeyPatch,
    relation: str,
    extra: dict[str, Any],
) -> None:
    monkeypatch.setattr(rt, "BACKUP_HISTORY_DB", db)
    world.add("a", "hello world", user_id="test:alice", **(extra.get("left_extra") or {}))
    world.add("b", "hello world and more", user_id="test:alice", **(extra.get("right_extra") or {}))
    dedupe_candidates.upsert(
        db, [_pair(left_id="a", right_id="b", suggested_keep="b", relation=relation)]
    )

    applied = dedupe_backfill.auto_merge_pending()

    assert applied == {"merged": 0, "skipped": 1, "failed": 0}
    assert "superseded_by" not in world.points["a"]
    assert dedupe_candidates.listing(db)["records"][0]["status"] == "pending"


def test_auto_merge_leaves_a_pair_with_a_hidden_side_pending(
    world: Any, db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rt, "BACKUP_HISTORY_DB", db)
    world.add(
        "a",
        "hello world",
        user_id="test:alice",
        invalid_at="2025-01-01T00:00:00+00:00",
    )
    world.add("b", "hello world and more", user_id="test:alice")
    dedupe_candidates.upsert(
        db, [_pair(left_id="a", right_id="b", suggested_keep="b", relation="contains")]
    )

    applied = dedupe_backfill.auto_merge_pending()

    assert applied == {"merged": 0, "skipped": 1, "failed": 0}
    assert "superseded_by" not in world.points["b"]
    assert "superseded_by" not in world.points["a"]
    row = dedupe_candidates.listing(db)["records"][0]
    assert row["status"] == "pending"


def test_auto_merge_leaves_a_pair_whose_suggested_keep_is_not_a_side_pending(
    world: Any, db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rt, "BACKUP_HISTORY_DB", db)
    world.add("a", "hello world", user_id="test:alice")
    world.add("b", "hello world and more", user_id="test:alice")
    dedupe_candidates.upsert(
        db, [_pair(left_id="a", right_id="b", suggested_keep="b", relation="contains")]
    )
    with sqlite3.connect(db) as connection:
        connection.execute("UPDATE dedupe_candidate SET suggested_keep = 'c' WHERE id = 1")

    applied = dedupe_backfill.auto_merge_pending()

    assert applied == {"merged": 0, "skipped": 1, "failed": 0}
    assert "superseded_by" not in world.points["a"]
    row = dedupe_candidates.listing(db)["records"][0]
    assert row["status"] == "pending"


def test_auto_merge_skips_a_pair_whose_texts_no_longer_nest(
    world: Any, db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rt, "BACKUP_HISTORY_DB", db)
    world.add("a", "hello world", user_id="test:alice")
    world.add("b", "unrelated text entirely", user_id="test:alice")
    dedupe_candidates.upsert(
        db, [_pair(left_id="a", right_id="b", suggested_keep="b", relation="contains")]
    )

    applied = dedupe_backfill.auto_merge_pending()

    assert applied == {"merged": 0, "skipped": 1, "failed": 0}
    assert "superseded_by" not in world.points["a"]


def test_scheduled_pass_reports_auto_merge_counts(
    world: Any, db: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rt, "BACKUP_HISTORY_DB", db)
    monkeypatch.setattr(rt, "DEDUPE_AUTO_MERGE", True)
    world.add("a", "hello world", user_id="test:alice")
    world.add("b", "hello world and more", user_id="test:alice")
    pair = _pair(left_id="a", right_id="b", suggested_keep="b", relation="contains")
    monkeypatch.setattr(dedupe_backfill, "scan", _scan_pairs(pair))

    result = dedupe_backfill.scheduled_pass()

    assert result["ok"] is True
    assert result["auto_merge"] is True
    assert result["merged"] == 1 and result["failed"] == 0
    assert world.points["a"]["superseded_by"] == "b"
    ok, text, stats = dedupe_backfill.pass_outcome(result)
    assert ok is True and "自动合并 1" in text
    assert stats["merged"] == 1


# --- 五、按钮：马上返回，线程扫完再写一行 ---------------------------------


def test_start_scheduled_returns_before_the_worker_records(
    world: Any, db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rt, "BACKUP_HISTORY_DB", db)
    entered, release = threading.Event(), threading.Event()

    def slow_scan(**_kwargs: Any) -> dict[str, Any]:
        entered.set()
        assert release.wait(10.0), "测试没有放行后台扫描"
        return {
            "ok": True,
            "examined": 4,
            "failures": 0,
            "pairs": [_pair()],
            "truncated": False,
        }

    monkeypatch.setattr(dedupe_backfill, "scan", slow_scan)

    started = dedupe_backfill.start_scheduled()

    assert started == {"ok": True, "text": "扫描已开始"}
    assert dedupe_backfill.scanning() is True
    # 线程还没扫完，这一刻没有 schedule_run 行。
    assert schedule_state.snapshot(path=db)["dedupe_scan"] == []
    assert entered.wait(5.0)

    release.set()
    _join_scan()

    assert dedupe_backfill.scanning() is False
    rows = schedule_state.snapshot(path=db)["dedupe_scan"]
    assert len(rows) == 1
    assert rows[0]["ok"] is True
    assert "扫描 4 条" in rows[0]["text"]
    assert "候选 1 对" in rows[0]["text"]
    assert "写入 1" in rows[0]["text"]
    assert rows[0]["stats"]["stored"] == 1


def test_start_scheduled_refuses_a_second_start(
    world: Any, db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rt, "BACKUP_HISTORY_DB", db)
    monkeypatch.setattr(dedupe_backfill, "_BUSY", True)

    result = dedupe_backfill.start_scheduled()

    assert result == {"ok": False, "error": "扫描进行中"}
    assert dedupe_backfill._THREAD is None


def test_start_scheduled_fails_without_qdrant(
    world: Any, db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rt, "BACKUP_HISTORY_DB", db)
    monkeypatch.setattr(rt, "QDRANT_CLIENT", None)

    result = dedupe_backfill.start_scheduled()

    assert result == {"ok": False, "error": "dedupe scan requires Qdrant"}
    assert dedupe_backfill._THREAD is None
    assert schedule_state.snapshot(path=db)["dedupe_scan"] == []


def test_worker_records_a_failed_scan_and_releases_the_slot(
    world: Any, db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rt, "BACKUP_HISTORY_DB", db)
    monkeypatch.setattr(
        dedupe_backfill,
        "scan",
        lambda **_kwargs: {"ok": False, "error": "dedupe scan failed"},
    )

    started = dedupe_backfill.start_scheduled()
    assert started["ok"] is True
    _join_scan()

    rows = schedule_state.snapshot(path=db)["dedupe_scan"]
    assert len(rows) == 1
    assert rows[0]["ok"] is False
    assert rows[0]["text"] == "dedupe scan failed"
    assert dedupe_backfill.scanning() is False


# --- 六、maybe_due：先计时，扫描中不动下次时间 ----------------------------


def test_maybe_due_is_silent_when_the_switch_is_off(monkeypatch: pytest.MonkeyPatch) -> None:
    now = _clock(monkeypatch)
    monkeypatch.setattr(rt, "DEDUPE_SCAN", False)
    calls: list[tuple[str, bool]] = []
    monkeypatch.setattr(scheduler, "invoke", lambda key, *, manual: calls.append((key, manual)))

    dedupe_backfill.maybe_due()

    assert calls == []
    assert dedupe_backfill._NEXT == 0.0
    now["now"] = 10_000.0
    dedupe_backfill.maybe_due()
    assert calls == []


def test_maybe_due_arms_first_then_invokes_and_respects_a_shorter_interval(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = _clock(monkeypatch)
    monkeypatch.setattr(rt, "DEDUPE_SCAN", True)
    monkeypatch.setattr(rt, "DEDUPE_SCAN_INTERVAL", 3600)
    calls: list[tuple[str, bool]] = []

    def fake_invoke(key: str, *, manual: bool) -> scheduler.Outcome:
        calls.append((key, manual))
        return scheduler.Outcome(text="扫描 2 条")

    monkeypatch.setattr(scheduler, "invoke", fake_invoke)
    stagger = schedule_plan.stagger_seconds("dedupe_scan")

    dedupe_backfill.maybe_due()
    assert calls == []
    assert dedupe_backfill._NEXT == 3600.0 + stagger

    now["now"] = 3599.0 + stagger
    dedupe_backfill.maybe_due()
    assert calls == []

    now["now"] = 3600.0 + stagger
    dedupe_backfill.maybe_due()
    assert calls == [("dedupe_scan", False)]
    assert dedupe_backfill._NEXT == 7200.0 + 2 * stagger

    monkeypatch.setattr(rt, "DEDUPE_SCAN_INTERVAL", 600)
    now["now"] = 3700.0 + stagger
    dedupe_backfill.maybe_due()
    assert calls == [("dedupe_scan", False)]
    assert dedupe_backfill._NEXT == 3700.0 + stagger + 600.0 + stagger

    now["now"] = dedupe_backfill._NEXT
    dedupe_backfill.maybe_due()
    assert calls == [("dedupe_scan", False), ("dedupe_scan", False)]
    assert dedupe_backfill._NEXT == now["now"] + 600.0 + stagger


def test_maybe_due_skips_a_pass_while_scanning_and_keeps_the_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = _clock(monkeypatch)
    monkeypatch.setattr(rt, "DEDUPE_SCAN", True)
    monkeypatch.setattr(rt, "DEDUPE_SCAN_INTERVAL", 3600)
    monkeypatch.setattr(dedupe_backfill, "_NEXT", 100.0)
    monkeypatch.setattr(dedupe_backfill, "_BUSY", True)
    calls: list[tuple[str, bool]] = []
    monkeypatch.setattr(scheduler, "invoke", lambda key, *, manual: calls.append((key, manual)))

    now["now"] = 500.0
    dedupe_backfill.maybe_due()

    assert calls == []
    assert dedupe_backfill._NEXT == 100.0

    monkeypatch.setattr(dedupe_backfill, "_BUSY", False)
    dedupe_backfill.maybe_due()

    assert calls == [("dedupe_scan", False)]
    assert dedupe_backfill._NEXT == 500.0 + 3600.0 + schedule_plan.stagger_seconds("dedupe_scan")
