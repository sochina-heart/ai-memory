"""memory_brief 压缩质量评测：指标、报告、脚本、接口与页面。"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from typing import Any

import pytest

from app import ai_memory_runtime as rt
from app import ai_memory_search as search_mod
from app import brief_compress, brief_eval, dashboard, onnx_support
from app.activity import ActivityLog


@pytest.fixture(autouse=True)
def sandbox(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(rt, "ROOT", tmp_path)
    monkeypatch.setattr(rt, "QDRANT_CLIENT", object())
    monkeypatch.setattr(rt, "BRIEF_COMPRESS", False)
    monkeypatch.setattr(rt, "BRIEF_COMPRESS_TIMEOUT_MS", 3000)
    monkeypatch.setattr(rt, "BRIEF_COMPRESS_CACHE_TTL", 3600.0)
    monkeypatch.setattr(rt, "BRIEF_COMPRESS_MAX_TOKENS", 4096)
    monkeypatch.setattr(rt, "LLM_MODEL", "judge-model")
    monkeypatch.setattr(brief_compress, "_RUNNER", onnx_support.BoundedRunner("test brief eval"))
    brief_compress.clear_cache()


def _brief_stub(monkeypatch: pytest.MonkeyPatch, body: dict[str, Any]) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []

    def fake(**kwargs: Any) -> tuple[dict[str, Any], str]:
        calls.append(kwargs)
        return body, "memory_brief"

    monkeypatch.setattr(search_mod, "_memory_brief_body", fake)
    return calls


def test_run_reports_read_errors_and_empty_memories_without_raising(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _brief_stub(monkeypatch, {"ok": False, "error": "brief 读取失败"})
    assert brief_eval.run() == {"ok": False, "error": "brief 读取失败"}
    _brief_stub(monkeypatch, {"ok": True, "memories": [], "core": []})
    assert brief_eval.run() == {"ok": False, "error": "brief 没有可评测的记忆"}


def test_run_forces_compression_and_reports_quality_fields(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    body = {
        "ok": True,
        "memories": [
            {
                "id": "m1",
                "category": "fact",
                "memory": "port 6333 path /srv/data/foo user_name-1 API_KEY 50%",
            },
            {"id": "m2", "category": "fact", "memory": "plain words only"},
        ],
        "core": [{"id": "c1", "memory": "core stays whole"}],
    }
    calls = _brief_stub(monkeypatch, body)
    monkeypatch.setattr(
        rt,
        "_llm_summary",
        lambda prompt, **kwargs: json.dumps(
            {
                "items": [
                    {"id": "m1", "summary": "port 6333 path /srv/data/foo API_KEY"},
                    {"id": "m2", "summary": "plain words only"},
                ]
            }
        ),
    )
    out = tmp_path / "report.json"
    result = brief_eval.run(project="p", limit=5, budget=1, timeout_ms=2500, report_path=out)
    assert result["ok"] is True
    assert rt.BRIEF_COMPRESS is False and rt.BRIEF_COMPRESS_CACHE_TTL == 3600.0
    assert calls and calls[0]["project"] == "p" and calls[0]["limit"] == 5
    assert calls[0]["include_global"] is True and calls[0]["include_cold"] is True
    summary = result["summary"]
    for key in (
        "items",
        "compressed_items",
        "total_before_chars",
        "total_after_chars",
        "compression_ratio",
        "tokens_before",
        "tokens_after",
        "key_tokens_total",
        "key_tokens_kept",
        "key_retention",
        "items_full_key_retention",
        "fallback",
        "core_unchanged",
        "elapsed_ms",
        "model",
    ):
        assert key in summary
    assert summary["items"] == 2 and summary["compressed_items"] == 1
    assert summary["compression_ratio"] < 1.0
    assert summary["key_tokens_total"] >= 3 and summary["key_retention"] < 1.0
    assert summary["fallback"] is False and summary["core_unchanged"] is True
    assert summary["model"] == "judge-model"
    row = result["items"][0]
    for key in (
        "id",
        "before_chars",
        "after_chars",
        "ratio",
        "key_tokens",
        "key_tokens_kept",
        "key_tokens_total",
        "key_tokens_kept_count",
        "key_retention",
        "compressed",
        "before",
        "after",
    ):
        assert key in row
    assert row["compressed"] is True and row["after_chars"] < row["before_chars"]
    assert row["key_tokens_kept_count"] == len(row["key_tokens_kept"])
    assert Path(result["report"]).is_file()
    assert Path(result["report"]).parent == tmp_path / "data" / "brief-compress"
    assert (tmp_path / "data" / "brief-compress" / "latest.json").is_file()
    assert json.loads(out.read_text(encoding="utf-8"))["summary"] == summary


def test_key_tokens_case_insensitive_and_fallback_keeps_core(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tokens = brief_eval._key_tokens("port 6333 path /srv/data/foo user_name-1 API_KEY 50%")
    for token in ("6333", "/srv/data/foo", "user_name-1", "API_KEY", "50"):
        assert token in tokens
    row = brief_eval._item_row(
        {"id": "m1", "memory": "API_KEY 6333 user_name-1"},
        {"id": "m1", "memory": "api_key 6333 user_name-1", "compressed": True},
    )
    assert row["key_retention"] == 1.0 and row["key_tokens_kept_count"] == row["key_tokens_total"]
    no_tokens = brief_eval._item_row(
        {"id": "m2", "memory": "plain words"}, {"id": "m2", "memory": "plain"}
    )
    assert no_tokens["key_tokens_total"] == 0 and no_tokens["key_retention"] == 1.0

    body = {
        "ok": True,
        "memories": [{"id": "m1", "memory": "x" * 200}],
        "core": [{"id": "c1", "memory": "core text"}],
    }
    _brief_stub(monkeypatch, body)

    def fail(prompt: str, **kwargs: Any) -> str:
        raise RuntimeError("model down")

    monkeypatch.setattr(rt, "_llm_summary", fail)
    result = brief_eval.run(budget=1)
    assert result["ok"] is True
    assert result["summary"]["fallback"] is True
    assert result["summary"]["core_unchanged"] is True
    assert result["summary"]["compressed_items"] == 0


def test_eval_brief_script_arguments_and_snapshot_dashboard_route(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    root = Path(__file__).resolve().parents[1]
    spec = importlib.util.spec_from_file_location(
        "eval_brief_script", root / "scripts/eval-brief-compress.py"
    )
    assert spec and spec.loader
    script = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(script)
    captured: dict[str, Any] = {}

    def fake_run(**kwargs: Any) -> dict[str, Any]:
        captured.update(kwargs)
        return {
            "ok": True,
            "report": str(tmp_path / "r.json"),
            "summary": {
                "items": 1,
                "compressed_items": 1,
                "compression_ratio": 0.5,
                "total_before_chars": 10,
                "total_after_chars": 5,
                "key_tokens_kept": 1,
                "key_tokens_total": 2,
                "key_retention": 0.5,
                "core_unchanged": True,
                "fallback": False,
                "elapsed_ms": 1.0,
            },
        }

    monkeypatch.setattr(script.brief_eval, "run", fake_run)
    out = tmp_path / "out.json"
    assert (
        script.main(
            [
                "--project",
                " proj ",
                "--limit",
                "99",
                "--budget",
                "5",
                "--timeout-ms",
                "2500",
                "--report",
                str(out),
            ]
        )
        == 0
    )
    assert captured["project"] == "proj" and captured["limit"] == 30
    assert captured["budget"] == 5 and captured["timeout_ms"] == 2500
    assert captured["report_path"] == out
    monkeypatch.setattr(
        script.brief_eval, "run", lambda **k: {"ok": False, "error": "brief 读取失败"}
    )
    assert script.main(["--limit", "0"]) == 1

    folder = tmp_path / "data" / "brief-compress"
    folder.mkdir(parents=True)
    report = {
        "meta": {"ran_at": "now", "llm_model": "judge-model"},
        "summary": {"items": 1, "key_retention": 1.0},
        "items": [{"id": "m1", "before_chars": 10, "after_chars": 5}],
    }
    (folder / "latest.json").write_text(json.dumps(report), encoding="utf-8")
    (folder / "brief-1.json").write_text(json.dumps(report), encoding="utf-8")
    monkeypatch.setattr(rt, "BRIEF_COMPRESS", True)
    view = brief_eval.snapshot()
    for key in (
        "enabled",
        "timeout_ms",
        "cache_ttl",
        "has_report",
        "meta",
        "summary",
        "items",
        "reports",
    ):
        assert key in view
    assert view["enabled"] is True and view["summary"]["items"] == 1
    assert view["reports"][0]["file"] == "brief-1.json"
    journal = ActivityLog(tmp_path, enabled=False)
    status, payload = dashboard.handle(
        "GET", "/dashboard/brief-compress-eval", {}, None, journal=journal
    )
    assert status == 200 and payload["enabled"] is True and payload["items"][0]["id"] == "m1"


def test_brief_compress_page_and_readonly_contract() -> None:
    page = (Path(__file__).resolve().parents[1] / "web/src/pages/DiagnosticsPage.tsx").read_text(
        encoding="utf-8"
    )
    for text in (
        "简报压缩",
        "压缩开关",
        "条目",
        "已压缩",
        "字数比",
        "关键标识保留",
        "核心槽未变",
        "耗时",
        "回退",
        "逐条压缩结果",
        "还没有报告。在服务器上运行 scripts/eval-brief-compress.py。",
    ):
        assert text in page
    start = page.index("function BriefCompressPanel")
    end = page.index("export function DiagnosticsPage", start)
    panel = page[start:end]
    assert "memory_add" not in panel and "saveConfig" not in panel
    assert "brief-compress-eval" not in panel  # load helper lives in api.ts
    api = (Path(__file__).resolve().parents[1] / "web/src/api.ts").read_text(encoding="utf-8")
    assert "/dashboard/brief-compress-eval" in api
