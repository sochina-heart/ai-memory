"""召回消融：variant 解析、参数透传、run/ablate 共用打分循环。"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location(
    "eval_recall_script", ROOT / "scripts" / "eval-recall.py"
)
assert _spec and _spec.loader
eval_recall = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(eval_recall)


def _questions(tmp_path: Path, items: list[dict[str, Any]] | None = None) -> Path:
    path = tmp_path / "questions.json"
    path.write_text(
        json.dumps(
            {
                "items": items if items is not None else [{"id": "gold", "question": "q"}],
                "abstain": ["a question nobody recorded"],
            }
        ),
        encoding="utf-8",
    )
    return path


def _patch_runtime(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(eval_recall.rt, "_connect_memory", lambda: None)
    monkeypatch.setattr(
        eval_recall.rt,
        "QDRANT_CLIENT",
        SimpleNamespace(count=lambda **_kwargs: SimpleNamespace(count=7)),
    )
    monkeypatch.setattr(eval_recall, "_search", lambda *_a, **_k: ({"ok": True}, 0.0))


# --- variant 解析 ----------------------------------------------------------


def test_parse_variant_baseline_and_empty_body() -> None:
    assert eval_recall._parse_variant("baseline:") == ("baseline", {})
    assert eval_recall._parse_variant("") == ("baseline", {})


def test_parse_variant_coerces_numbers() -> None:
    assert eval_recall._parse_variant("mmr_off:mmr_lambda=1.0") == (
        "mmr_off",
        {"mmr_lambda": 1.0},
    )
    assert eval_recall._parse_variant("rrf_k5:rrf_k=5") == ("rrf_k5", {"rrf_k": 5})
    name, params = eval_recall._parse_variant("pair:rrf_k=5,mmr_lambda=0.9")
    assert name == "pair"
    assert params == {"rrf_k": 5, "mmr_lambda": 0.9}


@pytest.mark.parametrize("spec", ["bad:foo=1", "bad:rrf_k", "bad:=1"])
def test_parse_variant_rejects_unknown_or_malformed(spec: str) -> None:
    with pytest.raises(ValueError):
        eval_recall._parse_variant(spec)


def test_parse_variant_error_lists_allowed_keys() -> None:
    with pytest.raises(ValueError) as caught:
        eval_recall._parse_variant("bad:foo=1")
    for key in ("rrf_k", "rrf_w_dense", "rrf_w_bm25", "rrf_w_entity", "mmr_lambda"):
        assert key in str(caught.value)


# --- 搜索与打分 ------------------------------------------------------------


def test_search_forwards_params(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}

    def fake_memory_search(question: str, **kwargs: Any) -> dict[str, Any]:
        captured["question"] = question
        captured.update(kwargs)
        return {"ok": True, "results": []}

    from app import ai_memory_search

    monkeypatch.setattr(ai_memory_search, "memory_search", fake_memory_search)

    payload, elapsed = eval_recall._search(
        "q", "ai-memory", 5, "hybrid", {"tags": ["ops"], "mmr_lambda": 0.9}
    )

    assert payload == {"ok": True, "results": []}
    assert elapsed >= 0
    assert captured == {
        "question": "q",
        "project": "ai-memory",
        "limit": 5,
        "mode": "hybrid",
        "tags": ["ops"],
        "mmr_lambda": 0.9,
    }


def test_search_without_params_uses_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}

    def fake_memory_search(question: str, **kwargs: Any) -> dict[str, Any]:
        captured.update(kwargs)
        return {"ok": True, "results": []}

    from app import ai_memory_search

    monkeypatch.setattr(ai_memory_search, "memory_search", fake_memory_search)

    eval_recall._search("q", None, 5, "hybrid")

    assert captured == {"project": None, "limit": 5, "mode": "hybrid"}


def test_evaluate_forwards_params_and_counts_abstain(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[dict[str, Any] | None] = []

    def fake_search(question: str, project: str | None, limit: int, mode: str, params=None):
        seen.append(params)
        if question == "q":
            return {"ok": True, "results": [{"id": "other"}, {"id": "gold"}]}, 12.0
        return {"ok": True, "results": []}, 8.0

    monkeypatch.setattr(eval_recall, "_search", fake_search)

    hits, latencies, empty, no_hit = eval_recall._evaluate(
        [{"id": "gold", "question": "q"}],
        ["a question nobody recorded"],
        5,
        "hybrid",
        {"mmr_lambda": 1.0},
    )

    assert seen == [{"mmr_lambda": 1.0}, {"mmr_lambda": 1.0}]
    assert hits[0]["rank"] == 2
    assert latencies == [12.0, 8.0]
    assert (empty, no_hit) == (1, 0)


def test_metrics_skip_failed_queries() -> None:
    hits = [
        {"ok": True, "rank": 1},
        {"ok": True, "rank": 0},
        {"ok": False, "rank": 0},
    ]

    answered, recall, top1 = eval_recall._metrics(hits, [1.0, 2.0])

    assert len(answered) == 2
    assert recall == 0.5
    assert top1 == 0.5


# --- ablate / run ----------------------------------------------------------


def test_ablate_runs_baseline_when_no_variant(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_runtime(monkeypatch)
    seen: list[dict[str, Any] | None] = []

    def fake_evaluate(items, abstain, limit, mode, params=None):
        seen.append(params)
        return [{"ok": True, "rank": 1}], [10.0], 1, 0

    monkeypatch.setattr(eval_recall, "_evaluate", fake_evaluate)
    report = tmp_path / "report.json"

    assert eval_recall.ablate(_questions(tmp_path), report, 5, "hybrid", []) == 0

    body = json.loads(report.read_text(encoding="utf-8"))
    assert seen == [{}]
    assert [row["name"] for row in body["configs"]] == ["baseline"]
    assert body["queries"] == 1
    assert body["abstain_queries"] == 1


def test_ablate_writes_one_row_per_variant(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_runtime(monkeypatch)
    seen: list[dict[str, Any] | None] = []

    def fake_evaluate(items, abstain, limit, mode, params=None):
        seen.append(params)
        return [{"ok": True, "rank": 2}], [20.0, 30.0], 0, 0

    monkeypatch.setattr(eval_recall, "_evaluate", fake_evaluate)
    report = tmp_path / "report.json"

    assert (
        eval_recall.ablate(
            _questions(tmp_path),
            report,
            5,
            "hybrid",
            ["baseline:", "mmr_off:mmr_lambda=1.0"],
        )
        == 0
    )

    body = json.loads(report.read_text(encoding="utf-8"))
    assert seen == [{}, {"mmr_lambda": 1.0}]
    assert [row["name"] for row in body["configs"]] == ["baseline", "mmr_off"]
    assert body["configs"][1]["params"] == {"mmr_lambda": 1.0}
    for row in body["configs"]:
        assert set(row) == {
            "name",
            "params",
            "recall_at_5",
            "top1",
            "misses",
            "median_ms",
            "p99_ms",
            "abstain_empty",
            "abstain_failed",
            "results",
        }
        assert row["recall_at_5"] == 1.0
        assert row["top1"] == 0.0


def test_ablate_rejects_empty_question_set(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_runtime(monkeypatch)
    report = tmp_path / "report.json"

    assert eval_recall.ablate(_questions(tmp_path, items=[]), report, 5, "hybrid", []) == 1
    assert not report.exists()


def test_run_uses_shared_evaluator(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_runtime(monkeypatch)
    seen: list[dict[str, Any] | None] = []

    def fake_evaluate(items, abstain, limit, mode, params=None):
        seen.append(params)
        return (
            [{"ok": True, "rank": 1}, {"ok": True, "rank": 3}, {"ok": True, "rank": 0}],
            [100.0, 200.0, 300.0],
            2,
            0,
        )

    monkeypatch.setattr(eval_recall, "_evaluate", fake_evaluate)
    report = tmp_path / "report.json"

    assert eval_recall.run(_questions(tmp_path), report, 5, "hybrid") == 0

    body = json.loads(report.read_text(encoding="utf-8"))
    assert seen == [None]
    assert body["recall_at_5"] == round(2 / 3, 4)
    assert body["top1"] == round(1 / 3, 4)
    assert body["misses"] == 1
    assert body["queries"] == 1
    assert body["collection"]
