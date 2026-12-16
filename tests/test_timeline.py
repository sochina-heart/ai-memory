"""记忆演化时间线：扫描、版本链、日期回看与筛选。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from app import ai_memory_runtime as rt
from app import ai_memory_search as search
from app import dashboard
from app.activity import ActivityLog
from tests.fakes import World


def _chain(result: dict[str, Any]) -> list[dict[str, Any]]:
    assert result["ok"] is True
    return result["chains"]


def _ids(result: dict[str, Any]) -> list[str]:
    return [version["id"] for chain in _chain(result) for version in chain["versions"]]


def test_timeline_without_qdrant_returns_empty_with_note(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(rt, "QDRANT_CLIENT", None)
    monkeypatch.setattr(rt, "VECTOR_STORE", "qdrant")

    result = search.memory_timeline()

    assert result["ok"] is True
    assert result["chains"] == []
    assert result["note"] == "qdrant_unavailable"


def test_timeline_excludes_private_but_keeps_superseded_expired_and_cold(
    world: World,
) -> None:
    world.add(
        "old",
        "旧版本内容",
        created_at="2026-01-01T00:00:00+00:00",
        superseded_by="new",
        updated_at="2026-01-02T00:00:00+00:00",
    )
    world.add(
        "new",
        "新版本内容",
        created_at="2026-01-02T00:00:00+00:00",
        supersedes="old",
    )
    world.add(
        "cold",
        "冷藏版本",
        storage_tier="cold",
        created_at="2026-01-03T00:00:00+00:00",
    )
    world.add(
        "expired",
        "过期版本",
        expiration_date="2020-01-01",
        created_at="2026-01-04T00:00:00+00:00",
    )
    world.add(
        "private",
        "私密版本",
        sensitivity="private",
        created_at="2026-01-05T00:00:00+00:00",
    )

    result = search.memory_timeline()
    ids = _ids(result)
    assert "private" not in ids
    assert {"old", "new", "cold", "expired"} <= set(ids)
    chain = next(c for c in _chain(result) if c["versions"][0]["id"] == "old")
    assert [v["id"] for v in chain["versions"]] == ["old", "new"]
    assert chain["id"] == "old"


def test_timeline_walks_chains_old_to_new_and_sorts_by_latest_version(world: World) -> None:
    world.add(
        "a1",
        "A 旧",
        created_at="2026-01-01T00:00:00+00:00",
        superseded_by="a2",
        updated_at="2026-01-02T00:00:00+00:00",
    )
    world.add(
        "a2",
        "A 中",
        created_at="2026-01-02T00:00:00+00:00",
        supersedes="a1",
        superseded_by="a3",
        updated_at="2026-01-03T00:00:00+00:00",
    )
    world.add(
        "a3",
        "A 新",
        created_at="2026-01-03T00:00:00+00:00",
        supersedes="a2",
    )
    world.add("solo", "单独一条", created_at="2026-01-02T12:00:00+00:00")

    chains = _chain(search.memory_timeline())
    assert [[v["id"] for v in chain["versions"]] for chain in chains] == [
        ["a1", "a2", "a3"],
        ["solo"],
    ]
    assert all(not v["active"] for v in chains[0]["versions"][:2])


def test_timeline_as_of_changes_active_flags_but_not_chain_members(
    world: World,
) -> None:
    world.add(
        "p1",
        "第一版",
        created_at="2025-12-01T00:00:00+00:00",
        valid_from="2026-01-01T00:00:00+00:00",
        invalid_at="2026-03-01T00:00:00+00:00",
        superseded_by="p2",
        updated_at="2026-03-01T00:00:00+00:00",
    )
    world.add(
        "p2",
        "第二版",
        created_at="2026-02-01T00:00:00+00:00",
        valid_from="2026-02-01T00:00:00+00:00",
        invalid_at="2026-05-01T00:00:00+00:00",
        supersedes="p1",
    )

    now = search.memory_timeline()
    assert [v["id"] for v in _chain(now)[0]["versions"]] == ["p1", "p2"]
    assert all(v["active"] is False for v in _chain(now)[0]["versions"])
    assert _chain(now)[0]["active_id"] is None

    early = search.memory_timeline(as_of="2026-01-15")
    early_chain = _chain(early)[0]
    assert [v["id"] for v in early_chain["versions"]] == ["p1", "p2"]
    assert [(v["id"], v["active"]) for v in early_chain["versions"]] == [
        ("p1", True),
        ("p2", False),
    ]
    assert early_chain["active_id"] == "p1"

    middle = search.memory_timeline(as_of="2026-04-01")
    middle_chain = _chain(middle)[0]
    assert [v["id"] for v in middle_chain["versions"]] == ["p1", "p2"]
    assert [(v["id"], v["active"]) for v in middle_chain["versions"]] == [
        ("p1", False),
        ("p2", True),
    ]
    assert middle_chain["active_id"] == "p2"

    late = search.memory_timeline(as_of="2026-06-01")
    late_chain = _chain(late)[0]
    assert [v["id"] for v in late_chain["versions"]] == ["p1", "p2"]
    assert all(v["active"] is False for v in late_chain["versions"])
    assert late_chain["active_id"] is None


def test_timeline_entity_filter_matches_any_version_case_insensitively(
    world: World,
) -> None:
    world.add(
        "e1",
        "Alpha Qdrant notes",
        created_at="2026-01-01T00:00:00+00:00",
        superseded_by="e2",
        updated_at="2026-01-02T00:00:00+00:00",
    )
    world.add(
        "e2",
        "Beta storage notes",
        created_at="2026-01-02T00:00:00+00:00",
        supersedes="e1",
    )
    world.add("other", "gamma only", created_at="2026-01-03T00:00:00+00:00")

    matched = search.memory_timeline(entity="  QDRANT ")
    assert [[v["id"] for v in chain["versions"]] for chain in _chain(matched)] == [
        ["e1", "e2"]
    ]
    assert matched["entity"] == "qdrant"
    none = search.memory_timeline(entity="missing")
    assert none["ok"] is True and none["chains"] == []
    too_long = search.memory_timeline(entity="x" * 81)
    assert too_long["ok"] is False and "80" in too_long["error"]


def test_timeline_limit_defaults_to_40_and_rejects_out_of_range(world: World) -> None:
    for index in range(45):
        world.add(
            f"m{index:02d}",
            f"memory {index}",
            created_at=f"2026-01-01T00:{index:02d}:00+00:00",
        )
    default = search.memory_timeline()
    assert len(_chain(default)) == 40
    assert default["count"] == 40
    assert default["total"] == 45

    maximum = search.memory_timeline(limit=80)
    assert len(_chain(maximum)) == 45

    clamped_low = search.memory_timeline(limit=0)
    assert clamped_low["ok"] is True and clamped_low["count"] == 1
    clamped_high = search.memory_timeline(limit=81)
    assert clamped_high["ok"] is True and clamped_high["count"] == 45
    bad = search.memory_timeline(limit="x")  # type: ignore[arg-type]
    assert bad["ok"] is False and "limit" in bad["error"]


def test_timeline_truncates_scan_at_2000(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    for index in range(2001):
        world.add(
            f"p{index:04d}",
            f"row {index}",
            created_at="2026-01-01T00:00:00+00:00",
        )
    monkeypatch.setattr(
        rt,
        "_read_scopes",
        lambda project, include_global, group=None: (
            [("global", "global"), ("project:other", "project")],
            None,
            None,
        ),
    )
    result = search.memory_timeline(limit=80)
    assert result["ok"] is True
    assert result["scanned"] == 2000
    assert result["truncated"] is True
    # 第一个 scope 已经扫到上限，后面的 scope 不再扫。
    assert world.qdrant.scrolls == 8


def test_timeline_without_global_or_project_matches_memory_list_error(
    world: World, tmp_path: Path
) -> None:
    list_error = search.memory_list(project=None, include_global=False)
    timeline_error = search.memory_timeline(project=None, include_global=False)
    assert timeline_error["ok"] is False
    assert timeline_error["error"] == list_error["error"]

    journal = ActivityLog(tmp_path, enabled=False)
    status, payload = dashboard.handle(
        "GET",
        "/dashboard/timeline",
        {"include_global": "false"},
        None,
        journal=journal,
    )
    assert status == 400
    assert payload["error"] == list_error["error"]

    for bad_limit in ("0", "81", "x"):
        status, payload = dashboard.handle(
            "GET", "/dashboard/timeline", {"limit": bad_limit}, None, journal=journal
        )
        assert status == 400 and "limit" in payload["error"]
    assert dashboard.methods_for("/dashboard/timeline") == "GET, OPTIONS"


def test_timeline_page_slider_and_active_card_contract() -> None:
    root = Path(__file__).resolve().parents[1]
    source = (root / "web" / "src" / "pages" / "TimelinePage.tsx").read_text(
        encoding="utf-8"
    )
    # 滑块右端是今天，不带 as_of；往回拖写 as_of=YYYY-MM-DD。
    assert "const today = utcDay(new Date().toISOString())" in source
    assert "max={span}" in source
    assert "type=\"range\"" in source
    assert "setQuery({ as_of: atNow ? null : next }, 'replace')" in source
    # 当时有效的卡片高亮，并写出失效时间。
    assert "version.active ? 'timeline-version active' : 'timeline-version'" in source
    assert "当时有效" in source and "当时无效" in source
    assert "ended ? ` · 失效 ${formatStamp(ended)}` : ''" in source
