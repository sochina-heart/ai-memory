"""语言模型档案上的「测评造题」勾选：公开字段、唯一性与密钥解密。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from app import secret_store


def _store(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> secret_store.SecretStore:
    """一份临时密钥库，eval_generate_profile() 也走同一份路径和密钥。"""
    database = tmp_path / "secrets.sqlite"
    key_file = tmp_path / "secrets.key"
    monkeypatch.setenv("AI_MEMORY_SECRETS_PATH", str(database))
    monkeypatch.setenv("AI_MEMORY_SECRETS_KEY_FILE", str(key_file))
    monkeypatch.delenv("AI_MEMORY_SECRETS_KEY", raising=False)
    key_file.write_text("wrapping-key-for-tests\n")
    key_file.chmod(0o600)
    return secret_store.SecretStore.open(database, "wrapping-key-for-tests")


def _llm(
    name: str,
    *,
    model: str = "model-x",
    base: str = "http://llm.example/v1",
    key: str = "sk-x",
    eval_generate: bool | None = None,
) -> tuple[str, dict[str, Any], dict[str, str], bool]:
    public: dict[str, Any] = {"model": model, "base_url": base}
    if eval_generate is not None:
        public["eval_generate"] = eval_generate
    return name, public, {"api_key": key}, eval_generate is True


def _save(store: secret_store.SecretStore, spec: tuple, *, select: bool = False) -> None:
    name, public, secret, _ = spec
    store.save("llm", name, public, secret, select=select)


def test_saving_the_mark_keeps_it_public_and_the_secret_decryptable(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    store = _store(monkeypatch, tmp_path)
    try:
        _save(
            store,
            _llm("writer", model="writer-model", key="sk-writer", eval_generate=True),
            select=True,
        )
        listed = store.list_public("llm")
        public, secret = store.get_profile("llm", "writer")
    finally:
        store.close()
    assert listed[0]["public"]["eval_generate"] is True
    assert public["eval_generate"] is True
    assert secret["api_key"] == "sk-writer"


def test_only_one_profile_keeps_the_mark_and_the_other_secret_still_opens(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    store = _store(monkeypatch, tmp_path)
    try:
        _save(store, _llm("first", key="sk-first", eval_generate=True))
        _save(store, _llm("second", key="sk-second", eval_generate=True))
        first_public, first_secret = store.get_profile("llm", "first")
        second_public, second_secret = store.get_profile("llm", "second")
    finally:
        store.close()
    # 公开字段参与加密标签，清掉标记的那条要重新封口，密钥仍须能解开。
    assert "eval_generate" not in first_public
    assert first_secret["api_key"] == "sk-first"
    assert second_public["eval_generate"] is True
    assert second_secret["api_key"] == "sk-second"


@pytest.mark.parametrize("extra", [{"eval_generate": False}, {}], ids=["false", "omitted"])
def test_unchecking_leaves_no_field_in_public_config(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, extra: dict[str, bool]
) -> None:
    store = _store(monkeypatch, tmp_path)
    try:
        _save(store, _llm("writer", key="sk-writer", eval_generate=True))
        public_fields = {"model": "model-x", "base_url": "http://llm.example/v1", **extra}
        store.save("llm", "writer", public_fields, {"api_key": "sk-writer"}, select=True)
        public, secret = store.get_profile("llm", "writer")
    finally:
        store.close()
    assert "eval_generate" not in public
    assert secret["api_key"] == "sk-writer"


def test_the_mark_never_reaches_process_environ_and_default_choice_is_untouched(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    store = _store(monkeypatch, tmp_path)
    try:
        _save(store, _llm("default", model="default-model", key="sk-default"), select=True)
        _save(store, _llm("writer", model="writer-model", key="sk-writer", eval_generate=True))
        env = store.export_environ()
        selected_public, _ = store.get_selected("llm")
    finally:
        store.close()
    assert not any("EVAL" in key.upper() for key in env)
    assert env["AI_MEMORY_LLM_MODEL"] == "default-model"
    assert env["AI_MEMORY_API_KEY"] == "sk-default"
    # 勾了「造题」的那条不该顶掉默认模型。
    assert selected_public["model"] == "default-model"
    assert "eval_generate" not in selected_public


def test_an_embedding_profile_cannot_carry_the_field(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    store = _store(monkeypatch, tmp_path)
    try:
        with pytest.raises(secret_store.SecretError):
            store.save(
                "embedding",
                "emb",
                {
                    "model": "embed-model",
                    "base_url": "http://embed.example/v1",
                    "dims": 768,
                    "eval_generate": True,
                },
                {"api_key": "sk-embed"},
                select=True,
            )
    finally:
        store.close()


def test_eval_generate_profile_is_none_without_a_mark(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    store = _store(monkeypatch, tmp_path)
    try:
        _save(store, _llm("plain", model="plain-model", key="sk-plain"))
    finally:
        store.close()
    assert secret_store.eval_generate_profile() is None


def test_eval_generate_profile_returns_the_marked_name_model_and_secret(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    store = _store(monkeypatch, tmp_path)
    try:
        _save(store, _llm("plain", model="plain-model", key="sk-plain"))
        _save(
            store,
            _llm("writer", model="writer-model", key="sk-writer", eval_generate=True),
        )
    finally:
        store.close()
    marked = secret_store.eval_generate_profile()
    assert marked is not None
    name, public, secret = marked
    assert name == "writer"
    assert public["model"] == "writer-model"
    assert public["eval_generate"] is True
    assert secret["api_key"] == "sk-writer"
