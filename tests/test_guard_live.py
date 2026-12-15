"""Live AstrLink Guard 0.1.3 INT8 checks.

Skipped unless the int8 folder is already on disk. The default location is
gitignored `data/models/astrlink-guard/0.1.3/int8`. `AI_MEMORY_GUARD_LIVE_DIR`
overrides it. This file does not download weights and does not replace the
silent guard used by the rest of the suite.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[1]
_DEFAULT = _ROOT / "data" / "models" / "astrlink-guard" / "0.1.3" / "int8"
_FILES = ("model_int8.onnx", "model_int8.onnx_data", "tokenizer.json", "labels.json")
_KEY = "q7Vt2LmX9pRk4sWz8bNc3yHd6fJg1aE5"
_WORD = "hunter2hunter2"


def _weights() -> Path | None:
    raw = os.environ.get("AI_MEMORY_GUARD_LIVE_DIR", "").strip()
    path = Path(raw).expanduser() if raw else _DEFAULT
    if path.is_dir() and all((path / name).is_file() for name in _FILES):
        return path
    return None


@pytest.fixture(scope="module")
def guard():
    path = _weights()
    if path is None:
        pytest.skip("AstrLink Guard int8 weights are not on this machine")
    from app.guard import open_guard

    model = open_guard(str(path), "both")
    assert model is not None
    return model


def test_detect_ignores_prose_names_addresses_and_format_talk(guard) -> None:
    samples = (
        "今天把部署脚本改成先检查磁盘空间，再重启服务。",
        "key 格式是 sk- 开头，48 位",
        "请联系张伟，邮箱 zhang.wei.example@example.com，地址是北京市朝阳区。",
        "服务在 10.1.2.3，文档见 https://example.com/docs/runbook",
    )
    for text in samples:
        assert guard.detect(text) == []


def test_model_catches_a_prefixless_secret_that_regex_misses(guard) -> None:
    from app.policy import screen

    text = f"the value is {_KEY} for the job"
    spans = guard.detect(text)

    assert [(text[span.start : span.end], span.kind, span.source) for span in spans] == [
        (_KEY, "common_secret", "model")
    ]
    result = screen(text, "both", guard)
    assert result.action == "redact"
    assert result.regex_kinds == {}
    assert result.model_kinds == {"common_secret": 1}
    assert result.model_only == 1
    assert result.regex_only == 0
    assert _KEY not in result.text
    assert result.text == "the value is [REDACTED:common_secret] for the job"


def test_regex_covers_a_repetitive_vendor_key_the_int8_model_misses(guard) -> None:
    from app.policy import screen

    secret = "sk-" + ("a" * 48)
    text = f"note the key {secret} in the runbook"
    assert guard.detect(text) == []

    result = screen(text, "both", guard)
    assert result.action == "redact"
    assert result.regex_kinds == {"sk": 1}
    assert result.model_kinds == {}
    assert result.regex_only == 1
    assert secret not in result.text
    assert result.text == "note the key [REDACTED:sk] in the runbook"


def test_bare_vendor_key_is_rejected_when_redaction_would_empty_it(guard) -> None:
    from app.policy import screen

    secret = "sk-" + ("a" * 48)
    result = screen(secret, "both", guard)
    assert result.action == "reject"
    assert result.chars_out == 0


def test_long_text_still_finds_the_secret_across_windows(guard) -> None:
    from app.policy import screen

    text = ("普通说明。" * 200) + f" {_KEY} " + ("收尾。" * 40)
    spans = guard.detect(text)

    assert [text[span.start : span.end] for span in spans] == [_KEY]
    result = screen(text, "both", guard)
    assert result.action == "redact"
    assert result.regex_kinds == {}
    assert result.model_only == 1
    assert _KEY not in result.text
    assert "[REDACTED:common_secret]" in result.text


def test_five_policies_on_one_live_detection(guard) -> None:
    from app.policy import screen

    text = f'config sets api_key = "{_KEY}" before boot'
    expected = {
        "reject": "reject",
        "both": "redact",
        "allow": "store",
        "regex": "redact",
        "model": "redact",
    }
    for policy, action in expected.items():
        result = screen(text, policy, guard)
        assert result.action == action
        assert result.regex_kinds == {"assignment": 1}
        assert result.model_kinds == {"common_secret": 1}
        assert result.overlap == 1
        if action == "store":
            assert result.text == text
        elif action == "redact":
            assert _KEY not in result.text
        else:
            assert result.text == text
            assert result.chars_out == 0

    model_only = screen(text, "model", guard)
    assert model_only.text == 'config sets api_key = "[REDACTED:common_secret]" before boot'


def test_live_log_records_counts_without_the_secret(guard) -> None:
    from app.policy import log_screen, screen

    text = f"密码是 {_WORD}"
    result = screen(text, "both", guard)
    assert result.action == "redact"
    assert result.regex_kinds == {}
    assert _WORD not in result.text

    records: list[logging.LogRecord] = []
    handler = logging.Handler()
    handler.emit = records.append  # type: ignore[method-assign]
    logger = logging.getLogger("ai-memory-mcp.secret")
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    try:
        log_screen("memory_add", result)
        log_screen("memory_add", screen("今天只是普通记录。", "both", guard))
    finally:
        logger.removeHandler(handler)

    assert len(records) == 1
    message = records[0].getMessage()
    assert _WORD not in message
    assert _KEY not in message
    assert "model_only=1" in message
    assert "model_status=ok" in message
    assert "action=redact" in message
