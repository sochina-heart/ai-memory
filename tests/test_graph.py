import os
import time
from pathlib import Path

import pytest

from app import ai_memory_background, doc_ingest_history, document_ingest, document_parser
from app.graph import MemoryGraph, entity_key, entity_name
from tests.fakes import World


class _Record:
    def __init__(self, row: dict[str, object]) -> None:
        self._row = row

    def data(self) -> dict[str, object]:
        return self._row


class _Session:
    """Returns one batch of rows per run() call, in order."""

    def __init__(self, batches: list[list[dict[str, object]]]) -> None:
        self.batches = batches
        self.statements: list[str] = []
        self.timeouts: list[float | None] = []
        self.params: dict[str, object] = {}
        self.index = 0

    def __enter__(self) -> "_Session":
        return self

    def __exit__(self, *args: object) -> bool:
        return False

    def run(self, cypher: str, timeout: float | None = None, **params: object) -> list[_Record]:
        self.statements.append(cypher)
        self.timeouts.append(timeout)
        self.params = params
        if not hasattr(self, "all_params"):
            self.all_params = []
        self.all_params.append(params)
        rows = self.batches[min(self.index, len(self.batches) - 1)]
        self.index += 1
        return [_Record(row) for row in rows]


class _Driver:
    def __init__(self, session: _Session) -> None:
        self._held = session

    def session(self, database: str) -> _Session:
        assert database == "neo4j"
        return self._held


def test_entity_key_folds_case_and_keeps_the_display_name() -> None:
    assert entity_name("  Neo4j  ") == "Neo4j"
    assert entity_key("  Neo4j  ") == "neo4j"
    assert entity_key("neo4j") == entity_key("NEO4J")


def test_entity_key_folds_separators_but_keeps_the_display_name() -> None:
    assert entity_name("  Neo4j-MCP  ") == "Neo4j-MCP"
    assert entity_key("  Neo4j-MCP  ") == entity_key("neo4j mcp")
    assert entity_key("Neo4j / Qdrant") == "neo4j qdrant"


def test_related_scored_matches_raw_and_canonical_tokens() -> None:
    graph = MemoryGraph("bolt://db", "neo4j", "secret")
    session = _Session([[]])
    graph._driver = _Driver(session)

    assert graph.related_scored(["global"], ["ai-memory-mcp"], []) == ([], True)
    assert session.all_params[0]["tokens"] == ["ai-memory-mcp", "ai memory mcp"]


def test_relate_uses_the_existing_database_and_does_not_rename_it() -> None:
    graph = MemoryGraph("bolt://db", "neo4j", "secret", database="neo4j")
    session = _Session([[]])
    graph._driver = _Driver(session)

    graph.relate(
        user_id="global",
        source="Neo4j",
        relation="stores",
        target="Qdrant",
        fact_id="fact-1",
    )

    text = "\n".join(session.statements)
    assert "CREATE DATABASE" not in text
    assert "ALTER DATABASE" not in text
    assert "ON CREATE SET n.name" in text
    created = [
        params
        for params in session.all_params
        if params.get("display") == "Neo4j" and params.get("key") == "neo4j"
    ]
    assert created
    assert session.all_params[-1]["source_key"] == "neo4j"
    assert session.all_params[-1]["target_key"] == "qdrant"
    assert session.all_params[-1]["fact_id"] == "fact-1"


def test_relate_stores_one_direction_and_marks_the_original_subject() -> None:
    graph = MemoryGraph("bolt://db", "neo4j", "secret")
    session = _Session([[]])
    graph._driver = _Driver(session)

    graph.relate(
        user_id="global",
        source="Zebra",
        relation="follows",
        target="Alpha",
        fact_id="fact-1",
    )

    merge = session.all_params[-2]
    assert merge["source_key"] == "alpha"
    assert merge["target_key"] == "zebra"
    assert merge["reversed"] is True
    assert merge["relation"] == "follows"
    assert "ON CREATE SET r.reversed" in session.statements[-2]
    assert "DELETE old" in session.statements[-1]
    assert any(params.get("legacy") == "zebra" for params in session.all_params)


def test_related_ids_reads_entity_links() -> None:
    graph = MemoryGraph("bolt://db", "neo4j", "secret")
    session = _Session(
        [
            [{"fact_id": "fact-1"}, {"fact_id": ""}, {"fact_id": "fact-1"}],
            [{"relationshipType": "CITES"}],
            [{"fact_id": "cited-1"}],
        ]
    )
    graph._driver = _Driver(session)

    assert graph.related_ids(["global"], ["Qdrant"], ["seed"]) == ["fact-1", "cited-1"]
    assert "RELATES" in session.statements[0]
    assert "db.relationshipTypes" in session.statements[1]
    assert "CITES" in session.statements[2]
    assert session.all_params[0]["tokens"] == ["qdrant"]
    assert graph.related_ids(["global"], [], []) == []


def test_related_ids_skips_cites_when_type_missing() -> None:
    graph = MemoryGraph("bolt://db", "neo4j", "secret")
    session = _Session(
        [
            [{"fact_id": "fact-1"}],
            [],  # no CITES relationship type yet
            [{"fact_id": "fact-1"}],
        ]
    )
    graph._driver = _Driver(session)

    assert graph.related_ids(["global"], ["Qdrant"], ["seed"]) == ["fact-1"]
    assert len(session.statements) == 2
    assert "db.relationshipTypes" in session.statements[1]
    assert all("[:CITES]" not in statement for statement in session.statements)
    assert graph._has_cites is False

    # Cached negative result: another search must not re-probe within the TTL.
    before = len(session.statements)
    assert graph.related_ids(["global"], ["Qdrant"], ["seed-2"]) == ["fact-1"]
    assert len(session.statements) == before + 1
    assert all("[:CITES]" not in statement for statement in session.statements)


def test_cite_writes_cites_edge() -> None:
    graph = MemoryGraph("bolt://db", "neo4j", "secret")
    session = _Session([[]])
    graph._driver = _Driver(session)

    graph.cite(from_id="lesson-1", to_id="mem-1", at="2026-11-30T00:00:00+00:00")

    assert "CITES" in session.statements[0]
    assert session.params["from_id"] == "lesson-1"
    assert session.params["to_id"] == "mem-1"
    assert graph._has_cites is True


def test_export_returns_nodes_and_relationships() -> None:
    graph = MemoryGraph("bolt://db", "neo4j", "secret")
    session = _Session(
        [
            [{"labels": ["Memory"], "props": {"id": "m1"}}],
            [
                {
                    "type": "CONTAINS",
                    "props": {},
                    "start_labels": ["Scope"],
                    "start_props": {"user_id": "global"},
                    "end_labels": ["Memory"],
                    "end_props": {"id": "m1"},
                }
            ],
        ]
    )
    graph._driver = _Driver(session)

    document = graph.export()

    assert document["enabled"] is True
    assert document["nodes"] == [{"labels": ["Memory"], "props": {"id": "m1"}}]
    assert document["relationships"][0]["type"] == "CONTAINS"
    assert session.timeouts == [30.0, 30.0]


def test_export_is_empty_when_the_graph_is_disabled() -> None:
    document = MemoryGraph("", "neo4j", "").export()
    assert document == {"enabled": False, "nodes": [], "relationships": []}


def test_restore_replays_nodes_and_relationships() -> None:
    graph = MemoryGraph("bolt://db", "neo4j", "secret")
    session = _Session([[]])
    graph._driver = _Driver(session)
    document = {
        "nodes": [
            {"labels": ["Scope"], "props": {"user_id": "global"}},
            {"labels": ["Memory"], "props": {"id": "m1"}},
            {"labels": ["Entity"], "props": {"user_id": "global", "name": "qdrant"}},
        ],
        "relationships": [
            {
                "type": "CONTAINS",
                "props": {},
                "start_props": {"user_id": "global"},
                "end_props": {"id": "m1"},
            },
            {
                "type": "RELATES",
                "props": {"fact_id": "f1"},
                "start_props": {"user_id": "global", "name": "qdrant"},
                "end_props": {"user_id": "global", "name": "memory"},
            },
            {"type": "UNKNOWN", "props": {}},
        ],
    }

    nodes, relationships = graph.restore(document)

    assert (nodes, relationships) == (3, 2)
    assert any("MERGE (n:Memory {id:" in item for item in session.statements)
    assert any("MERGE (a)-[r:RELATES {fact_id:" in item for item in session.statements)
    assert all(timeout == 60.0 for timeout in session.timeouts)


def test_restore_is_a_no_op_when_the_graph_is_disabled() -> None:
    graph = MemoryGraph("", "neo4j", "")
    assert graph.restore({"nodes": [{"labels": ["Memory"], "props": {"id": "m1"}}]}) == (0, 0)
    assert graph.connected() is False


def test_driver_uses_a_one_second_connection_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, object] = {}

    class _Ok:
        def session(self, database: str) -> _Session:
            assert database == "neo4j"
            return _Session([[{"ok": 1}]])

    def _driver(*args: object, **kwargs: object) -> _Ok:
        seen["args"] = args
        seen["kwargs"] = kwargs
        return _Ok()

    monkeypatch.setattr("app.graph.GraphDatabase.driver", _driver)
    graph = MemoryGraph("bolt://db", "neo4j", "secret")

    assert graph.connected() is True
    assert seen["kwargs"] == {"auth": ("neo4j", "secret"), "connection_timeout": 1.0}


def test_open_circuit_skips_the_next_read(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = {"n": 0}

    class _Down:
        def session(self, database: str) -> _Session:
            calls["n"] += 1
            raise OSError("tunnel down")

    monkeypatch.setattr("app.graph.GraphDatabase.driver", lambda *args, **kwargs: _Down())
    graph = MemoryGraph("bolt://db", "neo4j", "secret")
    for _ in range(3):
        assert graph.related_ids(["global"], ["neo4j"], []) == []
    seen = calls["n"]
    assert seen >= 3
    started = time.monotonic()
    assert graph.related_ids(["global"], ["neo4j"], []) == []
    assert graph.connected() is False
    assert calls["n"] == seen
    assert time.monotonic() - started < 0.1


def test_overview_is_disabled_without_a_uri() -> None:
    assert MemoryGraph("", "neo4j", "").overview(["global"]) == {"status": "disabled"}


def test_overview_reports_unavailable_while_the_circuit_is_open() -> None:
    graph = MemoryGraph("bolt://db", "neo4j", "secret")
    session = _Session([[{"total": 1}]])
    graph._driver = _Driver(session)
    graph._open_until = time.monotonic() + 30.0

    assert graph.overview(["global"]) == {"status": "unavailable"}
    assert session.statements == []


def test_overview_without_scopes_reads_nothing() -> None:
    graph = MemoryGraph("bolt://db", "neo4j", "secret")
    session = _Session([[]])
    graph._driver = _Driver(session)

    assert graph.overview([]) == {"status": "ok", "total": 0, "entities": [], "links": []}
    assert graph.overview([""]) == {"status": "ok", "total": 0, "entities": [], "links": []}
    assert session.statements == []


def test_overview_stops_after_an_empty_total() -> None:
    graph = MemoryGraph("bolt://db", "neo4j", "secret")
    session = _Session([[{"total": 0}]])
    graph._driver = _Driver(session)

    assert graph.overview(["global"]) == {"status": "ok", "total": 0, "entities": [], "links": []}
    assert len(session.statements) == 1
    assert session.timeouts == [2.0]
    assert "count(DISTINCT e)" in session.statements[0]
    assert "RELATES" in session.statements[0]


def test_overview_returns_no_page_when_offset_passes_the_total() -> None:
    graph = MemoryGraph("bolt://db", "neo4j", "secret")
    session = _Session([[{"total": 2}]])
    graph._driver = _Driver(session)

    assert graph.overview(["global"], offset=2) == {
        "status": "ok",
        "total": 2,
        "entities": [],
        "links": [],
    }
    assert len(session.statements) == 1


def test_overview_reads_page_facts_and_canonical_links() -> None:
    graph = MemoryGraph("bolt://db", "neo4j", "secret")
    session = _Session(
        [
            [{"total": 2}],
            [
                {
                    "name": "Qdrant",
                    "key": "qdrant",
                    "user_id": "global",
                    "degree": 4,
                    "score": 2.5,
                },
                {
                    "name": "Neo4j",
                    "key": "",
                    "user_id": "global",
                    "degree": 1,
                    "score": 0.5,
                },
            ],
            [
                {"user_id": "global", "key": "qdrant", "fact_ids": ["f1", "", "f1", "f2"]},
                {"user_id": "global", "key": "neo4j", "fact_ids": ["f3"]},
            ],
            [
                {
                    "user_id": "global",
                    "source": "qdrant",
                    "target": "neo4j",
                    "fact_ids": ["f1", "f2"],
                    "labels": ["stores", "uses"],
                },
                {
                    "user_id": "global",
                    "source": "neo4j",
                    "target": "qdrant",
                    "fact_ids": ["f2", "f3"],
                    "labels": ["links"],
                },
                {
                    "user_id": "global",
                    "source": "qdrant",
                    "target": "qdrant",
                    "fact_ids": ["f9"],
                    "labels": [],
                },
            ],
        ]
    )
    graph._driver = _Driver(session)

    page = graph.overview(["global"])

    assert session.timeouts == [2.0, 2.0, 2.0, 2.0]
    assert "ORDER BY score DESC, degree DESC, e.name ASC" in session.statements[1]
    assert "count { (o)-[:RELATES]-() } AS neighbor_degree" in session.statements[1]
    assert "SKIP $offset" in session.statements[1]
    assert "UNWIND $anchors AS anchor" in session.statements[2]
    assert session.all_params[2]["cap"] == 64
    assert session.all_params[2]["anchors"] == [
        {"user_id": "global", "key": "qdrant"},
        {"user_id": "global", "key": "neo4j"},
    ]
    assert "b.key IN $keys" in session.statements[3]
    assert session.all_params[3]["keys"] == ["qdrant", "neo4j"]
    assert page["status"] == "ok"
    assert page["total"] == 2
    qdrant, neo4j = page["entities"]
    assert qdrant["name"] == "Qdrant"
    assert qdrant["degree"] == 4
    assert qdrant["score"] == 2.5
    assert qdrant["fact_ids"] == ["f1", "f2"]
    assert isinstance(qdrant["degree"], int)
    assert neo4j["name"] == "Neo4j"
    assert neo4j["key"] == "neo4j"
    assert neo4j["degree"] == 1
    assert neo4j["fact_ids"] == ["f3"]
    assert page["links"] == [
        {
            "user_id": "global",
            "source": "neo4j",
            "target": "qdrant",
            "source_name": "Neo4j",
            "target_name": "Qdrant",
            "relation": "stores",
            "labels": ["stores", "uses", "links"],
            "strength": 3,
            "fact_ids": ["f1", "f2", "f3"],
        }
    ]


def test_overview_reports_unavailable_when_a_read_raises() -> None:
    class _Broken(_Session):
        def run(self, cypher: str, timeout: float | None = None, **params: object) -> list[_Record]:
            raise ConnectionError("neo4j is down")

    graph = MemoryGraph("bolt://db", "neo4j", "secret")
    graph._driver = _Driver(_Broken([[]]))

    assert graph.overview(["global"]) == {"status": "unavailable"}


def test_overview_reports_unavailable_when_the_link_read_fails() -> None:
    class _LinkBroken(_Session):
        def __init__(self, batches: list[list[dict[str, object]]]) -> None:
            super().__init__(batches)
            self.calls = 0

        def run(self, cypher: str, timeout: float | None = None, **params: object) -> list[_Record]:
            self.calls += 1
            if "b.key IN $keys" in cypher:
                raise ConnectionError("neo4j is down")
            return super().run(cypher, timeout=timeout, **params)

    graph = MemoryGraph("bolt://db", "neo4j", "secret")
    session = _LinkBroken(
        [
            [{"total": 1}],
            [{"name": "Qdrant", "key": "qdrant", "user_id": "global", "degree": 1}],
            [{"user_id": "global", "key": "qdrant", "fact_ids": ["f1"]}],
        ]
    )
    graph._driver = _Driver(session)

    assert graph.overview(["global"]) == {"status": "unavailable"}
    assert session.calls == 4


class _EntityGraphSession(_Session):
    """Simulates the RELATES cleanup so entity survival is observable.

    `entities` maps a key to the fact ids of the edges touching it. Only the
    two cleanup statements change state; the user-id read just answers with
    the configured value.
    """

    def __init__(self, user_id: str, entities: dict[str, set[str]]) -> None:
        super().__init__([])
        self.all_params: list[dict[str, object]] = []
        self.user_id = user_id
        self.entities = {key: set(facts) for key, facts in entities.items()}
        self.deleted_entities: list[str] = []

    def run(self, cypher: str, timeout: float | None = None, **params: object) -> list[_Record]:
        self.statements.append(cypher)
        self.timeouts.append(timeout)
        self.all_params.append(params)
        if "RETURN m.user_id" in cypher:
            return [_Record({"user_id": self.user_id})]
        if "DELETE r" in cypher:
            for facts in self.entities.values():
                facts.discard(str(params["id"]))
        elif "DETACH DELETE orphan" in cypher:
            assert params["user_id"] == self.user_id
            for key in [key for key, facts in self.entities.items() if not facts]:
                self.deleted_entities.append(key)
                del self.entities[key]
        return []


def test_delete_drops_an_entity_that_has_no_relates_left() -> None:
    graph = MemoryGraph("bolt://db", "neo4j", "secret")
    session = _EntityGraphSession("global", {"qdrant": {"doc-1"}})
    graph._driver = _Driver(session)

    graph.delete("doc-1")

    assert len(session.statements) == 4
    assert "RETURN m.user_id" in session.statements[0]
    assert "DETACH DELETE m" in session.statements[1]
    assert "fact_id: $id" in session.statements[2]
    assert "-[r:RELATES {fact_id: $id}]-" in session.statements[2]
    assert session.all_params[2] == {"id": "doc-1", "user_id": "global"}
    assert "WHERE NOT (orphan)-[:RELATES]-()" in session.statements[3]
    assert "DETACH DELETE orphan" in session.statements[3]
    assert session.deleted_entities == ["qdrant"]
    assert session.entities == {}


def test_delete_keeps_an_entity_still_linked_to_another_memory() -> None:
    graph = MemoryGraph("bolt://db", "neo4j", "secret")
    session = _EntityGraphSession("global", {"qdrant": {"doc-1", "doc-2"}})
    graph._driver = _Driver(session)

    graph.delete("doc-1")

    assert session.deleted_entities == []
    assert session.entities == {"qdrant": {"doc-2"}}
    assert "fact_id: $id" in session.statements[2]


def test_changed_document_text_keeps_the_id_and_never_supersedes(
    world: World, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    root = tmp_path / "docs"
    root.mkdir(parents=True)
    path = root / "setup.md"
    path.write_text("# 安装\n\n正文内容\n", encoding="utf-8")
    monkeypatch.setattr(
        document_parser, "snapshot", lambda: (document_parser.HeadingParser(), root)
    )
    monkeypatch.setattr(doc_ingest_history, "record", lambda *a, **kw: 1)
    monkeypatch.setattr(document_ingest.rt, "BACKUP_HISTORY_DB", tmp_path / "history.sqlite")

    first = document_ingest.memory_ingest_documents()
    original_id = next(iter(world.points))

    path.write_text("# 安装\n\n正文改了\n", encoding="utf-8")
    moment = path.stat().st_mtime_ns + 1_000_000_000
    os.utime(path, ns=(moment, moment))
    second = document_ingest.memory_ingest_documents()

    assert first["added"] == 1
    assert second["updated"] == 1
    assert list(world.points) == [original_id]
    assert world.points[original_id]["data"] == "# 安装\n\n正文改了"
    assert world.graph.superseded == []
    assert "supersedes" not in world.points[original_id]
    assert "superseded_by" not in world.points[original_id]


def test_document_source_is_excluded_from_distill_but_an_episode_is_not() -> None:
    document = {"source": "document", "data": "正文内容", "user_id": "global"}
    episode = {"source": "conversation", "data": "正文内容", "user_id": "global"}

    assert ai_memory_background._is_distill_episode(document) is False
    assert ai_memory_background._is_distill_episode(episode) is True


class _NormalizeSession:
    """Statement-aware fake: each Cypher shape returns its own rows."""

    def __init__(self) -> None:
        self.statements: list[str] = []
        self.all_params: list[dict[str, object]] = []

    def __enter__(self):
        return self

    def __exit__(self, *args: object) -> bool:
        return False

    def run(self, cypher: str, timeout: float | None = None, **params: object) -> list[_Record]:
        self.statements.append(cypher)
        self.all_params.append(params)
        if "coalesce(e.key, toLower(e.name))" in cypher:
            rows = [
                {
                    "eid": "1",
                    "user_id": "global",
                    "old_key": "ai-memory-mcp",
                    "name": "ai-memory MCP",
                },
                {
                    "eid": "2",
                    "user_id": "global",
                    "old_key": "ai memory mcp",
                    "name": "ai memory MCP",
                },
                {"eid": "3", "user_id": "global", "old_key": "neo4j", "name": "Neo4j"},
                {"eid": "4", "user_id": "global", "old_key": "neo4j", "name": "NEO4J"},
            ]
        elif "elementId(r) AS rid" in cypher:
            rows = [
                {
                    "rid": "r1",
                    "aid": "1",
                    "bid": "3",
                    "user_id": "global",
                    "fact_id": "f1",
                    "label": "uses",
                    "reversed": None,
                },
                {
                    "rid": "r1",
                    "aid": "3",
                    "bid": "1",
                    "user_id": "global",
                    "fact_id": "f1",
                    "label": "uses",
                    "reversed": None,
                },
                {
                    "rid": "r2",
                    "aid": "3",
                    "bid": "2",
                    "user_id": "global",
                    "fact_id": "f1",
                    "label": None,
                    "reversed": None,
                },
                {
                    "rid": "r3",
                    "aid": "3",
                    "bid": "4",
                    "user_id": "global",
                    "fact_id": "f1",
                    "label": "self",
                    "reversed": None,
                },
                {
                    "rid": "r4",
                    "aid": "3",
                    "bid": "2",
                    "user_id": "global",
                    "fact_id": "f2",
                    "label": "stores",
                    "reversed": None,
                },
            ]
        elif "RETURN elementId(e) AS eid" in cypher:
            key = params["key"]
            rows = (
                [{"eid": "1"}, {"eid": "2"}]
                if key == "ai memory mcp"
                else [{"eid": "3"}, {"eid": "4"}]
                if key == "neo4j"
                else []
            )
        else:
            rows = []
        return [_Record(row) for row in rows]


def test_normalize_relabels_merges_and_dedupes_edges() -> None:
    graph = MemoryGraph("bolt://db", "neo4j", "secret")
    session = _NormalizeSession()
    graph._driver = _Driver(session)

    result = graph.normalize()

    assert result == {
        "status": "ok",
        "entities_relabeled": 1,
        "entities_merged": 2,
        "edges_seen": 3,
        "edges_canonical": 2,
    }
    assert "SET e.key = $key" in session.statements[1]
    assert session.all_params[1]["key"] == "ai memory mcp"
    canonical = session.statements[-1]
    assert "MERGE (a)-[nr:RELATES {fact_id: row.fact_id}]->(b)" in canonical
    assert "WHERE old <> nr" in canonical
    assert "DELETE old" in canonical
    rows = session.all_params[-1]["rows"]
    assert [row["fact_id"] for row in rows] == ["f1", "f2"]
    assert rows[0]["label"] == "uses"
    assert rows[0]["reversed"] is False
    assert len(rows[0]["origins"]) == 2
    assert rows[1]["label"] == "stores"
    assert rows[1]["reversed"] is True


def test_normalize_is_a_noop_on_clean_data() -> None:
    class _CleanSession(_NormalizeSession):
        def run(self, cypher: str, timeout: float | None = None, **params: object) -> list[_Record]:
            self.statements.append(cypher)
            self.all_params.append(params)
            if "coalesce(e.key, toLower(e.name))" in cypher:
                rows = [
                    {"eid": "1", "user_id": "global", "old_key": "neo4j", "name": "Neo4j"},
                    {"eid": "2", "user_id": "global", "old_key": "qdrant", "name": "Qdrant"},
                ]
            elif "elementId(r) AS rid" in cypher:
                rows = [
                    {
                        "rid": "r1",
                        "aid": "1",
                        "bid": "2",
                        "user_id": "global",
                        "fact_id": "f1",
                        "label": "uses",
                        "reversed": False,
                    }
                ]
            elif "RETURN elementId(e) AS eid" in cypher:
                rows = [{"eid": "1"}] if params["key"] == "neo4j" else [{"eid": "2"}]
            else:
                rows = []
            return [_Record(row) for row in rows]

    graph = MemoryGraph("bolt://db", "neo4j", "secret")
    session = _CleanSession()
    graph._driver = _Driver(session)

    result = graph.normalize()

    assert result == {
        "status": "ok",
        "entities_relabeled": 0,
        "entities_merged": 0,
        "edges_seen": 1,
        "edges_canonical": 0,
    }
    assert not any("UNWIND $rows AS row" in statement for statement in session.statements)


def test_normalize_reports_disabled_and_open_circuit() -> None:
    assert MemoryGraph("", "neo4j", "").normalize() == {
        "status": "disabled",
        "entities_relabeled": 0,
        "entities_merged": 0,
        "edges_seen": 0,
        "edges_canonical": 0,
    }
    graph = MemoryGraph("bolt://db", "neo4j", "secret")
    graph._open_until = time.monotonic() + 60
    assert graph.normalize()["status"] == "unavailable"


class _CountSession(_Session):
    """Answers the duplicate-entity count; every other statement returns no rows."""

    def __init__(self, nodes: int) -> None:
        super().__init__([[]])
        self.nodes = nodes
        self.all_params: list[dict[str, object]] = []

    def run(self, cypher: str, timeout: float | None = None, **params: object) -> list[_Record]:
        self.statements.append(cypher)
        self.all_params.append(params)
        if "RETURN count(n) AS nodes" in cypher:
            return [_Record({"nodes": self.nodes})]
        return []


def test_related_scored_query_aggregates_distance_before_limit() -> None:
    graph = MemoryGraph("bolt://db", "neo4j", "secret")
    session = _Session(
        [
            [{"fact_id": "fact-1", "distance": 2}],
            [{"relationshipType": "CITES"}],
            [{"fact_id": "cited-1", "distance": 2}],
        ]
    )
    graph._driver = _Driver(session)

    found, ok = graph.related_scored(["global"], ["Qdrant"], ["seed"], hops=2)

    assert ok is True
    assert [fact for fact, _ in found] == ["fact-1", "cited-1"]
    relates = session.statements[0]
    assert "length(p) AS distance" in relates
    assert "min(distance) AS distance" in relates
    assert "NOT fact_id IN $seed_ids" in relates
    assert "ORDER BY distance ASC, fact_id ASC" in relates
    assert "[:RELATES*1..2]" in relates
    assert relates.index("LIMIT $limit") > relates.index("NOT fact_id IN $seed_ids")
    cites = session.statements[2]
    assert "[:CITES*1..2]" in cites
    assert "min(distance) AS distance" in cites
    assert "NOT fact_id IN $seed_ids" in cites
    assert cites.index("LIMIT $limit") > cites.index("NOT fact_id IN $seed_ids")


def test_related_scored_skips_cites_statement_when_the_type_is_missing() -> None:
    graph = MemoryGraph("bolt://db", "neo4j", "secret")
    session = _Session([[{"fact_id": "fact-1", "distance": 1}], []])
    graph._driver = _Driver(session)

    found, ok = graph.related_scored(["global"], ["Qdrant"], ["seed"], hops=2)

    assert ok is True
    assert [fact for fact, _ in found] == ["fact-1"]
    assert len(session.statements) == 2
    assert all("[:CITES" not in statement for statement in session.statements)


def test_related_channel_uses_the_aggregated_fact_query() -> None:
    graph = MemoryGraph("bolt://db", "neo4j", "secret")
    session = _Session([[{"fact_id": "fact-1", "distance": 1}]])
    graph._driver = _Driver(session)

    assert graph.related_channel(["global"], ["Qdrant"], []) == (["fact-1"], True)

    statement = session.statements[0]
    assert "RETURN DISTINCT rel.fact_id" not in statement
    assert "min(distance) AS distance" in statement
    assert "NOT fact_id IN $seed_ids" in statement
    assert "[:RELATES*1..1]" in statement


def test_related_channel_widens_the_span_for_two_hops() -> None:
    graph = MemoryGraph("bolt://db", "neo4j", "secret")
    session = _Session([[{"fact_id": "fact-1", "distance": 2}]])
    graph._driver = _Driver(session)

    assert graph.related_channel(["global"], ["Qdrant"], [], hops=2) == (["fact-1"], True)

    assert "[:RELATES*1..2]" in session.statements[0]


def test_fold_into_keep_excludes_self_edges_before_deleting_aliases() -> None:
    graph = MemoryGraph("bolt://db", "neo4j", "secret")
    session = _Session([[]])
    graph._driver = _Driver(session)

    assert graph._fold_into_keep("global", "ai-memory mcp") is True

    outgoing, incoming, detach, loops = session.statements
    assert "MATCH (alias)-[r:RELATES]->(dst)" in outgoing
    assert "dst <> keep AND dst <> alias" in outgoing
    assert "MATCH (src)-[r:RELATES]->(alias)" in incoming
    assert "src <> keep AND src <> alias" in incoming
    assert session.statements.index(detach) > session.statements.index(incoming)
    assert "DETACH DELETE alias" in detach
    assert "-[r:RELATES]->(keep)" in loops
    assert "DELETE r" in loops


@pytest.mark.parametrize("nodes", [2, 3])
def test_relate_folds_duplicate_keys_before_merging(nodes: int) -> None:
    graph = MemoryGraph("bolt://db", "neo4j", "secret")
    session = _CountSession(nodes)
    graph._driver = _Driver(session)

    graph.relate(
        user_id="global",
        source="ai-memory-mcp",
        relation="uses",
        target="Qdrant",
        fact_id="fact-1",
    )

    detach = next(i for i, text in enumerate(session.statements) if "DETACH DELETE alias" in text)
    merge = next(i for i, text in enumerate(session.statements) if "ON CREATE SET n.name" in text)
    assert detach < merge
    outgoing = next(
        text for text in session.statements if "MATCH (alias)-[r:RELATES]->(dst)" in text
    )
    incoming = next(
        text for text in session.statements if "MATCH (src)-[r:RELATES]->(alias)" in text
    )
    assert "dst <> keep AND dst <> alias" in outgoing
    assert "src <> keep AND src <> alias" in incoming


@pytest.mark.parametrize("nodes", [0, 1])
def test_relate_merges_before_folding_a_single_node(nodes: int) -> None:
    graph = MemoryGraph("bolt://db", "neo4j", "secret")
    session = _CountSession(nodes)
    graph._driver = _Driver(session)

    graph.relate(
        user_id="global",
        source="ai-memory-mcp",
        relation="uses",
        target="Qdrant",
        fact_id="fact-1",
    )

    merge = next(i for i, text in enumerate(session.statements) if "ON CREATE SET n.name" in text)
    detach = next(i for i, text in enumerate(session.statements) if "DETACH DELETE alias" in text)
    assert merge < detach
    outgoing = next(
        text for text in session.statements if "MATCH (alias)-[r:RELATES]->(dst)" in text
    )
    assert "dst <> keep AND dst <> alias" in outgoing


class _FoldBroken(_Session):
    """Fails the first outgoing move inside the fold helper."""

    def run(self, cypher: str, timeout: float | None = None, **params: object) -> list[_Record]:
        self.statements.append(cypher)
        self.all_params.append(params)
        if "MATCH (alias)-[r:RELATES]->(dst)" in cypher:
            raise ConnectionError("neo4j is down")
        return []


def test_fold_into_keep_stops_when_the_first_move_fails() -> None:
    graph = MemoryGraph("bolt://db", "neo4j", "secret")
    session = _FoldBroken([[]])
    graph._driver = _Driver(session)

    assert graph._fold_into_keep("global", "ai-memory mcp") is False

    assert len(session.statements) == 1
    assert all("DETACH DELETE alias" not in text for text in session.statements)


def test_normalize_deletes_a_self_edge_before_rewriting_edges() -> None:
    graph = MemoryGraph("bolt://db", "neo4j", "secret")
    session = _NormalizeSession()
    graph._driver = _Driver(session)

    result = graph.normalize()

    assert result["edges_seen"] == 3
    delete_ids = next(
        i for i, text in enumerate(session.statements) if "UNWIND $ids AS rid" in text
    )
    rewrite = next(i for i, text in enumerate(session.statements) if "UNWIND $rows AS row" in text)
    assert delete_ids < rewrite
    assert session.all_params[delete_ids]["ids"] == ["r3"]
    assert "elementId(r) = rid" in session.statements[delete_ids]


class _RelabelBroken(_NormalizeSession):
    def run(self, cypher: str, timeout: float | None = None, **params: object) -> list[_Record]:
        if "SET e.key = $key" in cypher:
            self.statements.append(cypher)
            self.all_params.append(params)
            raise ConnectionError("neo4j is down")
        return super().run(cypher, timeout=timeout, **params)


def test_normalize_stops_when_a_relabel_write_fails() -> None:
    graph = MemoryGraph("bolt://db", "neo4j", "secret")
    session = _RelabelBroken()
    graph._driver = _Driver(session)

    result = graph.normalize()

    assert result["status"] == "unavailable"
    assert result["entities_relabeled"] == 0
    assert all("UNWIND $rows AS row" not in text for text in session.statements)
    assert all("DETACH DELETE alias" not in text for text in session.statements)


class _RowsBroken(_NormalizeSession):
    def run(self, cypher: str, timeout: float | None = None, **params: object) -> list[_Record]:
        if "UNWIND $rows AS row" in cypher:
            self.statements.append(cypher)
            self.all_params.append(params)
            raise ConnectionError("neo4j is down")
        return super().run(cypher, timeout=timeout, **params)


def test_normalize_reports_unavailable_when_the_edge_rewrite_fails() -> None:
    graph = MemoryGraph("bolt://db", "neo4j", "secret")
    session = _RowsBroken()
    graph._driver = _Driver(session)

    result = graph.normalize()

    assert result["status"] == "unavailable"
    assert result["entities_relabeled"] == 1
    assert result["entities_merged"] == 2
    assert result["edges_canonical"] == 0
