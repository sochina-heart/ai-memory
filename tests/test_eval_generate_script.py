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
        lambda: ("broken", {"model": marked["model"], "base_url": marked["base_url"]},
                 {"api_key": marked["api_key"]}),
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
