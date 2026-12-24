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


def _gold_client(points: dict[str, dict[str, Any]]) -> SimpleNamespace:
    def retrieve(*, collection_name: str, ids: list[str], **_kwargs: Any) -> list[Any]:
        del collection_name
        return [
            SimpleNamespace(id=memory_id, payload=points[memory_id])
            for memory_id in ids
            if memory_id in points
        ]

    return SimpleNamespace(
        retrieve=retrieve,
        count=lambda **_kwargs: SimpleNamespace(count=len(points)),
    )


def _run_with_gold(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    points: dict[str, dict[str, Any]],
    items: list[dict[str, Any]],
    hits: dict[str, list[str]] | None = None,
) -> tuple[dict[str, Any], list[tuple[str, Any]]]:
    monkeypatch.setattr(eval_recall.rt, "_connect_memory", lambda: None)
    monkeypatch.setattr(eval_recall.rt, "QDRANT_CLIENT", _gold_client(points))
    mapping = hits or {}
    searches: list[tuple[str, Any]] = []

    def fake_search(question: str, project: str | None, limit: int, mode: str, params=None):
        del limit, mode, params
        searches.append((question, project))
        return {"ok": True, "results": [{"id": item} for item in mapping.get(question, [])]}, 1.0

    monkeypatch.setattr(eval_recall, "_search", fake_search)
    report = tmp_path / "report.json"
    assert eval_recall.run(_questions(tmp_path, items), report, 5, "hybrid") == 0
    return json.loads(report.read_text(encoding="utf-8")), searches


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


# --- gold 可见性 -----------------------------------------------------------


def test_visible_gold_keeps_id_and_rank(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    report, searches = _run_with_gold(
        tmp_path,
        monkeypatch,
        {"g1": {"project": "frozen", "data": "hello"}},
        [{"id": "g1", "question": "q", "project": "frozen"}],
        {"q": ["other", "g1"]},
    )

    assert ("q", "frozen") in searches
    assert report["gold_checked"] is True
    assert report["gold_invalid"] == 0
    assert report["gold_followed"] == 0
    assert report["gold_project_stale"] == 0
    assert report["answered"] == 1 and report["recall_at_5"] == 1.0 and report["top1"] == 0.0
    hit = report["results"][0]
    assert hit["id"] == "g1" and hit["original_id"] == "g1"
    assert hit["rank"] == 2 and hit["gold_status"] == "ok"


def test_visible_gold_with_stale_project_uses_live_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    report, searches = _run_with_gold(
        tmp_path,
        monkeypatch,
        {"g1": {"project": "live", "data": "hello"}},
        [{"id": "g1", "question": "q", "project": "frozen"}],
        {"q": ["g1"]},
    )

    assert ("q", "live") in searches
    assert report["gold_project_stale"] == 1
    assert report["gold_invalid"] == 0 and report["gold_followed"] == 0
    assert report["results"][0]["gold_status"] == "project_stale"
    assert report["results"][0]["project"] == "live"
    assert report["recall_at_5"] == 1.0 and report["top1"] == 1.0


def test_hidden_gold_follows_visible_keep_side(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    report, searches = _run_with_gold(
        tmp_path,
        monkeypatch,
        {
            "old": {"superseded": True, "superseded_by": "keep", "project": "frozen"},
            "keep": {"project": "live", "data": "hello"},
        },
        [{"id": "old", "question": "q", "project": "frozen"}],
        {"q": ["other", "keep"]},
    )

    assert ("q", "live") in searches
    assert report["gold_followed"] == 1 and report["gold_invalid"] == 0
    assert report["results"][0]["id"] == "keep"
    assert report["results"][0]["original_id"] == "old"
    assert report["results"][0]["gold_status"] == "followed"
    assert report["results"][0]["rank"] == 2


def test_hidden_gold_with_invisible_keep_side_is_invalid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    report, searches = _run_with_gold(
        tmp_path,
        monkeypatch,
        {
            "old": {"superseded": True, "superseded_by": "keep", "project": "frozen"},
            "keep": {"staging": True, "project": "live"},
        },
        [{"id": "old", "question": "q", "project": "frozen"}],
        {"q": ["keep"]},
    )

    assert not any(question == "q" for question, _ in searches)
    assert report["gold_invalid"] == 1 and report["queries"] == 1 and report["answered"] == 0
    assert report["recall_at_5"] == 0.0
    hit = report["results"][0]
    assert hit["gold_status"] == "invalid" and hit["gold_reason"] == "hidden"
    assert hit["rank"] == 0 and hit["found"] == 0


def test_missing_gold_is_invalid_and_out_of_denominator(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    report, searches = _run_with_gold(
        tmp_path,
        monkeypatch,
        {"other": {"project": "frozen", "data": "hello"}},
        [{"id": "gone", "question": "q", "project": "frozen"}],
        {"q": ["other"]},
    )

    assert not any(question == "q" for question, _ in searches)
    assert report["gold_invalid"] == 1 and report["answered"] == 0
    assert report["results"][0]["gold_status"] == "invalid"
    assert report["results"][0]["gold_reason"] == "missing"


def test_without_retrieve_scores_use_frozen_id_and_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_runtime(monkeypatch)
    searches: list[tuple[str, Any]] = []

    def fake_search(question: str, project: str | None, limit: int, mode: str, params=None):
        del limit, mode, params
        searches.append((question, project))
        return {"ok": True, "results": [{"id": "g1"}]}, 1.0

    monkeypatch.setattr(eval_recall, "_search", fake_search)
    report = tmp_path / "report.json"
    items = [{"id": "g1", "question": "q", "project": "frozen"}]
    assert eval_recall.run(_questions(tmp_path, items), report, 5, "hybrid") == 0

    body = json.loads(report.read_text(encoding="utf-8"))
    assert body["gold_checked"] is False
    assert ("q", "frozen") in searches
    assert body["results"][0]["id"] == "g1"
    assert body["results"][0]["project"] == "frozen"
    assert body["results"][0]["gold_status"] == "unchecked"
    assert body["results"][0]["rank"] == 1


def test_metrics_ignore_invalid_gold_and_failed_search() -> None:
    hits = [
        {"ok": True, "rank": 1, "gold_status": "ok"},
        {"ok": True, "rank": 0, "gold_status": "invalid"},
        {"ok": False, "rank": 0, "gold_status": "ok"},
    ]

    answered, recall, top1 = eval_recall._metrics(hits, [1.0, 2.0, 3.0])

    assert len(answered) == 1
    assert recall == 1.0 and top1 == 1.0


def test_inspect_reports_gold_resolution_without_touching_questions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(eval_recall.rt, "_connect_memory", lambda: None)
    monkeypatch.setattr(
        eval_recall.rt,
        "QDRANT_CLIENT",
        _gold_client(
            {
                "g1": {"project": "live", "data": "hello"},
                "old": {"superseded": True, "superseded_by": "keep"},
                "keep": {"project": "live", "data": "world"},
            }
        ),
    )
    items = [
        {"id": "g1", "question": "q1", "project": "frozen"},
        {"id": "old", "question": "q2", "project": "frozen"},
        {"id": "gone", "question": "q3", "project": "frozen"},
    ]
    questions = _questions(tmp_path, items)
    before = questions.read_bytes()
    out = tmp_path / "inspect.json"

    assert eval_recall.inspect(questions, out) == 0

    assert questions.read_bytes() == before
    body = json.loads(out.read_text(encoding="utf-8"))
    assert body["gold_checked"] is True
    assert body["counts"] == {"project_stale": 1, "followed": 1, "invalid": 1}
    assert body["changed"] == 2 and body["invalid"] == 1
    rows = {row["original_id"]: row for row in body["results"]}
    assert set(rows) == {"g1", "old", "gone"}
    assert rows["g1"]["gold"] == "g1" and rows["g1"]["frozen_project"] == "frozen"
    assert rows["g1"]["project"] == "live" and rows["g1"]["status"] == "project_stale"
    assert rows["old"]["gold"] == "keep" and rows["old"]["project"] == "live"
    assert rows["old"]["status"] == "followed"
    assert rows["gone"]["status"] == "invalid"


def test_repair_dry_run_is_read_only_and_apply_only_changes_id_and_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(eval_recall.rt, "_connect_memory", lambda: None)
    monkeypatch.setattr(
        eval_recall.rt,
        "QDRANT_CLIENT",
        _gold_client(
            {
                "g1": {"project": "live", "data": "hello"},
                "old": {"superseded": True, "superseded_by": "keep"},
                "keep": {"project": "live", "data": "world"},
                "ok": {"project": "frozen", "data": "stay"},
            }
        ),
    )
    items = [
        {"id": "g1", "question": "q1", "project": "frozen", "scope": "project"},
        {"id": "old", "question": "q2", "project": "frozen", "scope": "project"},
        {"id": "ok", "question": "q3", "project": "frozen", "scope": "project"},
    ]
    questions = _questions(tmp_path, items)
    before = questions.read_bytes()
    out = tmp_path / "repair.json"

    assert eval_recall.repair(questions, out, apply=False) == 0
    assert questions.read_bytes() == before
    assert json.loads(out.read_text(encoding="utf-8"))["changed"] == 2
    assert json.loads(out.read_text(encoding="utf-8"))["applied"] is False

    assert eval_recall.repair(questions, out, apply=True) == 0
    repaired = json.loads(questions.read_text(encoding="utf-8"))["items"]
    assert [row["question"] for row in repaired] == ["q1", "q2", "q3"]
    assert [row["id"] for row in repaired] == ["g1", "keep", "ok"]
    assert [row["project"] for row in repaired] == ["live", "live", "frozen"]
    assert all(row["scope"] == "project" for row in repaired)
    assert json.loads(out.read_text(encoding="utf-8"))["applied"] is True


def test_repair_apply_keeps_invalid_items_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(eval_recall.rt, "_connect_memory", lambda: None)
    monkeypatch.setattr(
        eval_recall.rt,
        "QDRANT_CLIENT",
        _gold_client(
            {
                "g1": {"project": "live", "data": "hello"},
                "old": {"superseded": True, "superseded_by": "keep"},
                "keep": {"staging": True, "project": "live"},
            }
        ),
    )
    items = [
        {"id": "g1", "question": "q1", "project": "frozen"},
        {"id": "old", "question": "q2", "project": "frozen"},
        {"id": "gone", "question": "q3", "project": "frozen"},
    ]
    questions = _questions(tmp_path, items)

    assert eval_recall.repair(questions, tmp_path / "repair.json", apply=True) == 0

    repaired = json.loads(questions.read_text(encoding="utf-8"))["items"]
    assert repaired[0]["id"] == "g1" and repaired[0]["project"] == "live"
    assert repaired[1]["id"] == "old" and repaired[1]["project"] == "frozen"
    assert repaired[2]["id"] == "gone" and repaired[2]["project"] == "frozen"
    assert [row["question"] for row in repaired] == ["q1", "q2", "q3"]
