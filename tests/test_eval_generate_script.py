"""eval-recall.py 的造题模型选择：勾选优先、缺项失败、无勾回退默认。

脚本不是 pytest 用例，这里按 test_release.py 的方式加载它，只测解析逻辑；
不连 Qdrant、不调真实模型，造题与落盘都用假对象替换。
"""

from __future__ import annotations

import importlib.util
import inspect
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from app import secret_store as secret_store_module

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location(
    "eval_recall_script", ROOT / "scripts" / "eval-recall.py"
)
assert _spec and _spec.loader
eval_recall = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(eval_recall)


def _store(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> secret_store_module.SecretStore:
    database = tmp_path / "secrets.sqlite"
    key_file = tmp_path / "secrets.key"
    monkeypatch.setenv("AI_MEMORY_SECRETS_PATH", str(database))
    monkeypatch.setenv("AI_MEMORY_SECRETS_KEY_FILE", str(key_file))
    monkeypatch.delenv("AI_MEMORY_SECRETS_KEY", raising=False)
    key_file.write_text("wrapping-key-for-tests\n")
    key_file.chmod(0o600)
    return secret_store_module.SecretStore.open(database, "wrapping-key-for-tests")


def _save_marked(
    store: secret_store_module.SecretStore,
    *,
    name: str = "writer",
    model: str = "writer-model",
    base: str = "http://marked.example/v1",
    key: str = "sk-marked",
) -> None:
    store.save(
        "llm",
        name,
        {"model": model, "base_url": base, "eval_generate": True},
        {"api_key": key},
        select=False,
    )


def _fake_runtime(monkeypatch: pytest.MonkeyPatch, fallback: Any) -> None:
    store = SimpleNamespace(llm=fallback)
    store._ensure = lambda: store
    monkeypatch.setattr(eval_recall.rt, "memory", store, raising=False)
    monkeypatch.setattr(eval_recall.rt, "_connect_memory", lambda: None)


def _one_row() -> dict[str, Any]:
    return {
        "id": "m1",
        "text": "这是一段足够长的记忆正文，用来通过取样长度门槛。" * 3,
        "kind": "fact",
        "category": "fact",
        "project": "project-a",
        "scope": "project",
    }


def _stub_generation(monkeypatch: pytest.MonkeyPatch, seen: list[Any]) -> None:
    monkeypatch.setattr(eval_recall, "_scroll_all", lambda: [_one_row()])
    monkeypatch.setattr(
        eval_recall,
        "_question_for",
        lambda llm, row: (seen.append(llm) or "造出来的问题", 0),
    )
    monkeypatch.setattr(eval_recall, "_git_rev", lambda: "test-rev")


def test_question_model_uses_the_marked_model_endpoint_and_key(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    store = _store(monkeypatch, tmp_path)
    try:
        _save_marked(store)
    finally:
        store.close()
    fallback = object()
    llm, model, label = eval_recall._question_model(fallback)
    assert llm is not fallback
    assert llm.model == "writer-model"
    assert llm.base_url == "http://marked.example/v1"
    assert llm.api_key == "sk-marked"
    assert model == "writer-model"
    assert label == "writer"


def test_question_model_falls_back_when_nothing_is_marked(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    store = _store(monkeypatch, tmp_path)
    try:
        store.save(
            "llm",
            "plain",
            {"model": "plain-model", "base_url": "http://plain.example/v1"},
            {"api_key": "sk-plain"},
            select=True,
        )
    finally:
        store.close()
    fallback = object()
    assert eval_recall._question_model(fallback) == (
        fallback,
        eval_recall.rt.LLM_MODEL,
        "默认",
    )


@pytest.mark.parametrize(
    "marked",
    [
        {"model": "", "base_url": "http://marked.example/v1", "api_key": "sk-marked"},
        {"model": "writer-model", "base_url": "", "api_key": "sk-marked"},
        {"model": "writer-model", "base_url": "http://marked.example/v1", "api_key": ""},
    ],
    ids=["no-model", "no-base-url", "no-api-key"],
)
def test_question_model_refuses_a_marked_profile_missing_a_required_part(
    monkeypatch: pytest.MonkeyPatch, marked: dict[str, str]
) -> None:
    monkeypatch.setattr(
        secret_store_module,
        "eval_generate_profile",
        lambda: (
            "broken",
            {"model": marked["model"], "base_url": marked["base_url"]},
            {"api_key": marked["api_key"]},
        ),
    )
    # 缺项时直接失败，不能悄悄退回默认模型。
    assert eval_recall._question_model(object()) is None


def test_question_model_falls_back_when_the_store_cannot_be_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def unreadable() -> Any:
        raise secret_store_module.SecretError("解密密钥打不开这份配置")

    monkeypatch.setattr(secret_store_module, "eval_generate_profile", unreadable)
    fallback = object()
    assert eval_recall._question_model(fallback) == (
        fallback,
        eval_recall.rt.LLM_MODEL,
        "默认",
    )


def test_generate_records_the_marked_model_in_the_question_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    store = _store(monkeypatch, tmp_path)
    try:
        _save_marked(store)
    finally:
        store.close()
    fallback = object()
    seen: list[Any] = []
    _fake_runtime(monkeypatch, fallback)
    _stub_generation(monkeypatch, seen)
    out = tmp_path / "questions.json"

    assert eval_recall.generate(limit=1, seed=42, out=out) == 0
    body = json.loads(out.read_text(encoding="utf-8"))
    assert body["llm_model"] == "writer-model"
    assert body["llm_profile"] == "writer"
    assert len(seen) == 1
    assert seen[0] is not fallback
    assert seen[0].model == "writer-model"


def test_generate_without_a_mark_uses_the_default_model(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    store = _store(monkeypatch, tmp_path)
    try:
        store.save(
            "llm",
            "plain",
            {"model": "plain-model", "base_url": "http://plain.example/v1"},
            {"api_key": "sk-plain"},
            select=True,
        )
    finally:
        store.close()
    fallback = object()
    seen: list[Any] = []
    _fake_runtime(monkeypatch, fallback)
    _stub_generation(monkeypatch, seen)
    out = tmp_path / "questions.json"

    assert eval_recall.generate(limit=1, seed=42, out=out) == 0
    body = json.loads(out.read_text(encoding="utf-8"))
    assert body["llm_model"] == eval_recall.rt.LLM_MODEL
    assert body["llm_profile"] == "默认"
    assert seen == [fallback]


def test_generate_stops_before_writing_when_the_marked_profile_is_incomplete(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(
        secret_store_module,
        "eval_generate_profile",
        lambda: ("broken", {"model": "", "base_url": ""}, {"api_key": ""}),
    )
    _fake_runtime(monkeypatch, object())
    written: list[Path] = []
    monkeypatch.setattr(eval_recall, "_write", lambda path, body: written.append(path))
    monkeypatch.setattr(eval_recall, "_scroll_all", lambda: pytest.fail("不该开始取样"))

    assert eval_recall.generate(limit=1, seed=42, out=tmp_path / "questions.json") == 1
    assert written == []


def test_run_never_reads_the_eval_generate_field() -> None:
    source = inspect.getsource(eval_recall.run)
    assert "eval_generate" not in source
    assert "_question_model" not in source
    assert "secret_store" not in source


def _fact_row(
    fid: str, *, project: str = "project-a", text: str | None = None, **payload: Any
) -> dict[str, Any]:
    """A row in the shape `_scroll_all` emits, with visibility flags in `payload`."""
    return {
        "id": fid,
        "text": text or f"这是一段足够长的普通记忆正文，编号 {fid}，用来通过取样长度门槛。" * 2,
        "kind": "fact",
        "category": "fact",
        "project": project,
        "scope": "project",
        "payload": payload,
    }


def _status_error(code: int) -> httpx.HTTPStatusError:
    """httpx keeps the code on `response`, not on the exception itself."""
    request = httpx.Request("POST", "http://llm.example/v1")
    response = httpx.Response(code, request=request)
    return httpx.HTTPStatusError(f"status {code}", request=request, response=response)


def test_candidates_excludes_hidden_facts_in_the_length_range(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(eval_recall.rt, "REVIEW_GATE", False)
    rows = [
        _fact_row("staged", staging=True),
        _fact_row("superseded", superseded_by="newer"),
        _fact_row("expired", expiration_date="2000-01-01"),
        _fact_row("cold", storage_tier="cold"),
        _fact_row("private", sensitivity="private"),
        _fact_row("normal"),
    ]
    # 长度都在 30–600 内，排除只能来自可见性门禁，不能是长度过滤。
    assert all(eval_recall._MIN_CHARS <= len(row["text"]) <= eval_recall._MAX_CHARS for row in rows)

    groups = eval_recall._candidates(rows)
    picked = [row["id"] for bucket in groups.values() for row in bucket]
    assert picked == ["normal"]


def test_candidates_groups_normal_facts_by_project(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(eval_recall.rt, "REVIEW_GATE", False)
    rows = [
        _fact_row("a1", project="alpha"),
        _fact_row("b1", project="beta"),
        _fact_row("a2", project="alpha"),
    ]

    groups = eval_recall._candidates(rows)
    assert set(groups) == {"alpha", "beta"}
    assert [row["id"] for row in groups["alpha"]] == ["a1", "a2"]
    assert [row["id"] for row in groups["beta"]] == ["b1"]


@pytest.mark.parametrize("code", [429, 500, 503], ids=["429", "500", "503"])
def test_ask_retries_rate_limit_and_server_errors(
    monkeypatch: pytest.MonkeyPatch, code: int
) -> None:
    monkeypatch.setattr(eval_recall.time, "sleep", lambda delay: None)
    monkeypatch.setattr(eval_recall.random, "uniform", lambda low, high: 0.0)
    calls = {"n": 0}

    class FlakyLLM:
        def generate_response(self, messages: Any) -> str:
            calls["n"] += 1
            if calls["n"] < 3:
                raise _status_error(code)
            return "重试后生成的问题"

    assert eval_recall._ask(FlakyLLM(), "prompt") == "重试后生成的问题"
    assert calls["n"] == 3


def test_ask_raises_immediately_on_other_status(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(eval_recall.time, "sleep", lambda delay: pytest.fail("不该重试"))
    calls = {"n": 0}

    class BadRequestLLM:
        def generate_response(self, messages: Any) -> str:
            calls["n"] += 1
            raise _status_error(400)

    with pytest.raises(httpx.HTTPStatusError):
        eval_recall._ask(BadRequestLLM(), "prompt")
    assert calls["n"] == 1


@pytest.mark.parametrize("answer", ["", "   ", "\n\n"], ids=["blank", "spaces", "newlines"])
def test_ask_returns_empty_string_for_a_blank_reply(answer: str) -> None:
    class BlankLLM:
        def generate_response(self, messages: Any) -> str:
            return answer

    assert eval_recall._ask(BlankLLM(), "prompt") == ""
