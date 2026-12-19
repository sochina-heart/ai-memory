"""Contract for the dashboard routes: graph view and the entity page."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from app import (
    ai_memory_runtime as rt,
)
from app import (
    backup_history,
    dictionaries,
    doc_ingest_history,
    document_ingest,
    document_parser,
    parser_schedule,
    secret_store,
)
from app.activity import ActivityLog
from app.dashboard import (
    _apply_dictionary_labels,
    _config_cache_key,
    _config_invalidate,
    handle,
    methods_for,
)
from app.secret_store import SecretStore
from tests.fakes import World, _patch_hub


def _request(
    method: str,
    path: str,
    *,
    query: dict[str, str] | None = None,
    body: dict[str, Any] | None = None,
    tmp_path: Any,
) -> tuple[int, dict[str, Any]]:
    journal = ActivityLog(tmp_path, enabled=False)
    return handle(method, path, query or {}, body, journal=journal)


def _entity(fact_ids: list[str], *, degree: int = 9) -> dict[str, Any]:
    return {
        "status": "ok",
        "total": 7,
        "entities": [
            {
                "name": "Qdrant",
                "key": "qdrant",
                "user_id": "global",
                "degree": degree,
                "score": 1.5,
                "fact_ids": fact_ids,
            }
        ],
        "links": [
            {
                "user_id": "global",
                "source": "qdrant",
                "target": "neo4j",
                "source_name": "Qdrant",
                "target_name": "Neo4j",
                "relation": "stores",
                "labels": ["stores"],
                "strength": 1,
                "fact_ids": ["old"],
            }
        ],
    }


def test_methods_for_covers_the_graph_page() -> None:
    assert methods_for("/dashboard/graph") == "GET, OPTIONS"
    assert methods_for("/dashboard/missing") is None


def test_methods_for_covers_the_backup_history_routes() -> None:
    assert methods_for("/dashboard/backups") == "GET, OPTIONS"
    assert methods_for("/dashboard/backups/12") == "GET, OPTIONS"
    assert methods_for("/dashboard/backups/nope") is None


def test_methods_for_covers_the_dictionary_routes() -> None:
    assert methods_for("/dashboard/dicts") == "GET, OPTIONS"
    assert methods_for("/dashboard/dicts/item") == "POST, OPTIONS"


def test_dictionary_labels_reorder_and_mark_disabled_choices() -> None:
    view: dict[str, Any] = {
        "kinds": [
            {
                "kind": "cache",
                "label": "旧名字",
                "providers": [],
                "public_fields": [
                    {
                        "name": "backend",
                        "label": "后端",
                        "choices": ["memory", "redis", "sqlite"],
                    }
                ],
            }
        ]
    }
    entries = {
        "config_kind": {
            "cache": {"label": "缓存", "sort_order": 0, "enabled": True, "active": True}
        },
        "cache_backend": {
            "memory": {"label": "内存", "sort_order": 2, "enabled": True, "active": True},
            "redis": {"label": "Redis", "sort_order": 1, "enabled": False, "active": True},
            "sqlite": {"label": "SQLite", "sort_order": 3, "enabled": True, "active": False},
        },
    }

    _apply_dictionary_labels(view, entries)

    kind = view["kinds"][0]
    field = kind["public_fields"][0]
    assert kind["label"] == "缓存"
    assert field["choices"] == ["redis", "memory"]
    assert field["choice_labels"] == {"redis": "Redis", "memory": "内存"}
    assert field["choice_disabled"] == ["redis"]


def test_dictionary_routes_list_and_update_items(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    _patch_hub(monkeypatch, "DICTIONARY_DB", tmp_path / "dictionary.sqlite")

    status, payload = _request("GET", "/dashboard/dicts", tmp_path=tmp_path)

    assert status == 200
    assert payload["ok"] is True
    types = {item["code"]: item for item in payload["types"]}
    assert "cache_backend" in types
    redis = next(item for item in types["cache_backend"]["items"] if item["value"] == "redis")

    status, saved = _request(
        "POST",
        "/dashboard/dicts/item",
        body={
            "type": "cache_backend",
            "value": redis["value"],
            "label": "Redis 缓存",
            "sort_order": 0,
            "enabled": False,
        },
        tmp_path=tmp_path,
    )
    assert status == 200
    assert saved["item"]["label"] == "Redis 缓存"
    assert saved["item"]["enabled"] is False

    status, missing = _request(
        "POST",
        "/dashboard/dicts/item",
        body={"type": "cache_backend", "value": "missing", "label": "x"},
        tmp_path=tmp_path,
    )
    assert status == 404
    assert missing["ok"] is False


def test_dictionary_edit_changes_the_config_cache_key(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    database = tmp_path / "dictionary.sqlite"
    _patch_hub(monkeypatch, "DICTIONARY_DB", database)
    dictionaries.sync(database)
    before = _config_cache_key()

    dictionaries.update_item(database, "cache_backend", "redis", label="Redis 缓存")

    assert _config_cache_key() != before


def test_config_invalidate_changes_the_config_cache_key() -> None:
    before = _config_cache_key()
    _config_invalidate()
    assert _config_cache_key() != before


def test_backup_history_lists_records_and_returns_one(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    database = tmp_path / "ai-memory.sqlite"
    _patch_hub(monkeypatch, "BACKUP_HISTORY_DB", database)
    started = datetime(2026, 12, 5, 1, 0, tzinfo=UTC)
    record_id = backup_history.record(
        database,
        started_at=started,
        finished_at=started,
        reason="manual",
        ok=True,
        target="local",
        name="ai-memory-a.tar.gz",
        bytes=10,
        count=2,
        local="/srv/backups/ai-memory-a.tar.gz",
    )

    status, payload = _request(
        "GET",
        "/dashboard/backups",
        query={"page": "1", "page_size": "10"},
        tmp_path=tmp_path,
    )

    assert status == 200
    assert payload["ok"] is True
    assert payload["pagination"]["total"] == 1
    assert payload["records"][0]["name"] == "ai-memory-a.tar.gz"

    status, detail = _request("GET", f"/dashboard/backups/{record_id}", tmp_path=tmp_path)
    assert status == 200
    assert detail["record"]["local"] == "/srv/backups/ai-memory-a.tar.gz"

    status, missing = _request("GET", "/dashboard/backups/999", tmp_path=tmp_path)
    assert status == 404
    assert missing["ok"] is False


def test_backup_history_search_matches_names_status_and_dictionary_labels(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    database = tmp_path / "ai-memory.sqlite"
    dictionary_db = tmp_path / "dictionary.sqlite"
    _patch_hub(monkeypatch, "BACKUP_HISTORY_DB", database)
    _patch_hub(monkeypatch, "DICTIONARY_DB", dictionary_db)
    dictionaries.sync(dictionary_db)
    started = datetime(2026, 12, 5, 1, 0, tzinfo=UTC)
    backup_history.record(
        database,
        started_at=started,
        finished_at=started,
        reason="manual",
        ok=True,
        target="local",
        name="ai-memory-a.tar.gz",
    )
    backup_history.record(
        database,
        started_at=started,
        finished_at=started,
        reason="daily",
        ok=False,
        target="s3",
        name="ai-memory-b.tar.gz",
    )

    status, payload = _request("GET", "/dashboard/backups", query={"q": "手动"}, tmp_path=tmp_path)
    assert status == 200
    assert [row["reason"] for row in payload["records"]] == ["manual"]
    assert payload["pagination"]["total"] == 1

    status, payload = _request("GET", "/dashboard/backups", query={"q": "失败"}, tmp_path=tmp_path)
    assert status == 200
    assert [row["reason"] for row in payload["records"]] == ["daily"]

    status, payload = _request(
        "GET", "/dashboard/backups", query={"q": "ai-memory-a"}, tmp_path=tmp_path
    )
    assert status == 200
    assert [row["name"] for row in payload["records"]] == ["ai-memory-a.tar.gz"]

    status, payload = _request(
        "GET", "/dashboard/backups", query={"q": "x" * 101}, tmp_path=tmp_path
    )
    assert status == 400
    assert payload["ok"] is False


def test_backup_history_structured_query_params(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    database = tmp_path / "ai-memory.sqlite"
    _patch_hub(monkeypatch, "BACKUP_HISTORY_DB", database)
    started = datetime(2026, 12, 5, 1, 0, tzinfo=UTC)
    backup_history.record(
        database,
        started_at=started,
        finished_at=started,
        reason="manual",
        ok=True,
        target="local",
        name="ai-memory-a.tar.gz",
    )
    backup_history.record(
        database,
        started_at=started + timedelta(days=1),
        finished_at=started + timedelta(days=1),
        reason="daily",
        ok=False,
        target="s3",
        name="ai-memory-b.tar.gz",
    )

    status, payload = _request(
        "GET",
        "/dashboard/backups",
        query={
            "keyword": "ai-memory-b",
            "ok": "false",
            "reason": "daily",
            "target": "s3",
            "started_after": "2026-12-06T00:00:00Z",
            "started_before": "2026-12-07T00:00:00Z",
        },
        tmp_path=tmp_path,
    )
    assert status == 200
    assert [row["name"] for row in payload["records"]] == ["ai-memory-b.tar.gz"]

    status, payload = _request(
        "GET", "/dashboard/backups", query={"ok": "maybe"}, tmp_path=tmp_path
    )
    assert status == 400

    status, payload = _request(
        "GET", "/dashboard/backups", query={"started_after": "not-a-date"}, tmp_path=tmp_path
    )
    assert status == 400


def test_project_list_counts_distinct_projects(world: World, tmp_path) -> None:
    world.add("a", "one", project="github.com/org/repo")
    world.add("b", "two", project="github.com/org/repo")
    world.add("c", "three", project="ai-memory")
    world.add("d", "four")

    status, payload = _request("GET", "/dashboard/projects", tmp_path=tmp_path)

    assert status == 200
    assert payload["projects"] == [
        {"project": "github.com/org/repo", "count": 2},
        {"project": "ai-memory", "count": 1},
    ]


def test_dashboard_memories_all_projects_reads_every_scope(world: World, tmp_path) -> None:
    from app import policy

    project_id = policy.project_user_id("ai-memory")
    world.add("g1", "global fact", updated_at="2026-01-02T00:00:00+00:00")
    world.add(
        "p1",
        "project fact",
        user_id=project_id,
        project="ai-memory",
        updated_at="2026-01-01T00:00:00+00:00",
    )

    status, payload = _request(
        "GET",
        "/dashboard/memories",
        query={"all_projects": "true", "limit": "10"},
        tmp_path=tmp_path,
    )
    assert status == 200
    assert payload["total"] == 2
    assert [item["id"] for item in payload["results"]] == ["g1", "p1"]

    status, payload = _request(
        "GET",
        "/dashboard/memories",
        query={"all_projects": "maybe"},
        tmp_path=tmp_path,
    )
    assert status == 400


def test_search_graph_view_returns_brief_memories(
    world: World, monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    _patch_hub(monkeypatch, "BRIEF_CACHE_TTL", 0.0)
    world.add("p1", "qdrant listens on 6333")

    status, payload = _request(
        "POST", "/dashboard/search", body={"view": "graph", "limit": 8}, tmp_path=tmp_path
    )

    assert status == 200
    assert payload["ok"] is True
    assert payload["view"] == "graph"
    assert [item["id"] for item in payload["memories"]] == ["p1"]
    for key in ("total", "offset", "core", "related"):
        assert key not in payload


def test_search_graph_view_attaches_a_neighbour(
    world: World, monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    _patch_hub(monkeypatch, "BRIEF_CACHE_TTL", 0.0)
    world.add("p1", "qdrant listens on 6333", updated_at="2026-12-03T00:00:00+00:00")
    world.add("p2", "tls certs live in certs/", updated_at="2020-01-01T00:00:00+00:00")
    world.graph.related = ["p2"]

    status, payload = _request(
        "POST", "/dashboard/search", body={"view": "graph", "limit": 1}, tmp_path=tmp_path
    )

    assert status == 200
    assert [item["id"] for item in payload["related"]] == ["p2"]


def test_graph_view_rejects_search_only_fields(world: World, tmp_path) -> None:
    for field, value in (
        ("query", "qdrant"),
        ("mode", "hybrid"),
        ("category", "fact"),
        ("include_private", True),
        ("include_cold", True),
    ):
        status, payload = _request(
            "POST",
            "/dashboard/search",
            body={"view": "graph", field: value},
            tmp_path=tmp_path,
        )
        assert status == 400
        assert payload["error"] == f"graph does not accept {field}"


def test_search_rejects_an_unknown_view(world: World, tmp_path) -> None:
    status, payload = _request(
        "POST", "/dashboard/search", body={"view": "other"}, tmp_path=tmp_path
    )

    assert status == 400
    assert payload["error"] == "view must be search, brief, or graph"


def test_graph_view_does_not_need_a_query_and_bounds_its_limit(world: World, tmp_path) -> None:
    status, payload = _request(
        "POST", "/dashboard/search", body={"view": "graph"}, tmp_path=tmp_path
    )
    assert status == 200
    assert payload["ok"] is True

    for limit in (0, 21):
        status, payload = _request(
            "POST", "/dashboard/search", body={"view": "graph", "limit": limit}, tmp_path=tmp_path
        )
        assert status == 400
        assert "1 and 20" in payload["error"]


def test_graph_page_keeps_public_memories_and_drops_private_and_cold(
    world: World, tmp_path
) -> None:
    world.add("old", "older fact", updated_at="2026-12-01T00:00:00+00:00")
    world.add("new", "newer fact", updated_at="2026-12-02T00:00:00+00:00")
    world.add("priv", "hidden fact", sensitivity="private", updated_at="2026-12-03T00:00:00+00:00")
    world.add("cold", "cold fact", storage_tier="cold", updated_at="2026-12-04T00:00:00+00:00")
    world.graph.overview_result = _entity(["old", "new", "priv", "cold", "gone"])

    status, payload = _request("GET", "/dashboard/graph", tmp_path=tmp_path)

    assert status == 200
    assert payload["ok"] is True
    assert payload["enabled"] is True
    assert "note" not in payload
    assert payload["count"] == 1
    assert payload["total"] == 7
    entity = payload["entities"][0]
    assert entity["scope"] == "global"
    assert entity["degree"] == 9
    assert entity["score"] == 1.5
    assert [item["id"] for item in entity["memories"]] == ["new", "old"]
    assert all(item["sources"] == ["graph"] for item in entity["memories"])
    assert payload["links"][0]["relation"] == "stores"
    assert payload["links"][0]["source_name"] == "Qdrant"


def test_graph_page_keeps_the_five_newest_memories(world: World, tmp_path) -> None:
    fact_ids = []
    for index in range(6):
        point_id = f"p{index}"
        world.add(point_id, f"fact {index}", updated_at=f"2026-12-{index + 1:02d}T00:00:00+00:00")
        fact_ids.append(point_id)
    world.graph.overview_result = _entity(fact_ids)

    status, payload = _request("GET", "/dashboard/graph", tmp_path=tmp_path)

    assert status == 200
    memories = payload["entities"][0]["memories"]
    assert [item["id"] for item in memories] == ["p5", "p4", "p3", "p2", "p1"]


def test_graph_page_keeps_one_of_two_identical_texts(world: World, tmp_path) -> None:
    world.add("newer", "same text", updated_at="2026-12-02T00:00:00+00:00")
    world.add("older", "same text", updated_at="2026-12-01T00:00:00+00:00")
    world.graph.overview_result = _entity(["newer", "older"])

    status, payload = _request("GET", "/dashboard/graph", tmp_path=tmp_path)

    assert status == 200
    assert [item["id"] for item in payload["entities"][0]["memories"]] == ["newer"]


def test_graph_page_without_a_graph_never_queries_neo4j(world: World, tmp_path) -> None:
    world.graph.enabled = False

    status, payload = _request("GET", "/dashboard/graph", tmp_path=tmp_path)

    assert status == 200
    assert payload["enabled"] is False
    assert "note" not in payload
    assert payload["entities"] == []
    assert world.graph.overview_calls == []


def test_graph_page_reports_an_unavailable_graph(world: World, tmp_path) -> None:
    world.graph.overview_result = {"status": "unavailable"}

    status, payload = _request("GET", "/dashboard/graph", tmp_path=tmp_path)

    assert status == 200
    assert payload["ok"] is True
    assert payload["enabled"] is False
    assert payload["note"] == "graph_unavailable"


def test_graph_page_rejects_bad_paging_and_a_missing_project(world: World, tmp_path) -> None:
    for limit in ("0", "51"):
        status, payload = _request(
            "GET", "/dashboard/graph", query={"limit": limit}, tmp_path=tmp_path
        )
        assert status == 400
        assert payload["error"] == "limit must be an integer between 1 and 50"

    status, payload = _request(
        "GET", "/dashboard/graph", query={"include_global": "false"}, tmp_path=tmp_path
    )
    assert status == 400
    assert "project is required" in payload["error"]


def test_graph_page_forwards_the_offset(world: World, tmp_path) -> None:
    status, payload = _request("GET", "/dashboard/graph", query={"offset": "5"}, tmp_path=tmp_path)

    assert status == 200
    assert payload["offset"] == 5
    assert world.graph.overview_calls == [{"user_ids": ["global"], "limit": 8, "offset": 5}]


# --- feedback scope summary -------------------------------------------------


def test_feedback_sums_counters_by_scope(world: World, tmp_path) -> None:
    world.add("feedback-p1", "alpha memory", user_id="alice", cite_count=3, reject_count=1)
    world.add("feedback-p2", "beta memory", user_id="alice", cite_count=2, reject_count=0)
    world.add("feedback-p3", "gamma memory", user_id="bob", cite_count=0, reject_count=4)

    status, payload = _request("GET", "/dashboard/feedback", tmp_path=tmp_path)

    assert status == 200
    assert payload["ok"] is True
    assert payload["useful"] == 5
    assert payload["wrong"] == 5
    assert {row["scope"]: row for row in payload["scopes"]} == {
        "alice": {"scope": "alice", "useful": 5, "wrong": 1, "memories": 2},
        "bob": {"scope": "bob", "useful": 0, "wrong": 4, "memories": 1},
    }


def test_feedback_drops_zero_and_non_integer_counters_and_folds_empty_scope(
    world: World, tmp_path
) -> None:
    world.add("feedback-q1", "empty scope", user_id="", cite_count=1, reject_count=0)
    world.add("feedback-q2", "no counters", user_id="carol")
    world.add("feedback-q3", "zero counters", user_id="carol", cite_count=0, reject_count=0)
    world.add(
        "feedback-q4", "one garbage counter", user_id="carol", cite_count="abc", reject_count=2
    )
    world.add("feedback-q5", "both garbage", user_id="dave", cite_count="abc", reject_count="xyz")

    status, payload = _request("GET", "/dashboard/feedback", tmp_path=tmp_path)

    assert status == 200
    assert payload["useful"] == 1
    assert payload["wrong"] == 2
    assert payload["scopes"] == [
        {"scope": "carol", "useful": 0, "wrong": 2, "memories": 1},
        {"scope": "global", "useful": 1, "wrong": 0, "memories": 1},
    ]


def test_feedback_sorts_by_wrong_then_useful_then_scope(world: World, tmp_path) -> None:
    world.add("s1", "alice memory", user_id="alice", cite_count=1, reject_count=2)
    world.add("s2", "bob memory", user_id="bob", cite_count=5, reject_count=2)
    world.add("s3", "aaron memory", user_id="aaron", cite_count=5, reject_count=2)
    world.add("s4", "carol memory", user_id="carol", cite_count=9, reject_count=0)
    world.add("s5", "global memory", user_id="", cite_count=1, reject_count=0)

    status, payload = _request("GET", "/dashboard/feedback", tmp_path=tmp_path)

    assert status == 200
    assert [row["scope"] for row in payload["scopes"]] == [
        "aaron",
        "bob",
        "alice",
        "carol",
        "global",
    ]


def test_feedback_exposes_only_counts_and_registers_get(world: World, tmp_path) -> None:
    world.add(
        "secret-point-id", "SECRET_MEMORY_TEXT", user_id="alice", cite_count=1, reject_count=1
    )

    assert "GET" in methods_for("/dashboard/feedback")

    status, payload = _request("GET", "/dashboard/feedback", tmp_path=tmp_path)

    assert status == 200
    assert "data" not in payload
    assert "SECRET_MEMORY_TEXT" not in str(payload)
    assert "secret-point-id" not in str(payload)


def test_feedback_without_qdrant_returns_empty_counts(
    world: World, monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    _patch_hub(monkeypatch, "QDRANT_CLIENT", None)

    status, payload = _request("GET", "/dashboard/feedback", tmp_path=tmp_path)

    assert status == 200
    assert payload == {"ok": True, "useful": 0, "wrong": 0, "scopes": []}


def test_feedback_scroll_failure_is_503_without_leaking_text(
    world: World, tmp_path, caplog
) -> None:
    world.add("leak-id", "SECRET_MEMORY_TEXT", user_id="alice", cite_count=1, reject_count=1)
    world.qdrant.fail_scroll = True

    status, payload = _request("GET", "/dashboard/feedback", tmp_path=tmp_path)

    assert status == 503
    assert payload["ok"] is False
    assert payload["error"] == "feedback scan failed"
    assert "SECRET_MEMORY_TEXT" not in caplog.text


@pytest.fixture()
def parser_store(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> SecretStore:
    database = tmp_path / "secrets.sqlite"
    key_file = tmp_path / "secrets.key"
    monkeypatch.setenv("AI_MEMORY_SECRETS_PATH", str(database))
    monkeypatch.setenv("AI_MEMORY_SECRETS_KEY_FILE", str(key_file))
    monkeypatch.delenv("AI_MEMORY_SECRETS_KEY", raising=False)
    key_file.write_text("wrapping-key-for-tests\n")
    key_file.chmod(0o600)
    monkeypatch.setattr(
        secret_store,
        "open_default",
        lambda: SecretStore.open(database, "wrapping-key-for-tests"),
    )
    opened = SecretStore.open(database, "wrapping-key-for-tests")
    _patch_hub(monkeypatch, "BACKUP_HISTORY_DB", tmp_path / "history.sqlite")
    yield opened
    opened.close()


def _save_parser(store: SecretStore, name: str, directory: Any, **extra: Any) -> None:
    public = {
        "strategy": "heading",
        "doc_dir": str(directory),
        "suffixes": "md",
        **extra,
    }
    store.save("parser", name, public, {}, select=False)


def _local(hour: int, minute: int = 0) -> datetime:
    return (
        datetime.now()
        .astimezone()
        .replace(
            year=2026,
            month=12,
            day=8,
            hour=hour,
            minute=minute,
            second=0,
            microsecond=0,
        )
    )


def _patch_clock(monkeypatch: pytest.MonkeyPatch, when: datetime) -> None:
    class Clock(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> datetime:
            return when if tz is None else when.astimezone(tz)

    monkeypatch.setattr(parser_schedule, "datetime", Clock)


class _Ingest:
    def __init__(self, *, result: dict[str, Any] | None = None):
        self.calls: list[dict[str, Any]] = []
        self.result = result if result is not None else {"ok": True, "ingest_id": 23}

    def __call__(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(kwargs)
        return dict(self.result)


def test_methods_for_covers_the_parser_routes() -> None:
    assert methods_for("/dashboard/parser-schedules") == "GET, OPTIONS"
    assert methods_for("/dashboard/parser-runs") == "POST, OPTIONS"


def test_parser_schedules_reports_modes_next_run_and_last_scan(
    parser_store: SecretStore, monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    directory = tmp_path / "docs"
    directory.mkdir()
    _patch_clock(monkeypatch, _local(10))
    _save_parser(parser_store, "now", directory, run_mode="now", run_at="09:00")
    _save_parser(parser_store, "plain", directory)
    _save_parser(parser_store, "once", directory, run_mode="once", run_at="09:00")
    _save_parser(parser_store, "catchup", directory, run_mode="daily", run_at="09:00")
    parser_schedule._mark("once", "09:00", "once")
    doc_ingest_history.record(
        rt.BACKUP_HISTORY_DB,
        started_at=_local(9),
        finished_at=_local(9, 5),
        ok=True,
        strategy="heading",
        doc_dir=str(directory),
        project="",
        files=6,
        added=1,
        updated=2,
        skipped=3,
        deleted=4,
        rejected=5,
        error="",
        items=[],
        profile="once",
        trigger="schedule",
    )

    status, payload = _request("GET", "/dashboard/parser-schedules", tmp_path=tmp_path)

    assert status == 200
    assert payload["ok"] is True
    profiles = {row["name"]: row for row in payload["profiles"]}
    assert set(profiles) == {"now", "plain", "once", "catchup"}

    assert profiles["now"]["run_at"] == ""
    assert profiles["now"]["next_run_at"] is None
    assert profiles["now"]["last"] is None
    assert profiles["plain"]["run_at"] == ""
    assert profiles["plain"]["next_run_at"] is None

    assert profiles["once"]["run_at"] == "09:00"
    assert profiles["once"]["next_run_at"] is None

    tomorrow = _local(10).replace(hour=9, minute=0) + timedelta(days=1)
    assert profiles["catchup"]["run_at"] == "09:00"
    assert profiles["catchup"]["next_run_at"] == tomorrow.isoformat(timespec="seconds")

    last = profiles["once"]["last"]
    assert last["status"] == "done"
    assert last["ok"] is True
    assert last["duration_ms"] == 300_000
    assert (last["added"], last["updated"], last["skipped"]) == (1, 2, 3)
    assert (last["deleted"], last["rejected"], last["error"]) == (4, 5, "")
    assert last["trigger"] == "schedule"
    assert last["id"] > 0
    assert last["started_at"] and last["finished_at"]


def test_parser_runs_validates_the_name_and_scans_only_that_profile(
    parser_store: SecretStore, monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    directory = tmp_path / "docs"
    directory.mkdir()
    _save_parser(parser_store, "p", directory, strategy="fixed", suffixes="txt")
    fake = _Ingest()
    monkeypatch.setattr(document_ingest, "ingest_documents", fake)
    monkeypatch.setattr(document_parser._registry, "_active", "code-aware")
    monkeypatch.setattr(document_parser._registry, "_suffixes", ("md",))

    status, payload = _request(
        "POST", "/dashboard/parser-runs", body={"name": "   "}, tmp_path=tmp_path
    )
    assert (status, payload["error"]) == (400, "名字要填写")

    status, payload = _request(
        "POST", "/dashboard/parser-runs", body={"name": "missing"}, tmp_path=tmp_path
    )
    assert (status, payload["error"]) == (404, "没有这条配置")
    assert fake.calls == []

    status, payload = _request(
        "POST", "/dashboard/parser-runs", body={"name": " p "}, tmp_path=tmp_path
    )

    assert status == 200
    assert payload["ok"] is True
    assert payload["ingest_id"] == 23
    assert payload["status"] == "done"
    assert payload["error"] == ""
    assert fake.calls == [
        {
            "strategy": "fixed",
            "doc_dir": str(directory),
            "suffixes": "txt",
            "profile": "p",
            "trigger": "manual",
        }
    ]
    assert document_parser.active_name() == "code-aware"
    assert document_parser.suffixes() == ("md",)


def test_parser_runs_rejects_a_missing_ingest_id_and_an_open_scan(
    parser_store: SecretStore, monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    directory = tmp_path / "docs"
    directory.mkdir()
    _save_parser(parser_store, "p", directory)
    fake = _Ingest(result={"ok": False, "error": ""})
    monkeypatch.setattr(document_ingest, "ingest_documents", fake)

    status, payload = _request(
        "POST", "/dashboard/parser-runs", body={"name": "p"}, tmp_path=tmp_path
    )
    assert (status, payload["error"]) == (400, "解析没有开始")

    doc_ingest_history.start_scan(
        rt.BACKUP_HISTORY_DB,
        started_at=_local(9),
        strategy="heading",
        doc_dir=str(directory),
        project="",
        files=0,
        added=0,
        updated=0,
        skipped=0,
        deleted=0,
        rejected=0,
        error="",
        pending=1,
        items=[],
        profile="p",
        trigger="manual",
    )
    before = len(fake.calls)
    status, payload = _request(
        "POST", "/dashboard/parser-runs", body={"name": "p"}, tmp_path=tmp_path
    )
    assert (status, payload["error"]) == (409, "这一条还在解析，等它结束再试")
    assert len(fake.calls) == before
