"""Rebuild entity edges from original episodes. Qdrant payloads stay unchanged.

The process loads the same selected profiles as the service. Run it after that
configuration is in place, or start the service with the flag and exit:

    python -m app.relink
    python -m app.ai_memory_mcp --relink

``--shard INDEX/TOTAL`` replays one slice of the user partitions. Partitions are
disjoint, so three processes cover the collection without writing the same
episode twice:

    python -m app.relink --shard 0/3
    python -m app.relink --shard 1/3
    python -m app.relink --shard 2/3

``--relink`` connects Qdrant and Neo4j, writes ``RELATES``, then exits. It does
not listen. Production collection ``ai-memory-v4`` and any Neo4j host outside this
machine are refused before Qdrant is opened.

``--dead-letter`` retries the extractions whose retries ran out, reading every
writer's file under ``data/`` (the consumer's and one per backfill shard), then
keeps only the ones that failed again:

    python -m app.relink --dead-letter
"""

from __future__ import annotations

import json
import os
import sys

_PRODUCTION_COLLECTIONS = frozenset({"ai-memory-v4"})
_LOCAL_NEO4J_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_ALLOW_FLAG = "AI_MEMORY_RELINK_ALLOW_PROD"
_TRUTHY = frozenset({"1", "true", "yes", "on"})
_SHARD_FLAG = "--shard"


def parse_shard(argv: list[str]) -> tuple[int, int] | None:
    """``--shard 0/3`` from the command line, or None to replay everything."""
    raw = ""
    for position, arg in enumerate(argv):
        if arg == _SHARD_FLAG:
            raw = argv[position + 1] if position + 1 < len(argv) else ""
            break
        if arg.startswith(_SHARD_FLAG + "="):
            raw = arg[len(_SHARD_FLAG) + 1 :]
            break
    if not raw:
        return None
    index_text, _, total_text = raw.partition("/")
    try:
        index, total = int(index_text), int(total_text)
    except ValueError:
        raise ValueError(f"{_SHARD_FLAG} wants INDEX/TOTAL, got {raw!r}") from None
    if total < 1 or not 0 <= index < total:
        raise ValueError(f"{_SHARD_FLAG} wants 0 <= INDEX < TOTAL, got {raw!r}")
    return index, total


def _allowed_by_env() -> bool:
    """Explicit override for one-off backfills against the live collection."""
    return os.environ.get(_ALLOW_FLAG, "").strip().lower() in _TRUTHY


def neo4j_host(uri: str) -> str:
    """Host from a bolt URI. Empty when the URI has no host."""
    text = (uri or "").strip()
    if "://" in text:
        text = text.split("://", 1)[1]
    text = text.split("/", 1)[0]
    if text.startswith("["):
        end = text.find("]")
        return text[1:end].lower() if end > 1 else ""
    return text.split(":")[0].lower()


def relink_refusal(collection: str, neo4j_uri: str) -> str | None:
    """Why this process must not write the graph, or None when the target is local dev."""
    if _allowed_by_env():
        return None
    name = (collection or "").strip()
    if not name:
        return "collection is empty"
    if name in _PRODUCTION_COLLECTIONS:
        return "refusing production collection ai-memory-v4"
    host = neo4j_host(neo4j_uri)
    if host not in _LOCAL_NEO4J_HOSTS:
        return "refusing non-local neo4j"
    return None


def main() -> int:
    from app import ai_memory_runtime as rt
    from app import graph_store, graphiti_memory
    from app.ai_memory_background import replay_dead_letter, replay_entity_links

    try:
        shard = parse_shard(sys.argv[1:])
    except ValueError as exc:
        print(exc)
        return 2
    dead_letter = "--dead-letter" in sys.argv[1:]
    collection = rt.COLLECTION
    if dead_letter and graph_store.current_name() != "graphiti":
        print("graphiti is disabled; the dead-letter file only holds graphiti tasks")
        return 2
    if dead_letter:
        print("dead-letter replay: retrying kept extractions, no Qdrant scan")
    if shard is not None and not dead_letter:
        print(f"shard {shard[0]}/{shard[1]}: users are disjoint, run every shard")
    if _allowed_by_env():
        print(f"{_ALLOW_FLAG} is set: production guards are off for this run")
    if graph_store.current_name() == "graphiti":
        refusal = relink_refusal(collection, graphiti_memory.uri())
        if refusal:
            print(refusal)
            return 2
        missing = rt.missing_service_config()
        if missing:
            print("service unavailable missing=" + ",".join(missing))
            return 2
        rt.load_secret_guard()
        rt._connect_memory()
        result = replay_dead_letter() if dead_letter else replay_entity_links(shard)
        print(json.dumps(result, ensure_ascii=False))
        return 0 if result.get("ok") else 1
    configured = os.environ.get("AI_MEMORY_NEO4J_URI", "")
    refusal = relink_refusal(collection, configured)
    if refusal:
        print(refusal)
        return 2
    if not rt.GRAPH.enabled:
        print("neo4j is disabled")
        return 2
    # The driver was built at import. Refuse that host too, so a later env edit
    # cannot point the check at a local URI while the open driver is remote.
    live = relink_refusal(collection, rt.GRAPH._uri)
    if live:
        print(live)
        return 2
    missing = rt.missing_service_config()
    if missing:
        print("service unavailable missing=" + ",".join(missing))
        return 2
    rt.load_secret_guard()
    rt._connect_memory()
    if not rt.GRAPH.connected():
        print("neo4j is not connected")
        return 2
    result = replay_entity_links(shard)
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
