"""本地小模型 provider：配置、路由、回退、指标与 ONNX 解码。"""

from __future__ import annotations

import json
import os
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest

from app import ai_memory_background as bg
from app import ai_memory_runtime as rt
from app import health_report, metrics, onnx_support, secret_store, small_llm
from app import store as store_lib
from tests.fakes import FakeLLM


def _store(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> secret_store.SecretStore:
    database = tmp_path / "secrets.sqlite"
    key_file = tmp_path / "secrets.key"
    monkeypatch.setenv("AI_MEMORY_SECRETS_PATH", str(database))
    monkeypatch.setenv("AI_MEMORY_SECRETS_KEY_FILE", str(key_file))
    monkeypatch.delenv("AI_MEMORY_SECRETS_KEY", raising=False)
    key_file.write_text("wrapping-key-for-tests\n", encoding="utf-8")
    key_file.chmod(0o600)
    return secret_store.SecretStore.open(database, "wrapping-key-for-tests")


@pytest.fixture()
def live_runtime(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("AI_MEMORY_SECRETS_OVERLAY", "1")
    saved_env = dict(os.environ)
    saved_globals = {name: value for name, value in vars(rt).items() if name.isupper()}
    yield
    os.environ.clear()
    os.environ.update(saved_env)
    for name, value in saved_globals.items():
        setattr(rt, name, value)


@pytest.fixture(autouse=True)
def isolated_small_llm(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(small_llm, "_PROVIDER", None)
    monkeypatch.setattr(small_llm, "_RUNNER", onnx_support.BoundedRunner("small llm test"))
    monkeypatch.setattr(metrics, "_small_llm_requests", {})
    monkeypatch.setattr(metrics, "_small_llm_fallbacks", {})


def _configure(
    monkeypatch: pytest.MonkeyPatch,
    *,
    enabled: bool = True,
    ratio: float = 1.0,
    tasks: tuple[str, ...] = ("summary", "distill"),
) -> None:
    monkeypatch.setattr(rt, "SMALL_LLM", enabled)
    monkeypatch.setattr(rt, "SMALL_LLM_RATIO", ratio)
    monkeypatch.setattr(rt, "SMALL_LLM_TASKS", tasks)
    monkeypatch.setattr(rt, "SMALL_LLM_TIMEOUT_MS", 5000)
    monkeypatch.setattr(rt, "SMALL_LLM_FALLBACK", True)
    monkeypatch.setattr(rt, "SMALL_LLM_MAX_TOKENS", 128)
    monkeypatch.setattr(rt, "SMALL_LLM_PROVIDER", "openai")
    monkeypatch.setattr(rt, "SMALL_LLM_MODEL", "small-model")
    monkeypatch.setattr(rt, "SMALL_LLM_DIR", "")


class _Provider:
    def __init__(self, answers: list[Any] | None = None) -> None:
        self.answers = list(answers or ["small answer"])
        self.calls: list[tuple[list[dict[str, str]], int]] = []

    def generate(self, messages: list[dict[str, str]], *, max_tokens: int) -> str:
        self.calls.append((list(messages), max_tokens))
        answer = self.answers.pop(0) if self.answers else ""
        if isinstance(answer, Exception):
            raise answer
        return str(answer)


def test_secret_store_small_llm_kind_is_optional_multiple_and_exports_fields(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    spec = secret_store.KINDS["small_llm"]
    assert spec.multiple is True
    assert spec.required is False
    fields = {field.name: field for field in spec.public}
    assert set(fields) == {"provider", "model", "base_url", "model_dir", "chat_format"}
    assert fields["provider"].choices == ("openai", "onnx")
    assert fields["chat_format"].choices == ("auto", "chatml", "plain")
    assert fields["model_dir"].env == "AI_MEMORY_SMALL_LLM_DIR"
    key = spec.secret[0]
    assert key.name == "api_key" and key.optional is True

    store = _store(monkeypatch, tmp_path)
    try:
        store.save(
            "small_llm",
            "local",
            {
                "provider": "onnx",
                "model": "smol",
                "base_url": "http://127.0.0.1:8000/v1/",
                "model_dir": "/models/smol",
                "chat_format": "chatml",
            },
            {},
            select=True,
        )
        env = store.export_environ()
        listed = store.list_public("small_llm")
    finally:
        store.close()
    assert env["AI_MEMORY_SMALL_LLM_PROVIDER"] == "onnx"
    assert env["AI_MEMORY_SMALL_LLM_MODEL"] == "smol"
    assert env["AI_MEMORY_SMALL_LLM_BASE_URL"] == "http://127.0.0.1:8000/v1"
    assert env["AI_MEMORY_SMALL_LLM_DIR"] == "/models/smol"
    assert env["AI_MEMORY_SMALL_LLM_CHAT_FORMAT"] == "chatml"
    assert "AI_MEMORY_SMALL_LLM_API_KEY" not in env
    assert listed[0]["name"] == "local"
    assert "api_key" not in listed[0]["public"]

    catalog = secret_store.catalog()
    kind = next(item for item in catalog["kinds"] if item["kind"] == "small_llm")
    assert kind["label"] == "本地小模型"
    assert kind["multiple"] is True and kind["required"] is False
    assert [row["name"] for row in kind["profiles"]] == ["local"]


def test_runtime_small_llm_switches_are_optional_with_bounds_and_groups() -> None:
    names = (
        "small_llm",
        "small_llm_ratio",
        "small_llm_tasks",
        "small_llm_timeout_ms",
        "small_llm_fallback",
        "small_llm_max_tokens",
    )
    spec = secret_store.KINDS["runtime"]
    fields = {field.name: field for field in spec.public}
    for name in names:
        assert name in fields and fields[name].optional is True
        assert fields[name].group == "本地小模型"
    assert fields["small_llm_ratio"].input == "float"
    assert (fields["small_llm_ratio"].low, fields["small_llm_ratio"].high) == (0.0, 1.0)
    assert (fields["small_llm_timeout_ms"].low, fields["small_llm_timeout_ms"].high) == (
        100,
        120000,
    )
    assert (fields["small_llm_max_tokens"].low, fields["small_llm_max_tokens"].high) == (
        32,
        4096,
    )
    views = {item["name"]: item for item in secret_store.field_views("runtime", names)}
    assert views["small_llm"]["group"] == "本地小模型"
    assert views["small_llm_ratio"]["low"] == 0.0
    assert views["small_llm_timeout_ms"]["high"] == 120000
    catalog = secret_store.catalog()
    runtime = next(item for item in catalog["kinds"] if item["kind"] == "runtime")
    rendered = {item["name"]: item for item in runtime["public_fields"]}
    assert rendered["small_llm_max_tokens"]["group"] == "本地小模型"
    assert rendered["small_llm_fallback"]["input"] == "bool"


def test_small_llm_profile_save_applies_live_and_rejects_invalid_fields(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, live_runtime: None
) -> None:
    calls: list[bool] = []
    monkeypatch.setattr(small_llm, "reset_provider", lambda: calls.append(True))
    store = _store(monkeypatch, tmp_path)
    try:
        with pytest.raises(secret_store.SecretError):
            store.save("small_llm", "bad", {"provider": "bogus"}, {}, select=True)
        with pytest.raises(secret_store.SecretError):
            store.save("small_llm", "bad2", {"chat_format": "json"}, {}, select=True)
        assert store.get_selected("small_llm") is None
        store.save(
            "small_llm",
            "local",
            {
                "provider": "openai",
                "model": "small-model",
                "base_url": "http://127.0.0.1:9000/v1",
                "chat_format": "plain",
            },
            {"api_key": "sk-small"},
            select=True,
        )
    finally:
        store.close()

    applied, error = bg.apply_live_config("small_llm")
    assert applied is True and error is None
    assert rt.SMALL_LLM_PROVIDER == "openai"
    assert rt.SMALL_LLM_MODEL == "small-model"
    assert rt.SMALL_LLM_BASE_URL == "http://127.0.0.1:9000/v1"
    assert rt.SMALL_LLM_API_KEY == "sk-small"
    assert rt.SMALL_LLM_CHAT_FORMAT == "plain"
    assert calls == [True]

    page = (Path(__file__).resolve().parents[1] / "web/src/pages/ConfigPage.tsx").read_text(
        encoding="utf-8"
    )
    moved_start = page.index("const MOVED = new Set([")
    moved_end = page.index("])", moved_start)
    assert "'small_llm'" not in page[moved_start:moved_end]


def test_runtime_small_llm_fields_hot_reload_and_parse_fallbacks(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    live_runtime: None,
    caplog: pytest.LogCaptureFixture,
) -> None:
    assert rt.parse_small_llm_tasks("summary, DISTILL, summary, bogus") == (
        "summary",
        "distill",
    )
    defaults = (
        "summary",
        "distill",
        "evolve",
        "topic_card",
        "absorb",
        "relink",
        "reflect",
    )
    assert rt.parse_small_llm_tasks("") == defaults
    assert rt.parse_small_llm_tasks(None) == defaults
    with caplog.at_level("WARNING", logger="ai-memory-mcp"):
        assert rt.parse_small_llm_tasks("bogus,unknown") == defaults
    assert "AI_MEMORY_SMALL_LLM_TASKS" in caplog.text

    monkeypatch.setenv("AI_MEMORY_SMALL_LLM_PROVIDER", "bogus")
    monkeypatch.setenv("AI_MEMORY_SMALL_LLM_CHAT_FORMAT", "bogus")
    monkeypatch.setenv("AI_MEMORY_SMALL_LLM_TASKS", "also-bogus")
    rt.reload_operator_switches()
    assert rt.SMALL_LLM_PROVIDER == "openai"
    assert rt.SMALL_LLM_CHAT_FORMAT == "auto"
    assert rt.SMALL_LLM_TASKS == defaults

    store = _store(monkeypatch, tmp_path)
    try:
        with pytest.raises(secret_store.SecretError):
            store.save("runtime", "default", {"small_llm_timeout_ms": 50}, {}, select=True)
        with pytest.raises(secret_store.SecretError):
            store.save("runtime", "default", {"small_llm_max_tokens": 5000}, {}, select=True)
        store.save(
            "runtime",
            "default",
            {
                "small_llm": True,
                "small_llm_ratio": 0.5,
                "small_llm_tasks": "summary, distill, summary",
                "small_llm_timeout_ms": 1234,
                "small_llm_fallback": False,
                "small_llm_max_tokens": 128,
            },
            {},
            select=True,
        )
    finally:
        store.close()
    applied, error = bg.apply_live_config("runtime")
    assert applied is True and error is None
    assert rt.SMALL_LLM is True
    assert rt.SMALL_LLM_RATIO == 0.5
    assert rt.SMALL_LLM_TASKS == ("summary", "distill")
    assert rt.SMALL_LLM_TIMEOUT_MS == 1234
    assert rt.SMALL_LLM_FALLBACK is False
    assert rt.SMALL_LLM_MAX_TOKENS == 128


def test_openai_provider_reuses_compat_client_and_status_hides_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    created: list[dict[str, Any]] = []

    class FakeClient:
        def __init__(self, **kwargs: Any) -> None:
            created.append(kwargs)
            self.max_tokens = kwargs["max_tokens"]
            self.answers = ["from small"]

        def generate_response(self, messages: list[dict[str, str]], *, extra: Any = None) -> str:
            del messages, extra
            return self.answers.pop(0)

    monkeypatch.setattr(store_lib, "OpenAICompatLLM", FakeClient)
    monkeypatch.setattr(rt, "SMALL_LLM", True)
    monkeypatch.setattr(rt, "SMALL_LLM_PROVIDER", "openai")
    monkeypatch.setattr(rt, "SMALL_LLM_BASE_URL", "http://127.0.0.1:8000/v1")
    monkeypatch.setattr(rt, "SMALL_LLM_MODEL", "small-model")
    monkeypatch.setattr(rt, "SMALL_LLM_API_KEY", "sk-hidden-secret")
    monkeypatch.setattr(rt, "SMALL_LLM_TIMEOUT_MS", 5000)
    monkeypatch.setattr(rt, "SMALL_LLM_MAX_TOKENS", 256)

    provider = small_llm.get_provider()
    assert provider is not None
    assert created == [
        {
            "base_url": "http://127.0.0.1:8000/v1",
            "api_key": "sk-hidden-secret",
            "model": "small-model",
            "max_tokens": 256,
            "timeout": 5.0,
        }
    ]
    assert provider.generate([{"role": "user", "content": "hi"}], max_tokens=64) == ("from small")
    assert provider._client.max_tokens == 64
    view = small_llm.status()
    assert view["ready"] is True
    assert view["loaded"] is True
    assert "sk-hidden-secret" not in repr(view)
    assert "api_key" not in view

    small_llm.reset_provider()
    monkeypatch.setattr(rt, "SMALL_LLM_BASE_URL", "")
    monkeypatch.setattr(rt, "SMALL_LLM_MODEL", "")
    created.clear()
    assert small_llm.status()["ready"] is False
    assert small_llm.get_provider() is None
    assert created == []


def test_onnx_provider_readiness_missing_files_and_load_failure_are_soft(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(rt, "SMALL_LLM", True)
    monkeypatch.setattr(rt, "SMALL_LLM_PROVIDER", "onnx")
    monkeypatch.setattr(rt, "SMALL_LLM_DIR", str(tmp_path))
    assert small_llm.status()["ready"] is False
    assert small_llm.get_provider() is None

    (tmp_path / "model_int8.onnx").write_text("x", encoding="utf-8")
    (tmp_path / "tokenizer.json").write_text("{}", encoding="utf-8")
    assert small_llm.status()["ready"] is True

    class Broken:
        def __init__(self, directory: Path) -> None:
            raise RuntimeError(f"bad model: {directory}")

    monkeypatch.setattr(small_llm, "OnnxCausalLLM", Broken)
    assert small_llm.get_provider() is None
    small_llm.reset_provider()

    class FakeModel:
        name = "smol"

        def __init__(self, directory: Path) -> None:
            self.directory = directory

        def generate(self, messages: list[dict[str, str]], *, max_tokens: int) -> str:
            del messages, max_tokens
            return "ok"

    monkeypatch.setattr(small_llm, "OnnxCausalLLM", FakeModel)
    provider = small_llm.get_provider()
    assert provider is not None and provider.name == "smol"
    assert small_llm.status()["loaded"] is True


class _FakeTokenizer:
    def __init__(self, ids: list[int], vocab: dict[str, int] | None = None) -> None:
        self.ids = ids
        self.vocab = vocab or {}

    def encode(self, text: str) -> Any:
        del text
        return SimpleNamespace(ids=list(self.ids))

    def decode(self, ids: list[int], *, skip_special_tokens: bool = True) -> str:
        del skip_special_tokens
        return " ".join(f"t{token}" for token in ids)

    def token_to_id(self, token: str) -> int:
        return self.vocab.get(token, -1)


def _fake_onnx(
    output_tokens: list[int],
    *,
    vocab: int = 10,
    past_shape: tuple[int, ...] = (1, 3, 2, 2),
) -> Any:
    feeds: list[dict[str, Any]] = []

    class FakeOnnx:
        np = np
        input_names = frozenset(
            {
                "input_ids",
                "attention_mask",
                "position_ids",
                "past_key_values.0.key",
                "past_key_values.0.value",
            }
        )
        output_names = ("logits", "present.0.key", "present.0.value")

        def __init__(self) -> None:
            self.session = SimpleNamespace(run=self.run, get_outputs=self.get_outputs)

        def get_outputs(self) -> list[Any]:
            return [SimpleNamespace(name=name) for name in self.output_names]

        def run(self, names: Any, feed: dict[str, Any]) -> list[Any]:
            del names
            copied = {
                key: np.array(value, copy=True) if hasattr(value, "shape") else value
                for key, value in feed.items()
            }
            feeds.append(copied)
            step = len(feeds) - 1
            target = output_tokens[min(step, len(output_tokens) - 1)]
            seq = int(copied["input_ids"].shape[1])
            logits = np.zeros((1, seq, vocab), dtype=np.float32)
            logits[0, -1, target] = 5.0
            key = np.full(past_shape, float(step + 1), dtype=np.float32)
            value = np.full(past_shape, float(step + 1), dtype=np.float32)
            return [logits, key, value]

    return FakeOnnx(), feeds


def _decoder(
    monkeypatch: pytest.MonkeyPatch,
    directory: Path,
    *,
    config: dict[str, Any],
    tokenizer_config: dict[str, Any],
    ids: list[int],
    vocab: dict[str, int] | None = None,
    output_tokens: list[int] | None = None,
    past_shape: tuple[int, ...] = (1, 3, 2, 2),
) -> tuple[small_llm.OnnxCausalLLM, list[dict[str, Any]]]:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "model_int8.onnx").write_text("x", encoding="utf-8")
    (directory / "tokenizer.json").write_text("{}", encoding="utf-8")
    (directory / "config.json").write_text(json.dumps(config), encoding="utf-8")
    (directory / "tokenizer_config.json").write_text(json.dumps(tokenizer_config), encoding="utf-8")
    onnx, feeds = _fake_onnx(output_tokens or [4], past_shape=past_shape)
    tokenizer = _FakeTokenizer(ids, vocab or {})
    monkeypatch.setattr(onnx_support, "open_session", lambda path, threads=4: onnx)
    monkeypatch.setattr(onnx_support, "open_tokenizer", lambda path: tokenizer)
    return small_llm.OnnxCausalLLM(directory), feeds


def test_onnx_decoder_kv_cache_pairing_attention_positions_and_stop_tokens(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, live_runtime: None
) -> None:
    config = {
        "num_key_value_heads": 3,
        "num_attention_heads": 9,
        "hidden_size": 576,
        "max_position_embeddings": 256,
        "eos_token_id": [2, 7],
    }
    tokenizer_config = {
        "eos_token": "<eos>",
        "pad_token": "<pad>",
        "chat_template": "{{ bos_token }}<|im_start|>user\n",
    }
    model, feeds = _decoder(
        monkeypatch,
        tmp_path / "main",
        config=config,
        tokenizer_config=tokenizer_config,
        ids=[1, 2, 3],
        vocab={"<eos>": 8, "<pad>": 9},
        output_tokens=[4, 5, 2],
        past_shape=(1, 3, 2, 2),
    )
    assert model._kv_heads == 3
    assert model._head_dim == 64
    assert {2, 7, 8, 9} <= model._stop_ids
    monkeypatch.setattr(rt, "SMALL_LLM_CHAT_FORMAT", "auto")
    text = model.generate([{"role": "user", "content": "hello"}], max_tokens=10)
    assert text == "t4 t5"
    assert len(feeds) == 3
    first = feeds[0]
    assert first["input_ids"].tolist() == [[1, 2, 3]]
    assert first["attention_mask"].tolist() == [[1, 1, 1]]
    assert first["position_ids"].tolist() == [[0, 1, 2]]
    assert first["past_key_values.0.key"].shape == (1, 3, 0, 64)
    assert first["past_key_values.0.value"].shape == (1, 3, 0, 64)
    second = feeds[1]
    assert second["input_ids"].tolist() == [[4]]
    assert second["attention_mask"].tolist() == [[1, 1, 1, 1]]
    assert second["position_ids"].tolist() == [[3]]
    assert second["past_key_values.0.key"].shape == (1, 3, 2, 2)
    assert float(second["past_key_values.0.key"].ravel()[0]) == 1.0
    assert float(second["past_key_values.0.value"].ravel()[0]) == 1.0
    third = feeds[2]
    assert third["input_ids"].tolist() == [[5]]
    assert third["position_ids"].tolist() == [[4]]
    assert float(third["past_key_values.0.key"].ravel()[0]) == 2.0

    bounded, bounded_feeds = _decoder(
        monkeypatch,
        tmp_path / "bounded",
        config=config,
        tokenizer_config=tokenizer_config,
        ids=[1, 2, 3],
        vocab={"<eos>": 8, "<pad>": 9},
        output_tokens=[4, 5, 6, 7],
        past_shape=(1, 3, 2, 2),
    )
    assert bounded.generate([{"role": "user", "content": "x"}], max_tokens=2) == "t4 t5"
    assert len(bounded_feeds) == 2

    truncated, truncated_feeds = _decoder(
        monkeypatch,
        tmp_path / "long",
        config={**config, "max_position_embeddings": 256},
        tokenizer_config=tokenizer_config,
        ids=list(range(1, 401)),
        output_tokens=[4],
        past_shape=(1, 3, 2, 2),
    )
    truncated.generate([{"role": "user", "content": "long"}], max_tokens=10)
    kept = truncated_feeds[0]["input_ids"].tolist()[0]
    assert len(kept) == 246
    assert kept[0] == 400 - 246 + 1


def test_chat_formatting_chatml_plain_auto_and_empty_messages(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    messages = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "hi"},
    ]
    chatml = (
        "<|im_start|>system\nsys<|im_end|>\n<|im_start|>user\nhi<|im_end|>\n<|im_start|>assistant\n"
    )
    assert small_llm._format_messages(messages, "chatml", prefer_chatml=False) == chatml
    assert small_llm._format_messages(messages, "plain", prefer_chatml=True) == "sys\n\nhi\n"
    assert small_llm._format_messages(messages, "auto", prefer_chatml=True) == chatml
    assert small_llm._format_messages(messages, "auto", prefer_chatml=False) == "sys\n\nhi\n"
    assert small_llm._format_messages([], "chatml", prefer_chatml=True) == (
        "<|im_start|>assistant\n"
    )
    assert small_llm._format_messages([], "plain", prefer_chatml=False) == "\n"
    blanks = [{"role": "user", "content": ""}, {"role": "assistant", "content": " "}]
    assert isinstance(small_llm._format_messages(blanks, "chatml", prefer_chatml=True), str)
    assert isinstance(small_llm._format_messages(blanks, "plain", prefer_chatml=False), str)

    with_chatml, _ = _decoder(
        monkeypatch,
        tmp_path / "a",
        config={"num_key_value_heads": 1, "num_attention_heads": 1, "hidden_size": 2},
        tokenizer_config={"chat_template": "<|im_start|>user\n{{ content }}"},
        ids=[1],
    )
    without, _ = _decoder(
        monkeypatch,
        tmp_path / "b",
        config={"num_key_value_heads": 1, "num_attention_heads": 1, "hidden_size": 2},
        tokenizer_config={"chat_template": "plain {{ content }}"},
        ids=[1],
    )
    assert with_chatml._prefer_chatml is True
    assert without._prefer_chatml is False
    empty, _ = _decoder(
        monkeypatch,
        tmp_path / "c",
        config={"num_key_value_heads": 1, "num_attention_heads": 1, "hidden_size": 2},
        tokenizer_config={},
        ids=[],
    )
    assert empty.generate([], max_tokens=4) == ""


def test_status_fields_do_not_load_weights_or_expose_key(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(rt, "SMALL_LLM", True)
    monkeypatch.setattr(rt, "SMALL_LLM_PROVIDER", "openai")
    monkeypatch.setattr(rt, "SMALL_LLM_BASE_URL", "http://127.0.0.1:8000/v1")
    monkeypatch.setattr(rt, "SMALL_LLM_MODEL", "small-model")
    monkeypatch.setattr(rt, "SMALL_LLM_API_KEY", "sk-must-not-leak")
    monkeypatch.setattr(rt, "SMALL_LLM_DIR", str(tmp_path))
    monkeypatch.setattr(rt, "SMALL_LLM_CHAT_FORMAT", "chatml")
    monkeypatch.setattr(rt, "SMALL_LLM_RATIO", 0.25)
    monkeypatch.setattr(rt, "SMALL_LLM_TASKS", ("summary", "distill"))
    monkeypatch.setattr(rt, "SMALL_LLM_TIMEOUT_MS", 30000)
    monkeypatch.setattr(rt, "SMALL_LLM_FALLBACK", True)
    monkeypatch.setattr(rt, "SMALL_LLM_MAX_TOKENS", 512)
    view = small_llm.status()
    assert set(view) == {
        "enabled",
        "provider",
        "model",
        "base_url",
        "directory",
        "chat_format",
        "ready",
        "loaded",
        "ratio",
        "tasks",
        "timeout_ms",
        "fallback",
        "max_tokens",
    }
    assert view["loaded"] is False
    assert "sk-must-not-leak" not in repr(view)
    assert small_llm.get_provider(load=False) is None
    assert small_llm.status()["loaded"] is False


def test_default_off_task_empty_and_primary_fallback_never_call_small_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    primary = FakeLLM()
    primary.responses = ["primary-1", "primary-2"]
    monkeypatch.setattr(rt, "memory", SimpleNamespace(llm=primary))
    _configure(monkeypatch, enabled=False)
    provider = _Provider()
    monkeypatch.setattr(small_llm, "get_provider", lambda: provider)
    assert rt._llm_summary("hello", task="summary") == "primary-1"
    assert rt._llm_summary("hello", task="") == "primary-2"
    assert provider.calls == []

    _configure(monkeypatch, enabled=True, ratio=0.0)
    primary.responses = ["primary-3"]
    assert rt._llm_summary("hello", task="summary") == "primary-3"
    assert provider.calls == []
    assert metrics._small_llm_requests == {}
    assert metrics._small_llm_fallbacks == {}


def test_routing_ratio_bucket_is_stable_and_task_scoped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _configure(monkeypatch, enabled=True, ratio=1.0, tasks=("summary",))
    assert small_llm.should_route("summary") is True
    assert small_llm.should_route("distill") is False
    assert small_llm.should_route("") is False
    _configure(monkeypatch, enabled=True, ratio=0.0, tasks=("summary",))
    assert small_llm.should_route("summary") is False
    assert small_llm.should_route("summary", sample="anything") is False

    _configure(monkeypatch, enabled=True, ratio=0.5, tasks=("summary",))
    sample = "same input text"
    assert small_llm.should_route("summary", sample=sample) is small_llm.should_route(
        "summary", sample=sample
    )
    bucket = small_llm._ratio_bucket("summary", sample)
    assert 0.0 <= bucket < 1.0
    assert small_llm.should_route("summary", sample=sample) is (bucket < 0.5)
    monkeypatch.setattr(rt, "SMALL_LLM_MODEL", "other-model")
    assert small_llm._ratio_bucket("summary", sample) != bucket
    monkeypatch.setattr(rt, "SMALL_LLM_MODEL", "small-model")
    monkeypatch.setattr(rt, "SMALL_LLM_DIR", "/other/dir")
    assert small_llm._ratio_bucket("summary", sample) != bucket


def test_maybe_generate_records_ok_empty_error_unavailable_and_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _configure(monkeypatch, enabled=True, ratio=1.0, tasks=("summary", "distill"))
    provider = _Provider([" short answer ", ""])
    monkeypatch.setattr(small_llm, "get_provider", lambda: provider)
    assert (
        small_llm.maybe_generate([{"role": "user", "content": "x"}], task="summary")
        == "short answer"
    )
    assert provider.calls and provider.calls[0][1] == 128
    assert small_llm.maybe_generate([{"role": "user", "content": "x"}], task="summary") is None
    assert metrics._small_llm_requests == {("summary", "ok"): 1, ("summary", "empty"): 1}
    assert metrics._small_llm_fallbacks == {"summary": 1}

    provider.answers = [RuntimeError("boom")]
    assert small_llm.maybe_generate([{"role": "user", "content": "x"}], task="distill") is None
    assert metrics._small_llm_requests[("distill", "error")] == 1
    assert metrics._small_llm_fallbacks["distill"] == 1

    monkeypatch.setattr(small_llm, "get_provider", lambda: None)
    assert small_llm.maybe_generate([{"role": "user", "content": "x"}], task="distill") is None
    assert metrics._small_llm_requests[("distill", "unavailable")] == 1
    assert metrics._small_llm_fallbacks["distill"] == 2


def test_maybe_generate_timeout_and_busy_fallback_without_blocking_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _configure(monkeypatch, enabled=True, ratio=1.0, tasks=("summary",))
    started = threading.Event()
    release = threading.Event()
    done = threading.Event()

    class SlowProvider:
        def generate(self, messages: list[dict[str, str]], *, max_tokens: int) -> str:
            del messages, max_tokens
            started.set()
            release.wait(2)
            done.set()
            return "late"

    monkeypatch.setattr(small_llm, "get_provider", lambda: SlowProvider())
    monkeypatch.setattr(rt, "SMALL_LLM_TIMEOUT_MS", 20)
    before = time.perf_counter()
    assert small_llm.maybe_generate([{"role": "user", "content": "x"}], task="summary") is None
    assert time.perf_counter() - before < 0.3
    assert metrics._small_llm_requests[("summary", "timeout")] == 1
    assert metrics._small_llm_fallbacks["summary"] == 1
    release.set()
    assert done.wait(1)
    time.sleep(0.05)

    started.clear()
    release.clear()
    done.clear()
    monkeypatch.setattr(rt, "SMALL_LLM_TIMEOUT_MS", 5000)
    outcome: dict[str, Any] = {}

    def first_call() -> None:
        outcome["first"] = small_llm.maybe_generate(
            [{"role": "user", "content": "x"}], task="summary"
        )

    thread = threading.Thread(target=first_call)
    thread.start()
    assert started.wait(1)
    busy_started = time.perf_counter()
    assert small_llm.maybe_generate([{"role": "user", "content": "x"}], task="summary") is None
    assert time.perf_counter() - busy_started < 0.3
    assert metrics._small_llm_requests[("summary", "busy")] == 1
    assert metrics._small_llm_fallbacks["summary"] == 2
    release.set()
    thread.join(2)
    assert outcome["first"] == "late"
    assert metrics._small_llm_requests[("summary", "ok")] == 1


def test_fallback_disabled_raises_and_does_not_call_primary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    primary = FakeLLM()
    monkeypatch.setattr(rt, "memory", SimpleNamespace(llm=primary))
    _configure(monkeypatch, enabled=True, ratio=1.0, tasks=("summary",))
    monkeypatch.setattr(rt, "SMALL_LLM_FALLBACK", False)
    provider = _Provider([""])
    monkeypatch.setattr(small_llm, "get_provider", lambda: provider)
    with pytest.raises(RuntimeError):
        rt._llm_summary("prompt", task="summary")
    assert primary.calls == []

    monkeypatch.setattr(small_llm, "get_provider", lambda: None)
    with pytest.raises(RuntimeError):
        rt._llm_summary("prompt", task="summary")
    assert primary.calls == []


def test_small_model_answer_is_returned_and_primary_used_after_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    primary = FakeLLM()
    primary.responses = ["primary"]
    monkeypatch.setattr(rt, "memory", SimpleNamespace(llm=primary))
    _configure(monkeypatch, enabled=True, ratio=1.0, tasks=("summary",))
    provider = _Provider(["small result", ""])
    monkeypatch.setattr(small_llm, "get_provider", lambda: provider)
    assert rt._llm_summary("prompt", task="summary") == "small result"
    assert primary.calls == []
    assert provider.calls[0][0][0]["role"] == "system"
    assert rt._llm_summary("prompt", task="summary") == "primary"
    assert len(primary.calls) == 1
    assert metrics._small_llm_fallbacks["summary"] == 1


def test_background_task_names_are_passed_and_defaults_control_routing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = Path(__file__).resolve().parents[1]
    sources = [
        (root / "app/ai_memory_background.py").read_text(encoding="utf-8"),
        (root / "app/ai_memory_reflect.py").read_text(encoding="utf-8"),
        (root / "app/query_rewrite.py").read_text(encoding="utf-8"),
        (root / "app/brief_compress.py").read_text(encoding="utf-8"),
        (root / "app/skill_drafts.py").read_text(encoding="utf-8"),
    ]
    joined = "\n".join(sources)
    for task in (
        "summary",
        "distill",
        "evolve",
        "topic_card",
        "absorb",
        "relink",
        "reflect",
        "query_rewrite",
        "brief_compress",
        "skill_draft",
    ):
        assert f'task="{task}"' in joined
        assert task in rt.SMALL_LLM_TASK_NAMES
    assert set(rt.SMALL_LLM_TASK_NAMES) >= set(rt._SMALL_LLM_DEFAULT_TASKS)
    _configure(
        monkeypatch,
        enabled=True,
        ratio=1.0,
        tasks=rt._SMALL_LLM_DEFAULT_TASKS,
    )
    for task in rt._SMALL_LLM_DEFAULT_TASKS:
        assert small_llm.should_route(task) is True
    for task in ("query_rewrite", "brief_compress", "skill_draft"):
        assert small_llm.should_route(task) is False


def test_small_llm_metrics_render_labels_and_sorted_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _configure(monkeypatch, enabled=True, ratio=1.0, tasks=("summary",))
    provider = _Provider(["ok", ""])
    monkeypatch.setattr(small_llm, "get_provider", lambda: provider)
    small_llm.maybe_generate([{"role": "user", "content": "x"}], task="summary")
    small_llm.maybe_generate([{"role": "user", "content": "x"}], task="summary")
    monkeypatch.setattr(metrics, "_onnx_requests", {})
    monkeypatch.setattr(metrics, "_onnx_duration", {})
    monkeypatch.setattr(metrics, "_onnx_flagged", {})
    text = metrics.render()
    assert 'ai_memory_small_llm_requests_total{task="summary",outcome="empty"} 1' in text
    assert 'ai_memory_small_llm_requests_total{task="summary",outcome="ok"} 1' in text
    assert 'ai_memory_small_llm_fallbacks_total{task="summary"} 1' in text
    assert text.index('requests_total{task="summary",outcome="empty"}') < text.index(
        'requests_total{task="summary",outcome="ok"}'
    )


def test_small_llm_status_in_memory_health_and_health_report(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(rt, "QDRANT_CLIENT", None)
    expected = {"enabled": True, "provider": "onnx", "model": "m", "ready": True}
    monkeypatch.setattr(small_llm, "status", lambda: dict(expected))
    assert bg.memory_health()["small_llm"] == expected
    monkeypatch.setattr("app.graphiti_memory.enabled", lambda: False)
    monkeypatch.setattr("app.conflict_review.health_summary", lambda: {})
    report = health_report.build()
    assert report["small_llm"] == expected
    assert "onnx" in report

    def fail() -> dict[str, Any]:
        raise RuntimeError("boom")

    monkeypatch.setattr(small_llm, "status", fail)
    assert bg._small_llm_status() == {"enabled": False, "error": "status_unavailable"}
    from app import onnx_status

    monkeypatch.setattr(onnx_status, "health_payload", fail)
    fallback = health_report.build()
    assert fallback["small_llm"] == {"enabled": False}
    assert fallback["onnx"] == {"enabled": False}
