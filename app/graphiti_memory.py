"""Graphiti entity graph. Qdrant stays the source of memory text.

This module is the current graph strategy. It does not open ``AI_MEMORY_NEO4J_URI``.
The projection strategy is retired, so a Graphiti URI enables this store even
when that URI is the same Bolt endpoint. An episode's ``name`` is the Qdrant
memory id search should return.
"""

from __future__ import annotations

import asyncio
import contextvars
import os
import re
import threading
import time
from datetime import UTC, datetime
from typing import Any

from app import ai_memory_runtime as rt
from app import embed_lane, graph_circuit
from app.relink import neo4j_host

_GROUP_ID = re.compile(r"[^A-Za-z0-9_-]+")
_OPEN_TIMEOUT_S = 60.0
_SEARCH_TIMEOUT_S = 20.0
_INGEST_TIMEOUT_S = 600.0
# After a timed-out call is cancelled, wait until that task leaves the loop
# before another call may start. A retry must not extract the same partition
# while the timed-out add is still running.
_CANCEL_GRACE_S = 30.0
_EMBED_BATCH = 10
# One memory_search may read the entity channel and `related`. Both use the
# same query and the same edge limit. The pass stores the episode names from
# that single search; each caller still drops its own seeds. Unset means every
# call searches, which is what memory_graph and a bare related() do.
_PassKey = tuple[str, tuple[str, ...], int]
_PassValue = tuple[list[str], bool]
_PassSlot = dict[_PassKey, _PassValue]
_SEARCH_PASS: contextvars.ContextVar[_PassSlot | None] = contextvars.ContextVar(
    "graphiti_search_pass", default=None
)


def uri() -> str:
    return os.environ.get("AI_MEMORY_GRAPHITI_URI", "").strip()


def bolt_port(value: str) -> int:
    """Port from a bolt URI. 7687 when the URI names no port."""
    text = (value or "").strip()
    if "://" in text:
        text = text.split("://", 1)[1]
    text = text.split("/", 1)[0]
    if text.startswith("["):
        end = text.find("]")
        rest = text[end + 1 :] if end > 1 else ""
    else:
        rest = ":" + text.rsplit(":", 1)[-1] if ":" in text else ""
    if rest.startswith(":") and rest[1:].isdigit():
        return int(rest[1:])
    return 7687


def same_endpoint(left: str, right: str) -> bool:
    """True when two Bolt URIs reach the same host and port."""
    if not (left or "").strip() or not (right or "").strip():
        return False
    return neo4j_host(left) == neo4j_host(right) and bolt_port(left) == bolt_port(right)


def group_id(user_id: str) -> str:
    """Graphiti group id. Colons in project scope ids become underscores."""
    cleaned = _GROUP_ID.sub("_", (user_id or "global").strip()).strip("_")
    return (cleaned or "global")[:64]


def enabled() -> bool:
    """True when Graphiti has a Bolt URI.

    The retired projection is not a reason to turn this off. The same host and
    port still counts as Graphiti. An empty ``AI_MEMORY_GRAPHITI_URI`` leaves it off.
    """
    return bool(uri())


class _GraphitiClient:
    """One event loop owns the async driver. Callers stay synchronous."""

    def __init__(self) -> None:
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._graphiti: Any = None
        self._ready = threading.Event()
        self._error: BaseException | None = None
        self._lock = threading.Lock()
        self._call_lock = threading.Lock()

    def _ensure(self) -> None:
        """Open the driver.

        A failed or slow open does not stick, and does not start a second loop.
        """
        with self._lock:
            if self._graphiti is not None:
                return
            thread = self._thread
            if thread is None or not thread.is_alive():
                # The previous attempt is finished. Drop its error so the next
                # call can connect after Neo4j or the gateway comes back.
                self._error = None
                self._loop = None
                self._ready = threading.Event()
                self._thread = threading.Thread(
                    target=self._serve, name="ai-memory-graphiti", daemon=True
                )
                self._thread.start()
            ready = self._ready
        if not ready.wait(_OPEN_TIMEOUT_S):
            raise TimeoutError("graphiti did not open")
        with self._lock:
            if self._graphiti is not None:
                return
            error = self._error
        if error is not None:
            raise error
        raise RuntimeError("graphiti did not open")

    def _serve(self) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._loop = loop
        try:
            self._graphiti = loop.run_until_complete(self._open())
        except Exception as exc:
            self._error = exc
            rt.logger.warning("graphiti open failed", exc_info=True)
            self._ready.set()
            loop.close()
            return
        self._ready.set()
        loop.run_forever()

    async def _open(self) -> Any:
        os.environ["GRAPHITI_TELEMETRY_ENABLED"] = "false"
        from graphiti_core.driver.neo4j_driver import Neo4jDriver

        driver = Neo4jDriver(
            uri(),
            os.environ.get("AI_MEMORY_GRAPHITI_USER", "neo4j").strip() or "neo4j",
            os.environ.get("AI_MEMORY_GRAPHITI_PASSWORD", ""),
            os.environ.get("AI_MEMORY_GRAPHITI_DATABASE", "neo4j").strip() or "neo4j",
        )
        try:
            return await self._build(driver)
        except Exception:
            try:
                await driver.close()
            except Exception:
                rt.logger.warning("graphiti driver close failed", exc_info=True)
            raise

    async def _build(self, driver: Any) -> Any:
        from graphiti_core import Graphiti
        from graphiti_core.cross_encoder.openai_reranker_client import OpenAIRerankerClient
        from graphiti_core.embedder.openai import OpenAIEmbedderConfig
        from graphiti_core.llm_client.config import LLMConfig
        from graphiti_core.llm_client.openai_client import OpenAIClient

        if driver._init_task is not None:
            await driver._init_task
        llm_config = LLMConfig(
            api_key=rt.API_KEY,
            model=rt.LLM_MODEL,
            small_model=rt.LLM_MODEL,
            base_url=rt.BASE_URL,
        )

        embedder = _chunked_embedder_type()(
            config=OpenAIEmbedderConfig(
                api_key=rt.EMBED_API_KEY,
                embedding_model=rt.EMBED_MODEL,
                embedding_dim=rt.EMBED_DIMS,
                base_url=rt.EMBED_BASE_URL,
            )
        )
        graphiti = Graphiti(
            graph_driver=driver,
            llm_client=OpenAIClient(config=llm_config),
            embedder=embedder,
            cross_encoder=OpenAIRerankerClient(config=llm_config),
        )
        rt.logger.info("graphiti ready at %s", neo4j_host(uri()))
        return graphiti

    def _call(self, coro: Any, timeout: float) -> Any:
        try:
            self._ensure()
        except Exception:
            coro.close()
            raise
        loop = self._loop
        if loop is None:
            coro.close()
            raise RuntimeError("graphiti loop is missing")
        lane = embed_lane.current()
        with self._call_lock:
            task_box: dict[str, asyncio.Task[Any]] = {}

            async def _run() -> Any:
                # The coroutine runs on the Graphiti loop. Copy the caller's lane
                # here; create() reads it, and create_batch stays background.
                if lane == "background":
                    embed_lane.use_background()
                task = asyncio.current_task()
                if task is not None:
                    task_box["task"] = task
                return await coro

            future = asyncio.run_coroutine_threadsafe(_run(), loop)
            try:
                return future.result(timeout)
            except TimeoutError:
                self._cancel_running(loop, future, task_box)
                raise

    def _cancel_running(
        self,
        loop: asyncio.AbstractEventLoop,
        future: Any,
        task_box: dict[str, asyncio.Task[Any]],
    ) -> None:
        """Stop the timed-out task and wait until it leaves the loop."""
        task = task_box.get("task")
        if task is None:
            deadline = time.monotonic() + 0.5
            while task_box.get("task") is None and time.monotonic() < deadline:
                time.sleep(0.01)
            task = task_box.get("task")
        if task is not None and not task.done():
            loop.call_soon_threadsafe(task.cancel)
        else:
            future.cancel()
        try:
            future.result(_CANCEL_GRACE_S)
        except TimeoutError:
            rt.logger.error("graphiti call did not stop after cancel")
        except (KeyboardInterrupt, SystemExit):
            raise
        except BaseException:
            return

    def related(
        self,
        user_ids: list[str],
        query: str,
        seeds: list[str],
        limit: int,
    ) -> tuple[list[tuple[str, float]], bool]:
        """Edge search, then drop `seeds`. A search pass reuses one search.

        The reused value is the ordered memory ids before the seed filter, so a
        second caller can drop a different set and still fill `related`.
        """
        text = (query or "").strip()
        if not text:
            return [], True
        key = (text, tuple(user_ids), int(limit))
        slot = _SEARCH_PASS.get()
        if slot is not None and key in slot:
            names, ok = slot[key]
            if not ok:
                return [], False
            return _pick(names, seeds, limit), True
        try:
            names = self._call(self._memory_ids(user_ids, text, limit), _SEARCH_TIMEOUT_S)
        except Exception:
            rt.logger.warning("graphiti search failed", exc_info=True)
            graph_circuit.search.fail()
            if slot is not None:
                slot[key] = ([], False)
            return [], False
        if not isinstance(names, list):
            names = []
        graph_circuit.search.ok()
        if slot is not None:
            slot[key] = (names, True)
        return _pick(names, seeds, limit), True

    async def _memory_ids(self, user_ids: list[str], query: str, limit: int) -> list[str]:
        """Memory ids from one edge search. No seed filter and no id cap.

        `limit` is only `graphiti.search`'s `num_results`. Callers cap ids
        after they drop their own seeds.
        """
        from graphiti_core.nodes import EpisodicNode

        graphiti = self._graphiti
        groups = list(dict.fromkeys(group_id(user_id) for user_id in user_ids))
        edges = await graphiti.search(query, group_ids=groups, num_results=max(1, limit))
        ordered: list[str] = []
        seen: set[str] = set()
        for edge in edges:
            if edge.invalid_at is not None or edge.expired_at is not None:
                continue
            for episode_uuid in edge.episodes or []:
                if episode_uuid and episode_uuid not in seen:
                    seen.add(episode_uuid)
                    ordered.append(episode_uuid)
        if not ordered:
            return []
        nodes = await EpisodicNode.get_by_uuids(graphiti.driver, ordered)
        names = {node.uuid: str(node.name or "").strip() for node in nodes}
        found: list[str] = []
        for episode_uuid in ordered:
            memory_id = names.get(episode_uuid, "")
            if memory_id:
                found.append(memory_id)
        return found

    def ingest(self, user_id: str, memory_id: str, text: str, when: datetime) -> bool:
        """Add one episode named with the Qdrant id. False when it already exists or fails."""
        return self.ingest_status(user_id, memory_id, text, when) == "added"

    def ingest_status(self, user_id: str, memory_id: str, text: str, when: datetime) -> str:
        """``added`` / ``exists`` / ``failed``.

        ``exists`` means this exact body is already stored under this name.
        A different body under the same name is ``added``: both episodic nodes
        stay, and search still returns that name. A redelivery of the same body
        must not be retried; a real failure must be.
        """
        body = (text or "").strip()
        point_id = (memory_id or "").strip()
        if not body or not point_id:
            return "failed"
        moment = when if when.tzinfo is not None else when.replace(tzinfo=UTC)
        try:
            return str(
                self._call(
                    self._add(user_id, point_id, body[:8000], moment),
                    _INGEST_TIMEOUT_S,
                )
            )
        except Exception:
            rt.logger.warning("graphiti ingest failed", exc_info=True)
            return "failed"

    async def _add(self, user_id: str, memory_id: str, text: str, when: datetime) -> str:
        from graphiti_core.nodes import EpisodeType

        graphiti = self._graphiti
        partition = group_id(user_id)
        existing = await graphiti.driver.execute_query(
            """
            MATCH (e:Episodic {name: $memory_name, group_id: $group_id})
            WHERE e.content = $content
            RETURN e.uuid AS uuid
            LIMIT 1
            """,
            memory_name=memory_id,
            group_id=partition,
            content=text,
        )
        if existing.records:
            return "exists"
        await graphiti.add_episode(
            name=memory_id,
            episode_body=text,
            source_description="ai-memory",
            reference_time=when,
            source=EpisodeType.text,
            group_id=partition,
            update_communities=False,
        )
        return "added"

    def episode_names(self) -> list[str]:
        """Distinct episodic names. Each name is the Qdrant id used at ingest."""
        found = self._call(self._episode_names(), _SEARCH_TIMEOUT_S)
        if not isinstance(found, list):
            return []
        return [name for name in found if isinstance(name, str) and name]

    async def _episode_names(self) -> list[str]:
        graphiti = self._graphiti
        if graphiti is None:
            return []
        result = await graphiti.driver.execute_query(
            """
            MATCH (e:Episodic)
            WHERE e.name IS NOT NULL AND e.name <> ''
            RETURN DISTINCT e.name AS name
            """
        )
        names: list[str] = []
        for record in result.records:
            try:
                raw = record["name"]
            except Exception:
                raw = ""
            name = str(raw or "").strip()
            if name:
                names.append(name)
        return names


def _chunked_embedder_type() -> type:
    """Graphiti embedder that shares the process lane. Built on first use."""
    from graphiti_core.embedder.openai import OpenAIEmbedder

    class _ChunkedEmbedder(OpenAIEmbedder):
        """The embedding gateway rejects batches above ten inputs.

        ``create`` follows the caller copied onto this loop. ``create_batch``
        is extraction and always takes the background lane. The lock stops two
        coroutines on this loop from walking through the lane together.
        """

        def __init__(self, config: Any, client: Any = None) -> None:
            super().__init__(config=config, client=client)
            self._lane_lock = asyncio.Lock()

        async def create(self, input_data: Any) -> list[float]:
            async with self._lane_lock:
                with embed_lane.hold():
                    return await super().create(input_data)

        async def create_batch(self, input_data_list: list[str]) -> list[list[float]]:
            if not input_data_list:
                return []
            rows: list[list[float]] = []
            for start in range(0, len(input_data_list), _EMBED_BATCH):
                chunk = input_data_list[start : start + _EMBED_BATCH]
                async with self._lane_lock:
                    with embed_lane.hold("background"):
                        rows.extend(await super().create_batch(chunk))
            return rows

    return _ChunkedEmbedder


_CLIENT = _GraphitiClient()


def open_search_pass() -> contextvars.Token[_PassSlot | None]:
    """Reuse one edge search for the entity channel and `related` on this thread."""
    return _SEARCH_PASS.set({})


def close_search_pass(token: contextvars.Token[_PassSlot | None]) -> None:
    _SEARCH_PASS.reset(token)


def _pick(names: list[str], seeds: list[str], limit: int) -> list[tuple[str, float]]:
    """Drop seeds, keep first-seen order, stop at `limit` ids. Weights stay 1.0."""
    seed_set = {seed for seed in seeds if seed}
    found: list[tuple[str, float]] = []
    used: set[str] = set()
    for memory_id in names:
        if not memory_id or memory_id in seed_set or memory_id in used:
            continue
        used.add(memory_id)
        found.append((memory_id, 1.0))
        if len(found) >= limit:
            break
    return found


def related(
    user_ids: list[str],
    query: str,
    seeds: list[str],
    limit: int,
) -> tuple[list[tuple[str, float]], bool]:
    return _CLIENT.related(user_ids, query, seeds, limit)


def ingest(user_id: str, memory_id: str, text: str, when: datetime) -> bool:
    return _CLIENT.ingest(user_id, memory_id, text, when)


def ingest_status(user_id: str, memory_id: str, text: str, when: datetime) -> str:
    return _CLIENT.ingest_status(user_id, memory_id, text, when)


def episode_names() -> list[str]:
    """Episodic names while Graphiti is on. Empty when it is off."""
    if not enabled():
        return []
    return _CLIENT.episode_names()
