"""实体别名、合并和无主实体。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from app import activity
from app import ai_memory_runtime as rt
from app import dashboard, entity_admin
from app.activity import ActivityLog


@pytest.fixture()
def entity_db(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    database = tmp_path / "history.sqlite"
    monkeypatch.setattr(rt, "BACKUP_HISTORY_DB", database)
    monkeypatch.setattr(entity_admin, "BACKUP_HISTORY_DB", database)
    return database


class _Graph:
    def __init__(self) -> None:
        self.calls: list[list[dict[str, Any]]] = []
        self.responses: list[dict[str, Any]] = []
        self.preview_row: list[Any] | None = None

    def run(self, statements: list[dict[str, Any]]) -> dict[str, Any]:
        self.calls.append(statements)
        if self.responses:
            return self.responses.pop(0)
        if len(self.calls) == 1:
            row = self.preview_row
            if row is None:
                row = ["旧实体", "target-uuid", "新实体", ["fact one"]]
            return {
                "ok": True,
                "results": [{"data": [{"row": row}]}],
            }
        return {"ok": True, "results": [{"data": [{"row": [1]}]}]}


def _install(monkeypatch: pytest.MonkeyPatch, graph: _Graph) -> None:
    monkeypatch.setattr(entity_admin.graph_view, "run_statements", graph.run)


def _merge_rows(database: Path) -> list[Any]:
    if not database.exists():
        return []
    connection = entity_admin.audit_log.connect(database)
    try:
        try:
            return connection.execute("SELECT * FROM entity_merge ORDER BY id").fetchall()
        except entity_admin.sqlite3.OperationalError:
            return []
    finally:
        connection.close()


def _alias_rows(database: Path) -> list[Any]:
    if not database.exists():
        return []
    connection = entity_admin.audit_log.connect(database)
    try:
        try:
            return connection.execute("SELECT * FROM entity_alias ORDER BY alias").fetchall()
        except entity_admin.sqlite3.OperationalError:
            return []
    finally:
        connection.close()


def test_alias_validation_normalization_and_upsert(
    entity_db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for alias, canonical in (
        ("", "canon"),
        ("   ", "canon"),
        ("alias", ""),
        ("a" * 201, "canon"),
        ("alias", "c" * 201),
        ("Qdrant", " qdrant "),
    ):
        result = entity_admin.save_alias(alias, canonical)
        assert result["ok"] is False, (alias, canonical)

    stamps = iter(["2026-01-01T00:00:00+00:00", "2026-01-02T00:00:00+00:00"])
    monkeypatch.setattr(entity_admin, "_now", lambda: next(stamps))
    first = entity_admin.save_alias("  Qdrant ", "  向量库  ")
    assert first == {"ok": True, "alias": "Qdrant", "canonical": "向量库"}
    second = entity_admin.save_alias("Qdrant", "向量数据库")
    assert second == {"ok": True, "alias": "Qdrant", "canonical": "向量数据库"}

    rows = _alias_rows(entity_db)
    assert len(rows) == 1
    assert rows[0]["alias"] == "Qdrant"
    assert rows[0]["canonical"] == "向量数据库"
    assert rows[0]["updated_at"] == "2026-01-02T00:00:00+00:00"


def test_alias_write_does_not_touch_graph_or_qdrant(
    entity_db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def forbidden(*args: Any, **kwargs: Any) -> Any:
        del args, kwargs
        raise AssertionError("alias save must not touch the graph")

    monkeypatch.setattr(entity_admin.graph_view, "run_statements", forbidden)
    assert entity_admin.save_alias("Qdrant", "向量库")["ok"] is True
    assert len(_alias_rows(entity_db)) == 1


def test_merge_requires_two_distinct_uuids_and_fails_when_either_missing(
    entity_db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    graph = _Graph()
    _install(monkeypatch, graph)
    assert entity_admin.merge_entities("", "t")["ok"] is False
    assert entity_admin.merge_entities("s", "s")["ok"] is False
    assert entity_admin.merge_entities("has space", "t")["ok"] is False

    graph.preview_row = ["source", None, "target", []]
    missing_target = entity_admin.merge_entities("source-id", "target-id")
    assert missing_target["ok"] is False and "not found" in missing_target["error"]
    assert len(graph.calls) == 1
    assert _merge_rows(entity_db) == []

    graph.calls.clear()
    graph.responses = [{"ok": True, "results": [{"data": []}]}]
    missing_source = entity_admin.merge_entities("source-id", "target-id")
    assert missing_source["ok"] is False and "not found" in missing_source["error"]
    assert len(graph.calls) == 1
    assert _merge_rows(entity_db) == []


def test_merge_moves_edges_and_mentions_in_four_statements_and_records_result(
    entity_db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    graph = _Graph()
    facts = [f"fact {index}" for index in range(25)]
    graph.preview_row = ["源实体", "target-uuid", "目标实体", facts]
    _install(monkeypatch, graph)

    result = entity_admin.merge_entities("source-uuid", "target-uuid")

    assert result["ok"] is True
    assert result["source_name"] == "源实体" and result["target_name"] == "目标实体"
    assert result["facts"] == facts[:20]
    assert len(graph.calls) == 2
    preview, moves = graph.calls
    assert "source-uuid" not in preview[0]["statement"]
    assert "target-uuid" not in preview[0]["statement"]
    assert preview[0]["parameters"] == {"src": "source-uuid", "dst": "target-uuid"}
    assert len(moves) == 4
    assert [item["parameters"] for item in moves] == [
        {"src": "source-uuid", "dst": "target-uuid"}
    ] * 4
    assert "RELATES_TO" in moves[0]["statement"] and "DELETE r" in moves[0]["statement"]
    assert "RELATES_TO" in moves[1]["statement"] and "DELETE r" in moves[1]["statement"]
    assert "other <> dst AND other <> src" in moves[0]["statement"]
    assert "other <> dst AND other <> src" in moves[1]["statement"]
    assert "MENTIONS" in moves[2]["statement"] and "MERGE" in moves[2]["statement"]
    assert "DETACH DELETE src" in moves[3]["statement"]
    for statements in graph.calls:
        for item in statements:
            assert "source-uuid" not in item["statement"]
            assert "target-uuid" not in item["statement"]

    rows = _merge_rows(entity_db)
    assert len(rows) == 1
    assert rows[0]["source_uuid"] == "source-uuid"
    assert rows[0]["target_uuid"] == "target-uuid"
    assert rows[0]["source_name"] == "源实体" and rows[0]["target_name"] == "目标实体"
    # 名称不同时把源名称记成目标名称的别名
    aliases = _alias_rows(entity_db)
    assert [(row["alias"], row["canonical"]) for row in aliases] == [("源实体", "目标实体")]


def test_merge_same_names_skips_alias_and_failed_transaction_writes_nothing(
    entity_db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    graph = _Graph()
    graph.preview_row = ["Same", "target", "same", ["f"]]
    _install(monkeypatch, graph)
    assert entity_admin.merge_entities("source", "target")["ok"] is True
    assert _alias_rows(entity_db) == []

    graph2 = _Graph()
    graph2.responses = [
        {"ok": True, "results": [{"data": [{"row": ["A", "target", "B", ["f"]]}]}]},
        {"ok": False, "error": "graph_query_failed"},
    ]
    _install(monkeypatch, graph2)
    failed = entity_admin.merge_entities("source-2", "target-2")
    assert failed["ok"] is False and failed["error"] == "graph_query_failed"
    assert len(_merge_rows(entity_db)) == 1


def test_orphan_delete_only_removes_still_orphan_entities(
    entity_db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    graph = _Graph()
    graph.responses = [
        {"ok": True, "results": [{"data": [{"row": ["gone"]}]}]},
        {"ok": True, "results": [{"data": []}]},
        {"ok": False, "error": "graph_unreachable"},
        {"ok": True, "results": [{"data": [{"row": [1]}]}]},
    ]
    _install(monkeypatch, graph)
    assert entity_admin.delete_orphan("  ")["ok"] is False
    assert entity_admin.delete_orphan("bad uuid")["ok"] is False

    ok = entity_admin.delete_orphan("orphan-uuid")
    assert ok == {"ok": True, "uuid": "orphan-uuid"}
    statement = graph.calls[0][0]
    assert "NOT (e)-[:RELATES_TO]-()" in statement["statement"]
    assert "NOT ()-[:MENTIONS]->(e)" in statement["statement"]
    assert statement["parameters"] == {"uuid": "orphan-uuid"}

    not_orphan = entity_admin.delete_orphan("connected-uuid")
    assert not_orphan == {"ok": False, "error": "entity is not an orphan"}
    unavailable = entity_admin.delete_orphan("orphan-uuid")
    assert unavailable["ok"] is False and unavailable["error"] == "graph_unreachable"


def test_list_admin_keeps_sqlite_rows_when_graph_is_unavailable(
    entity_db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    graph = _Graph()
    _install(monkeypatch, graph)
    assert entity_admin.save_alias("Old", "New")["ok"] is True
    graph.preview_row = ["Old", "target", "New", ["fact"]]
    assert entity_admin.merge_entities("source", "target")["ok"] is True

    graph.responses = [
        {"ok": False, "error": "graph_not_configured", "note": "图库没有配置"},
    ]
    payload = entity_admin.list_admin()
    assert payload["ok"] is True
    assert payload["note"] == "图库没有配置"
    assert payload["orphans"] == []
    assert [(row["alias"], row["canonical"]) for row in payload["aliases"]] == [
        ("Old", "New")
    ]
    assert len(payload["merges"]) == 1
    assert payload["merges"][0]["facts"] == ["fact"]


def test_dashboard_entity_routes_validate_and_forward(
    entity_db: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    graph = _Graph()
    _install(monkeypatch, graph)
    journal = ActivityLog(tmp_path, enabled=False)
    assert dashboard.methods_for("/dashboard/entities") == "GET, OPTIONS"
    assert dashboard.methods_for("/dashboard/entities/alias") == "POST, OPTIONS"
    assert dashboard.methods_for("/dashboard/entities/merge") == "POST, OPTIONS"
    assert dashboard.methods_for("/dashboard/entities/orphan") == "POST, OPTIONS"

    status, payload = dashboard.handle(
        "POST",
        "/dashboard/entities/alias",
        {},
        {"alias": "Q", "canonical": "Q"},
        journal=journal,
    )
    assert status == 400 and payload["ok"] is False

    status, payload = dashboard.handle(
        "POST",
        "/dashboard/entities/alias",
        {},
        {"alias": "Qdrant", "canonical": "向量库"},
        journal=journal,
    )
    assert status == 200 and payload["ok"] is True

    status, payload = dashboard.handle(
        "GET", "/dashboard/entities", {}, None, journal=journal
    )
    assert status == 200 and payload["aliases"][0]["alias"] == "Qdrant"


def test_entity_admin_page_requires_selection_then_refreshes() -> None:
    root = Path(__file__).resolve().parents[1]
    panel = (root / "web" / "src" / "components" / "EntityAdminPanel.tsx").read_text(
        encoding="utf-8"
    )
    page = (root / "web" / "src" / "pages" / "GraphPage.tsx").read_text(
        encoding="utf-8"
    )
    assert "EntityAdminPanel sourceId={picked?.id ?? ''}" in page
    assert "target" in panel and "目标实体 uuid" in panel
    assert "disabled={busy || !sourceId || !target.trim()}" in panel
    assert "保存别名" in panel and "删除无主实体" not in panel
    assert "reload()" in panel
    assert "onMerged" in panel and "loadEntities" in panel
