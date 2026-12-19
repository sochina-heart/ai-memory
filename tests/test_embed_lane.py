"""嵌入车道的互斥、优先级与落点。

不连真嵌入服务，不连 Neo4j，不读仓库 ``data/``。假嵌入停在进程里，不打开
18484。前台优先级用线程和 ``embed_lane.use_background()`` 区分，不启整段抽取。
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from app import (
    ai_memory_background as bg,
)
from app import (
    ai_memory_mcp,
    ai_memory_write,
    embed_lane,
    graphiti_memory,
    store,
)
from app import (
    ai_memory_runtime as rt,
)
from app import (
    distill_queue as dq,
)
from tests.marks import test_user as _test_user

_WHEN = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
_LOG = "ai-memory-mcp"


@pytest.fixture(autouse=True)
def clean_lane():
    """每条用例从空闲车道、前台上下文开始，收尾还原全局状态。"""
    saved = (embed_lane._owner, embed_lane._depth, embed_lane._foreground_waiters)
    embed_lane._owner = None
    embed_lane._depth = 0
    embed_lane._foreground_waiters = 0
    token = embed_lane._LANE.set("foreground")
    yield
    embed_lane._LANE.reset(token)
    embed_lane._owner, embed_lane._depth, embed_lane._foreground_waiters = saved


def _thread_result(fn: Callable[[], Any], *, timeout: float = 3.0) -> Any:
    """在独立线程里跑完 fn；车道泄漏会让 join 超时，当场暴露死锁。"""
    box: dict[str, Any] = {}

    def wrapped() -> None:
        try:
            box["value"] = fn()
        except BaseException as exc:  # noqa: BLE001 - 测试里原样抛回主线程
            box["error"] = exc

    thread = threading.Thread(target=wrapped, daemon=True)
    thread.start()
    thread.join(timeout)
    assert not thread.is_alive(), "线程未在超时内结束，车道可能没有释放"
    if "error" in box:
        raise box["error"]
    return box.get("value")


def _embed_lines(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        record.getMessage()
        for record in caplog.records
        if "embed lane=" in record.getMessage()
    ]


class _FakeEmbedder(store.OpenAICompatEmbedder):
    """只把 HTTP 那一下换成进程内回调，车道/批次逻辑仍是生产代码。"""

    def __init__(
        self,
        *,
        batch_hook: Callable[[int, list[str]], Any] | None = None,
        request_hook: Callable[[int, str], Any] | None = None,
        fail_batch: bool = False,
    ) -> None:
        super().__init__(
            base_url="http://127.0.0.1:9", api_key="k", model="m", dims=4
        )
        self.batch_hook = batch_hook
        self.request_hook = request_hook
        self.fail_batch = fail_batch
        self.batch_calls = 0
        self.request_calls = 0

    def _embed_batch(self, texts: Any) -> list[list[float]]:
        self.batch_calls += 1
        if self.batch_hook:
            self.batch_hook(self.batch_calls, list(texts))
        if self.fail_batch:
            raise RuntimeError("batch down")
        return [[0.1] * 4 for _ in texts]

    def _embed_request(self, text: str) -> list[float]:
        self.request_calls += 1
        if self.request_hook:
            self.request_hook(self.request_calls, text)
        return [0.1] * 4


class _FakeEmbeddings:
    def __init__(self, hook: Callable[[int, Any], Any] | None = None) -> None:
        self.hook = hook
        self.calls = 0

    async def create(self, *, input: Any, model: str) -> Any:  # noqa: A002 - Graphiti 的参数名
        del model
        self.calls += 1
        if self.hook:
            await self.hook(self.calls, input)
        texts = input if isinstance(input, list) else [input]
        return SimpleNamespace(data=[SimpleNamespace(embedding=[0.1] * 4) for _ in texts])


def _chunked(
    hook: Callable[[int, Any], Any] | None = None,
) -> Any:
    """造一个走假 embeddings.create 的 _ChunkedEmbedder，不建真实客户端。"""
    cls = graphiti_memory._chunked_embedder_type()
    config = SimpleNamespace(
        embedding_model="m", embedding_dim=4, api_key="k", base_url="http://127.0.0.1:9"
    )
    client = SimpleNamespace(embeddings=_FakeEmbeddings(hook))
    return cls(config=config, client=client)


# --- 1. 同一时刻只有一个调用在车道里 ---------------------------------------


def test_only_one_call_is_in_the_lane_at_a_time() -> None:
    trace: list[tuple[str, str, float]] = []
    bg_started = threading.Event()

    def background() -> None:
        with embed_lane.hold("background"):
            trace.append(("bg", "in", time.monotonic()))
            bg_started.set()
            time.sleep(0.15)
            trace.append(("bg", "out", time.monotonic()))

    thread = threading.Thread(target=background, daemon=True)
    thread.start()
    assert bg_started.wait(2.0)

    with embed_lane.hold("foreground"):
        trace.append(("fg", "in", time.monotonic()))
        time.sleep(0.05)
        trace.append(("fg", "out", time.monotonic()))

    thread.join(2.0)
    assert not thread.is_alive()
    assert [name for name, _, _ in trace] == ["bg", "bg", "fg", "fg"]
    bg_out = next(t for n, p, t in trace if n == "bg" and p == "out")
    fg_in = next(t for n, p, t in trace if n == "fg" and p == "in")
    assert bg_out <= fg_in, "两段睡眠不能重叠"


# --- 2. 前台插到等待中的后台之前 -------------------------------------------


def test_foreground_cuts_in_front_of_a_waiting_background() -> None:
    trace: list[tuple[str, str, float]] = []
    bg1_started = threading.Event()
    bg2_waiting = threading.Event()

    def bg1() -> None:
        with embed_lane.hold("background"):
            trace.append(("bg1", "in", time.monotonic()))
            bg1_started.set()
            time.sleep(0.2)
            trace.append(("bg1", "out", time.monotonic()))

    def bg2() -> None:
        bg2_waiting.set()
        with embed_lane.hold("background"):
            trace.append(("bg2", "in", time.monotonic()))

    first = threading.Thread(target=bg1, daemon=True)
    first.start()
    assert bg1_started.wait(2.0)
    second = threading.Thread(target=bg2, daemon=True)
    second.start()
    assert bg2_waiting.wait(2.0)
    time.sleep(0.05)  # 让第二个后台真的停在条件变量上

    with embed_lane.hold("foreground"):
        trace.append(("fg", "in", time.monotonic()))

    first.join(2.0)
    second.join(2.0)
    assert not first.is_alive() and not second.is_alive()
    enters = [name for name, phase, _ in trace if phase == "in"]
    assert enters == ["bg1", "fg", "bg2"], "前台应插到已等待的后台之前"
    bg_in = next(t for n, p, t in trace if n == "bg1" and p == "in")
    bg_out = next(t for n, p, t in trace if n == "bg1" and p == "out")
    assert bg_out - bg_in >= 0.15, "正在飞的后台调用要跑完，不中途打断"


# --- 3. 前台抛错后车道放开 -------------------------------------------------


def test_a_failed_foreground_call_releases_the_lane() -> None:
    with pytest.raises(RuntimeError, match="boom"):
        with embed_lane.hold("foreground"):
            raise RuntimeError("boom")

    entered = threading.Event()

    def next_call() -> None:
        with embed_lane.hold("foreground"):
            entered.set()

    _thread_result(next_call)
    assert entered.is_set()


# --- 4. 同线程重入、embed_many 批次与逐条回退 ------------------------------


def test_nested_hold_on_one_thread_does_not_deadlock() -> None:
    depths: list[int] = []

    def nested() -> None:
        with embed_lane.hold("foreground"):
            depths.append(embed_lane._depth)
            with embed_lane.hold("foreground"):
                depths.append(embed_lane._depth)
                assert embed_lane._owner == threading.get_ident()
            depths.append(embed_lane._depth)
        depths.append(embed_lane._depth)

    _thread_result(nested)
    assert depths == [1, 2, 1, 0]


def test_embed_many_releases_the_lane_between_chunks() -> None:
    chunk1_started = threading.Event()
    second_chunk_started = threading.Event()
    fg_acquired = threading.Event()
    trace: list[tuple[str, float]] = []

    def batch_hook(number: int, _texts: list[str]) -> None:
        if number == 1:
            chunk1_started.set()
        else:
            second_chunk_started.set()
            trace.append(("chunk2", time.monotonic()))
        time.sleep(0.1)

    embedder = _FakeEmbedder(batch_hook=batch_hook)

    def run_many() -> None:
        embed_lane.use_background()
        assert len(embedder.embed_many([f"t{i}" for i in range(33)], "add")) == 33

    thread = threading.Thread(target=run_many, daemon=True)
    thread.start()
    assert chunk1_started.wait(2.0)

    with embed_lane.hold("foreground"):
        fg_acquired.set()
        trace.append(("fg", time.monotonic()))
        time.sleep(0.05)

    thread.join(3.0)
    assert not thread.is_alive()
    assert fg_acquired.is_set() and second_chunk_started.is_set()
    fg_at = next(t for n, t in trace if n == "fg")
    chunk2_at = next(t for n, t in trace if n == "chunk2")
    assert fg_at < chunk2_at, "前台应在第二批之前拿到车道"


def test_a_failed_batch_falls_back_to_one_lane_hold_per_text() -> None:
    depths: list[int] = []
    embedder = _FakeEmbedder(
        fail_batch=True,
        request_hook=lambda _number, _text: depths.append(embed_lane._depth),
    )

    vectors = embedder.embed_many(["a", "b"], "add")

    assert len(vectors) == 2
    assert embedder.request_calls == 2
    assert depths == [1, 1], "逐条嵌入时每条各自占一次车道"
    assert embed_lane._owner is None


def test_embed_many_with_no_text_does_not_enter_the_lane(caplog: pytest.LogCaptureFixture) -> None:
    embedder = _FakeEmbedder()
    with caplog.at_level(logging.INFO, logger=_LOG):
        assert embedder.embed_many([], "add") == []
    assert _embed_lines(caplog) == []
    assert embedder.batch_calls == 0 and embedder.request_calls == 0


# --- 5. 日志记录车道、等待与耗时，不写正文 ---------------------------------


def test_embed_logs_lane_and_timings_without_the_body(caplog: pytest.LogCaptureFixture) -> None:
    embedder = _FakeEmbedder(request_hook=lambda _number, _text: time.sleep(0.01))

    with caplog.at_level(logging.INFO, logger=_LOG):
        embedder.embed("SECRET BODY TEXT")
    lines = _embed_lines(caplog)
    assert lines and "lane=foreground" in lines[0]
    assert "wait_ms=" in lines[0] and "call_ms=" in lines[0]
    assert "SECRET BODY TEXT" not in caplog.text

    caplog.clear()

    def background_embed() -> None:
        embed_lane.use_background()
        embedder.embed("SECRET BODY TEXT")

    with caplog.at_level(logging.INFO, logger=_LOG):
        _thread_result(background_embed)
    lines = _embed_lines(caplog)
    assert lines and "lane=background" in lines[0]
    assert "SECRET BODY TEXT" not in caplog.text


# --- 6. Graphiti 的分批与单条嵌入 ------------------------------------------


def test_graphiti_create_batch_with_no_input_does_not_enter_the_lane(
    caplog: pytest.LogCaptureFixture,
) -> None:
    embedder = _chunked()
    with caplog.at_level(logging.INFO, logger=_LOG):
        assert asyncio.run(embedder.create_batch([])) == []
    assert _embed_lines(caplog) == []
    assert embedder.client.embeddings.calls == 0


def test_graphiti_create_batch_holds_background_lane_per_chunk(
    caplog: pytest.LogCaptureFixture,
) -> None:
    embedder = _chunked()
    with caplog.at_level(logging.INFO, logger=_LOG):
        assert len(asyncio.run(embedder.create_batch([f"t{i}" for i in range(12)]))) == 12
    lines = _embed_lines(caplog)
    assert len(lines) == 2, "每小批各自占一次车道"
    assert all("lane=background" in line for line in lines)
    assert embed_lane._owner is None, "车道不包住后续的大模型调用"


def test_graphiti_create_follows_the_caller_lane(caplog: pytest.LogCaptureFixture) -> None:
    embedder = _chunked()
    with caplog.at_level(logging.INFO, logger=_LOG):
        assert asyncio.run(embedder.create("hello")) == [0.1] * 4
    lines = _embed_lines(caplog)
    assert lines and "lane=foreground" in lines[0]


def test_graphiti_create_is_background_after_use_background(
    caplog: pytest.LogCaptureFixture,
) -> None:
    embedder = _chunked()

    def consume() -> None:
        embed_lane.use_background()
        assert asyncio.run(embedder.create("hello")) == [0.1] * 4

    with caplog.at_level(logging.INFO, logger=_LOG):
        _thread_result(consume)
    lines = _embed_lines(caplog)
    assert lines and "lane=background" in lines[0]


def test_concurrent_creates_on_one_loop_do_not_overlap() -> None:
    inside = 0
    max_inside = 0

    async def hook(_number: int, _text: Any) -> None:
        nonlocal inside, max_inside
        inside += 1
        max_inside = max(max_inside, inside)
        await asyncio.sleep(0.05)
        inside -= 1

    embedder = _chunked(hook)

    async def main() -> Any:
        return await asyncio.gather(embedder.create("a"), embedder.create("b"))

    results = asyncio.run(main())
    assert len(results) == 2
    assert max_inside == 1, "同一循环上的 create 不能叠着打出去"


def test_create_runs_on_the_graphiti_loop_with_the_callers_lane() -> None:
    loop = asyncio.new_event_loop()
    started = threading.Event()

    def serve() -> None:
        asyncio.set_event_loop(loop)
        loop.call_soon(started.set)
        loop.run_forever()

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    assert started.wait(2.0), "事件循环没有起来"

    loop_ids: list[int] = []
    lanes: list[str] = []

    async def hook(_number: int, _text: Any) -> None:
        loop_ids.append(threading.get_ident())
        lanes.append(embed_lane.current())

    embedder = _chunked(hook)
    client = graphiti_memory._GraphitiClient()
    client._graphiti = object()
    client._loop = loop

    async def create() -> Any:
        return await embedder.create("hello")

    try:
        assert client._call(create(), 2.0) == [0.1] * 4
        assert loop_ids[0] == thread.ident
        assert lanes[0] == "foreground"

        def consume() -> Any:
            embed_lane.use_background()
            return client._call(create(), 2.0)

        assert _thread_result(consume) == [0.1] * 4
        assert loop_ids[1] == thread.ident
        assert lanes[1] == "background"
    finally:
        loop.call_soon_threadsafe(loop.stop)
        thread.join(2.0)
        assert not thread.is_alive()
        loop.close()


# --- 7. 循环在取下一条任务前让路 -------------------------------------------


def test_pause_for_foreground_waits_then_stops(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(embed_lane, "_foreground_waiters", 1)
    stop = threading.Event()
    result: dict[str, bool] = {}

    def run() -> None:
        result["value"] = embed_lane.pause_for_foreground(stop, interval=0.01)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    time.sleep(0.05)
    assert thread.is_alive(), "前台有人等嵌入时循环应停在原地"
    stop.set()
    thread.join(2.0)
    assert not thread.is_alive()
    assert result["value"] is True


def test_pause_for_foreground_returns_immediately_when_idle() -> None:
    assert embed_lane.pause_for_foreground(threading.Event(), interval=0.01) is False


class _FastDistillQueue(dq.MemoryDistillQueue):
    """消费线程正常会在空队列上阻塞 20 秒，收尾会被拖住。"""

    def get(self, timeout: float) -> tuple[str, str] | None:
        return super().get(0.02)


def _distill_fixture(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[threading.Event, _FastDistillQueue, list[Any]]:
    stop = threading.Event()
    queue = _FastDistillQueue(4)
    batches: list[Any] = []
    monkeypatch.setattr(rt, "_DISTILL_STOP", stop)
    monkeypatch.setattr(rt, "_DISTILL_QUEUE", queue)
    monkeypatch.setattr(rt, "REVIEW_TTL_HOURS", 0)
    monkeypatch.setattr(rt, "TRIAGE", False)
    monkeypatch.setattr(rt, "DISTILL_BATCH", 1)
    monkeypatch.setattr(bg, "_run_due_maintenance", lambda **_kw: (0.0, 0.0, 0.0, 0.0, False))
    monkeypatch.setattr(bg, "_run_distill_batch", lambda batch: batches.append(list(batch)))
    return stop, queue, batches


def test_distill_loop_waits_while_a_foreground_embed_is_queued(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stop, queue, batches = _distill_fixture(monkeypatch)
    fg = {"waiting": True}
    monkeypatch.setattr(embed_lane, "foreground_waiting", lambda: fg["waiting"])
    queue.put(_test_user("alice"), "m1")

    thread = threading.Thread(target=bg._distill_loop, daemon=True)
    thread.start()
    time.sleep(0.1)
    assert batches == [], "前台排队时不应取下一条 distill 任务"

    fg["waiting"] = False
    deadline = time.monotonic() + 2.0
    while not batches and time.monotonic() < deadline:
        time.sleep(0.01)
    assert batches == [[(_test_user("alice"), "m1")]]

    stop.set()
    thread.join(2.0)
    assert not thread.is_alive()


class _OneShotGraphitiQueue(_FastDistillQueue):
    """取出一条任务时把车道标记为「前台有人等」，用于测停止时不记失败。"""

    def __init__(self, on_take: Callable[[], None]) -> None:
        super().__init__(4)
        self.on_take = on_take
        self.taken = False

    def get(self, timeout: float) -> tuple[str, str] | None:
        if not self.taken:
            self.taken = True
            self.on_take()
            return (_test_user("alice"), "payload")
        return super().get(0.02)


def _graphiti_fixture(
    monkeypatch: pytest.MonkeyPatch, queue: dq.DistillQueue, consumed: list[Any]
) -> threading.Event:
    stop = threading.Event()
    monkeypatch.setattr(rt, "_GRAPHITI_STOP", stop)
    monkeypatch.setattr(rt, "_GRAPHITI_QUEUE", queue)
    monkeypatch.setattr(
        rt,
        "_GRAPHITI_STATS",
        {"submitted": 0, "added": 0, "exists": 0, "failed": 0, "dropped": 0},
    )
    monkeypatch.setattr(bg, "_recover_graphiti_inflight", lambda: None)
    monkeypatch.setattr(bg, "_remember_graphiti_inflight", lambda *_a, **_k: None)
    monkeypatch.setattr(bg, "_forget_graphiti_inflight", lambda *_a, **_k: None)
    monkeypatch.setattr(
        bg,
        "_unpack_graphiti",
        lambda _payload: ("ep", "anchor", "text", _WHEN, 0.0),
    )
    monkeypatch.setattr(
        bg, "_consume_graphiti_task", lambda user_id, payload, pending: consumed.append(user_id)
    )
    return stop


def test_graphiti_loop_waits_while_a_foreground_embed_is_queued(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fg = {"waiting": True}
    monkeypatch.setattr(embed_lane, "foreground_waiting", lambda: fg["waiting"])
    queue = _FastDistillQueue(4)
    consumed: list[Any] = []
    stop = _graphiti_fixture(monkeypatch, queue, consumed)
    queue.put(_test_user("alice"), "payload")

    thread = threading.Thread(target=bg._graphiti_loop, daemon=True)
    thread.start()
    time.sleep(0.1)
    assert consumed == [], "前台排队时不应取下一条 Graphiti 任务"

    fg["waiting"] = False
    deadline = time.monotonic() + 2.0
    while not consumed and time.monotonic() < deadline:
        time.sleep(0.01)
    assert len(consumed) == 1

    stop.set()
    thread.join(2.0)
    assert not thread.is_alive()


def test_stop_does_not_count_an_already_taken_graphiti_task_as_failed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fg = {"waiting": False}
    monkeypatch.setattr(embed_lane, "foreground_waiting", lambda: fg["waiting"])
    queue = _OneShotGraphitiQueue(on_take=lambda: fg.__setitem__("waiting", True))
    consumed: list[Any] = []
    stop = _graphiti_fixture(monkeypatch, queue, consumed)

    thread = threading.Thread(target=bg._graphiti_loop, daemon=True)
    thread.start()
    deadline = time.monotonic() + 2.0
    while not queue.taken and time.monotonic() < deadline:
        time.sleep(0.01)
    assert queue.taken, "任务应该已经被取出"
    stop.set()
    thread.join(2.0)

    assert not thread.is_alive()
    assert consumed == [], "停止后不应再消费已经取出的任务"
    assert rt._GRAPHITI_STATS["failed"] == 0, "已取出的任务不算失败次数"


# --- 8. 后台线程标后台，请求线程保持前台 -----------------------------------


def test_background_loops_mark_their_embeds(monkeypatch: pytest.MonkeyPatch) -> None:
    marked: list[str] = []
    monkeypatch.setattr(
        embed_lane, "use_background", lambda: marked.append(threading.current_thread().name)
    )

    distill = threading.Event()
    monkeypatch.setattr(rt, "_DISTILL_STOP", distill)
    distill.set()
    _thread_result(bg._distill_loop)
    assert marked == ["Thread-None"] or marked, "distill 循环开头要标后台"

    graphiti = threading.Event()
    monkeypatch.setattr(rt, "_GRAPHITI_STOP", graphiti)
    monkeypatch.setattr(bg, "_recover_graphiti_inflight", lambda: None)
    graphiti.set()
    _thread_result(bg._graphiti_loop)

    monkeypatch.setattr(rt, "_DOC_INGEST_ASYNC", False)
    doc_ingest = threading.Event()
    monkeypatch.setattr(rt, "_DOC_INGEST_STOP", doc_ingest)
    doc_ingest.set()
    _thread_result(bg._doc_ingest_loop)

    summary = threading.Event()
    monkeypatch.setattr(rt, "_SUMMARY_STOP", summary)
    monkeypatch.setattr(rt, "DAILY_SUMMARY", False)
    monkeypatch.setattr(bg, "_summary_reset", lambda: None)
    summary.set()
    _thread_result(bg._daily_summary_loop)

    assert len(marked) == 4, "distill / Graphiti / 文档入库 / 日终总结都走后台"
    assert "main" not in marked


def test_request_paths_embed_on_the_foreground_lane(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    lanes: list[str] = []
    original = world.memory.embedding_model.embed

    def recording(text: str, action: str) -> list[float]:
        lanes.append(embed_lane.current())
        return original(text, action)

    monkeypatch.setattr(world.memory.embedding_model, "embed", recording)
    rt.EMBED_CACHE.clear()
    world.add("p1", "qdrant listens on 6333")

    ai_memory_mcp.memory_add("redis keeps the queue")
    ai_memory_mcp.memory_update("p1", text="qdrant listens on 6334")
    ai_memory_mcp.memory_search("qdrant", mode="semantic")
    ai_memory_mcp.memory_reflect(
        trajectory="started qdrant twice",
        outcome="address already in use",
        success=False,
    )

    assert lanes, "这些请求路径都要真的嵌一次"
    assert set(lanes) == {"foreground"}, "请求线程的嵌入仍走前台"


# --- 9. 完全相同的文本在嵌入之前返回 ---------------------------------------


def test_identical_query_text_skips_the_embed_and_the_lane(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []
    monkeypatch.setattr(
        world.memory.embedding_model,
        "embed",
        lambda text, _action: (calls.append(text), [0.01] * rt.EMBED_DIMS)[1],
    )
    rt.EMBED_CACHE.clear()

    first = rt._embed_query("same text")
    second = rt._embed_query("same text")

    assert first == second
    assert calls == ["same text"], "第二次直接从缓存返回，不进车道"


def test_identical_write_text_skips_the_embed_and_the_lane(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []
    monkeypatch.setattr(
        world.memory.embedding_model,
        "embed",
        lambda text, _action: (calls.append(text), [0.01] * rt.EMBED_DIMS)[1],
    )
    cache = rt.EMBED_CACHE
    cache.clear()

    first = ai_memory_write._embed_cached(["same text"], cache)
    second = ai_memory_write._embed_cached(["same text"], cache)

    assert first == second
    assert calls == ["same text"], "命中缓存的文本不再打嵌入服务"
