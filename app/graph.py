"""Optional Neo4j projection of memories. Deprecated.

``ProjectionGate`` opens this driver only when the projection strategy is
selected, which is when Graphiti is off. Qdrant remains the source of truth.
Entity edges go to Graphiti while that strategy is selected.
"""

from __future__ import annotations

import logging
import time
import unicodedata
from collections.abc import Mapping, Sequence
from typing import Any

logger = logging.getLogger("ai-memory-mcp")

# Skip CITES reads until the type exists; Neo4j otherwise emits 01N51 on every search.
_CITES_PROBE_TTL_S = 300.0
# The driver default is 30s. A dead tunnel must not stall memory_search that long.
_CONNECT_TIMEOUT_S = 1.0
_CIRCUIT_FAILURES = 3
_CIRCUIT_COOLDOWN_S = 30.0
# Overview is a page load, not a search. A stalled Neo4j must fail this call fast.
_OVERVIEW_TIMEOUT_S = 2.0
# Neo4j has no updated_at. Keep a bounded candidate set and let Qdrant pick the newest.
_OVERVIEW_FACT_CAP = 64
_OVERVIEW_LINK_CAP = 200
_NORMALIZE_BATCH = 256

try:
    from neo4j import GraphDatabase
except ImportError:  # pragma: no cover - dependency is declared, import is defensive
    GraphDatabase = None  # type: ignore[misc, assignment]


def entity_name(value: str) -> str:
    """Display spelling. Whitespace is folded; the letters stay as first seen."""
    return " ".join((value or "").split())[:64]


def _legacy_key(value: str) -> str:
    """Key written before canonicalization: lowercase display name, whitespace folded."""
    return entity_name(value).lower()


def entity_key(value: str) -> str:
    """Identity used to merge entity spellings inside one user scope.

    NFKC + casefold + separator folding makes `ai-memory-mcp`, `AI-Memory MCP` and
    `ai-memory  mcp` the same node. The display `name` is left untouched; old keys
    written by `_legacy_key` are migrated when a new link touches them.
    """
    text = unicodedata.normalize("NFKC", entity_name(value)).casefold()
    text = "".join(char if char.isalnum() else " " for char in text)
    return " ".join(text.split())[:64]


def _canonical_tokens(tokens: Sequence[str]) -> list[str]:
    """Raw tokens plus canonical keys so both old and new entity nodes match."""
    result: list[str] = []
    for token in tokens:
        value = token.strip().lower()
        if not value:
            continue
        if value not in result:
            result.append(value)
        key = entity_key(value)
        if key not in result:
            result.append(key)
    return result


def _hop_span(hops: int) -> str:
    return "*1..2" if int(hops) >= 2 else "*1..1"


def _fact_hits_query(kind: str, span: str) -> str:
    """Nearest fact ids. Seeds are dropped before LIMIT; distance is the shortest path.

    `length(p)` is reduced with `min` per fact, so an edge that also sits on a
    longer walk keeps hop 1. LIMIT then applies to those facts, not to raw walks.
    """
    if kind == "cites":
        match = f"""
            MATCH p = (m:Memory)-[:CITES{span}]-(n:Memory)
            WHERE m.id IN $seed_ids AND n.user_id IN $user_ids
            WITH trim(toString(n.id)) AS fact_id, length(p) AS distance
        """
    else:
        match = f"""
            MATCH (a:Entity)-[hit:RELATES]-(:Entity)
            WHERE a.user_id IN $user_ids
              AND (
                a.key IN $tokens
                OR toLower(a.name) IN $tokens
                OR hit.fact_id IN $seed_ids
              )
            MATCH p = (a)-[:RELATES{span}]-(:Entity)
            UNWIND relationships(p) AS rel
            WITH trim(toString(rel.fact_id)) AS fact_id, length(p) AS distance
        """
    return (
        match
        + """
            WHERE fact_id <> '' AND NOT fact_id IN $seed_ids
            WITH fact_id, min(distance) AS distance
            ORDER BY distance ASC, fact_id ASC
            LIMIT $limit
            RETURN fact_id, distance
        """
    )


# Restore merges nodes on the same keys the writers use, so replaying an export
# onto a live database updates instead of duplicating. The database itself is
# the existing one (default name `neo4j`) and is never created or renamed.
_NODE_STATEMENTS = (
    (
        "Memory",
        "UNWIND $rows AS row MERGE (n:Memory {id: row.props.id}) SET n += row.props",
    ),
    (
        "Scope",
        "UNWIND $rows AS row MERGE (n:Scope {user_id: row.props.user_id}) SET n += row.props",
    ),
    (
        "Entity",
        "UNWIND $rows AS row "
        "MERGE (n:Entity {user_id: row.props.user_id, "
        "key: coalesce(row.props.key, toLower(row.props.name))}) "
        "ON CREATE SET n.name = row.props.name "
        "SET n += row.props",
    ),
)

_RELATIONSHIP_STATEMENTS = {
    "CONTAINS": """
        UNWIND $rows AS row
        MATCH (a:Scope {user_id: row.start.user_id})
        MATCH (b:Memory {id: row.end.id})
        MERGE (a)-[r:CONTAINS]->(b)
        SET r += row.props
    """,
    "SUPERSEDES": """
        UNWIND $rows AS row
        MATCH (a:Memory {id: row.start.id})
        MATCH (b:Memory {id: row.end.id})
        MERGE (a)-[r:SUPERSEDES]->(b)
        SET r += row.props
    """,
    "RELATES": """
        UNWIND $rows AS row
        MATCH (a:Entity {user_id: row.start.user_id,
          key: coalesce(row.start.key, toLower(row.start.name))})
        MATCH (b:Entity {user_id: row.end.user_id,
          key: coalesce(row.end.key, toLower(row.end.name))})
        MERGE (a)-[r:RELATES {fact_id: row.props.fact_id}]->(b)
        SET r += row.props
    """,
    "CITES": """
        UNWIND $rows AS row
        MATCH (a:Memory {id: row.start.id})
        MATCH (b:Memory {id: row.end.id})
        MERGE (a)-[r:CITES]->(b)
        SET r += row.props
    """,
}


class MemoryGraph:
    def __init__(self, uri: str, user: str, password: str, database: str = "neo4j") -> None:
        self._uri = uri.strip()
        self._user = user
        self._password = password
        # Community edition cannot rename this database. Keep the configured name.
        self._database = database or "neo4j"
        self._driver: Any = None
        self._has_cites: bool | None = None
        self._has_cites_at = 0.0
        self._failures = 0
        self._open_until = 0.0

    @property
    def enabled(self) -> bool:
        return bool(self._uri and GraphDatabase is not None)

    def circuit_open(self) -> bool:
        """True while this projection client is skipping Neo4j calls."""
        return self._open()

    def _open(self) -> bool:
        return time.monotonic() < self._open_until

    def _fail(self) -> None:
        self._failures += 1
        self._driver = None
        if self._failures >= _CIRCUIT_FAILURES:
            self._open_until = time.monotonic() + _CIRCUIT_COOLDOWN_S
            logger.warning("neo4j circuit open for %.0fs", _CIRCUIT_COOLDOWN_S)

    def _ok(self) -> None:
        self._failures = 0
        self._open_until = 0.0

    def connected(self) -> bool:
        """True only after a live probe. `enabled` only means a URI is configured."""
        if not self.enabled or self._open():
            return False
        return bool(self._query("RETURN 1 AS ok", timeout=0.5))

    def _session(self) -> Any:
        if self._driver is None:
            self._driver = GraphDatabase.driver(
                self._uri,
                auth=(self._user, self._password),
                connection_timeout=_CONNECT_TIMEOUT_S,
            )
        return self._driver.session(database=self._database)

    def _cites_ready(self) -> bool:
        """True when CITES edges may exist. Avoids MATCH on a missing relationship type."""
        if self._has_cites is True:
            return True
        now = time.monotonic()
        if self._has_cites is not None and now - self._has_cites_at < _CITES_PROBE_TTL_S:
            return self._has_cites
        rows = self._query(
            """
            CALL db.relationshipTypes() YIELD relationshipType
            WHERE relationshipType = 'CITES'
            RETURN relationshipType
            LIMIT 1
            """,
            timeout=2.0,
        )
        self._has_cites = bool(rows)
        self._has_cites_at = now
        return self._has_cites

    def _run(self, cypher: str, **params: Any) -> bool:
        """Run one write. False when the graph is skipped or the statement fails."""
        if not self.enabled or self._open():
            return False
        try:
            with self._session() as session:
                session.run(cypher, **params)
            self._ok()
            return True
        except Exception:
            logger.warning("neo4j write failed", exc_info=True)
            self._fail()
            return False

    def _read(
        self, cypher: str, *, timeout: float = 2.0, **params: Any
    ) -> list[dict[str, Any]] | None:
        """Rows from one read. None when Neo4j is disabled, open-circuit, or the read fails."""
        if not self.enabled or self._open():
            return None
        try:
            with self._session() as session:
                result = session.run(cypher, timeout=timeout, **params)
                rows = [record.data() for record in result]
            self._ok()
            return rows
        except Exception:
            logger.warning("neo4j read failed", exc_info=True)
            self._fail()
            return None

    def _query(self, cypher: str, *, timeout: float = 2.0, **params: Any) -> list[dict[str, Any]]:
        return self._read(cypher, timeout=timeout, **params) or []

    def _write(self, cypher: str, **params: Any) -> None:
        """Bulk write used by restore: one statement per label or relationship type."""
        if not self.enabled or self._open():
            return
        try:
            with self._session() as session:
                session.run(cypher, timeout=60.0, **params)
            self._ok()
        except Exception:
            logger.warning("neo4j restore write failed", exc_info=True)
            self._fail()

    def export(self) -> dict[str, Any]:
        """Every node and relationship as plain JSON, small enough to sit in a backup."""
        if not self.enabled:
            return {"enabled": False, "nodes": [], "relationships": []}
        nodes = self._query(
            "MATCH (n) RETURN labels(n) AS labels, properties(n) AS props",
            timeout=30.0,
        )
        relationships = self._query(
            """
            MATCH (a)-[r]->(b)
            RETURN type(r) AS type,
                   properties(r) AS props,
                   labels(a) AS start_labels, properties(a) AS start_props,
                   labels(b) AS end_labels, properties(b) AS end_props
            """,
            timeout=30.0,
        )
        logger.info("neo4j export nodes=%s relationships=%s", len(nodes), len(relationships))
        return {"enabled": True, "nodes": nodes, "relationships": relationships}

    def restore(self, document: Mapping[str, Any]) -> tuple[int, int]:
        """Replay an export snapshot. Returns (nodes written, relationships written)."""
        if not self.enabled:
            return 0, 0
        nodes = [node for node in document.get("nodes") or [] if isinstance(node, dict)]
        relationships = [
            item for item in document.get("relationships") or [] if isinstance(item, dict)
        ]
        written_nodes = 0
        for label, cypher in _NODE_STATEMENTS:
            rows = [
                {"props": node.get("props") or {}}
                for node in nodes
                if label in (node.get("labels") or [])
            ]
            if not rows:
                continue
            self._write(cypher, rows=rows)
            written_nodes += len(rows)

        written_relationships = 0
        skipped = 0
        for rel_type, cypher in _RELATIONSHIP_STATEMENTS.items():
            rows = [
                {
                    "props": item.get("props") or {},
                    "start": item.get("start_props") or {},
                    "end": item.get("end_props") or {},
                }
                for item in relationships
                if item.get("type") == rel_type
            ]
            if not rows:
                continue
            self._write(cypher, rows=rows)
            written_relationships += len(rows)
        for item in relationships:
            if item.get("type") not in _RELATIONSHIP_STATEMENTS:
                skipped += 1
        logger.info(
            "neo4j restore nodes=%s relationships=%s skipped=%s",
            written_nodes,
            written_relationships,
            skipped,
        )
        return written_nodes, written_relationships

    def related_ids(
        self,
        user_ids: Sequence[str],
        tokens: Sequence[str],
        seed_ids: Sequence[str],
        *,
        limit: int = 8,
        hops: int = 1,
    ) -> list[str]:
        """Memory ids linked by shared entities or CITES edges to the hits.

        `hops` stays 1 unless the caller asks for 2. A disabled graph or a failed
        read returns an empty list. `related_channel` reports that failure.
        """
        found, _ok = self.related_channel(user_ids, tokens, seed_ids, limit=limit, hops=hops)
        return found

    def related_channel(
        self,
        user_ids: Sequence[str],
        tokens: Sequence[str],
        seed_ids: Sequence[str],
        *,
        limit: int = 8,
        hops: int = 1,
    ) -> tuple[list[str], bool]:
        """Same ids as `related_ids`, plus whether this read was served.

        The second value is false when Neo4j is disabled, the circuit is open,
        or a read fails. An empty id list with true means the graph answered
        and had nothing to add. Seed memory ids are removed before the limit,
        and the rows that remain are the nearest facts.
        """
        if not self.enabled:
            return [], False
        names = _canonical_tokens(tokens)
        seeds = [seed for seed in seed_ids if seed]
        if not user_ids or (not names and not seeds):
            return [], True
        span = _hop_span(hops)
        found: list[str] = []
        seed_set = set(seeds)
        cap = max(1, limit)
        failed = False
        if names or seeds:
            rows = self._read(
                _fact_hits_query("relates", span),
                user_ids=list(user_ids),
                tokens=names,
                seed_ids=seeds,
                limit=cap,
            )
            if rows is None:
                return [], False
            for row in rows:
                fact_id = str(row.get("fact_id") or "").strip()
                if fact_id and fact_id not in found and fact_id not in seed_set:
                    found.append(fact_id)
        if seeds and len(found) < cap and self._cites_ready():
            rows = self._read(
                _fact_hits_query("cites", span),
                seed_ids=seeds,
                user_ids=list(user_ids),
                limit=cap,
            )
            if rows is None:
                failed = True
            else:
                for row in rows:
                    fact_id = str(row.get("fact_id") or "").strip()
                    if fact_id and fact_id not in found and fact_id not in seed_set:
                        found.append(fact_id)
                    if len(found) >= cap:
                        break
        return found[:cap], not failed

    def related_scored(
        self,
        user_ids: Sequence[str],
        tokens: Sequence[str],
        seed_ids: Sequence[str],
        *,
        limit: int = 8,
        hops: int = 1,
    ) -> tuple[list[tuple[str, float]], bool]:
        """Like `related_channel` but attach a distance/source weight.

        Weight is 1.0 for a one-hop RELATES hit, 0.7 for two hops, and 0.8 of
        that for a CITES hit. Distance is the shortest path to that fact, and
        seed ids are removed before the limit. A fact reachable by several
        paths keeps its best (highest) weight. The second value reports whether
        the read succeeded. Callers that do not care about weights should use
        `related_channel`.
        """
        if not self.enabled:
            return [], False
        names = _canonical_tokens(tokens)
        seeds = [seed for seed in seed_ids if seed]
        if not user_ids or (not names and not seeds):
            return [], True
        span = _hop_span(hops)
        cap = max(1, limit)
        seed_set = set(seeds)
        best: dict[str, float] = {}
        failed = False

        rows = self._read(
            _fact_hits_query("relates", span),
            user_ids=list(user_ids),
            tokens=names,
            seed_ids=seeds,
            limit=cap,
        )
        if rows is None:
            return [], False
        for row in rows:
            fact_id = str(row.get("fact_id") or "").strip()
            if not fact_id or fact_id in seed_set:
                continue
            try:
                distance = max(1, min(2, int(row.get("distance") or 1)))
            except (TypeError, ValueError):
                distance = 1
            weight = 1.0 if distance == 1 else 0.7
            best[fact_id] = max(best.get(fact_id, 0.0), weight)

        if seeds and len(best) < cap and self._cites_ready():
            cite_rows = self._read(
                _fact_hits_query("cites", span),
                seed_ids=seeds,
                user_ids=list(user_ids),
                limit=cap,
            )
            if cite_rows is None:
                failed = True
            else:
                for row in cite_rows:
                    fact_id = str(row.get("fact_id") or "").strip()
                    if not fact_id or fact_id in seed_set:
                        continue
                    try:
                        distance = max(1, min(2, int(row.get("distance") or 1)))
                    except (TypeError, ValueError):
                        distance = 1
                    weight = (1.0 if distance == 1 else 0.7) * 0.8
                    best[fact_id] = max(best.get(fact_id, 0.0), weight)
                    if len(best) >= cap:
                        break
        ordered = sorted(best.items(), key=lambda kv: kv[1], reverse=True)
        return ordered[:cap], not failed

    def overview(
        self,
        user_ids: Sequence[str],
        *,
        limit: int = 8,
        offset: int = 0,
    ) -> dict[str, Any]:
        """Entities ordered by weighted degree, with the edges between them.

        Raw degree lets generic hubs win. Each neighbor contributes
        `strength / (1 + neighbor degree)`, so a link to a quiet, specific
        entity counts more than the hundredth link to "project". `links` holds
        the edges among the returned page, canonicalized to one row per pair;
        each entity still carries at most 64 fact ids for the caller to load.
        """
        if not self.enabled:
            return {"status": "disabled"}
        ids = [user_id for user_id in user_ids if user_id]
        if not ids:
            return {"status": "ok", "total": 0, "entities": [], "links": []}
        if self._open():
            return {"status": "unavailable"}
        cap = max(1, min(int(limit), 50))
        start = max(0, int(offset))
        total_rows = self._read(
            """
            MATCH (e:Entity)-[:RELATES]-(o:Entity)
            WHERE e.user_id IN $user_ids AND o.user_id IN $user_ids
            RETURN count(DISTINCT e) AS total
            """,
            timeout=_OVERVIEW_TIMEOUT_S,
            user_ids=list(ids),
        )
        if total_rows is None:
            return {"status": "unavailable"}
        total = int(total_rows[0].get("total") or 0) if total_rows else 0
        if total <= 0 or start >= total:
            return {"status": "ok", "total": max(0, total), "entities": [], "links": []}
        page_rows = self._read(
            """
            MATCH (e:Entity)-[r:RELATES]-(o:Entity)
            WHERE e.user_id IN $user_ids AND o.user_id IN $user_ids
            WITH e, o, count(DISTINCT r.fact_id) AS strength,
                 count { (o)-[:RELATES]-() } AS neighbor_degree
            WITH e, o, strength / (1.0 + toFloat(neighbor_degree)) AS weight
            WITH e, sum(weight) AS score, count(DISTINCT o) AS degree
            ORDER BY score DESC, degree DESC, e.name ASC
            SKIP $offset
            LIMIT $limit
            RETURN e.name AS name, e.key AS key, e.user_id AS user_id, degree, score
            """,
            timeout=_OVERVIEW_TIMEOUT_S,
            user_ids=list(ids),
            offset=start,
            limit=cap,
        )
        if page_rows is None:
            return {"status": "unavailable"}
        entities: list[dict[str, Any]] = []
        anchors: list[dict[str, str]] = []
        names: dict[tuple[str, str], str] = {}
        for row in page_rows:
            user_id = str(row.get("user_id") or "").strip()
            name = str(row.get("name") or "").strip()
            key = str(row.get("key") or "").strip() or entity_key(name)
            if not user_id or not key:
                continue
            try:
                degree = int(row.get("degree") or 0)
            except (TypeError, ValueError):
                degree = 0
            try:
                score = float(row.get("score") or 0.0)
            except (TypeError, ValueError):
                score = 0.0
            display = name or key
            entities.append(
                {
                    "name": display,
                    "key": key,
                    "user_id": user_id,
                    "degree": degree,
                    "score": score,
                    "fact_ids": [],
                }
            )
            anchors.append({"user_id": user_id, "key": key})
            names[(user_id, key)] = display
        if not anchors:
            return {"status": "ok", "total": total, "entities": [], "links": []}
        fact_rows = self._read(
            """
            UNWIND $anchors AS anchor
            MATCH (e:Entity {user_id: anchor.user_id, key: anchor.key})-[r:RELATES]-(:Entity)
            WITH anchor, collect(DISTINCT r.fact_id)[0..$cap] AS fact_ids
            RETURN anchor.user_id AS user_id, anchor.key AS key, fact_ids
            """,
            timeout=_OVERVIEW_TIMEOUT_S,
            anchors=anchors,
            cap=_OVERVIEW_FACT_CAP,
        )
        if fact_rows is None:
            return {"status": "unavailable"}
        by_anchor: dict[tuple[str, str], list[str]] = {}
        for row in fact_rows:
            user_id = str(row.get("user_id") or "")
            key = str(row.get("key") or "")
            cleaned: list[str] = []
            seen: set[str] = set()
            for fact_id in row.get("fact_ids") or []:
                text = str(fact_id or "").strip()
                if not text or text in seen:
                    continue
                seen.add(text)
                cleaned.append(text)
            by_anchor[(user_id, key)] = cleaned
        for entity in entities:
            entity["fact_ids"] = by_anchor.get((entity["user_id"], entity["key"]), [])
        link_rows = self._read(
            """
            UNWIND $anchors AS anchor
            MATCH (a:Entity {user_id: anchor.user_id, key: anchor.key})
                  -[r:RELATES]-(b:Entity)
            WHERE b.user_id = a.user_id AND b.key IN $keys
            WITH a.user_id AS user_id, a.key AS source, b.key AS target,
                 collect(DISTINCT r.fact_id) AS fact_ids,
                 collect(DISTINCT coalesce(r.label, '')) AS labels
            RETURN user_id, source, target, fact_ids, labels
            LIMIT $cap
            """,
            timeout=_OVERVIEW_TIMEOUT_S,
            anchors=anchors,
            keys=[anchor["key"] for anchor in anchors],
            cap=_OVERVIEW_LINK_CAP * 2,
        )
        if link_rows is None:
            return {"status": "unavailable"}
        pairs: dict[tuple[str, str, str], dict[str, Any]] = {}
        for row in link_rows:
            user_id = str(row.get("user_id") or "").strip()
            source = str(row.get("source") or "").strip()
            target = str(row.get("target") or "").strip()
            if not user_id or not source or not target or source == target:
                continue
            left, right = sorted((source, target))
            bucket = pairs.setdefault(
                (user_id, left, right),
                {
                    "user_id": user_id,
                    "source": left,
                    "target": right,
                    "fact_ids": [],
                    "labels": [],
                },
            )
            for fact_id in row.get("fact_ids") or []:
                text = str(fact_id or "").strip()
                if text and text not in bucket["fact_ids"]:
                    bucket["fact_ids"].append(text)
            for label in row.get("labels") or []:
                text = str(label or "").strip()
                if text and text not in bucket["labels"]:
                    bucket["labels"].append(text)
        links: list[dict[str, Any]] = []
        ordered = sorted(
            pairs.values(),
            key=lambda item: (-len(item["fact_ids"]), item["source"], item["target"]),
        )
        for bucket in ordered:
            if len(links) >= _OVERVIEW_LINK_CAP:
                break
            labels = bucket["labels"][:8]
            source_name = names.get((bucket["user_id"], bucket["source"]), bucket["source"])
            target_name = names.get((bucket["user_id"], bucket["target"]), bucket["target"])
            links.append(
                {
                    "user_id": bucket["user_id"],
                    "source": bucket["source"],
                    "target": bucket["target"],
                    "source_name": source_name,
                    "target_name": target_name,
                    "relation": labels[0] if labels else "",
                    "labels": labels,
                    "strength": len(bucket["fact_ids"]),
                    "fact_ids": bucket["fact_ids"][:_OVERVIEW_FACT_CAP],
                }
            )
        return {"status": "ok", "total": total, "entities": entities, "links": links}

    def cite(self, *, from_id: str, to_id: str, at: str | None = None) -> None:
        """Record that one memory (lesson) cites another."""
        self._run(
            """
            MERGE (a:Memory {id: $from_id})
            MERGE (b:Memory {id: $to_id})
            MERGE (a)-[r:CITES]->(b)
            SET r.at = coalesce($at, r.at)
            """,
            from_id=from_id,
            to_id=to_id,
            at=at,
        )
        self._has_cites = True
        self._has_cites_at = time.monotonic()

    def upsert(
        self,
        *,
        memory_id: str,
        user_id: str,
        scope: str,
        text: str,
        category: str | None = None,
        project: str | None = None,
        core: bool = False,
        invalid_at: str | None = None,
    ) -> None:
        self._run(
            """
            MERGE (m:Memory {id: $id})
            SET m.user_id = $user_id,
                m.scope = $scope,
                m.text = $text,
                m.category = $category,
                m.project = $project,
                m.core = $core,
                m.invalid_at = $invalid_at
            MERGE (s:Scope {user_id: $user_id})
            MERGE (s)-[:CONTAINS]->(m)
            """,
            id=memory_id,
            user_id=user_id,
            scope=scope,
            text=text,
            category=category,
            project=project,
            core=core,
            invalid_at=invalid_at,
        )

    def supersede(self, *, new_id: str, old_id: str, invalid_at: str) -> None:
        self._run(
            """
            MERGE (n:Memory {id: $new_id})
            MERGE (o:Memory {id: $old_id})
            MERGE (n)-[r:SUPERSEDES]->(o)
            SET r.at = $invalid_at,
                o.invalid_at = $invalid_at,
                o.superseded_by = $new_id
            """,
            new_id=new_id,
            old_id=old_id,
            invalid_at=invalid_at,
        )

    def restore_supersede(self, *, new_id: str, old_id: str) -> None:
        """Undo one supersede edge and clear the old node's invalidation fields."""
        self._run(
            """
            MATCH (n:Memory {id: $new_id})-[r:SUPERSEDES]->(o:Memory {id: $old_id})
            SET o.invalid_at = null,
                o.superseded_by = null
            DELETE r
            """,
            new_id=new_id,
            old_id=old_id,
        )

    def delete(self, memory_id: str) -> None:
        """Drop one Memory, its fact edges, and entities left with no RELATES.

        The caller's memory delete already succeeded. A disabled graph or a
        failed query is logged and does not raise.
        """
        rows = self._read(
            "MATCH (m:Memory {id: $id}) RETURN m.user_id AS user_id",
            id=memory_id,
        )
        user_id = str(rows[0].get("user_id") or "") if rows else ""
        self._run("MATCH (m:Memory {id: $id}) DETACH DELETE m", id=memory_id)
        if not user_id:
            return
        self._run(
            """
            MATCH (a:Entity {user_id: $user_id})-[r:RELATES {fact_id: $id}]-
                  (b:Entity {user_id: $user_id})
            DELETE r
            """,
            id=memory_id,
            user_id=user_id,
        )
        self._run(
            """
            MATCH (orphan:Entity {user_id: $user_id})
            WHERE NOT (orphan)-[:RELATES]-()
            DETACH DELETE orphan
            """,
            user_id=user_id,
        )

    def touch(
        self,
        *,
        memory_id: str,
        text: str | None = None,
        category: str | None = None,
        core: bool | None = None,
    ) -> None:
        self._run(
            """
            MERGE (m:Memory {id: $id})
            SET m.text = coalesce($text, m.text),
                m.category = coalesce($category, m.category),
                m.core = coalesce($core, m.core)
            """,
            id=memory_id,
            text=text,
            category=category,
            core=core,
        )

    def _fold_into_keep(
        self,
        user_id: str,
        key: str,
        *,
        legacy: str = "",
        match_name: bool = False,
    ) -> bool:
        """Fold aliases onto the lowest elementId and delete edges that would loop.

        An edge whose two ends are the same entity is not rewritten onto `keep`.
        `DETACH DELETE` then drops it with the alias. Self-loops already on the
        kept node are deleted after the aliases are gone. A failed move returns
        before any alias is deleted.
        """
        params: dict[str, Any] = {
            "user_id": user_id,
            "key": key,
            "legacy": legacy,
            "match_name": match_name,
        }
        alias_where = """
            alias <> keep AND (
              alias.key = $key
              OR ($match_name AND toLower(alias.name) = $key)
              OR ($legacy <> '' AND alias.key = $legacy)
            )
        """
        if not self._run(
            f"""
            MATCH (keep:Entity {{user_id: $user_id, key: $key}})
            WITH keep ORDER BY elementId(keep) LIMIT 1
            MATCH (alias:Entity {{user_id: $user_id}})
            WHERE {alias_where}
            MATCH (alias)-[r:RELATES]->(dst)
            WHERE dst <> keep AND dst <> alias
            MERGE (keep)-[nr:RELATES {{fact_id: r.fact_id}}]->(dst)
            SET nr.label = coalesce(nr.label, r.label)
            DELETE r
            """,
            **params,
        ):
            return False
        if not self._run(
            f"""
            MATCH (keep:Entity {{user_id: $user_id, key: $key}})
            WITH keep ORDER BY elementId(keep) LIMIT 1
            MATCH (alias:Entity {{user_id: $user_id}})
            WHERE {alias_where}
            MATCH (src)-[r:RELATES]->(alias)
            WHERE src <> keep AND src <> alias
            MERGE (src)-[nr:RELATES {{fact_id: r.fact_id}}]->(keep)
            SET nr.label = coalesce(nr.label, r.label)
            DELETE r
            """,
            **params,
        ):
            return False
        if not self._run(
            f"""
            MATCH (keep:Entity {{user_id: $user_id, key: $key}})
            WITH keep ORDER BY elementId(keep) LIMIT 1
            MATCH (alias:Entity {{user_id: $user_id}})
            WHERE {alias_where}
            DETACH DELETE alias
            """,
            **params,
        ):
            return False
        return self._delete_self_loops(user_id, key)

    def _delete_self_loops(self, user_id: str, key: str) -> bool:
        return self._run(
            """
            MATCH (keep:Entity {user_id: $user_id, key: $key})-[r:RELATES]->(keep)
            DELETE r
            """,
            user_id=user_id,
            key=key,
        )

    def _ensure_entity(
        self, user_id: str, key: str, display: str, legacy: str | None = None
    ) -> None:
        """Bind one entity key inside the current database. Do not rename it.

        An existing node keeps its `name`. A case variant or a pre-canonical key
        is attached by `key`, then dropped after its relationships move onto the
        kept node. `legacy` is the key spelling written before normalization.
        Duplicate nodes that already share `key` are folded before `MERGE`,
        because Neo4j rejects `MERGE` when more than one node matches.
        """
        legacy_key = legacy or ""
        if not self._run(
            """
            MATCH (n:Entity {user_id: $user_id})
            WHERE n.key IS NULL AND (
              toLower(n.name) = $key OR ($legacy <> '' AND toLower(n.name) = $legacy)
            )
            WITH n LIMIT 1
            SET n.key = $key
            """,
            user_id=user_id,
            key=key,
            legacy=legacy_key,
        ):
            return
        counted = self._read(
            """
            MATCH (n:Entity {user_id: $user_id, key: $key})
            RETURN count(n) AS nodes
            """,
            user_id=user_id,
            key=key,
        )
        if counted is None:
            return
        try:
            count = int(counted[0].get("nodes") or 0) if counted else 0
        except (TypeError, ValueError, IndexError):
            count = 0
        if count > 1 and not self._fold_into_keep(user_id, key, legacy=legacy_key, match_name=True):
            return
        if not self._run(
            """
            MERGE (n:Entity {user_id: $user_id, key: $key})
            ON CREATE SET n.name = $display
            """,
            user_id=user_id,
            key=key,
            display=display,
        ):
            return
        if count <= 1:
            self._fold_into_keep(user_id, key, legacy=legacy_key, match_name=True)

    def normalize(self, *, batch: int = _NORMALIZE_BATCH) -> dict[str, Any]:
        """One-shot deterministic cleanup of legacy entity keys and RELATES edges.

        No LLM calls, no Qdrant writes, no schema changes. Safe to re-run.
        Relabel and merge counts return to zero once every key is canonical.
        A write that does not land stops the pass and returns status
        ``unavailable`` without counting that write. Edges whose ends collapse
        to one entity are deleted. The direction rewrite still merges and
        deletes the old copies in one statement.
        """
        counts: dict[str, Any] = {
            "status": "ok",
            "entities_relabeled": 0,
            "entities_merged": 0,
            "edges_seen": 0,
            "edges_canonical": 0,
        }
        if not self.enabled:
            counts["status"] = "disabled"
            return counts
        if self._open():
            counts["status"] = "unavailable"
            return counts
        size = max(1, min(int(batch), _NORMALIZE_BATCH))

        keys: dict[str, tuple[str, str]] = {}
        relabel: list[tuple[str, str]] = []
        offset = 0
        while True:
            rows = self._read(
                """
                MATCH (e:Entity)
                RETURN elementId(e) AS eid, coalesce(e.user_id, '') AS user_id,
                       coalesce(e.key, toLower(e.name)) AS old_key, e.name AS name
                ORDER BY eid
                SKIP $offset
                LIMIT $limit
                """,
                timeout=_OVERVIEW_TIMEOUT_S,
                offset=offset,
                limit=size,
            )
            if rows is None:
                counts["status"] = "unavailable"
                return counts
            for row in rows:
                eid = str(row.get("eid") or "")
                user_id = str(row.get("user_id") or "")
                old_key = str(row.get("old_key") or "")
                name = str(row.get("name") or "")
                key = entity_key(old_key or name)
                if not eid or not user_id or not key:
                    continue
                keys[eid] = (user_id, key)
                if old_key != key:
                    relabel.append((eid, key))
            offset += len(rows)
            if len(rows) < size:
                break

        for eid, key in relabel:
            if not self._run(
                """
                MATCH (e:Entity)
                WHERE elementId(e) = $eid
                SET e.key = $key
                """,
                eid=eid,
                key=key,
            ):
                counts["status"] = "unavailable"
                return counts
            counts["entities_relabeled"] += 1

        for user_id, key in sorted(set(keys.values())):
            found = self._read(
                """
                MATCH (e:Entity {user_id: $user_id, key: $key})
                RETURN elementId(e) AS eid
                ORDER BY eid
                """,
                timeout=_OVERVIEW_TIMEOUT_S,
                user_id=user_id,
                key=key,
            )
            if found is None:
                counts["status"] = "unavailable"
                return counts
            if len(found) <= 1:
                if not self._delete_self_loops(user_id, key):
                    counts["status"] = "unavailable"
                    return counts
                continue
            if not self._fold_into_keep(user_id, key):
                counts["status"] = "unavailable"
                return counts
            counts["entities_merged"] += len(found) - 1

        buckets: dict[tuple[str, str, str, str], dict[str, Any]] = {}
        origins: dict[tuple[str, str, str, str], list[dict[str, str]]] = {}
        labels: dict[tuple[str, str, str, str], list[str]] = {}
        first_reversed: dict[tuple[str, str, str, str], bool] = {}
        seen: set[tuple[str, str, str, str]] = set()
        seen_rids: set[str] = set()
        self_loop_ids: list[str] = []
        offset = 0
        while True:
            rows = self._read(
                """
                MATCH (a:Entity)-[r:RELATES]->(b:Entity)
                RETURN elementId(r) AS rid, elementId(a) AS aid, elementId(b) AS bid,
                       a.user_id AS user_id, r.fact_id AS fact_id,
                       r.label AS label, r.reversed AS reversed
                ORDER BY rid
                SKIP $offset
                LIMIT $limit
                """,
                timeout=_OVERVIEW_TIMEOUT_S,
                offset=offset,
                limit=size,
            )
            if rows is None:
                counts["status"] = "unavailable"
                return counts
            for row in rows:
                rid = str(row.get("rid") or "")
                if rid and rid in seen_rids:
                    continue
                if rid:
                    seen_rids.add(rid)
                aid = str(row.get("aid") or "")
                bid = str(row.get("bid") or "")
                a = keys.get(aid)
                b = keys.get(bid)
                if a and b and a[0] == b[0] and a[1] == b[1]:
                    if rid:
                        self_loop_ids.append(rid)
                    continue
                fact_id = str(row.get("fact_id") or "").strip()
                if not a or not b or a[0] != b[0] or not fact_id:
                    continue
                user_id = a[0]
                from_key, to_key = sorted((a[1], b[1]))
                marker = (user_id, from_key, to_key, fact_id)
                raw_reversed = row.get("reversed")
                label = str(row.get("label") or "")
                duplicate = marker in seen
                seen.add(marker)
                origins.setdefault(marker, []).append({"a_key": a[1], "b_key": b[1]})
                labels.setdefault(marker, []).append(label)
                first_reversed.setdefault(
                    marker,
                    bool(raw_reversed) if raw_reversed is not None else a[1] != from_key,
                )
                counts["edges_seen"] += 1
                if not duplicate and a[1] == from_key and raw_reversed is not None:
                    continue
                if marker not in buckets:
                    buckets[marker] = {
                        "user_id": user_id,
                        "from_key": from_key,
                        "to_key": to_key,
                        "fact_id": fact_id,
                        "label": next((text for text in labels[marker] if text), ""),
                        "reversed": first_reversed[marker],
                        "origins": origins[marker],
                    }
                else:
                    buckets[marker]["origins"] = origins[marker]
                if not buckets[marker]["label"]:
                    buckets[marker]["label"] = next((text for text in labels[marker] if text), "")
            offset += len(rows)
            if len(rows) < size:
                break

        if self_loop_ids and not self._delete_relationships(self_loop_ids):
            counts["status"] = "unavailable"
            return counts

        records = list(buckets.values())
        written = 0
        for start in range(0, len(records), size):
            batch_rows = records[start : start + size]
            if not self._run(
                """
                UNWIND $rows AS row
                MATCH (a:Entity {user_id: row.user_id, key: row.from_key})
                MATCH (b:Entity {user_id: row.user_id, key: row.to_key})
                MERGE (a)-[nr:RELATES {fact_id: row.fact_id}]->(b)
                ON CREATE SET nr.label = row.label, nr.reversed = row.reversed
                ON MATCH SET nr.label = coalesce(nr.label, row.label),
                            nr.reversed = coalesce(nr.reversed, row.reversed)
                WITH row, nr
                UNWIND row.origins AS origin
                MATCH (x:Entity {user_id: row.user_id, key: origin.a_key})
                      -[old:RELATES {fact_id: row.fact_id}]-
                      (y:Entity {user_id: row.user_id, key: origin.b_key})
                WHERE old <> nr
                DELETE old
                """,
                rows=batch_rows,
            ):
                counts["edges_canonical"] = written
                counts["status"] = "unavailable"
                return counts
            written += len(batch_rows)
        counts["edges_canonical"] = written
        return counts

    def _delete_relationships(self, ids: Sequence[str]) -> bool:
        """Delete RELATES edges by element id. Stops on the first failed batch."""
        size = _NORMALIZE_BATCH
        for start in range(0, len(ids), size):
            if not self._run(
                """
                UNWIND $ids AS rid
                MATCH ()-[r:RELATES]->()
                WHERE elementId(r) = rid
                DELETE r
                """,
                ids=list(ids[start : start + size]),
            ):
                return False
        return True

    def relate(
        self,
        *,
        user_id: str,
        source: str,
        relation: str,
        target: str,
        fact_id: str,
    ) -> None:
        source_name = entity_name(source)
        target_name = entity_name(target)
        source_key = entity_key(source)
        target_key = entity_key(target)
        if not source_key or not target_key or source_key == target_key or not fact_id:
            return
        source_legacy = _legacy_key(source)
        target_legacy = _legacy_key(target)
        # Store every pair in one direction. The original subject survives in
        # `reversed` and the relation label, so reads stay undirected.
        from_key, to_key = sorted((source_key, target_key))
        reversed_edge = from_key != source_key
        self._ensure_entity(user_id, source_key, source_name, source_legacy)
        self._ensure_entity(user_id, target_key, target_name, target_legacy)
        self._run(
            """
            MATCH (a:Entity {user_id: $user_id, key: $source_key})
            MATCH (b:Entity {user_id: $user_id, key: $target_key})
            MERGE (a)-[r:RELATES {fact_id: $fact_id}]->(b)
            ON CREATE SET r.reversed = $reversed, r.label = $relation
            ON MATCH SET r.label = coalesce(r.label, $relation)
            """,
            user_id=user_id,
            source_key=from_key,
            target_key=to_key,
            relation=relation,
            reversed=reversed_edge,
            fact_id=fact_id,
        )
        # Old data can hold both directions for the same fact. Fold any reverse
        # edge into the canonical one; Qdrant and the fact id are never touched.
        self._run(
            """
            MATCH (a:Entity {user_id: $user_id, key: $source_key})
                  -[keep:RELATES {fact_id: $fact_id}]->
                  (b:Entity {user_id: $user_id, key: $target_key})
            MATCH (x:Entity {user_id: $user_id, key: $target_key})
                  -[old:RELATES {fact_id: $fact_id}]->
                  (y:Entity {user_id: $user_id, key: $source_key})
            SET keep.label = coalesce(keep.label, old.label)
            DELETE old
            """,
            user_id=user_id,
            source_key=from_key,
            target_key=to_key,
            fact_id=fact_id,
        )

    def retarget(self, *, memory_id: str, user_id: str, project: str) -> None:
        self._run(
            """
            MATCH (m:Memory {id: $id})
            OPTIONAL MATCH (:Scope)-[c:CONTAINS]->(m)
            DELETE c
            WITH m
            SET m.user_id = $user_id, m.project = $project, m.scope = 'project'
            MERGE (s:Scope {user_id: $user_id})
            MERGE (s)-[:CONTAINS]->(m)
            """,
            id=memory_id,
            user_id=user_id,
            project=project,
        )


def _normalize_command() -> None:
    """One-shot maintenance entrypoint: `python -m app.graph`."""
    from app import ai_memory_runtime as rt

    if not rt.GRAPH.enabled:
        print("graph disabled")
        return
    print(rt.GRAPH.normalize())


if __name__ == "__main__":
    _normalize_command()
