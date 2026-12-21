"""Qdrant collection checks that can run before the first write."""

from __future__ import annotations

import json
import logging
from collections.abc import Sequence
from pathlib import Path
from typing import Any

logger = logging.getLogger("ai-memory-mcp")


def dense_size(vectors: Any) -> int | None:
    """Read the dense vector width from a Qdrant vectors config."""
    if vectors is None:
        return None
    size = getattr(vectors, "size", None)
    if isinstance(size, int):
        return size
    if isinstance(vectors, dict):
        for value in vectors.values():
            found = dense_size(value)
            if found is not None:
                return found
    return None


def require_dims(client: Any, collection: str, dims: int) -> None:
    """Fail startup when an existing collection does not match AI_MEMORY_EMBED_DIMS."""
    try:
        listed = client.get_collections()
    except Exception as exc:
        raise RuntimeError(f"Qdrant is unreachable at startup: {exc}") from exc
    names = {item.name for item in listed.collections}
    if collection not in names:
        return
    try:
        info = client.get_collection(collection)
    except Exception as exc:
        raise RuntimeError(f"cannot read Qdrant collection {collection}: {exc}") from exc
    actual = dense_size(info.config.params.vectors)
    if actual is None:
        logger.error("collection %s has no dense vector size; refusing to start", collection)
        raise RuntimeError(f"collection {collection} has no dense vector size")
    if actual != dims:
        logger.error(
            "collection %s vector size is %s, AI_MEMORY_EMBED_DIMS is %s; refusing to start",
            collection,
            actual,
            dims,
        )
        raise RuntimeError(
            f"collection {collection} is {actual}-dimensional, AI_MEMORY_EMBED_DIMS is {dims}"
        )


def reembed_targets(
    rows: Sequence[tuple[str, str]], done: set[str]
) -> tuple[list[tuple[str, str]], list[str]]:
    """Split points into those that still need a vector and those with no text."""
    pending: list[tuple[str, str]] = []
    skipped: list[str] = []
    for point_id, text in rows:
        if point_id in done:
            continue
        if not text.strip():
            skipped.append(point_id)
            continue
        pending.append((point_id, text))
    return pending, skipped


def load_reembed_done(path: Path, *, model: str, dims: int) -> tuple[set[str], bool]:
    """Return completed ids. A different model or width discards the old progress."""
    if not path.is_file():
        return set(), False
    try:
        state = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return set(), True
    if not isinstance(state, dict):
        return set(), True
    if state.get("embed_model") != model or state.get("dims") != dims:
        return set(), True
    raw = state.get("done") or []
    if not isinstance(raw, list):
        return set(), True
    return {str(item) for item in raw if str(item)}, False


def save_reembed_done(path: Path, *, model: str, dims: int, done: set[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"embed_model": model, "dims": dims, "done": sorted(done)}
    path.write_text(json.dumps(payload))


def point_count(info: Any) -> int | None:
    count = getattr(info, "points_count", None)
    return count if isinstance(count, int) else None


def collection_counts(info: Any) -> dict[str, int | None]:
    """Points, indexed vectors, and segments from one get_collection result."""

    def _as_int(value: Any) -> int | None:
        if isinstance(value, bool) or not isinstance(value, int):
            return None
        return value

    return {
        "points": _as_int(getattr(info, "points_count", None)),
        "indexed": _as_int(getattr(info, "indexed_vectors_count", None)),
        "segments": _as_int(getattr(info, "segments_count", None)),
    }


def embed_action(
    *,
    stored_model: str | None,
    stored_dims: int | None,
    model: str,
    dims: int,
    points: int | None,
) -> str:
    """Compare the config file with the environment. Both model and width must match."""
    if stored_model == model and stored_dims == dims:
        return "skip"
    if points == 0:
        return "stamp"
    return "reembed"


def load_embed_config(path: Path) -> tuple[str | None, int | None]:
    """Model and width last written after a successful embed."""
    if not path.is_file():
        return None, None
    try:
        state = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return None, None
    if not isinstance(state, dict):
        return None, None
    model = state.get("model")
    dims = state.get("dims")
    model_name = model if isinstance(model, str) and model else None
    width = dims if isinstance(dims, int) else None
    return model_name, width


def save_embed_config(path: Path, *, model: str, dims: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"model": model, "dims": dims}))
