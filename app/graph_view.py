"""Read-only graph view over the Graphiti Neo4j instance.

The browser gets one fixed projection (entity -> RELATES_TO -> entity). The
credentials stay in the service and the query is not caller supplied, so the
dashboard route cannot be used to run arbitrary Cypher.
"""

from __future__ import annotations

import logging
import os
import time
from typing import Any
from urllib.parse import urlsplit

import httpx

from app import graph_circuit, secret_store

logger = logging.getLogger("ai-memory-mcp")

QUERY = (
    "MATCH (s:Entity)-[r:RELATES_TO]->(t:Entity) "
    "WHERE s.name IS NOT NULL AND t.name IS NOT NULL "
    "RETURN s.uuid AS sid, s.name AS sname, s.summary AS ssum, "
    "t.uuid AS tid, t.name AS tname, t.summary AS tsum, "
    "r.fact AS fact, r.name AS rel "
    "LIMIT $limit"
)

# Neo4j keeps its HTTP port 213 below the bolt port: 7687/7474, 7688/7475.
_BOLT_HTTP_GAP = 213


def _endpoint() -> tuple[str, str, str, str] | None:
    """HTTP endpoint plus credentials, read fresh so settings changes apply.

    Only the Graphiti profile is used. The deprecated projection has a different
    edge type, and its password must not be sent to the Graphiti host.
    """
    secret_store.overlay_process_environ()
    raw = (os.environ.get("AI_MEMORY_GRAPHITI_URI") or "").strip()
    if not raw:
        return None
    password = (os.environ.get("AI_MEMORY_GRAPHITI_PASSWORD") or "").strip()
    user = (os.environ.get("AI_MEMORY_GRAPHITI_USER") or "").strip() or "neo4j"
    database = (os.environ.get("AI_MEMORY_GRAPHITI_DATABASE") or "").strip() or "neo4j"
    parts = urlsplit(raw)
    host = parts.hostname
    if not host:
        return None
    userinfo = parts.netloc.rsplit("@", 1)[0] if "@" in parts.netloc else ""
    if userinfo and ":" in userinfo:
        user, password = userinfo.split(":", 1)
    if not password:
        return None
    override = os.environ.get("AI_MEMORY_GRAPHITI_HTTP_PORT") or ""
    if override.isdigit():
        http_port = int(override)
    else:
        http_port = (parts.port or 7687) - _BOLT_HTTP_GAP
    return f"http://{host}:{http_port}", user, password, database


def run_statements(statements: list[dict[str, Any]]) -> dict[str, Any]:
    """Run fixed Cypher in one Graphiti transaction. The caller supplies the text."""
    target = _endpoint()
    if target is None:
        return {
            "ok": False,
            "error": "graph_not_configured",
            "note": "没有配置 Graphiti 图库连接（AI_MEMORY_GRAPHITI_URI / 密码）",
        }
    if graph_circuit.http.open():
        return {
            "ok": False,
            "error": "graph_circuit_open",
            "note": "图库连续失败，熔断窗口内不再请求",
        }
    base, user, password, database = target
    payload = {"statements": statements}
    try:
        with httpx.Client(timeout=25.0) as client:
            response = client.post(
                f"{base}/db/{database}/tx/commit",
                json=payload,
                auth=(user, password),
            )
    except (httpx.TransportError, httpx.TimeoutException):
        if graph_circuit.http.fail():
            logger.warning("graphiti http circuit open for 30s")
        return {
            "ok": False,
            "error": "graph_unreachable",
            "note": f"图库 {base} 连不上",
        }
    if response.status_code == 401:
        return {"ok": False, "error": "graph_unauthorized", "note": "图库认证失败"}
    if response.status_code >= 500:
        if graph_circuit.http.fail():
            logger.warning("graphiti http circuit open for 30s")
    if response.status_code >= 400:
        return {
            "ok": False,
            "error": f"graph_http_{response.status_code}",
            "note": response.text[:200],
        }
    data = response.json()
    errors = data.get("errors") or []
    if errors:
        detail = "; ".join(str(item.get("message") or item.get("code")) for item in errors[:3])
        return {"ok": False, "error": "graph_query_failed", "note": detail[:300]}
    graph_circuit.http.ok()
    return {"ok": True, "results": data.get("results") or []}


def graph_view(limit: int) -> dict[str, Any]:
    """Return entity pairs for the dashboard graph page."""
    started = time.perf_counter()
    result = run_statements([{"statement": QUERY, "parameters": {"limit": limit}}])
    if result.get("ok") is not True:
        return result
    results = result.get("results") or []
    rows = [item.get("row") for item in results[0].get("data", [])] if results else []
    nodes: set[str] = set()
    for row in rows:
        if row and row[0]:
            nodes.add(str(row[0]))
        if row and len(row) > 3 and row[3]:
            nodes.add(str(row[3]))
    return {
        "ok": True,
        "elapsed_ms": round((time.perf_counter() - started) * 1000, 1),
        "nodes": len(nodes),
        "rels": len(rows),
        "rows": rows,
    }
