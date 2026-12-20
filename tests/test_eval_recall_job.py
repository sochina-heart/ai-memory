"""召回测评任务：时钟、手动动作、页面数据和设置页契约。

造题与跑分都是假的：脚本模块直接挂在 `app.eval_recall._CLI` 上，不执行
scripts/eval-recall.py 的正文，不连 Qdrant、嵌入或对话模型。目录用
`AI_MEMORY_EVAL_DIR` 指到 tmp_path，运行记录写临时 sqlite，仓库 data/ 不碰。
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import threading
import time
from collections.abc import Callable, Iterator
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from app import ai_memory_runtime as rt
from app import (
    dashboard,
    eval_archive,
    eval_feedback,
    eval_recall,
    schedule_plan,
    schedule_state,
    secret_store,
    sqlite_store,
)
from app.activity import ActivityLog

ROOT = Path(__file__).resolve().parents[1]

# 题面正文和命中明细都只该留在磁盘上。
QUESTION_TEXT = "这条题面正文只该留在磁盘上 kx01zq"
HIT_TEXT = "这条命中正文也不该出现在页面数据里 kz02zk"


def _write_questions(path: Path, *, items: int = 1, overlap: int = 1) -> None:
    """一份像真的题面：带正文、弃答集和造题模型。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    body = {
        "generated_at": "2026-12-18T20:00:00+08:00",
        "git": "test-rev",
        "collection": "ai-memory-v4",
        "points": 120,
        "seed": 20261212,
        "limit": 200,
        "embed_model": "embed-x",
        "llm_model": "writer-model",
        "llm_profile": "writer",
        "overlap_violations": overlap,
        "items": [
            {"id": f"m{index}", "question": QUESTION_TEXT, "project": "project-a"}
            for index in range(items)
        ],
        "abstain": ["库里没有的主题 kz03vv"],
    }
    path.write_text(json.dumps(body, ensure_ascii=False), encoding="utf-8")


def _write_report(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    body = {
        "ran_at": "2026-12-18T21:00:00+08:00",
        "git": "test-rev",
        "questions_file": str(eval_recall.questions_path()),
        "collection": "ai-memory-v4",
        "points_live": 321,
        "embed_model": "embed-x",
        "llm_model": "writer-model",
        "mode": "hybrid",
        "limit": 5,
        "queries": 4,
        "answered": 4,
        "recall_at_5": 0.75,
        "top1": 0.5,
        "misses": 1,
        "median_ms": 12.5,
        "p99_ms": 40.0,
        "abstain_queries": 2,
        "abstain_empty": 2,
        "abstain_failed": 0,
        "overlap_violations": 1,
        "results": [{"id": "m1", "question": HIT_TEXT, "rank": 1}],
    }
    path.write_text(json.dumps(body, ensure_ascii=False), encoding="utf-8")


class _FakeCli:
    """scripts/eval-recall.py 的替身。默认只落盘，返回 0。"""

    def __init__(self) -> None:
        self.generated: list[tuple[int, int, Path]] = []
        self.scored: list[tuple[Path, Path, int, str]] = []
        self.on_generate: Callable[[int, int, Path], int] | None = None
        self.on_run: Callable[[Path, Path, int, str], int] | None = None

    def generate(self, limit: int, seed: int, out: Path) -> int:
        out = Path(out)
        self.generated.append((limit, seed, out))
        if self.on_generate is not None:
            return self.on_generate(limit, seed, out)
        _write_questions(out)
        return 0

    def run(self, questions: Path, report: Path, limit: int, mode: str) -> int:
        questions, report = Path(questions), Path(report)
        self.scored.append((questions, report, limit, mode))
        if self.on_run is not None:
            return self.on_run(questions, report, limit, mode)
        _write_report(report)
        return 0


def _explode(*_args: Any, **_kwargs: Any) -> int:
    raise AssertionError("这条路径不该调用脚本")


def _join(timeout: float = 10.0) -> None:
    """后台线程在断言之前必须结束。"""
    thread = eval_recall._THREAD
    assert thread is not None
    thread.join(timeout)
    assert not thread.is_alive(), "后台测评线程没有在超时前结束"


def _rows() -> list[dict[str, Any]]:
    return schedule_state.snapshot()["eval_recall"]


def _state_path() -> Path:
    return eval_recall._state_path()


def _write_state(stamp: str) -> None:
    _state_path().parent.mkdir(parents=True, exist_ok=True)
    _state_path().write_text(
        json.dumps({"last_finished": stamp}, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )


def _last_finished() -> str:
    path = _state_path()
    if not path.is_file():
        return ""
    body = json.loads(path.read_text(encoding="utf-8"))
    return str(body.get("last_finished") or "")


def _ago(*, hours: float = 0, seconds: float = 0) -> str:
    moment = datetime.now().astimezone() - timedelta(hours=hours, seconds=seconds)
    return moment.isoformat(timespec="seconds")


@pytest.fixture()
def cli(monkeypatch: pytest.MonkeyPatch) -> _FakeCli:
    """加载器返回假脚本，真实正文不执行。"""
    fake = _FakeCli()
    monkeypatch.setattr(eval_recall, "_CLI", fake)
    return fake


@pytest.fixture(autouse=True)
def sandbox(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """临时题面目录和临时运行记录库，并把模块全局量还原。"""
    monkeypatch.setenv("AI_MEMORY_EVAL_DIR", str(tmp_path))
    monkeypatch.setattr(rt, "BACKUP_HISTORY_DB", tmp_path / "history.sqlite")
    monkeypatch.setattr(eval_recall, "_BUSY", False)
    monkeypatch.setattr(eval_recall, "_PHASE", "idle")
    monkeypatch.setattr(eval_recall, "_THREAD", None)
    yield
    thread = eval_recall._THREAD
    if thread is not None:
        thread.join(10.0)
    with eval_recall._LOCK:
        eval_recall._BUSY = False
        eval_recall._PHASE = "idle"


def _journal(tmp_path: Path) -> ActivityLog:
    return ActivityLog(tmp_path, enabled=False)


def test_maybe_due_is_silent_when_the_switch_is_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cli: _FakeCli
) -> None:
    """EVAL_RECALL 为假时不读题面、不调用脚本，也不记运行记录。"""
    monkeypatch.setattr(rt, "EVAL_RECALL", False)
    cli.on_generate = _explode
    cli.on_run = _explode
    assert eval_recall.directory() == tmp_path

    eval_recall.maybe_due()

    assert cli.generated == []
    assert cli.scored == []
    assert _rows() == []
    assert not _state_path().exists()


def test_maybe_due_waits_out_the_interval(
    monkeypatch: pytest.MonkeyPatch, cli: _FakeCli
) -> None:
    """开关开着但 last_finished 还在间隔内，时钟什么都不做。"""
    monkeypatch.setattr(rt, "EVAL_RECALL", True)
    monkeypatch.setattr(rt, "EVAL_RECALL_INTERVAL", 86400)
    cli.on_generate = _explode
    cli.on_run = _explode
    stamp = _ago(seconds=60)
    _write_state(stamp)

    eval_recall.maybe_due()

    assert cli.generated == []
    assert cli.scored == []
    assert _rows() == []
    assert _last_finished() == stamp


def test_maybe_due_without_questions_records_once_per_interval(
    monkeypatch: pytest.MonkeyPatch, cli: _FakeCli
) -> None:
    """到点却没有题面：记一笔，同一间隔内不记第二笔，也不造题。"""
    monkeypatch.setattr(rt, "EVAL_RECALL", True)
    monkeypatch.setattr(rt, "EVAL_RECALL_INTERVAL", 3600)
    cli.on_generate = _explode
    cli.on_run = _explode
    assert not eval_recall.questions_path().exists()

    eval_recall.maybe_due()
    rows = _rows()
    assert len(rows) == 1
    assert rows[0]["ok"] is False
    assert rows[0]["text"] == "还没有题面，先造题"
    assert _last_finished() != ""

    eval_recall.maybe_due()
    assert len(_rows()) == 1, "同一间隔内不该记第二笔"
    assert cli.generated == []
    assert cli.scored == []

    # 过了间隔再问一次，才记新的一笔。
    _write_state(_ago(hours=2))
    eval_recall.maybe_due()
    assert len(_rows()) == 2
    assert cli.generated == []
    assert cli.scored == []


def test_maybe_due_with_questions_only_starts_the_scorer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cli: _FakeCli
) -> None:
    """题面存在时只启动 run，不重新造题。"""
    monkeypatch.setattr(rt, "EVAL_RECALL", True)
    monkeypatch.setattr(rt, "EVAL_RECALL_INTERVAL", 86400)
    _write_questions(eval_recall.questions_path())

    eval_recall.maybe_due()
    _join()

    assert cli.generated == []
    assert cli.scored == [
        (tmp_path / "eval-questions.json", tmp_path / "eval-recall-report.json", 5, "hybrid")
    ]
    assert _last_finished() != ""
    assert len(_rows()) == 1
    assert _rows()[0]["ok"] is True


def test_start_run_without_questions_is_refused_and_records_one_row(
    monkeypatch: pytest.MonkeyPatch, cli: _FakeCli
) -> None:
    """手动测评没有题面：返回假，记一笔，不推后 last_finished。"""
    stamp = _ago(seconds=30)
    _write_state(stamp)
    cli.on_run = _explode
    cli.on_generate = _explode

    result = eval_recall.start("run")

    assert result == {"ok": False, "error": "还没有题面，先造题"}
    assert cli.scored == []
    assert _last_finished() == stamp
    rows = _rows()
    assert len(rows) == 1
    assert rows[0]["text"] == "还没有题面，先造题"
    assert rows[0]["ok"] is False


def test_second_start_while_busy_is_refused(
    monkeypatch: pytest.MonkeyPatch, cli: _FakeCli
) -> None:
    """已有线程在跑时，run 和 generate 都返回「测评进行中」，不另起线程。"""
    _write_questions(eval_recall.questions_path())
    entered, release = threading.Event(), threading.Event()

    def slow_run(questions: Path, report: Path, limit: int, mode: str) -> int:
        entered.set()
        assert release.wait(10), "测试没有放行后台线程"
        _write_report(report)
        return 0

    cli.on_run = slow_run
    try:
        first = eval_recall.start("run")
        assert first["ok"] is True
        assert entered.wait(5)
        thread = eval_recall._THREAD

        assert eval_recall.start("run") == {"ok": False, "error": "测评进行中"}
        assert eval_recall.start("generate") == {"ok": False, "error": "测评进行中"}
        assert eval_recall._THREAD is thread, "忙时不该换线程"
        assert cli.generated == []
    finally:
        release.set()
        _join()
    assert cli.scored == [
        (eval_recall.questions_path(), eval_recall.report_path(), 5, "hybrid")
    ]


def test_start_returns_before_the_background_pass_finishes(
    monkeypatch: pytest.MonkeyPatch, cli: _FakeCli
) -> None:
    """start 立刻返回，真正的造题发生在后台线程里。"""
    monkeypatch.setattr(rt, "EVAL_RECALL_QUESTIONS", 37)
    entered, release = threading.Event(), threading.Event()

    def slow_generate(limit: int, seed: int, out: Path) -> int:
        entered.set()
        assert release.wait(10), "测试没有放行后台线程"
        _write_questions(out)
        return 0

    cli.on_generate = slow_generate
    try:
        started = eval_recall.start("generate")
        assert started == {"ok": True, "text": "造题已开始"}
        assert entered.wait(5)
        # 造题还没结束，start 已经返回了。
        assert not release.is_set()
        assert eval_recall._THREAD is not None
        assert eval_recall._THREAD.is_alive()
        assert not eval_recall.questions_path().exists()
    finally:
        release.set()
        _join()
    assert eval_recall.questions_path().is_file()


def test_generate_uses_the_saved_count_seed_and_output_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cli: _FakeCli
) -> None:
    """手动造题：条数取 EVAL_RECALL_QUESTIONS，种子固定，输出在测评目录。"""
    monkeypatch.setattr(rt, "EVAL_RECALL_QUESTIONS", 37)

    result = eval_recall.start("generate")
    assert result["ok"] is True
    _join()

    assert cli.generated == [(37, 20261212, tmp_path / "eval-questions.json")]
    assert cli.scored == []
    rows = _rows()
    assert len(rows) == 1
    assert rows[0]["ok"] is True
    assert "造题 1 条" in rows[0]["text"]
    assert rows[0]["stats"] == {"count": 1, "overlap_violations": 1}


def test_run_uses_the_saved_questions_and_fixed_limit_and_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cli: _FakeCli
) -> None:
    """手动测评：题面、报告、limit 5 和 hybrid 都是固定的。"""
    _write_questions(eval_recall.questions_path())

    result = eval_recall.start("run")
    assert result == {"ok": True, "text": "测评已开始"}
    _join()

    assert cli.scored == [
        (tmp_path / "eval-questions.json", tmp_path / "eval-recall-report.json", 5, "hybrid")
    ]
    assert cli.generated == []


def test_only_the_score_updates_last_finished(
    monkeypatch: pytest.MonkeyPatch, cli: _FakeCli
) -> None:
    """跑分结束才推后 last_finished，造题结束不推。"""
    monkeypatch.setattr(rt, "EVAL_RECALL_QUESTIONS", 20)

    assert eval_recall.start("generate")["ok"] is True
    _join()
    assert _last_finished() == "", "造题不该推后下一次时钟"
    assert _rows()[0]["ok"] is True

    eval_recall.start("run")
    _join()
    finished = _last_finished()
    assert finished != ""
    rows = _rows()
    assert rows[0]["ok"] is True
    assert rows[0]["text"] == "recall@5 0.750 · top1 0.500 · 未命中 1"
    assert rows[0]["stats"]["recall_at_5"] == 0.75


def test_a_failed_score_still_updates_last_finished(
    monkeypatch: pytest.MonkeyPatch, cli: _FakeCli
) -> None:
    """跑分失败也算这一轮结束，同样推后 last_finished。"""
    _write_questions(eval_recall.questions_path())
    cli.on_run = lambda questions, report, limit, mode: 1

    eval_recall.start("run")
    _join()

    assert _last_finished() != ""
    rows = _rows()
    assert len(rows) == 1
    assert rows[0]["ok"] is False
    assert rows[0]["text"] == "测评失败，详见日志"


def test_snapshot_and_get_leave_question_text_on_disk(tmp_path: Path) -> None:
    """页面数据只有题数、模型名和分数，没有 items、results 或题面正文。"""
    _write_questions(eval_recall.questions_path())
    _write_report(eval_recall.report_path())

    view = eval_recall.snapshot()

    assert view["running"] is False
    assert view["phase"] == "idle"
    assert view["questions"]["count"] == 1
    assert view["questions"]["llm_model"] == "writer-model"
    assert view["questions"]["overlap_violations"] == 1
    assert view["report"]["recall_at_5"] == 0.75
    assert view["report"]["top1"] == 0.5
    assert "items" not in view["questions"]
    assert "abstain" not in view["questions"]
    assert "results" not in view["report"]
    body = json.dumps(view, ensure_ascii=False)
    assert QUESTION_TEXT not in body
    assert HIT_TEXT not in body
    assert "库里没有的主题" not in body

    status, payload = dashboard.handle(
        "GET", "/dashboard/eval-recall", {}, None, journal=_journal(tmp_path)
    )
    assert status == 200
    assert payload["questions"]["count"] == 1
    assert payload["report"]["recall_at_5"] == 0.75
    assert "items" not in payload["questions"]
    assert "results" not in payload["report"]
    page_body = json.dumps(payload, ensure_ascii=False)
    assert QUESTION_TEXT not in page_body
    assert HIT_TEXT not in page_body


def test_post_rejects_an_unknown_action(tmp_path: Path) -> None:
    """POST 只接受 save、run、generate，别的动作是 400。"""
    status, payload = dashboard._eval_recall_post({"action": "nope"})
    assert status == 400
    assert payload["ok"] is False

    status, payload = dashboard.handle(
        "POST", "/dashboard/eval-recall", {}, {"action": "nope"}, journal=_journal(tmp_path)
    )
    assert status == 400
    assert payload["ok"] is False
    assert payload["error"] == "未知动作"


def test_post_is_409_while_a_pass_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cli: _FakeCli
) -> None:
    """进行中再 run 或 generate 是 409，正文里有「测评进行中」。"""
    _write_questions(eval_recall.questions_path())
    entered, release = threading.Event(), threading.Event()

    def slow_generate(limit: int, seed: int, out: Path) -> int:
        entered.set()
        assert release.wait(10), "测试没有放行后台线程"
        return 1

    cli.on_generate = slow_generate
    try:
        assert eval_recall.start("generate")["ok"] is True
        assert entered.wait(5)

        for action in ("run", "generate"):
            status, payload = dashboard._eval_recall_post({"action": action})
            assert status == 409
            assert payload["ok"] is False
            assert "测评进行中" in payload["error"]

        status, payload = dashboard.handle(
            "POST", "/dashboard/eval-recall", {}, {"action": "run"}, journal=_journal(tmp_path)
        )
        assert status == 409
        assert "测评进行中" in payload["error"]
    finally:
        release.set()
        _join()


def test_schedule_row_lists_the_eval_recall_switches(tmp_path: Path) -> None:
    """定时任务列表里 eval_recall 的开关和可编辑字段。"""
    status, payload = dashboard._schedules_read()
    assert status == 200
    job = next(item for item in payload["jobs"] if item["key"] == "eval_recall")
    assert job["label"] == "召回测评"
    assert job["group"] == "测评"
    assert job["switch"] == "eval_recall"
    assert [field["name"] for field in job["fields"]] == [
        "eval_recall_interval",
        "eval_recall_questions",
    ]
    assert job["values"]["eval_recall_interval"] == rt.EVAL_RECALL_INTERVAL
    assert job["values"]["eval_recall_questions"] == rt.EVAL_RECALL_QUESTIONS


def _runtime_store(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> secret_store.SecretStore:
    """临时密钥库，`dashboard._schedules_config` 也走同一份路径和密钥。"""
    database = tmp_path / "secrets.sqlite"
    key_file = tmp_path / "secrets.key"
    monkeypatch.setenv("AI_MEMORY_SECRETS_PATH", str(database))
    monkeypatch.setenv("AI_MEMORY_SECRETS_KEY_FILE", str(key_file))
    monkeypatch.delenv("AI_MEMORY_SECRETS_KEY", raising=False)
    key_file.write_text("wrapping-key-for-tests\n")
    key_file.chmod(0o600)
    return secret_store.SecretStore.open(database, "wrapping-key-for-tests")


@pytest.fixture()
def live_runtime(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """打开运行时覆盖层，结束后还原进程环境和运行时全局量。"""
    monkeypatch.setenv("AI_MEMORY_SECRETS_OVERLAY", "1")
    saved_env = dict(os.environ)
    saved_globals = {name: value for name, value in vars(rt).items() if name.isupper()}
    yield
    os.environ.clear()
    os.environ.update(saved_env)
    for name, value in saved_globals.items():
        setattr(rt, name, value)


def test_out_of_range_interval_and_count_are_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """保存超出范围的间隔或题数被拒绝，运行时开关和档案都不变。"""
    interval_before = rt.EVAL_RECALL_INTERVAL
    questions_before = rt.EVAL_RECALL_QUESTIONS
    store = _runtime_store(monkeypatch, tmp_path)
    try:
        store.save("runtime", "default", {}, {}, select=True)
    finally:
        store.close()

    status, payload = dashboard._schedules_config(
        {"key": "eval_recall", "values": {"eval_recall_interval": 60}}
    )
    assert status == 400
    assert payload["ok"] is False
    assert "召回测评间隔秒数不能小于 3600" in payload["error"]

    status, payload = dashboard._schedules_config(
        {"key": "eval_recall", "values": {"eval_recall_questions": 10}}
    )
    assert status == 400
    assert "造题条数不能小于 20" in payload["error"]

    status, payload = dashboard._schedules_config(
        {"key": "eval_recall", "values": {"eval_recall_interval": 31622401}}
    )
    assert status == 400
    # 上界按 :g 打印，断言前缀就够，别把数字格式钉死。
    assert "召回测评间隔秒数不能大于" in payload["error"]

    status, payload = dashboard._schedules_config(
        {"key": "eval_recall", "values": {"eval_recall_questions": 401}}
    )
    assert status == 400
    assert "造题条数不能大于 400" in payload["error"]

    assert rt.EVAL_RECALL_INTERVAL == interval_before
    assert rt.EVAL_RECALL_QUESTIONS == questions_before

    reopened = secret_store.SecretStore.open(
        tmp_path / "secrets.sqlite", "wrapping-key-for-tests"
    )
    try:
        selected = reopened.get_selected("runtime")
    finally:
        reopened.close()
    assert selected is not None
    public, _secret = selected
    assert "eval_recall_interval" not in public
    assert "eval_recall_questions" not in public


def test_in_range_interval_and_count_are_saved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """范围内的值能保存，落进运行时档案。"""
    store = _runtime_store(monkeypatch, tmp_path)
    try:
        store.save("runtime", "default", {}, {}, select=True)
    finally:
        store.close()

    status, payload = dashboard._schedules_config(
        {
            "key": "eval_recall",
            "values": {"eval_recall_interval": 7200, "eval_recall_questions": 40},
        }
    )
    assert status == 200
    assert payload["ok"] is True

    reopened = secret_store.SecretStore.open(
        tmp_path / "secrets.sqlite", "wrapping-key-for-tests"
    )
    try:
        public, _secret = reopened.get_selected("runtime")
    finally:
        reopened.close()
    assert public["eval_recall_interval"] == 7200
    assert public["eval_recall_questions"] == 40


def test_schedules_config_updates_the_eval_page_clock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, live_runtime: None
) -> None:
    """定时任务页保存召回测评开关、间隔和造题条数后，测评页数据跟着变。"""
    store = _runtime_store(monkeypatch, tmp_path)
    try:
        store.save("runtime", "default", {}, {}, select=True)
    finally:
        store.close()

    status, saved = dashboard._schedules_config(
        {
            "key": "eval_recall",
            "values": {
                "eval_recall": True,
                "eval_recall_interval": 7200,
                "eval_recall_questions": 40,
            },
        }
    )
    assert status == 200 and saved["ok"] is True

    status, view = dashboard.handle(
        "GET", "/dashboard/eval-recall", {}, None, journal=_journal(tmp_path)
    )
    assert status == 200
    assert view["enabled"] is True
    assert view["interval"] == 7200
    assert view["questions_limit"] == 40


def test_system_settings_and_eval_page_contract() -> None:
    """系统设置页有「召回测评」标签，页上只留展示与手动动作，定时项在定时任务页。"""
    settings = (ROOT / "web" / "src" / "pages" / "SystemSettingsPage.tsx").read_text(
        encoding="utf-8"
    )
    assert "{ value: 'eval', label: '召回测评' }," in settings
    assert "{tab === 'eval' ? <EvalRecallPage /> : null}" in settings

    page = (ROOT / "web" / "src" / "pages" / "EvalRecallPage.tsx").read_text(encoding="utf-8")
    assert "<h2>召回测评</h2>" in page
    assert "定时开关、间隔和造题条数在「定时任务 → 召回测评」" in page
    # 页上不再放定时开关、间隔秒数、造题条数输入框和保存按钮。
    assert 'type="checkbox"' not in page
    assert "<input" not in page
    assert "间隔秒数" not in page
    # 「造题条数」只在帮助文字里提一句，不再对应输入框。
    assert page.count("造题条数") == 1
    assert "范围 3600 到 31622400" not in page
    assert "范围 20 到 400" not in page
    assert not re.search(r"<Button[^>]*>\s*保存\s*</Button>", page)
    # 仍显示定时开/关，造题、立即测评、造题记录、评测记录仍可用。
    assert "{view?.enabled ? '定时开' : '定时关'}" in page
    assert "造题记录" in page
    assert "评测记录" in page
    # 造题按钮总是可用（除了忙或在跑），立即测评还要求已有题面。
    assert re.search(
        r"<Button disabled=\{busy \|\| !view \|\| running\} "
        r"onClick=\{\(\) => void onStart\('generate'\)\}>\s*造题",
        page,
    )
    assert re.search(
        r"<Button disabled=\{busy \|\| !view \|\| running \|\| !ready\} "
        r"onClick=\{\(\) => void onStart\('run'\)\}>\s*立即测评",
        page,
    )
    assert "const ready = (view?.questions?.count ?? 0) > 0" in page
    assert "!ready" in page


def _archive_rows(table: str) -> list[dict[str, Any]]:
    """直接数归档表，不走带补登记副作用的 question_sets() / runs()。"""
    assert table in {"eval_question_set", "eval_recall_run"}
    connection = sqlite_store.connect(str(rt.BACKUP_HISTORY_DB))
    try:
        connection.row_factory = sqlite3.Row
        return [dict(row) for row in connection.execute(f"SELECT * FROM {table}")]
    finally:
        connection.close()


def _css_rule(css: str, selector: str) -> str:
    """取一条 CSS 规则的正文，断言钉在规则上而不是整份样式表。"""
    start = css.index(selector)
    return css[start : css.index("}", start)]


def test_successful_generate_archives_the_question_file(tmp_path: Path, cli: _FakeCli) -> None:
    """造题成功多一行 eval_question_set，归档文件就是当时的题面。"""
    assert eval_recall.start("generate")["ok"] is True
    _join()

    records = eval_archive.question_sets()
    assert len(records) == 1
    record = records[0]
    archived = tmp_path / "questions" / f"{record['id']}.json"
    assert Path(record["path"]) == archived
    assert archived.read_bytes() == eval_recall.questions_path().read_bytes()
    assert record["count"] == 1
    assert record["llm_model"] == "writer-model"
    assert record["llm_profile"] == "writer"
    assert len(_archive_rows("eval_question_set")) == 1


def test_successful_run_archives_the_report_and_links_the_newest_question_set(
    tmp_path: Path, cli: _FakeCli
) -> None:
    """跑分成功多一行 eval_recall_run，指向最新题面，归档文件就是当时的报告。"""
    eval_recall.start("generate")
    _join()
    eval_recall.start("generate")
    _join()
    sets = eval_archive.question_sets()
    assert len(sets) == 2
    newest = max(sets, key=lambda item: item["id"])

    eval_recall.start("run")
    _join()

    records = eval_archive.runs()
    assert len(records) == 1
    record = records[0]
    assert record["question_set_id"] == newest["id"]
    archived = tmp_path / "reports" / f"{record['id']}.json"
    assert Path(record["path"]) == archived
    assert archived.read_bytes() == eval_recall.report_path().read_bytes()
    assert record["recall_at_5"] == 0.75
    assert record["top1"] == 0.5
    assert len(_archive_rows("eval_recall_run")) == 1


def test_failed_generate_and_run_do_not_archive(cli: _FakeCli) -> None:
    """失败的造题和跑分都不写归档表。"""
    cli.on_generate = lambda limit, seed, out: 1
    assert eval_recall.start("generate")["ok"] is True
    _join()
    assert _archive_rows("eval_question_set") == []
    assert _archive_rows("eval_recall_run") == []

    _write_questions(eval_recall.questions_path())
    cli.on_run = lambda questions, report, limit, mode: 1
    assert eval_recall.start("run")["ok"] is True
    _join()
    assert _archive_rows("eval_question_set") == []
    assert _archive_rows("eval_recall_run") == []
    assert not eval_recall.report_path().exists()


def test_first_list_backfills_files_already_on_disk(tmp_path: Path) -> None:
    """两张表都空、磁盘上已有题面和报告时，各补登记一次，再查不重复复制。"""
    _write_questions(eval_recall.questions_path())
    _write_report(eval_recall.report_path())

    first_sets = eval_archive.question_sets()
    assert len(first_sets) == 1
    assert eval_archive.question_sets() == first_sets

    first_runs = eval_archive.runs()
    assert len(first_runs) == 1
    assert first_runs[0]["question_set_id"] == first_sets[0]["id"]
    assert eval_archive.runs() == first_runs
    assert len(_archive_rows("eval_question_set")) == 1
    assert len(_archive_rows("eval_recall_run")) == 1


def test_archive_endpoints_expose_metadata_without_question_text(
    tmp_path: Path, cli: _FakeCli
) -> None:
    """两个列表接口返回编号、时间、路径，不把题面正文或命中明细带出去。"""
    eval_recall.start("generate")
    _join()
    eval_recall.start("run")
    _join()

    for route in ("/dashboard/eval-recall/questions", "/dashboard/eval-recall/runs"):
        status, payload = dashboard.handle(
            "GET", route, {}, None, journal=_journal(tmp_path)
        )
        assert status == 200
        assert payload["ok"] is True
        records = payload["records"]
        assert len(records) == 1
        record = records[0]
        assert {"id", "created_at", "path"} <= record.keys()
        assert Path(record["path"]).is_file()
        assert "items" not in record
        assert "results" not in record
        body = json.dumps(payload, ensure_ascii=False)
        assert QUESTION_TEXT not in body
        assert HIT_TEXT not in body
        assert "库里没有的主题" not in body


def test_eval_recall_page_has_two_record_buttons_and_a_wide_dialog() -> None:
    """两个记录按钮打开宽窗口，表格按列宽铺满、长文本省略可悬停、不出横向滚动条。"""
    page = (ROOT / "web" / "src" / "pages" / "EvalRecallPage.tsx").read_text(encoding="utf-8")
    assert "onClick={() => openRecords('questions')}" in page
    assert "onClick={() => openRecords('runs')}" in page
    assert "造题记录" in page
    assert "评测记录" in page
    assert "<Modal wide title={drawer === 'questions' ? '造题记录' : '评测记录'}" in page
    assert "loadEvalQuestions(token)" in page
    assert "loadEvalRuns(token)" in page
    assert "eval-question-table" in page
    assert "eval-run-table" in page
    assert "<HoverText text={model}>{model}</HoverText>" in page
    assert "<HoverText text={row.path}>{row.path}</HoverText>" in page
    assert "<colgroup>" in page

    css = (ROOT / "web" / "src" / "styles.css").read_text(encoding="utf-8")
    assert "1040px" in _css_rule(css, ".dialog.wide:has(.eval-record-table)")
    assert "overflow-x: hidden" in _css_rule(
        css, ".dialog-body:has(.eval-record-table),"
    )
    assert "table-layout: fixed" in _css_rule(css, ".eval-record-table {")
    table_rule = _css_rule(css, ".eval-record-table th,")
    assert "text-overflow: ellipsis" in table_rule
    assert "white-space: nowrap" in table_rule
    clip_rule = _css_rule(css, ".eval-record-table td.clip > span,")
    assert "text-overflow: ellipsis" in clip_rule
    for selector in (
        ".eval-question-table col.id",
        ".eval-question-table col.model",
        ".eval-question-table col.path",
        ".eval-run-table col.id",
        ".eval-run-table col.path",
    ):
        assert selector in css

# --- 负反馈回归题与分数趋势 ------------------------------------------------


def test_feedback_score_keeps_frozen_questions_and_writes_its_own_report(
    tmp_path: Path, world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_questions(eval_recall.questions_path())
    frozen_before = eval_recall.questions_path().read_bytes()
    world.add("p1", "qdrant listens on 6333", score=0.9)
    assert eval_feedback.remember("p1", "qdrant listens on 6333", None) is True

    import app.ai_memory_search as search_mod

    calls: list[tuple[str, dict[str, Any], bool]] = []
    original_search = search_mod.memory_search

    def spy(query: str, **kwargs: Any) -> dict[str, Any]:
        calls.append((query, kwargs, rt.QUIET_READ.get()))
        return original_search(query, **kwargs)

    monkeypatch.setattr(search_mod, "memory_search", spy)
    summary = eval_feedback.score()

    assert summary is not None
    assert calls == [
        ("qdrant listens on 6333", {"project": None, "limit": 5, "mode": "hybrid"}, True)
    ]
    assert summary["queries"] == 1
    assert summary["answered"] == 1
    assert summary["skipped"] == 0
    assert summary["recall_at_5"] == 1.0
    assert summary["top1"] == 1.0
    assert summary["misses"] == 0
    assert eval_recall.questions_path().read_bytes() == frozen_before
    assert eval_feedback.report_path() == tmp_path / "eval-feedback-report.json"
    body = json.loads(eval_feedback.report_path().read_text(encoding="utf-8"))
    assert body["mode"] == "hybrid" and body["limit"] == 5
    assert body["embed_model"] == rt.EMBED_MODEL


@pytest.mark.parametrize(
    "gold_payload",
    [
        {"staging": True},
        {"invalid_at": "2020-01-01T00:00:00+00:00"},
    ],
)
def test_feedback_score_skips_a_gold_memory_hidden_from_retrieval(
    world: Any, gold_payload: dict[str, Any]
) -> None:
    world.add("p1", "qdrant listens on 6333", score=0.9, **gold_payload)
    assert eval_feedback.remember("p1", "qdrant listens 6333", None) is True

    summary = eval_feedback.score()

    assert summary is not None
    assert summary["queries"] == 1
    assert summary["skipped"] == 1
    assert summary["answered"] == 0
    assert summary["misses"] == 0
    assert summary["recall_at_5"] is None
    assert summary["top1"] is None


def test_feedback_score_failure_does_not_fail_the_frozen_run(
    monkeypatch: pytest.MonkeyPatch, cli: _FakeCli
) -> None:
    _write_questions(eval_recall.questions_path())
    called: list[bool] = []

    def boom() -> None:
        called.append(True)
        raise RuntimeError("feedback scoring exploded")

    monkeypatch.setattr(eval_feedback, "score", boom)
    assert eval_recall.start("run")["ok"] is True
    _join()

    assert called == [True]
    rows = _rows()
    assert len(rows) == 1
    assert rows[0]["ok"] is True
    assert "recall@5" in rows[0]["text"]
    assert len(_archive_rows("eval_recall_run")) == 1


def test_eval_pages_hide_question_and_feedback_query_text(
    tmp_path: Path, cli: _FakeCli, world: Any
) -> None:
    _write_questions(eval_recall.questions_path())
    _write_report(eval_recall.report_path())
    world.add("m1", HIT_TEXT, score=0.9)
    feedback_query = "这条负反馈问句只该留在 sqlite 里 kq04zz"
    assert eval_feedback.remember("m1", feedback_query, None) is True
    assert eval_feedback.score() is not None

    status, payload = dashboard.handle(
        "GET", "/dashboard/eval-recall", {}, None, journal=_journal(tmp_path)
    )
    assert status == 200
    assert payload["feedback"]["count"] == 1
    assert payload["feedback"]["report"]["recall_at_5"] == 1.0
    page_body = json.dumps(payload, ensure_ascii=False)
    for text in (QUESTION_TEXT, HIT_TEXT, feedback_query):
        assert text not in page_body

    status, runs_payload = dashboard.handle(
        "GET", "/dashboard/eval-recall/runs", {}, None, journal=_journal(tmp_path)
    )
    assert status == 200 and runs_payload["ok"] is True
    record = runs_payload["records"][0]
    assert record["embed_model"] == "embed-x"
    runs_body = json.dumps(runs_payload, ensure_ascii=False)
    for text in (QUESTION_TEXT, HIT_TEXT, feedback_query):
        assert text not in runs_body


def test_eval_trend_explains_when_a_question_set_has_fewer_than_two_runs() -> None:
    page = (ROOT / "web" / "src" / "pages" / "EvalRecallPage.tsx").read_text(encoding="utf-8")
    assert "同一套题至少跑完两次，才会画出 recall@5 和 top1 的走势" in page
    assert "row.question_set_id === setId" in page
    assert "series.length < 2" in page
    assert "<EvalTrend rows={runRows} />" in page


# --- 负反馈回归独立定时任务与结果接口 --------------------------------------


def test_eval_feedback_job_records_summary_and_handles_empty_and_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app import schedule_state, scheduler

    summary = {
        "queries": 2,
        "answered": 2,
        "skipped": 0,
        "recall_at_5": 0.5,
        "top1": 0.5,
        "misses": 1,
    }
    monkeypatch.setattr(eval_feedback, "score", lambda: summary)
    monkeypatch.setattr(rt, "EVAL_FEEDBACK_INTERVAL", 7200)

    outcome = scheduler.invoke("eval_feedback", manual=True)

    assert outcome.ok is True
    assert outcome.text == "回归题 2 条 · recall@5 0.500 · top1 0.500 · 未命中 1"
    assert outcome.stats == summary
    assert outcome.wait == 7200.0
    runs = schedule_state.snapshot()["eval_feedback"]
    assert runs[0]["ok"] is True and runs[0]["stats"] == summary

    monkeypatch.setattr(eval_feedback, "score", lambda: None)
    monkeypatch.setattr(eval_feedback, "count", lambda: 0)
    assert scheduler.run_now("eval_feedback") == {"ok": True, "text": "回归题 0 条"}

    monkeypatch.setattr(eval_feedback, "count", lambda: 2)
    assert scheduler.run_now("eval_feedback") == {"ok": False, "text": "回归题打分失败"}


def test_eval_feedback_maybe_due_waits_first_then_runs_and_respects_shorter_interval(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    from app import scheduler

    clock = {"now": 0.0}
    monkeypatch.setattr(
        eval_feedback,
        "time",
        SimpleNamespace(monotonic=lambda: clock["now"], perf_counter=time.perf_counter),
    )
    monkeypatch.setattr(eval_feedback, "_next", 0.0)
    monkeypatch.setattr(rt, "EVAL_FEEDBACK_INTERVAL", 3600)
    calls: list[tuple[str, bool]] = []

    def fake_invoke(key: str, *, manual: bool) -> scheduler.Outcome:
        calls.append((key, manual))
        return scheduler.Outcome(text="回归题 0 条")

    monkeypatch.setattr(scheduler, "invoke", fake_invoke)
    stagger = schedule_plan.stagger_seconds("eval_feedback")
    eval_feedback.maybe_due()
    assert calls == [] and eval_feedback._next == 3600.0 + stagger

    clock["now"] = 3600.0 + stagger
    eval_feedback.maybe_due()
    assert calls == [("eval_feedback", False)]
    assert eval_feedback._next == 7200.0 + 2 * stagger

    monkeypatch.setattr(rt, "EVAL_FEEDBACK_INTERVAL", 600)
    clock["now"] = 3700.0 + stagger
    eval_feedback.maybe_due()
    assert calls == [("eval_feedback", False)]
    assert eval_feedback._next == 3700.0 + stagger + 600.0 + stagger

    clock["now"] = eval_feedback._next
    eval_feedback.maybe_due()
    assert calls == [("eval_feedback", False), ("eval_feedback", False)]
    assert eval_feedback._next == clock["now"] + 600.0 + stagger


def test_eval_feedback_result_endpoint_reads_latest_and_runs_manually(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    summary = {
        "ran_at": "2026-12-19T13:00:00+08:00",
        "embed_model": "qwen3-embedding-0.6b",
        "mode": "hybrid",
        "limit": 5,
        "queries": 3,
        "answered": 3,
        "skipped": 0,
        "recall_at_5": 0.667,
        "top1": 0.333,
        "misses": 1,
    }
    monkeypatch.setattr(eval_feedback, "score", lambda: summary)
    monkeypatch.setattr(
        eval_feedback, "snapshot", lambda: {"count": 3, "report": summary}
    )
    assert dashboard.methods_for("/dashboard/eval-feedback") == "GET, POST, OPTIONS"

    status, before = dashboard.handle(
        "GET", "/dashboard/eval-feedback", {}, None, journal=_journal(tmp_path)
    )
    assert status == 200
    assert before["ok"] is True
    assert before["interval"] == rt.EVAL_FEEDBACK_INTERVAL
    assert before["count"] == 3 and before["report"] == summary
    assert before["latest"] is None and before["history"] == []

    status, ran = dashboard.handle(
        "POST",
        "/dashboard/eval-feedback",
        {},
        {"action": "run"},
        journal=_journal(tmp_path),
    )
    assert status == 200 and ran["ok"] is True
    assert ran["ran"]["key"] == "eval_feedback"
    assert "recall@5 0.667" in ran["ran"]["text"]
    assert ran["latest"]["stats"] == summary

    status, after = dashboard.handle(
        "GET", "/dashboard/eval-feedback", {}, None, journal=_journal(tmp_path)
    )
    assert status == 200 and after["latest"] == ran["latest"]
    assert len(after["history"]) == 1

    status, bad = dashboard.handle(
        "POST",
        "/dashboard/eval-feedback",
        {},
        {"action": "nope"},
        journal=_journal(tmp_path),
    )
    assert status == 400 and bad["ok"] is False
