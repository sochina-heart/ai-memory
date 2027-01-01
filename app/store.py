"""Self-hosted memory store: Qdrant CRUD + OpenAI-compatible embed/LLM.

Payload shape stays compatible with existing collections (`scope_id`, `data`, md5 `hash`,
plus caller metadata). Old points may still carry `user_id` until they are renamed.
"""

from __future__ import annotations

import hashlib
import logging
import random
import threading
import time
import uuid
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

import httpx
from qdrant_client import models

from app import embed_lane, scope_field

logger = logging.getLogger("ai-memory-mcp")

_HTTP_CLIENT: httpx.Client | None = None
_HTTP_CLIENT_LOCK = threading.Lock()
_RETRYABLE_STATUS = frozenset({408, 425, 429, 500, 502, 503, 504})
_EMBED_BATCH = 32
# A hostile or stuck provider must not park a request thread for hours.
_MAX_RETRY_AFTER = 8.0


def _http_client() -> httpx.Client:
    global _HTTP_CLIENT
    with _HTTP_CLIENT_LOCK:
        if _HTTP_CLIENT is None or _HTTP_CLIENT.is_closed:
            _HTTP_CLIENT = httpx.Client(timeout=60.0)
        return _HTTP_CLIENT


class OpenAICompatEmbedder:
    """POST /embeddings against an OpenAI-compatible endpoint."""

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str,
        model: str,
        dims: int,
        timeout: float = 60.0,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.model = model
        self.dims = dims
        self.timeout = timeout

    def embed(self, text: str, action: str = "search") -> list[float]:
        del action  # kept for call-site compatibility
        with embed_lane.hold():
            return self._embed_request(text)

    def _embed_request(self, text: str) -> list[float]:
        body = {"model": self.model, "input": text, "dimensions": self.dims}
        # Some providers ignore dimensions; others require it. Retry without if rejected.
        try:
            payload = _post_json(
                f"{self.base_url}/embeddings",
                self.api_key,
                body,
                timeout=self.timeout,
            )
        except httpx.HTTPStatusError as exc:
            if self.dims and exc.response.status_code in {400, 422}:
                body.pop("dimensions", None)
                payload = _post_json(
                    f"{self.base_url}/embeddings",
                    self.api_key,
                    body,
                    timeout=self.timeout,
                )
            else:
                raise
        data = payload.get("data") or []
        if not data:
            raise RuntimeError("embedding response missing data")
        vector = data[0].get("embedding")
        if not isinstance(vector, list) or not vector:
            raise RuntimeError("embedding response missing embedding")
        return [float(value) for value in vector]

    def embed_many(self, texts: Sequence[str], action: str = "add") -> list[list[float]]:
        """Embed a batch. One failed batch falls back to per-text calls."""
        rows = [text for text in texts]
        if not rows:
            return []
        vectors: list[list[float]] = []
        for start in range(0, len(rows), _EMBED_BATCH):
            chunk = rows[start : start + _EMBED_BATCH]
            # Release between chunks so a waiting foreground embed can cut in.
            try:
                with embed_lane.hold():
                    vectors.extend(self._embed_batch(chunk))
            except Exception:
                logger.warning("batch embed failed; embedding one by one", exc_info=True)
                for text in chunk:
                    vectors.append(self.embed(text, action))
        return vectors

    def _embed_batch(self, texts: Sequence[str]) -> list[list[float]]:
        body: dict[str, Any] = {
            "model": self.model,
            "input": list(texts),
            "dimensions": self.dims,
        }
        try:
            payload = _post_json(
                f"{self.base_url}/embeddings",
                self.api_key,
                body,
                timeout=self.timeout,
            )
        except httpx.HTTPStatusError as exc:
            if self.dims and exc.response.status_code in {400, 422}:
                body.pop("dimensions", None)
                payload = _post_json(
                    f"{self.base_url}/embeddings",
                    self.api_key,
                    body,
                    timeout=self.timeout,
                )
            else:
                raise
        data = payload.get("data") or []
        ordered = sorted(data, key=lambda item: int(item.get("index") or 0))
        if len(ordered) != len(texts):
            raise RuntimeError("embedding batch length mismatch")
        vectors: list[list[float]] = []
        for item in ordered:
            vector = item.get("embedding")
            if not isinstance(vector, list) or not vector:
                raise RuntimeError("embedding response missing embedding")
            vectors.append([float(value) for value in vector])
        return vectors


class OpenAICompatLLM:
    """POST /chat/completions; exposes generate_response like the old ai-memory llm."""

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str,
        model: str,
        temperature: float = 0.1,
        max_tokens: int = 2000,
        timeout: float = 120.0,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.model = model
        self.temperature = temperature
        self.max_tokens = max_tokens
        self.timeout = timeout

    def generate_with_usage(
        self,
        messages: list[dict[str, str]],
        *,
        extra: Mapping[str, Any] | None = None,
    ) -> tuple[str, dict[str, Any]]:
        payload_body: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "temperature": self.temperature,
            "max_tokens": self.max_tokens,
        }
        if extra:
            payload_body.update(
                {
                    str(key): value
                    for key, value in extra.items()
                    if str(key) not in {"model", "messages"}
                }
            )
        payload = _post_json(
            f"{self.base_url}/chat/completions",
            self.api_key,
            payload_body,
            timeout=self.timeout,
        )
        raw_usage = payload.get("usage")
        usage = dict(raw_usage) if isinstance(raw_usage, Mapping) else {}
        choices = payload.get("choices") or []
        if not choices:
            return "", usage
        message = choices[0].get("message") or {}
        content = message.get("content")
        return (content if isinstance(content, str) else str(content or "")), usage

    def generate_response(
        self,
        messages: list[dict[str, str]],
        *,
        extra: Mapping[str, Any] | None = None,
    ) -> str:
        content, _usage = self.generate_with_usage(messages, extra=extra)
        return content


class QdrantVectorSearch:
    """Thin dense-search helper matching the old memory.vector_store.search shape."""

    def __init__(self, client: Any, collection: str) -> None:
        self.client = client
        self.collection = collection

    def search(
        self,
        query: str,
        vector: list[float],
        limit: int,
        filters: dict[str, Any],
        with_vectors: bool = False,
    ) -> list[dict[str, Any]]:
        del query
        query_filter = _user_ids_filter(scope_field.filter_values(filters))
        try:
            raw = self.client.query_points(
                collection_name=self.collection,
                query=vector,
                query_filter=query_filter,
                limit=limit,
                with_payload=True,
                with_vectors=with_vectors,
            )
            points = getattr(raw, "points", raw)
        except AttributeError:
            points = self.client.search(
                collection_name=self.collection,
                query_vector=vector,
                query_filter=query_filter,
                limit=limit,
                with_payload=True,
                with_vectors=with_vectors,
            )
        rows: list[dict[str, Any]] = []
        for point in points or []:
            row = {
                "id": str(point.id),
                "score": float(getattr(point, "score", 0.0) or 0.0),
                "payload": dict(point.payload or {}),
            }
            if with_vectors:
                row["vector"] = getattr(point, "vector", None)
            rows.append(row)
        return rows


class MemoryStore:
    """Verbatim memory CRUD on a shared Qdrant client."""

    def __init__(
        self,
        *,
        client: Any,
        collection: str,
        embedder: OpenAICompatEmbedder,
        llm: OpenAICompatLLM,
    ) -> None:
        self.client = client
        self.collection = collection
        self.embedding_model = embedder
        self.llm = llm
        self.vector_store = QdrantVectorSearch(client, collection)

    def add(
        self,
        messages: list[dict[str, str]],
        *,
        user_id: str,
        metadata: dict[str, Any] | None = None,
        expiration_date: str | None = None,
        vector: list[float] | None = None,
    ) -> dict[str, Any]:
        """Upsert one verbatim memory. Text is never rewritten by an LLM here.

        Pass a precomputed `vector` to keep embedding outside a write lock.
        """
        text = messages[0]["content"]
        memory_id = str(uuid.uuid4())
        if vector is None:
            vector = self.embedding_model.embed(text, "add")
        now = datetime.now(UTC).isoformat()
        payload: dict[str, Any] = {
            "scope_id": user_id,
            "data": text,
            # Exact-text payload fingerprint kept compatible with existing collections.
            # nosemgrep: ai-memory-weak-hash
            "hash": hashlib.md5(text.encode("utf-8"), usedforsecurity=False).hexdigest(),
            "created_at": now,
            "updated_at": now,
        }
        if metadata:
            payload.update({key: value for key, value in metadata.items() if value is not None})
        scope_field.normalize_payload(payload, default=user_id)
        if expiration_date:
            payload["expiration_date"] = expiration_date
        self.client.upsert(
            collection_name=self.collection,
            points=[models.PointStruct(id=memory_id, vector=vector, payload=payload)],
            wait=True,
        )
        return {"results": [{"id": memory_id, "memory": text, "event": "ADD"}]}

    def update(
        self,
        *,
        memory_id: str,
        text: str | None = None,
        metadata: dict[str, Any] | None = None,
        expiration_date: Any = "unset",
        vector: list[float] | None = None,
    ) -> dict[str, Any]:
        points = self.client.retrieve(
            collection_name=self.collection,
            ids=[memory_id],
            with_payload=True,
            with_vectors=False,
        )
        if not points:
            raise KeyError(f"memory {memory_id} not found")
        # Only touch keys this call intends to change. Rewriting the whole payload
        # would clobber concurrent distill / access / cold annotations.
        changed: dict[str, Any] = {"updated_at": datetime.now(UTC).isoformat()}
        if text is not None:
            changed["data"] = text
            # Exact-text payload fingerprint, same compatibility rule as add.
            # nosemgrep: ai-memory-weak-hash
            changed["hash"] = hashlib.md5(text.encode("utf-8"), usedforsecurity=False).hexdigest()
        if metadata:
            changed.update({key: value for key, value in metadata.items() if value is not None})
        if scope_field.FIELD in changed or scope_field.LEGACY in changed:
            changed[scope_field.FIELD] = scope_field.payload_scope(changed)
            changed.pop(scope_field.LEGACY, None)
        clear_expiration = False
        if expiration_date != "unset":
            if expiration_date is None:
                clear_expiration = True
            else:
                changed["expiration_date"] = expiration_date

        if text is not None:
            point_vector = (
                vector if vector is not None else self.embedding_model.embed(text, "update")
            )
            if hasattr(self.client, "batch_update_points"):
                # Payload before vectors, strong ordering: prefer "new text + old
                # vector" over "new vector + old text" if the batch is reordered
                # or partially applied. Qdrant batch_update is not transactional.
                self.client.batch_update_points(
                    collection_name=self.collection,
                    update_operations=[
                        models.SetPayloadOperation(
                            set_payload=models.SetPayload(payload=changed, points=[memory_id])
                        ),
                        models.UpdateVectorsOperation(
                            update_vectors=models.UpdateVectors(
                                points=[models.PointVectors(id=memory_id, vector=point_vector)]
                            )
                        ),
                    ],
                    wait=True,
                    ordering=models.WriteOrdering.STRONG,
                )
            elif hasattr(self.client, "update_vectors"):
                # Prefer payload first so a vector-only success cannot leave
                # new vectors paired with stale text if set_payload fails later.
                self.client.set_payload(
                    collection_name=self.collection,
                    payload=changed,
                    points=[memory_id],
                    wait=True,
                )
                self.client.update_vectors(
                    collection_name=self.collection,
                    points=[models.PointVectors(id=memory_id, vector=point_vector)],
                    wait=True,
                )
            else:
                # Re-read just before upsert so concurrent distill / access
                # annotations are not clobbered by a stale full payload.
                fresh = self.client.retrieve(
                    collection_name=self.collection,
                    ids=[memory_id],
                    with_payload=True,
                    with_vectors=False,
                )
                payload = dict((fresh[0].payload if fresh else points[0].payload) or {})
                payload.update(changed)
                if clear_expiration:
                    payload.pop("expiration_date", None)
                self.client.upsert(
                    collection_name=self.collection,
                    points=[models.PointStruct(id=memory_id, vector=point_vector, payload=payload)],
                    wait=True,
                )
                return {"message": "Memory updated successfully!"}
        else:
            self.client.set_payload(
                collection_name=self.collection,
                payload=changed,
                points=[memory_id],
                wait=True,
            )
        if clear_expiration:
            try:
                self.client.delete_payload(
                    collection_name=self.collection,
                    keys=["expiration_date"],
                    points=[memory_id],
                    wait=True,
                )
            except Exception:
                logger.debug("delete expiration_date failed for %s", memory_id, exc_info=True)
        return {"message": "Memory updated successfully!"}

    def delete(self, *, memory_id: str) -> dict[str, Any]:
        self.client.delete(
            collection_name=self.collection,
            points_selector=models.PointIdsList(points=[memory_id]),
            wait=True,
        )
        return {"message": "Memory deleted successfully!"}

    def search(
        self,
        query: str,
        filters: dict[str, Any] | None = None,
        top_k: int = 8,
    ) -> dict[str, Any]:
        vector = self.embedding_model.embed(query, "search")
        rows = self.vector_store.search(query, vector, top_k, filters or {})
        return {
            "results": [
                {
                    "id": row["id"],
                    "memory": (row.get("payload") or {}).get("data", ""),
                    "score": row.get("score", 0.0),
                    "metadata": dict(row.get("payload") or {}),
                }
                for row in rows
            ]
        }

    def get_all(self, filters: dict[str, Any] | None = None, top_k: int = 100) -> dict[str, Any]:
        query_filter = _user_ids_filter(scope_field.filter_values(filters))
        points, _offset = self.client.scroll(
            collection_name=self.collection,
            scroll_filter=query_filter,
            limit=top_k,
            with_payload=True,
            with_vectors=False,
        )
        return {
            "results": [
                {
                    "id": str(point.id),
                    "memory": (point.payload or {}).get("data", ""),
                    "score": 0.0,
                    "metadata": dict(point.payload or {}),
                }
                for point in points or []
            ]
        }


def _user_ids_filter(allowed: Any) -> models.Filter | None:
    if allowed is None:
        return None
    if isinstance(allowed, dict):
        values = list(allowed.get("in") or [])
        if not values:
            return None
        return models.Filter(must=[scope_field.condition(values)])
    return models.Filter(must=[scope_field.condition(str(allowed))])


def _bounded_retry_delay(base: float, retry_after: str | None) -> float:
    """Honor Retry-After, but never sleep longer than `_MAX_RETRY_AFTER`."""
    delay = base
    if retry_after:
        try:
            delay = max(delay, float(retry_after))
        except (TypeError, ValueError):
            pass
    return min(delay, _MAX_RETRY_AFTER)


def _post_json(
    url: str,
    api_key: str,
    body: dict[str, Any],
    *,
    timeout: float,
    attempts: int = 3,
) -> dict[str, Any]:
    """POST JSON with shared TLS pool and retry on 429 / 5xx / transport errors."""
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {api_key}",
    }
    last_error: Exception | None = None
    for attempt in range(attempts):
        try:
            response = _http_client().post(url, headers=headers, json=body, timeout=timeout)
            if response.status_code in _RETRYABLE_STATUS and attempt + 1 < attempts:
                delay = (0.5 * (2**attempt)) + random.uniform(0, 0.25)
                headers_map = getattr(response, "headers", None) or {}
                retry_after = None
                getter = getattr(headers_map, "get", None)
                if callable(getter):
                    retry_after = getter("Retry-After") or getter("retry-after")
                delay = _bounded_retry_delay(
                    delay, None if retry_after is None else str(retry_after)
                )
                logger.warning(
                    "retryable HTTP %s from %s; sleep %.2fs (%s/%s)",
                    response.status_code,
                    url,
                    delay,
                    attempt + 1,
                    attempts,
                )
                time.sleep(delay)
                continue
            if response.status_code >= 400:
                detail = (response.text or "")[:500]
                raise httpx.HTTPStatusError(
                    f"{response.status_code}: {detail}",
                    request=response.request,
                    response=response,
                )
            payload = response.json() if response.content else {}
            if not isinstance(payload, dict):
                raise RuntimeError("API returned a non-object JSON payload")
            return payload
        except (httpx.TransportError, httpx.TimeoutException) as exc:
            last_error = exc
            if attempt + 1 >= attempts:
                break
            delay = (0.5 * (2**attempt)) + random.uniform(0, 0.25)
            logger.warning(
                "transport error talking to %s; sleep %.2fs (%s/%s): %s",
                url,
                delay,
                attempt + 1,
                attempts,
                exc,
            )
            time.sleep(delay)
    assert last_error is not None
    raise last_error
