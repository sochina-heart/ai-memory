"""Fixed eval corpus: query → expected memory ids (and reflect goldens).

Used by tests/test_eval_set.py so ranking / reflection changes have a
stable signal. Keep cases small; ids are stable strings, not Qdrant UUIDs.
"""

from __future__ import annotations

from typing import Any, TypedDict


class MemoryRow(TypedDict, total=False):
    id: str
    text: str
    score: float
    category: str
    kind: str
    source: str
    user_id: str
    cite_count: int
    storage_tier: str


class SearchCase(TypedDict, total=False):
    name: str
    query: str
    mode: str  # semantic | keyword | hybrid
    category: str | None
    expect_ids: list[str]
    """Ordered: first id must appear at rank 0; remaining must appear in results."""
    top1: str | None
    must_include: list[str]
    must_exclude: list[str]


class ReflectCase(TypedDict, total=False):
    name: str
    trajectory: str
    outcome: str
    success: bool
    cited_ids: str
    eval_raw: str
    reflect_raw: str
    expect_verdict: str
    expect_lesson_category: str
    expect_lesson_contains: str
    expect_cite_ids: list[str]


# Dense scores are FakeQdrant ranks (higher = closer). Texts are chosen so
# keyword mode also resolves without embedding quality.
CORPUS: list[MemoryRow] = [
    {
        "id": "qdrant-port",
        "text": "Qdrant listens on 6333 on the server LAN 192.0.2.10",
        "score": 0.92,
        "category": "fact",
        "kind": "fact",
    },
    {
        "id": "mcp-port",
        "text": "ai-memory MCP service listens on port 8765 with TLS",
        "score": 0.55,
        "category": "fact",
        "kind": "episode",
    },
    {
        "id": "webdav-backup",
        "text": "Nightly backup target is WebDAV under data/backups",
        "score": 0.7,
        "category": "decision",
        "kind": "episode",
    },
    {
        "id": "prefer-remote",
        "text": "Pass project as a git remote or stable slug, not a local path",
        "score": 0.8,
        "category": "preference",
        "kind": "lesson",
        "source": "__self_evo__",
        "cite_count": 3,
    },
    {
        "id": "neo4j-bolt",
        "text": "Neo4j Bolt uses bolt+ssc on 7687; external proxy maps 8443 for remote",
        "score": 0.6,
        "category": "gotcha",
        "kind": "episode",
    },
    {
        "id": "noise-unrelated",
        "text": "Prefer short commit messages that explain why",
        "score": 0.4,
        "category": "preference",
        "kind": "episode",
    },
    {
        "id": "cold-old-port",
        "text": "Old Qdrant port was 6335 before the LAN move",
        "score": 0.88,
        "category": "fact",
        "kind": "episode",
        "storage_tier": "cold",
    },
]

SEARCH_CASES: list[SearchCase] = [
    {
        "name": "semantic_qdrant_port_top1",
        "query": "which port does qdrant listen on",
        "mode": "semantic",
        "top1": "qdrant-port",
        "must_include": ["qdrant-port"],
        "must_exclude": ["cold-old-port"],
    },
    {
        "name": "keyword_identifier_8765",
        "query": "8765",
        "mode": "keyword",
        "top1": "mcp-port",
        "must_include": ["mcp-port"],
        "must_exclude": ["qdrant-port", "noise-unrelated"],
    },
    {
        "name": "keyword_webdav",
        "query": "WebDAV backup",
        "mode": "keyword",
        "top1": "webdav-backup",
        "must_include": ["webdav-backup"],
    },
    {
        "name": "hybrid_qdrant_6333",
        "query": "qdrant 6333",
        "mode": "hybrid",
        "top1": "qdrant-port",
        "must_include": ["qdrant-port"],
    },
    {
        "name": "semantic_category_preference",
        "query": "how should project be passed",
        "mode": "semantic",
        "category": "preference",
        "top1": "prefer-remote",
        "must_include": ["prefer-remote"],
        "must_exclude": ["qdrant-port", "webdav-backup"],
    },
    {
        "name": "keyword_neo4j_bolt",
        "query": "bolt+ssc 7687",
        "mode": "keyword",
        "top1": "neo4j-bolt",
        "must_include": ["neo4j-bolt"],
    },
]

REFLECT_CASES: list[ReflectCase] = [
    {
        "name": "port_collision_lesson",
        "trajectory": "started Qdrant twice on the server",
        "outcome": "address already in use on 6333",
        "success": False,
        "cited_ids": "qdrant-port",
        "eval_raw": "EVAL fail 0.15 port already bound",
        "reflect_raw": (
            "LESSON gotcha Probe Qdrant 6333 before starting a second instance\nCITE qdrant-port"
        ),
        "expect_verdict": "fail",
        "expect_lesson_category": "gotcha",
        "expect_lesson_contains": "6333",
        "expect_cite_ids": ["qdrant-port"],
    },
    {
        "name": "path_project_lesson",
        "trajectory": "passed D:/Repo as project from another machine",
        "outcome": "memories missing on 服务器",
        "success": False,
        "cited_ids": "prefer-remote",
        "eval_raw": "EVAL fail 0.3 scope mismatch across machines",
        "reflect_raw": (
            "LESSON preference Pass git remote or slug for project, never a local path\n"
            "CITE prefer-remote"
        ),
        "expect_verdict": "fail",
        "expect_lesson_category": "preference",
        "expect_lesson_contains": "remote",
        "expect_cite_ids": ["prefer-remote"],
    },
]


def load_corpus(world: Any) -> None:
    """Insert CORPUS rows into a test World (see the tests/test_ai_memory_*.py modules)."""
    for row in CORPUS:
        extras = {
            key: value
            for key, value in row.items()
            if key not in {"id", "text", "score", "user_id"}
        }
        world.add(
            row["id"],
            row["text"],
            user_id=row.get("user_id", "global"),
            score=float(row.get("score", 0.0)),
            **extras,
        )


def hit_at_k(result_ids: list[str], expected: str, k: int = 3) -> bool:
    return expected in result_ids[:k]


def rank_of(result_ids: list[str], expected: str) -> int | None:
    try:
        return result_ids.index(expected)
    except ValueError:
        return None
