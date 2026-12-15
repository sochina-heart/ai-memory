from pathlib import Path

import pytest

from app.env import read_bool, read_float, read_int, read_str, set_env_file


def test_read_str_uses_default_for_unset_and_blank_values(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AI_MEMORY_TEST_VALUE", raising=False)
    assert read_str("AI_MEMORY_TEST_VALUE", "fallback") == "fallback"

    monkeypatch.setenv("AI_MEMORY_TEST_VALUE", "   ")
    assert read_str("AI_MEMORY_TEST_VALUE", "fallback") == "fallback"


def test_read_str_strips_and_requires_values_without_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AI_MEMORY_TEST_VALUE", "  token  ")
    assert read_str("AI_MEMORY_TEST_VALUE") == "token"

    monkeypatch.setenv("AI_MEMORY_TEST_VALUE", "")
    with pytest.raises(RuntimeError, match="AI_MEMORY_TEST_VALUE"):
        read_str("AI_MEMORY_TEST_VALUE")


@pytest.mark.parametrize("raw", ["1", "true", "YES", " on "])
def test_read_bool_accepts_truthy_values(monkeypatch: pytest.MonkeyPatch, raw: str) -> None:
    monkeypatch.setenv("AI_MEMORY_TEST_FLAG", raw)
    assert read_bool("AI_MEMORY_TEST_FLAG") is True


@pytest.mark.parametrize("raw", ["0", "false", "off", "no"])
def test_read_bool_accepts_falsey_values(monkeypatch: pytest.MonkeyPatch, raw: str) -> None:
    monkeypatch.setenv("AI_MEMORY_TEST_FLAG", raw)
    assert read_bool("AI_MEMORY_TEST_FLAG", True) is False


def test_read_bool_rejects_garbage(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AI_MEMORY_TEST_FLAG", "ture")
    with pytest.raises(RuntimeError, match="AI_MEMORY_TEST_FLAG"):
        read_bool("AI_MEMORY_TEST_FLAG", True)


def test_read_int_and_float_fall_back_on_blank_and_reject_garbage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("AI_MEMORY_TEST_NUMBER", raising=False)
    assert read_int("AI_MEMORY_TEST_NUMBER", 7) == 7
    assert read_float("AI_MEMORY_TEST_NUMBER", 1.5) == 1.5

    monkeypatch.setenv("AI_MEMORY_TEST_NUMBER", "12")
    assert read_int("AI_MEMORY_TEST_NUMBER", 7) == 12
    assert read_float("AI_MEMORY_TEST_NUMBER", 1.5) == 12.0

    monkeypatch.setenv("AI_MEMORY_TEST_NUMBER", "12s")
    with pytest.raises(RuntimeError, match="AI_MEMORY_TEST_NUMBER"):
        read_int("AI_MEMORY_TEST_NUMBER", 7)
    with pytest.raises(RuntimeError, match="AI_MEMORY_TEST_NUMBER"):
        read_float("AI_MEMORY_TEST_NUMBER", 1.5)


def test_set_env_file_replaces_embed_keys_and_keeps_the_rest(tmp_path: Path) -> None:
    path = tmp_path / ".env"
    path.write_text(
        "AI_MEMORY_API_KEY=secret\n"
        "AI_MEMORY_EMBED_MODEL=qwen3-embedding-0.6b\n"
        "AI_MEMORY_EMBED_MODEL=old\n# keep\n"
    )
    set_env_file(
        path,
        {"AI_MEMORY_EMBED_MODEL": "text-embedding-v4", "AI_MEMORY_EMBED_DIMS": "1024"},
    )
    text = path.read_text()
    assert "AI_MEMORY_API_KEY=secret" in text
    assert "# keep" in text
    assert text.count("AI_MEMORY_EMBED_MODEL=") == 1
    assert "AI_MEMORY_EMBED_MODEL=text-embedding-v4" in text
    assert "AI_MEMORY_EMBED_DIMS=1024" in text
    assert "secret" in text
