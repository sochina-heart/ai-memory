"""运行时开关存进配置库：审核门禁、分桶学习、信任档和查询缺口阈值。

每个用例用临时密钥库，不连 Qdrant，不调模型。`apply_live_config("runtime")`
要读进程环境里的密钥库，因此 conftest 的 AI_MEMORY_SECRETS_OVERLAY=0 要在本文件里
改回 1；用例结束后把被它改写的环境变量和 ai_memory_runtime 模块全局量都还原。
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path

import pytest

from app import ai_memory_background, migrate_secrets, secret_store
from app import ai_memory_runtime as rt

# apply_live_config("runtime") 会写进 os.environ 的全部键。
_RUNTIME_ENV_KEYS = (
    "AI_MEMORY_SECRET_POLICY",
    "AI_MEMORY_EVOLVE",
    "AI_MEMORY_EVOLVE_INTERVAL",
    "AI_MEMORY_DAILY_SUMMARY",
    "AI_MEMORY_SUMMARY_AT",
    "AI_MEMORY_COLD",
    "AI_MEMORY_COLD_INTERVAL",
    "AI_MEMORY_PURGE",
    "AI_MEMORY_PURGE_INTERVAL",
    "AI_MEMORY_WORKFLOW_REVIEW_SWEEP",
    "AI_MEMORY_WORKFLOW_REVIEW_SWEEP_INTERVAL",
    "AI_MEMORY_WORKFLOW_REVIEW_TTL_DAYS",
    "AI_MEMORY_WORKFLOW_REVIEW_BATCH",
    "AI_MEMORY_SCAN_PAGE",
    "AI_MEMORY_SCAN_PAGES",
    "AI_MEMORY_SCAN_GAP",
    "AI_MEMORY_TALLY",
    "AI_MEMORY_TALLY_INTERVAL",
    "AI_MEMORY_HEALTH_REPORT_INTERVAL",
    "AI_MEMORY_HEALTH_CHECK_INTERVAL",
    "AI_MEMORY_EVAL_FEEDBACK_INTERVAL",
    "AI_MEMORY_DEDUPE_SCAN",
    "AI_MEMORY_DEDUPE_SCAN_INTERVAL",
    "AI_MEMORY_DEDUPE_AUTO_MERGE",
    "AI_MEMORY_DEDUPE_REVIEW",
    "AI_MEMORY_DEDUPE_REVIEW_INTERVAL",
    "AI_MEMORY_ADVISORY_AUTO_APPLY",
    "AI_MEMORY_TRIAGE_LLM_REVIEW",
    "AI_MEMORY_TRIAGE_LLM_LIMIT",
    "AI_MEMORY_TRIAGE_LLM_BATCH",
    "AI_MEMORY_TRIAGE_LLM_TIMEOUT_MS",
    "AI_MEMORY_AUTO_APPLY_CROSS_SCOPE",
    "AI_MEMORY_AUTO_APPLY_CROSS_SCOPE_CONFIDENCE",
    "AI_MEMORY_AUTO_APPLY_DEDUPE",
    "AI_MEMORY_AUTO_APPLY_DEDUPE_COSINE",
    "AI_MEMORY_AUTO_APPLY_CONFLICT",
    "AI_MEMORY_AUTO_APPLY_CONFLICT_CONFIDENCE",
    "AI_MEMORY_CONFLICT_ARCHIVE_LOW",
    "AI_MEMORY_CONFLICT_ARCHIVE_LOW_SCORE",
    "AI_MEMORY_CONFLICT_ARCHIVE_LOW_LAYER_SCORE",
    "AI_MEMORY_AUTO_APPLY_ENTITY_REVIEW",
    "AI_MEMORY_AUTO_APPLY_ENTITY_REVIEW_CONFIDENCE",
    "AI_MEMORY_AI_DECISION",
    "AI_MEMORY_AI_DECISION_INTERVAL",
    "AI_MEMORY_AI_DECISION_LIMIT",
    "AI_MEMORY_AI_DECISION_CONFIDENCE",
    "AI_MEMORY_BACKFILL_INTERVAL",
    "AI_MEMORY_STAGGER_MINUTES",
    "AI_MEMORY_BACKUP_INTERVAL",
    "AI_MEMORY_ACTIVITY",
    "AI_MEMORY_ACTIVITY_ORIGINS",
    "AI_MEMORY_REVIEW_GATE",
    "AI_MEMORY_RERANK_BUCKET_LEARN",
    "AI_MEMORY_TRUST_DEFAULT",
    "AI_MEMORY_TRUST_LOW",
    "AI_MEMORY_TRUST_HIGH",
    "AI_MEMORY_GAP_COSINE_MIN",
    "AI_MEMORY_GAP_RRF_MIN",
    "AI_MEMORY_GAP_KEEP_DAYS",
    "AI_MEMORY_LOG_LEVEL",
    "AI_MEMORY_WRITE_LOCK_TIMEOUT",
    "AI_MEMORY_WRITE_LOCK_WARN_S",
    "AI_MEMORY_RRF_K",
    "AI_MEMORY_RRF_W_DENSE",
    "AI_MEMORY_RRF_W_BM25",
    "AI_MEMORY_RRF_W_ENTITY",
    "AI_MEMORY_MMR_LAMBDA",
    "AI_MEMORY_DENSE_MIN_SCORE",
    "AI_MEMORY_ABSTAIN_COSINE_MIN",
    "AI_MEMORY_MAX_QUERY_CHARS",
    "AI_MEMORY_HYBRID_ENABLED",
    "AI_MEMORY_HYBRID_POOL",
    "AI_MEMORY_HYBRID_MAX_POOL",
    "AI_MEMORY_HYBRID_MAX_SCOPES",
    "AI_MEMORY_HYBRID_TTL",
    "AI_MEMORY_BM25_CJK_UNIGRAM",
    "AI_MEMORY_DEDUPE_ENABLED",
    "AI_MEMORY_DEDUPE_COSINE",
    "AI_MEMORY_CORE_MAX_CHARS",
    "AI_MEMORY_EMBED_CACHE_TTL",
    "AI_MEMORY_SUMMARY_MAX_ITEMS",
    "AI_MEMORY_SUMMARY_MAX_SCOPES",
    "AI_MEMORY_BRIEF_CACHE_TTL",
    "AI_MEMORY_BRIEF_CACHE_MAX",
    "AI_MEMORY_BRIEF_HALF_LIFE_DAYS",
    "AI_MEMORY_ACCESS_HALF_LIFE_DAYS",
    "AI_MEMORY_SKILL_DRAFT",
    "AI_MEMORY_SKILL_DRAFT_INTERVAL",
    "AI_MEMORY_SKILL_DRAFT_LLM",
    "AI_MEMORY_SKILL_DRAFT_TIMEOUT_MS",
    "AI_MEMORY_SKILL_DRAFT_MIN",
    "AI_MEMORY_SKILL_DRAFT_DIR",
    "AI_MEMORY_SKILL_PUBLISH_DIR",
    "AI_MEMORY_FACT_AUDIT_NLI",
    "AI_MEMORY_NLI_DIR",
    "AI_MEMORY_NLI_THREADS",
    "AI_MEMORY_NLI_MAX_LENGTH",
    "AI_MEMORY_NLI_TIMEOUT_MS",
    "AI_MEMORY_GAP_QUESTIONS_CLIENT",
    "AI_MEMORY_GRAPH_ASK",
    "AI_MEMORY_GRAPH_ASK_TIMEOUT_MS",
    "AI_MEMORY_ABSORB_WORKFLOW",
)


def _store(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> secret_store.SecretStore:
    database = tmp_path / "secrets.sqlite"
    key_file = tmp_path / "secrets.key"
    monkeypatch.setenv("AI_MEMORY_SECRETS_PATH", str(database))
    monkeypatch.setenv("AI_MEMORY_SECRETS_KEY_FILE", str(key_file))
    monkeypatch.delenv("AI_MEMORY_SECRETS_KEY", raising=False)
    key_file.write_text("wrapping-key-for-tests\n")
    key_file.chmod(0o600)
    return secret_store.SecretStore.open(database, "wrapping-key-for-tests")


@pytest.fixture()
def live(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """打开覆盖层，并在用例结束后还原环境和模块里的开关。"""
    monkeypatch.setenv("AI_MEMORY_SECRETS_OVERLAY", "1")
    saved_env = {key: os.environ.get(key) for key in _RUNTIME_ENV_KEYS}
    saved_globals = {
        "REVIEW_GATE": rt.REVIEW_GATE,
        "RERANK_BUCKET_LEARN": rt.RERANK_BUCKET_LEARN,
        "TRUST_LOW": rt.TRUST_LOW,
        "TRUST_HIGH": rt.TRUST_HIGH,
        "TRUST_DEFAULT": rt.TRUST_DEFAULT,
        "GAP_COSINE_MIN": rt.GAP_COSINE_MIN,
        "GAP_RRF_MIN": rt.GAP_RRF_MIN,
        "GAP_KEEP_DAYS": rt.GAP_KEEP_DAYS,
        "EVOLVE": rt.EVOLVE,
        "DAILY_SUMMARY": rt.DAILY_SUMMARY,
        "COLD": rt.COLD,
        "PURGE": rt.PURGE,
        "SUMMARY_AT": rt.SUMMARY_AT,
        "BACKFILL_INTERVAL": rt.BACKFILL_INTERVAL,
        "EVOLVE_INTERVAL": rt.EVOLVE_INTERVAL,
        "COLD_INTERVAL": rt.COLD_INTERVAL,
        "PURGE_INTERVAL": rt.PURGE_INTERVAL,
        "STAGGER_MINUTES": rt.STAGGER_MINUTES,
        "HEALTH_REPORT_INTERVAL": rt.HEALTH_REPORT_INTERVAL,
        "HEALTH_CHECK_INTERVAL": rt.HEALTH_CHECK_INTERVAL,
        "EVAL_FEEDBACK_INTERVAL": rt.EVAL_FEEDBACK_INTERVAL,
        "DEDUPE_SCAN": rt.DEDUPE_SCAN,
        "DEDUPE_SCAN_INTERVAL": rt.DEDUPE_SCAN_INTERVAL,
        "DEDUPE_AUTO_MERGE": rt.DEDUPE_AUTO_MERGE,
        "DEDUPE_REVIEW": rt.DEDUPE_REVIEW,
        "DEDUPE_REVIEW_INTERVAL": rt.DEDUPE_REVIEW_INTERVAL,
        "WORKFLOW_REVIEW_SWEEP": rt.WORKFLOW_REVIEW_SWEEP,
        "WORKFLOW_REVIEW_SWEEP_INTERVAL": rt.WORKFLOW_REVIEW_SWEEP_INTERVAL,
        "WORKFLOW_REVIEW_TTL_DAYS": rt.WORKFLOW_REVIEW_TTL_DAYS,
        "WORKFLOW_REVIEW_BATCH": rt.WORKFLOW_REVIEW_BATCH,
        "LOG_LEVEL": rt.LOG_LEVEL,
        "WRITE_LOCK_TIMEOUT": rt.WRITE_LOCK_TIMEOUT,
        "WRITE_LOCK_WARN_S": rt.WRITE_LOCK_WARN_S,
        "HYBRID_RRF_K": rt.HYBRID_RRF_K,
        "HYBRID_W_DENSE": rt.HYBRID_W_DENSE,
        "HYBRID_W_BM25": rt.HYBRID_W_BM25,
        "HYBRID_W_ENTITY": rt.HYBRID_W_ENTITY,
        "MMR_LAMBDA": rt.MMR_LAMBDA,
        "DENSE_MIN_SCORE": rt.DENSE_MIN_SCORE,
        "ABSTAIN_COSINE_MIN": rt.ABSTAIN_COSINE_MIN,
        "MAX_QUERY_CHARS": rt.MAX_QUERY_CHARS,
        "HYBRID_ENABLED": rt.HYBRID_ENABLED,
        "HYBRID_POOL": rt.HYBRID_POOL,
        "HYBRID_MAX_POOL": rt.HYBRID_MAX_POOL,
        "HYBRID_MAX_SCOPES": rt.HYBRID_MAX_SCOPES,
        "BM25_CJK_UNIGRAM": rt.BM25_CJK_UNIGRAM,
        "DEDUPE_ENABLED": rt.DEDUPE_ENABLED,
        "DEDUPE_COSINE": rt.DEDUPE_COSINE,
        "CORE_MAX_CHARS": rt.CORE_MAX_CHARS,
        "EMBED_CACHE_TTL": rt.EMBED_CACHE_TTL,
        "SUMMARY_MAX_ITEMS": rt.SUMMARY_MAX_ITEMS,
        "SUMMARY_MAX_SCOPES": rt.SUMMARY_MAX_SCOPES,
        "BRIEF_CACHE_TTL": rt.BRIEF_CACHE_TTL,
        "BRIEF_CACHE_MAX": rt.BRIEF_CACHE_MAX,
        "BRIEF_HALF_LIFE_DAYS": rt.BRIEF_HALF_LIFE_DAYS,
        "ACCESS_HALF_LIFE": rt.ACCESS_HALF_LIFE,
        "SKILL_DRAFT": rt.SKILL_DRAFT,
        "SKILL_DRAFT_INTERVAL": rt.SKILL_DRAFT_INTERVAL,
        "SKILL_DRAFT_LLM": rt.SKILL_DRAFT_LLM,
        "SKILL_DRAFT_TIMEOUT_MS": rt.SKILL_DRAFT_TIMEOUT_MS,
        "SKILL_DRAFT_MIN": rt.SKILL_DRAFT_MIN,
        "SKILL_DRAFT_DIR": rt.SKILL_DRAFT_DIR,
        "ADVISORY_AUTO_APPLY": rt.ADVISORY_AUTO_APPLY,
        "TRIAGE_LLM_REVIEW": rt.TRIAGE_LLM_REVIEW,
        "TRIAGE_LLM_LIMIT": rt.TRIAGE_LLM_LIMIT,
        "TRIAGE_LLM_BATCH": rt.TRIAGE_LLM_BATCH,
        "TRIAGE_LLM_TIMEOUT_MS": rt.TRIAGE_LLM_TIMEOUT_MS,
        "AUTO_APPLY_CROSS_SCOPE": rt.AUTO_APPLY_CROSS_SCOPE,
        "AUTO_APPLY_CROSS_SCOPE_CONFIDENCE": rt.AUTO_APPLY_CROSS_SCOPE_CONFIDENCE,
        "AUTO_APPLY_DEDUPE": rt.AUTO_APPLY_DEDUPE,
        "AUTO_APPLY_DEDUPE_COSINE": rt.AUTO_APPLY_DEDUPE_COSINE,
        "AUTO_APPLY_CONFLICT": rt.AUTO_APPLY_CONFLICT,
        "AUTO_APPLY_CONFLICT_CONFIDENCE": rt.AUTO_APPLY_CONFLICT_CONFIDENCE,
        "CONFLICT_ARCHIVE_LOW": rt.CONFLICT_ARCHIVE_LOW,
        "CONFLICT_ARCHIVE_LOW_SCORE": rt.CONFLICT_ARCHIVE_LOW_SCORE,
        "CONFLICT_ARCHIVE_LOW_LAYER_SCORE": rt.CONFLICT_ARCHIVE_LOW_LAYER_SCORE,
        "AUTO_APPLY_ENTITY_REVIEW": rt.AUTO_APPLY_ENTITY_REVIEW,
        "AUTO_APPLY_ENTITY_REVIEW_CONFIDENCE": rt.AUTO_APPLY_ENTITY_REVIEW_CONFIDENCE,
        "AI_DECISION": rt.AI_DECISION,
        "AI_DECISION_INTERVAL": rt.AI_DECISION_INTERVAL,
        "AI_DECISION_LIMIT": rt.AI_DECISION_LIMIT,
        "AI_DECISION_CONFIDENCE": rt.AI_DECISION_CONFIDENCE,
    }
    saved_hybrid_ttl = rt.HYBRID_CACHE._ttl
    saved_built_at = dict(rt.HYBRID_CACHE._built_at)
    saved_activity_enabled = rt.ACTIVITY.enabled
    saved_level = rt.logger.level
    saved_bucket_learn = getattr(getattr(rt, "RERANK", None), "bucket_learn", None)
    yield
    for key, value in saved_env.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value
    for name, value in saved_globals.items():
        setattr(rt, name, value)
    rt.ACTIVITY.enabled = saved_activity_enabled
    rt.logger.setLevel(saved_level)
    rt.HYBRID_CACHE._ttl = saved_hybrid_ttl
    rt.HYBRID_CACHE._built_at.clear()
    rt.HYBRID_CACHE._built_at.update(saved_built_at)
    rerank = getattr(rt, "RERANK", None)
    if rerank is not None and saved_bucket_learn is not None:
        rerank.bucket_learn = saved_bucket_learn


def test_runtime_kind_lists_every_switch_the_page_renders(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # 目录只读字段，不打开任何密钥库。
    monkeypatch.setenv("AI_MEMORY_SECRETS_PATH", str(tmp_path / "missing.sqlite"))
    monkeypatch.setenv("AI_MEMORY_SECRETS_KEY_FILE", str(tmp_path / "missing.key"))
    monkeypatch.delenv("AI_MEMORY_SECRETS_KEY", raising=False)

    spec = secret_store.KINDS["runtime"]
    fields = {field.name: field for field in spec.public}

    assert spec.multiple is False
    assert spec.secret == ()
    assert set(fields) >= {
        "review_gate",
        "rerank_bucket_learn",
        "trust_default",
        "trust_low",
        "trust_high",
        "gap_cosine_min",
        "gap_rrf_min",
        "gap_keep_days",
        "health_check_interval",
        "dedupe_scan",
        "dedupe_scan_interval",
        "dedupe_auto_merge",
        "dedupe_review",
        "dedupe_review_interval",
    }
    assert fields["review_gate"].input == "bool"
    assert fields["rerank_bucket_learn"].input == "bool"
    assert fields["trust_default"].choices == ("high", "normal", "low")
    assert fields["gap_keep_days"].input == "int"
    assert all(field.optional for field in spec.public)

    env_bindings = {
        "review_gate": "AI_MEMORY_REVIEW_GATE",
        "rerank_bucket_learn": "AI_MEMORY_RERANK_BUCKET_LEARN",
        "trust_default": "AI_MEMORY_TRUST_DEFAULT",
        "trust_low": "AI_MEMORY_TRUST_LOW",
        "trust_high": "AI_MEMORY_TRUST_HIGH",
        "gap_cosine_min": "AI_MEMORY_GAP_COSINE_MIN",
        "gap_rrf_min": "AI_MEMORY_GAP_RRF_MIN",
        "gap_keep_days": "AI_MEMORY_GAP_KEEP_DAYS",
        "health_check_interval": "AI_MEMORY_HEALTH_CHECK_INTERVAL",
        "dedupe_scan": "AI_MEMORY_DEDUPE_SCAN",
        "dedupe_scan_interval": "AI_MEMORY_DEDUPE_SCAN_INTERVAL",
        "dedupe_auto_merge": "AI_MEMORY_DEDUPE_AUTO_MERGE",
        "dedupe_review": "AI_MEMORY_DEDUPE_REVIEW",
        "dedupe_review_interval": "AI_MEMORY_DEDUPE_REVIEW_INTERVAL",
    }
    for name, env in env_bindings.items():
        assert fields[name].env == env

    views = {
        item["name"]: item
        for kind in secret_store.catalog()["kinds"]
        if kind["kind"] == "runtime"
        for item in kind["public_fields"]
    }
    assert views["review_gate"]["input"] == "bool"
    assert views["trust_default"]["choices"] == ["high", "normal", "low"]
    assert views["gap_keep_days"]["input"] == "int"


def test_review_gate_reaches_the_export_only_when_saved(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    store = _store(monkeypatch, tmp_path)
    try:
        store.save("runtime", "default", {"review_gate": True}, {}, select=True)
        env = store.export_environ()
        store.save("runtime", "default", {"evolve": False}, {}, select=True)
        without = store.export_environ()
    finally:
        store.close()

    assert env["AI_MEMORY_REVIEW_GATE"] == "true"
    assert "AI_MEMORY_REVIEW_GATE" not in without


def test_invalid_switches_are_refused_and_valid_ones_saved(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    store = _store(monkeypatch, tmp_path)
    try:
        with pytest.raises(secret_store.SecretError):
            store.save("runtime", "default", {"trust_default": "sideways"}, {}, select=True)
        with pytest.raises(secret_store.SecretError):
            store.save("runtime", "default", {"gap_cosine_min": 1.5}, {}, select=True)
        with pytest.raises(secret_store.SecretError):
            store.save("runtime", "default", {"gap_keep_days": 0}, {}, select=True)

        store.save("runtime", "default", {"gap_cosine_min": 0.35}, {}, select=True)
        public, _secret = store.get_selected("runtime")
    finally:
        store.close()

    assert public["gap_cosine_min"] == 0.35


def test_review_gate_turns_on_and_off_without_a_restart(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, live: None
) -> None:
    store = _store(monkeypatch, tmp_path)
    try:
        store.save("runtime", "default", {"review_gate": True}, {}, select=True)
        assert ai_memory_background.apply_live_config("runtime") == (True, None)
        assert rt.REVIEW_GATE is True
        assert os.environ["AI_MEMORY_REVIEW_GATE"] == "true"

        store.save("runtime", "default", {"review_gate": False}, {}, select=True)
        assert ai_memory_background.apply_live_config("runtime") == (True, None)
        assert rt.REVIEW_GATE is False
        assert os.environ["AI_MEMORY_REVIEW_GATE"] == "false"

        # 字段从档案里去掉后，进程环境里旧的 true 也不能留着。
        store.save("runtime", "default", {}, {}, select=True)
        assert ai_memory_background.apply_live_config("runtime") == (True, None)
    finally:
        store.close()

    assert rt.REVIEW_GATE is False
    assert "AI_MEMORY_REVIEW_GATE" not in os.environ


def test_bucket_learning_switch_is_applied_in_place(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, live: None
) -> None:
    store = _store(monkeypatch, tmp_path)
    try:
        store.save("runtime", "default", {"rerank_bucket_learn": True}, {}, select=True)
        assert ai_memory_background.apply_live_config("runtime") == (True, None)
    finally:
        store.close()

    assert rt.RERANK.bucket_learn is True
    assert rt.RERANK_BUCKET_LEARN is True


def test_trust_names_union_with_the_builtin_low_list(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, live: None
) -> None:
    store = _store(monkeypatch, tmp_path)
    try:
        store.save(
            "runtime",
            "default",
            {"trust_low": "import", "trust_default": "low"},
            {},
            select=True,
        )
        assert ai_memory_background.apply_live_config("runtime") == (True, None)
    finally:
        store.close()

    assert {"hook", "untrusted"} <= rt.TRUST_LOW
    assert "import" in rt.TRUST_LOW
    assert "import" not in rt.TRUST_HIGH
    assert rt.TRUST_DEFAULT == "low"


def test_a_cold_key_in_the_same_save_asks_for_a_restart_after_the_hot_switch(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, live: None
) -> None:
    # backup_interval stays cold: the loop reads it once at startup.
    monkeypatch.delenv("AI_MEMORY_EVOLVE", raising=False)
    monkeypatch.delenv("AI_MEMORY_BACKUP_INTERVAL", raising=False)
    store = _store(monkeypatch, tmp_path)
    try:
        store.save(
            "runtime",
            "default",
            {"review_gate": True, "evolve": True, "backup_interval": 7200},
            {},
            select=True,
        )
        applied, error = ai_memory_background.apply_live_config("runtime")
    finally:
        store.close()

    # The hot keys above still landed; only the cold one asks for a restart.
    assert (applied, error) == (False, None)
    assert rt.REVIEW_GATE is True
    assert os.environ["AI_MEMORY_REVIEW_GATE"] == "true"
    assert os.environ["AI_MEMORY_EVOLVE"] == "true"
    assert os.environ["AI_MEMORY_BACKUP_INTERVAL"] == "7200"


def test_env_draft_carries_review_gate_and_drops_a_bad_trust_default() -> None:
    drafts = {
        item[0]: item
        for item in migrate_secrets.drafts_from_env(
            {
                "AI_MEMORY_REVIEW_GATE": "true",
                "AI_MEMORY_TRUST_DEFAULT": "sideways",
                "AI_MEMORY_GAP_COSINE_MIN": "0.35",
            }
        )
    }
    runtime = drafts["runtime"]

    assert runtime[1] == "default"
    assert runtime[2]["review_gate"] is True
    assert runtime[2]["gap_cosine_min"] == 0.35
    assert "trust_default" not in runtime[2]
    assert runtime[3] == {}
    assert "AI_MEMORY_REVIEW_GATE" in runtime[4]


def test_retrieval_kind_covers_every_ranking_knob(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("AI_MEMORY_SECRETS_PATH", str(tmp_path / "missing.sqlite"))
    monkeypatch.setenv("AI_MEMORY_SECRETS_KEY_FILE", str(tmp_path / "missing.key"))
    monkeypatch.delenv("AI_MEMORY_SECRETS_KEY", raising=False)

    spec = secret_store.KINDS["retrieval"]
    fields = {field.name: field for field in spec.public}

    assert spec.multiple is False
    assert spec.secret == ()
    assert all(field.optional for field in spec.public)
    assert set(fields) == {
        "rrf_k",
        "rrf_w_dense",
        "rrf_w_bm25",
        "rrf_w_entity",
        "mmr_lambda",
        "dense_min_score",
        "abstain_cosine_min",
        "max_query_chars",
    }
    assert fields["rrf_k"].input == "int"
    assert fields["rrf_k"].low == 1
    assert fields["rrf_k"].high == 1000
    assert fields["max_query_chars"].input == "int"
    assert fields["rrf_w_dense"].input == "float"
    assert fields["mmr_lambda"].high == 1.0

    views = {
        item["name"]: item
        for kind in secret_store.catalog()["kinds"]
        if kind["kind"] == "retrieval"
        for item in kind["public_fields"]
    }
    assert views["rrf_w_bm25"]["input"] == "float"
    assert views["rrf_w_bm25"]["low"] == 0.0
    assert views["rrf_w_bm25"]["high"] == 10.0


def test_retrieval_values_are_range_checked(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    store = _store(monkeypatch, tmp_path)
    try:
        for bad in (
            {"mmr_lambda": 1.5},
            {"mmr_lambda": -0.1},
            {"dense_min_score": "half"},
            {"rrf_k": 0},
            {"rrf_k": 2.5},
            {"max_query_chars": 20},
        ):
            with pytest.raises(secret_store.SecretError):
                store.save("retrieval", "default", bad, {}, select=True)

        store.save(
            "retrieval",
            "default",
            {"rrf_k": 5, "mmr_lambda": 0.5, "abstain_cosine_min": 0},
            {},
            select=True,
        )
        public, _secret = store.get_selected("retrieval")
    finally:
        store.close()

    assert public["rrf_k"] == 5
    assert public["mmr_lambda"] == 0.5
    assert public["abstain_cosine_min"] == 0


def test_ranking_changes_land_without_a_restart(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, live: None
) -> None:
    store = _store(monkeypatch, tmp_path)
    try:
        store.save(
            "retrieval",
            "default",
            {"rrf_k": 5, "rrf_w_bm25": 0.2, "mmr_lambda": 0.9, "max_query_chars": 4000},
            {},
            select=True,
        )
        assert ai_memory_background.apply_live_config("retrieval") == (True, None)
        assert rt.HYBRID_RRF_K == 5
        assert rt.HYBRID_W_BM25 == pytest.approx(0.2)
        assert rt.MMR_LAMBDA == pytest.approx(0.9)
        assert rt.MAX_QUERY_CHARS == 4000
        assert os.environ["AI_MEMORY_RRF_K"] == "5"
    finally:
        store.close()


def test_all_zero_channel_weights_are_refused_and_the_old_values_stay(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, live: None
) -> None:
    store = _store(monkeypatch, tmp_path)
    before = rt.HYBRID_W_DENSE
    try:
        store.save(
            "retrieval",
            "default",
            {"rrf_w_dense": 0, "rrf_w_bm25": 0, "rrf_w_entity": 0},
            {},
            select=True,
        )
        applied, error = ai_memory_background.apply_live_config("retrieval")
    finally:
        store.close()

    assert applied is False
    assert error and "cannot all be 0" in error
    assert rt.HYBRID_W_DENSE == before


def test_env_draft_carries_ranking_knobs_and_drops_out_of_range_ones() -> None:
    drafts = {
        item[0]: item
        for item in migrate_secrets.drafts_from_env(
            {
                "AI_MEMORY_RRF_K": "5",
                "AI_MEMORY_MMR_LAMBDA": "1.5",
                "AI_MEMORY_ABSTAIN_COSINE_MIN": "0.6",
                "AI_MEMORY_MAX_QUERY_CHARS": "999999",
            }
        )
    }
    retrieval = drafts["retrieval"]

    assert retrieval[1] == "default"
    assert retrieval[2]["rrf_k"] == 5
    assert retrieval[2]["abstain_cosine_min"] == pytest.approx(0.6)
    assert "mmr_lambda" not in retrieval[2]
    assert "max_query_chars" not in retrieval[2]
    assert "AI_MEMORY_RRF_K" in retrieval[4]


def test_new_cards_cover_every_knob_with_bounds(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("AI_MEMORY_SECRETS_PATH", str(tmp_path / "missing.sqlite"))
    monkeypatch.setenv("AI_MEMORY_SECRETS_KEY_FILE", str(tmp_path / "missing.key"))
    monkeypatch.delenv("AI_MEMORY_SECRETS_KEY", raising=False)

    expected = {
        "hybrid": {
            "hybrid_enabled",
            "hybrid_pool",
            "hybrid_max_pool",
            "hybrid_max_scopes",
            "hybrid_ttl",
            "bm25_cjk_unigram",
        },
        "summary": {
            "summary_max_items",
            "summary_max_scopes",
            "brief_cache_ttl",
            "brief_cache_max",
            "brief_half_life_days",
            "access_half_life_days",
        },
        "ingest": {
            "dedupe_enabled",
            "dedupe_cosine",
            "core_max_chars",
            "embed_cache_ttl",
        },
    }
    views = {
        item["kind"]: {field["name"]: field for field in item["public_fields"]}
        for item in secret_store.catalog()["kinds"]
        if item["kind"] in expected
    }

    for kind, names in expected.items():
        spec = secret_store.KINDS[kind]
        assert spec.multiple is False
        assert spec.secret == ()
        assert all(field.optional for field in spec.public)
        assert set(views[kind]) == names
        for name, view in views[kind].items():
            if view.get("input") in {"int", "float"}:
                assert view["low"] is not None, name
                assert view["high"] is not None, name


def test_half_lives_and_pool_are_range_checked(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    store = _store(monkeypatch, tmp_path)
    try:
        for kind, bad in (
            ("hybrid", {"hybrid_ttl": 0}),
            ("hybrid", {"hybrid_pool": 300, "hybrid_max_pool": 100}),
            # An omitted pool still counts as 200, so a lone 100 sits below it.
            ("hybrid", {"hybrid_max_pool": 100}),
            ("summary", {"brief_half_life_days": 0}),
            ("summary", {"access_half_life_days": "old"}),
            ("summary", {"summary_max_items": 0}),
            ("ingest", {"dedupe_cosine": 0.1}),
            ("ingest", {"core_max_chars": 50}),
        ):
            with pytest.raises(secret_store.SecretError):
                store.save(kind, "default", bad, {}, select=True)
    finally:
        store.close()


def test_pool_cap_equal_to_pool_is_accepted(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    store = _store(monkeypatch, tmp_path)
    try:
        store.save(
            "hybrid", "default", {"hybrid_pool": 400, "hybrid_max_pool": 400}, {}, select=True
        )
        public, _secret = store.get_selected("hybrid")
    finally:
        store.close()

    assert public["hybrid_pool"] == 400
    assert public["hybrid_max_pool"] == 400


def test_hybrid_save_swaps_the_pool_and_drops_bm25_indexes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, live: None
) -> None:
    store = _store(monkeypatch, tmp_path)
    try:
        store.save(
            "hybrid",
            "default",
            {
                "hybrid_enabled": False,
                "hybrid_pool": 300,
                "hybrid_max_pool": 400,
                "hybrid_ttl": 5,
            },
            {},
            select=True,
        )
        rt.HYBRID_CACHE._built_at["scope"] = 1.0
        assert ai_memory_background.apply_live_config("hybrid") == (True, None)
        assert rt.HYBRID_ENABLED is False
        assert rt.HYBRID_POOL == 300
        assert rt.HYBRID_MAX_POOL == 400
        assert rt.HYBRID_CACHE._ttl == 5.0
        # A TTL change alone must not throw away built indexes.
        assert rt.HYBRID_CACHE._built_at == {"scope": 1.0}

        store.save(
            "hybrid",
            "default",
            {
                "hybrid_enabled": False,
                "hybrid_pool": 300,
                "hybrid_max_pool": 400,
                "hybrid_ttl": 5,
                "bm25_cjk_unigram": True,
            },
            {},
            select=True,
        )
        assert ai_memory_background.apply_live_config("hybrid") == (True, None)
        assert rt.BM25_CJK_UNIGRAM is True
        assert rt.HYBRID_CACHE._built_at == {}
    finally:
        store.close()


def test_summary_and_ingest_land_without_a_restart(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, live: None
) -> None:
    store = _store(monkeypatch, tmp_path)
    try:
        store.save(
            "summary",
            "default",
            {"summary_max_items": 12, "brief_half_life_days": 7},
            {},
            select=True,
        )
        store.save(
            "ingest", "default", {"dedupe_cosine": 0.8, "embed_cache_ttl": 60}, {}, select=True
        )
        assert ai_memory_background.apply_live_config("summary") == (True, None)
        assert ai_memory_background.apply_live_config("ingest") == (True, None)
    finally:
        store.close()

    assert rt.SUMMARY_MAX_ITEMS == 12
    assert rt.BRIEF_HALF_LIFE_DAYS == pytest.approx(7.0)
    assert rt.DEDUPE_COSINE == pytest.approx(0.8)
    assert rt.EMBED_CACHE_TTL == pytest.approx(60.0)
    assert os.environ["AI_MEMORY_SUMMARY_MAX_ITEMS"] == "12"


def test_cadence_and_summary_clock_land_without_a_restart(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, live: None
) -> None:
    """四个节奏和总结时间都在「运行时开关」里，保存即生效。"""
    store = _store(monkeypatch, tmp_path)
    try:
        store.save(
            "runtime",
            "default",
            {
                "backfill_interval": 120,
                "evolve_interval": 900,
                "cold_interval": 1200,
                "purge_interval": 7200,
                "summary_at": "03:15",
            },
            {},
            select=True,
        )
        assert ai_memory_background.apply_live_config("runtime") == (True, None)
    finally:
        store.close()

    assert rt.BACKFILL_INTERVAL == 120
    assert rt.EVOLVE_INTERVAL == 900
    assert rt.COLD_INTERVAL == 1200
    assert rt.PURGE_INTERVAL == 7200
    assert rt.SUMMARY_AT == (3, 15)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("10", 3600), ("999999999", 31622400), (None, 86400)],
)
def test_health_report_interval_is_bounded(
    monkeypatch: pytest.MonkeyPatch, live: None, raw: str | None, expected: int
) -> None:
    if raw is None:
        monkeypatch.delenv("AI_MEMORY_HEALTH_REPORT_INTERVAL", raising=False)
    else:
        monkeypatch.setenv("AI_MEMORY_HEALTH_REPORT_INTERVAL", raw)
    rt.reload_operator_switches()
    assert rt.HEALTH_REPORT_INTERVAL == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("10", 60), ("999999999", 31622400), (None, 3600)],
)
def test_health_check_interval_is_bounded(
    monkeypatch: pytest.MonkeyPatch, live: None, raw: str | None, expected: int
) -> None:
    if raw is None:
        monkeypatch.delenv("AI_MEMORY_HEALTH_CHECK_INTERVAL", raising=False)
    else:
        monkeypatch.setenv("AI_MEMORY_HEALTH_CHECK_INTERVAL", raw)
    rt.reload_operator_switches()
    assert rt.HEALTH_CHECK_INTERVAL == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("10", 60), ("999999999", 31622400), (None, 3600)],
)
def test_eval_feedback_interval_is_bounded(
    monkeypatch: pytest.MonkeyPatch, live: None, raw: str | None, expected: int
) -> None:
    if raw is None:
        monkeypatch.delenv("AI_MEMORY_EVAL_FEEDBACK_INTERVAL", raising=False)
    else:
        monkeypatch.setenv("AI_MEMORY_EVAL_FEEDBACK_INTERVAL", raw)
    rt.reload_operator_switches()
    assert rt.EVAL_FEEDBACK_INTERVAL == expected


def test_dedupe_scan_switch_defaults_to_on_with_auto_merge_off(
    monkeypatch: pytest.MonkeyPatch, live: None
) -> None:
    monkeypatch.delenv("AI_MEMORY_DEDUPE_SCAN", raising=False)
    monkeypatch.delenv("AI_MEMORY_DEDUPE_SCAN_INTERVAL", raising=False)
    monkeypatch.delenv("AI_MEMORY_DEDUPE_AUTO_MERGE", raising=False)
    rt.reload_operator_switches()

    assert rt.DEDUPE_SCAN is True
    assert rt.DEDUPE_SCAN_INTERVAL == 86400
    assert rt.DEDUPE_AUTO_MERGE is False


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("10", 3600), ("999999999", 31622400), (None, 86400)],
)
def test_dedupe_scan_interval_is_bounded(
    monkeypatch: pytest.MonkeyPatch, live: None, raw: str | None, expected: int
) -> None:
    if raw is None:
        monkeypatch.delenv("AI_MEMORY_DEDUPE_SCAN_INTERVAL", raising=False)
    else:
        monkeypatch.setenv("AI_MEMORY_DEDUPE_SCAN_INTERVAL", raw)
    rt.reload_operator_switches()
    assert rt.DEDUPE_SCAN_INTERVAL == expected


def test_schedule_page_saves_dedupe_scan_and_auto_merge(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, live: None
) -> None:
    from app import dashboard

    store = _store(monkeypatch, tmp_path)
    try:
        store.save("runtime", "default", {}, {}, select=True)
        status, payload = dashboard._schedules_config(
            {
                "key": "dedupe_scan",
                "values": {
                    "dedupe_scan": False,
                    "dedupe_scan_interval": 7200,
                    "dedupe_auto_merge": True,
                },
            }
        )
    finally:
        store.close()

    assert status == 200
    assert payload["restart_required"] is False
    assert rt.DEDUPE_SCAN is False
    assert rt.DEDUPE_SCAN_INTERVAL == 7200
    assert rt.DEDUPE_AUTO_MERGE is True
    assert os.environ["AI_MEMORY_DEDUPE_SCAN"] == "false"
    assert os.environ["AI_MEMORY_DEDUPE_SCAN_INTERVAL"] == "7200"
    assert os.environ["AI_MEMORY_DEDUPE_AUTO_MERGE"] == "true"
    job = next(item for item in payload["jobs"] if item["key"] == "dedupe_scan")
    assert job["enabled"] is False
    assert job["values"] == {
        "dedupe_scan_interval": 7200,
        "dedupe_auto_merge": True,
    }


def test_dedupe_review_switch_defaults_to_off(monkeypatch: pytest.MonkeyPatch, live: None) -> None:
    monkeypatch.delenv("AI_MEMORY_DEDUPE_REVIEW", raising=False)
    monkeypatch.delenv("AI_MEMORY_DEDUPE_REVIEW_INTERVAL", raising=False)
    rt.reload_operator_switches()

    assert rt.DEDUPE_REVIEW is False
    assert rt.DEDUPE_REVIEW_INTERVAL == 86400


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("10", 3600), ("999999999", 31622400), (None, 86400)],
)
def test_dedupe_review_interval_is_bounded(
    monkeypatch: pytest.MonkeyPatch, live: None, raw: str | None, expected: int
) -> None:
    if raw is None:
        monkeypatch.delenv("AI_MEMORY_DEDUPE_REVIEW_INTERVAL", raising=False)
    else:
        monkeypatch.setenv("AI_MEMORY_DEDUPE_REVIEW_INTERVAL", raw)
    rt.reload_operator_switches()
    assert rt.DEDUPE_REVIEW_INTERVAL == expected


def test_schedule_page_saves_dedupe_review_and_interval(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, live: None
) -> None:
    from app import dashboard

    store = _store(monkeypatch, tmp_path)
    try:
        store.save("runtime", "default", {}, {}, select=True)
        status, payload = dashboard._schedules_config(
            {
                "key": "dedupe_review",
                "values": {"dedupe_review": True, "dedupe_review_interval": 7200},
            }
        )
    finally:
        store.close()

    assert status == 200
    assert payload["restart_required"] is False
    assert rt.DEDUPE_REVIEW is True
    assert rt.DEDUPE_REVIEW_INTERVAL == 7200
    job = next(item for item in payload["jobs"] if item["key"] == "dedupe_review")
    assert job["enabled"] is True
    assert job["values"] == {"dedupe_review_interval": 7200}


def test_schedule_page_saves_eval_feedback_interval(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, live: None
) -> None:
    from app import dashboard

    store = _store(monkeypatch, tmp_path)
    try:
        store.save("runtime", "default", {}, {}, select=True)
        status, payload = dashboard._schedules_config(
            {"key": "eval_feedback", "values": {"eval_feedback_interval": 7200}}
        )
    finally:
        store.close()

    assert status == 200
    assert payload["restart_required"] is False
    assert rt.EVAL_FEEDBACK_INTERVAL == 7200
    assert os.environ["AI_MEMORY_EVAL_FEEDBACK_INTERVAL"] == "7200"
    job = next(item for item in payload["jobs"] if item["key"] == "eval_feedback")
    assert job["values"] == {"eval_feedback_interval": 7200}


def test_schedule_page_saves_health_check_interval(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, live: None
) -> None:
    from app import dashboard

    store = _store(monkeypatch, tmp_path)
    try:
        store.save("runtime", "default", {}, {}, select=True)
        status, payload = dashboard._schedules_config(
            {"key": "health_check", "values": {"health_check_interval": 7200}}
        )
    finally:
        store.close()

    assert status == 200
    assert payload["restart_required"] is False
    assert rt.HEALTH_CHECK_INTERVAL == 7200
    assert os.environ["AI_MEMORY_HEALTH_CHECK_INTERVAL"] == "7200"
    assert payload["jobs"]
    job = next(item for item in payload["jobs"] if item["key"] == "health_check")
    assert job["values"] == {"health_check_interval": 7200}


def test_schedule_page_saves_health_report_interval(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, live: None
) -> None:
    from app import dashboard

    store = _store(monkeypatch, tmp_path)
    try:
        store.save("runtime", "default", {}, {}, select=True)
        status, payload = dashboard._schedules_config(
            {"key": "health_report", "values": {"health_report_interval": 7200}}
        )
    finally:
        store.close()

    assert status == 200
    assert payload["restart_required"] is False
    assert rt.HEALTH_REPORT_INTERVAL == 7200
    assert os.environ["AI_MEMORY_HEALTH_REPORT_INTERVAL"] == "7200"


def test_schedule_page_saves_stagger_and_applies_live(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, live: None
) -> None:
    from app import dashboard, schedule_plan

    store = _store(monkeypatch, tmp_path)
    try:
        store.save("runtime", "default", {}, {}, select=True)
        status, payload = dashboard._schedules_config(
            {"key": "stagger", "values": {"stagger_minutes": 5}}
        )
    finally:
        store.close()

    assert status == 200
    assert payload["restart_required"] is False
    assert rt.STAGGER_MINUTES == 5
    assert os.environ["AI_MEMORY_STAGGER_MINUTES"] == "5"
    assert payload["stagger"]["value"] == 5
    assert schedule_plan.stagger_seconds("backfill") == 300.0
    backfill = next(item for item in payload["jobs"] if item["key"] == "backfill")
    assert "错峰 +5 分钟" in backfill["cadence"]
    health_check = next(item for item in payload["jobs"] if item["key"] == "health_check")
    assert "错峰 +10 分钟" in health_check["cadence"]


def test_bad_summary_clock_falls_back_to_midnight(
    monkeypatch: pytest.MonkeyPatch, live: None
) -> None:
    monkeypatch.setenv("AI_MEMORY_SUMMARY_AT", "25:00")
    rt.reload_operator_switches()
    assert rt.SUMMARY_AT == (0, 0)


def test_env_draft_lifts_the_new_knobs_and_drops_bad_ones() -> None:
    drafts = {
        item[0]: item
        for item in migrate_secrets.drafts_from_env(
            {
                "AI_MEMORY_HYBRID_POOL": "300",
                "AI_MEMORY_HYBRID_TTL": "0",
                "AI_MEMORY_BM25_CJK_UNIGRAM": "true",
                "AI_MEMORY_SUMMARY_MAX_ITEMS": "12",
                "AI_MEMORY_BRIEF_CACHE_MAX": "8.5",
                "AI_MEMORY_DEDUPE_COSINE": "0.8",
                "AI_MEMORY_DEDUPE_ENABLED": "off",
                "AI_MEMORY_CORE_MAX_CHARS": "50",
            }
        )
    }

    assert drafts["hybrid"][2] == {"hybrid_pool": 300, "bm25_cjk_unigram": True}
    assert drafts["summary"][2] == {"summary_max_items": 12}
    assert drafts["ingest"][2] == {"dedupe_enabled": False, "dedupe_cosine": pytest.approx(0.8)}
    assert "AI_MEMORY_HYBRID_TTL" in drafts["hybrid"][4]
    assert "AI_MEMORY_CORE_MAX_CHARS" in drafts["ingest"][4]


def test_rerank_timeout_field_label_shows_new_default_and_bounds() -> None:
    fields = {
        field["name"]: field for field in secret_store.field_views("runtime", ["rerank_timeout_ms"])
    }

    field = fields["rerank_timeout_ms"]
    assert "默认 3000" in field["label"]
    assert field["low"] == 100 and field["high"] == 60000


def test_saved_runtime_rerank_timeout_15000_survives_hot_reload(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, live: None
) -> None:
    monkeypatch.delenv("AI_MEMORY_RERANK_TIMEOUT_MS", raising=False)
    monkeypatch.setattr(rt, "RERANK_TIMEOUT_MS", 3000)
    store = _store(monkeypatch, tmp_path)
    try:
        store.save("runtime", "default", {"rerank_timeout_ms": 15000}, {}, select=True)
    finally:
        store.close()

    applied, error = ai_memory_background.apply_live_config("runtime")

    assert applied is True and error is None
    assert rt.RERANK_TIMEOUT_MS == 15000


def test_skill_draft_switch_defaults_to_off(monkeypatch: pytest.MonkeyPatch, live: None) -> None:
    monkeypatch.delenv("AI_MEMORY_SKILL_DRAFT", raising=False)
    monkeypatch.delenv("AI_MEMORY_SKILL_DRAFT_INTERVAL", raising=False)
    rt.reload_operator_switches()

    assert rt.SKILL_DRAFT is False
    assert rt.SKILL_DRAFT_INTERVAL == 86400


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("10", 3600), ("999999999", 31622400), (None, 86400)],
)
def test_skill_draft_interval_is_bounded(
    monkeypatch: pytest.MonkeyPatch, live: None, raw: str | None, expected: int
) -> None:
    if raw is None:
        monkeypatch.delenv("AI_MEMORY_SKILL_DRAFT_INTERVAL", raising=False)
    else:
        monkeypatch.setenv("AI_MEMORY_SKILL_DRAFT_INTERVAL", raw)
    rt.reload_operator_switches()
    assert rt.SKILL_DRAFT_INTERVAL == expected


def test_schedule_page_saves_skill_draft_and_interval(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, live: None
) -> None:
    from app import dashboard

    store = _store(monkeypatch, tmp_path)
    try:
        store.save("runtime", "default", {}, {}, select=True)
        status, payload = dashboard._schedules_config(
            {"key": "skill_draft", "values": {"skill_draft": True, "skill_draft_interval": 7200}}
        )
    finally:
        store.close()

    assert status == 200
    assert payload["restart_required"] is False
    assert rt.SKILL_DRAFT is True
    assert rt.SKILL_DRAFT_INTERVAL == 7200
    assert os.environ["AI_MEMORY_SKILL_DRAFT"] == "true"
    assert os.environ["AI_MEMORY_SKILL_DRAFT_INTERVAL"] == "7200"
    job = next(item for item in payload["jobs"] if item["key"] == "skill_draft")
    assert job["enabled"] is True
    assert job["values"] == {"skill_draft_interval": 7200}


@pytest.mark.parametrize("bad", [10, 31622401])
def test_schedule_page_refuses_a_skill_draft_interval_out_of_range(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, live: None, bad: int
) -> None:
    from app import dashboard

    store = _store(monkeypatch, tmp_path)
    try:
        store.save("runtime", "default", {"skill_draft_interval": 86400}, {}, select=True)
        status, payload = dashboard._schedules_config(
            {"key": "skill_draft", "values": {"skill_draft_interval": bad}}
        )
    finally:
        store.close()

    assert status == 400
    assert payload["ok"] is False
    assert "技能草稿间隔秒数" in payload["error"]
    assert rt.SKILL_DRAFT_INTERVAL == 86400


def test_skill_draft_fields_are_listed_on_the_runtime_kind() -> None:
    spec = secret_store.KINDS["runtime"]
    fields = {field.name: field for field in spec.public}

    assert fields["skill_draft"].input == "bool"
    assert fields["skill_draft"].env == "AI_MEMORY_SKILL_DRAFT"
    assert fields["skill_draft_interval"].low == 3600
    assert fields["skill_draft_interval"].high == 31622400
    assert fields["skill_draft_interval"].env == "AI_MEMORY_SKILL_DRAFT_INTERVAL"
    assert fields["skill_draft_min"].low == 1 and fields["skill_draft_min"].high == 100

    views = {
        item["name"]: item
        for item in secret_store.field_views(
            "runtime",
            ["skill_draft", "skill_draft_interval"],
        )
    }
    assert views["skill_draft"]["label"] == "技能草稿"
    assert views["skill_draft_interval"]["group"] == "定时任务"


def test_schedule_page_saves_triage_llm_fields_live(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, live: None
) -> None:
    from app import dashboard

    store = _store(monkeypatch, tmp_path)
    try:
        store.save("runtime", "default", {}, {}, select=True)
        status, payload = dashboard._schedules_config(
            {
                "key": "triage",
                "values": {
                    "triage_llm_review": True,
                    "triage_llm_limit": 12,
                    "triage_llm_batch": 4,
                    "triage_llm_timeout_ms": 5000,
                },
            }
        )
    finally:
        store.close()

    assert status == 200
    assert payload["restart_required"] is False
    assert rt.TRIAGE_LLM_REVIEW is True
    assert rt.TRIAGE_LLM_LIMIT == 12
    assert rt.TRIAGE_LLM_BATCH == 4
    assert rt.TRIAGE_LLM_TIMEOUT_MS == 5000
    assert os.environ["AI_MEMORY_TRIAGE_LLM_REVIEW"] == "true"
    assert os.environ["AI_MEMORY_TRIAGE_LLM_LIMIT"] == "12"
    assert os.environ["AI_MEMORY_TRIAGE_LLM_BATCH"] == "4"
    assert os.environ["AI_MEMORY_TRIAGE_LLM_TIMEOUT_MS"] == "5000"
    job = next(item for item in payload["jobs"] if item["key"] == "triage")
    assert job["values"]["triage_llm_review"] is True
    assert job["values"]["triage_llm_limit"] == 12
    assert job["values"]["triage_llm_batch"] == 4
    assert job["values"]["triage_llm_timeout_ms"] == 5000


def test_runtime_review_queue_group_saves_auto_apply_switches_and_thresholds(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, live: None
) -> None:
    store = _store(monkeypatch, tmp_path)
    values = {
        "advisory_auto_apply": False,
        "auto_apply_cross_scope": True,
        "auto_apply_cross_scope_confidence": 0.7,
        "auto_apply_dedupe": True,
        "auto_apply_dedupe_cosine": 0.93,
        "auto_apply_conflict": True,
        "auto_apply_conflict_confidence": 0.85,
        "auto_apply_entity_review": True,
        "auto_apply_entity_review_confidence": 0.88,
    }
    try:
        store.save("runtime", "default", values, {}, select=True)
        applied, error = ai_memory_background.apply_live_config("runtime")
    finally:
        store.close()

    assert applied is True and error is None
    assert rt.ADVISORY_AUTO_APPLY is False
    assert rt.AUTO_APPLY_CROSS_SCOPE is True
    assert rt.AUTO_APPLY_CROSS_SCOPE_CONFIDENCE == pytest.approx(0.7)
    assert rt.AUTO_APPLY_DEDUPE is True
    assert rt.AUTO_APPLY_DEDUPE_COSINE == pytest.approx(0.93)
    assert rt.AUTO_APPLY_CONFLICT is True
    assert rt.AUTO_APPLY_CONFLICT_CONFIDENCE == pytest.approx(0.85)
    assert rt.AUTO_APPLY_ENTITY_REVIEW is True
    assert rt.AUTO_APPLY_ENTITY_REVIEW_CONFIDENCE == pytest.approx(0.88)
    assert os.environ["AI_MEMORY_AUTO_APPLY_CROSS_SCOPE"] == "true"
    assert os.environ["AI_MEMORY_AUTO_APPLY_DEDUPE_COSINE"] == "0.93"

    views = {
        item["name"]: item
        for item in secret_store.field_views(
            "runtime",
            [
                "auto_apply_cross_scope",
                "auto_apply_cross_scope_confidence",
                "auto_apply_dedupe",
                "auto_apply_dedupe_cosine",
                "auto_apply_conflict",
                "auto_apply_conflict_confidence",
                "auto_apply_entity_review",
                "auto_apply_entity_review_confidence",
            ],
        )
    }
    assert all(view["group"] == "审核队列" for view in views.values())


def test_conflict_archive_low_defaults_off(monkeypatch: pytest.MonkeyPatch, live: None) -> None:
    monkeypatch.delenv("AI_MEMORY_CONFLICT_ARCHIVE_LOW", raising=False)
    monkeypatch.delenv("AI_MEMORY_CONFLICT_ARCHIVE_LOW_SCORE", raising=False)
    monkeypatch.delenv("AI_MEMORY_CONFLICT_ARCHIVE_LOW_LAYER_SCORE", raising=False)
    rt.reload_operator_switches()

    assert rt.CONFLICT_ARCHIVE_LOW is False
    assert rt.CONFLICT_ARCHIVE_LOW_SCORE == pytest.approx(0.8)
    assert rt.CONFLICT_ARCHIVE_LOW_LAYER_SCORE == pytest.approx(0.5)


def test_runtime_review_queue_saves_conflict_archive_switch_and_threshold(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, live: None
) -> None:
    store = _store(monkeypatch, tmp_path)
    values = {
        "conflict_archive_low": True,
        "conflict_archive_low_score": 0.72,
        "conflict_archive_low_layer_score": 0.62,
    }
    try:
        store.save("runtime", "default", values, {}, select=True)
        applied, error = ai_memory_background.apply_live_config("runtime")
    finally:
        store.close()

    assert applied is True and error is None
    assert rt.CONFLICT_ARCHIVE_LOW is True
    assert rt.CONFLICT_ARCHIVE_LOW_SCORE == pytest.approx(0.72)
    assert rt.CONFLICT_ARCHIVE_LOW_LAYER_SCORE == pytest.approx(0.62)
    assert os.environ["AI_MEMORY_CONFLICT_ARCHIVE_LOW"] == "true"
    assert os.environ["AI_MEMORY_CONFLICT_ARCHIVE_LOW_SCORE"] == "0.72"
    assert os.environ["AI_MEMORY_CONFLICT_ARCHIVE_LOW_LAYER_SCORE"] == "0.62"
    views = {
        item["name"]: item
        for item in secret_store.field_views(
            "runtime",
            [
                "conflict_archive_low",
                "conflict_archive_low_score",
                "conflict_archive_low_layer_score",
            ],
        )
    }
    assert views["conflict_archive_low"]["label"] == "冲突低分建议定时归档"
    assert views["conflict_archive_low_score"]["label"] == "冲突低分归档分数门槛"
    layer = views["conflict_archive_low_layer_score"]
    assert layer["label"] == "跨层低分归档词重叠门槛"
    assert (layer["input"], layer["low"], layer["high"]) == ("float", 0.0, 1.0)
    assert all(view["group"] == "审核队列" for view in views.values())


def test_schedule_page_saves_conflict_archive_switch_and_threshold(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, live: None
) -> None:
    from app import dashboard

    store = _store(monkeypatch, tmp_path)
    try:
        store.save("runtime", "default", {}, {}, select=True)
        status, payload = dashboard._schedules_config(
            {
                "key": "conflict_review",
                "values": {
                    "conflict_review": True,
                    "conflict_archive_low": True,
                    "conflict_archive_low_score": 0.75,
                    "conflict_archive_low_layer_score": 0.45,
                },
            }
        )
    finally:
        store.close()

    assert status == 200
    assert payload["restart_required"] is False
    assert rt.CONFLICT_ARCHIVE_LOW is True
    assert rt.CONFLICT_ARCHIVE_LOW_SCORE == pytest.approx(0.75)
    assert rt.CONFLICT_ARCHIVE_LOW_LAYER_SCORE == pytest.approx(0.45)
    assert os.environ["AI_MEMORY_CONFLICT_ARCHIVE_LOW"] == "true"
    assert os.environ["AI_MEMORY_CONFLICT_ARCHIVE_LOW_SCORE"] == "0.75"
    assert os.environ["AI_MEMORY_CONFLICT_ARCHIVE_LOW_LAYER_SCORE"] == "0.45"
    job = next(item for item in payload["jobs"] if item["key"] == "conflict_review")
    assert job["values"]["conflict_archive_low"] is True
    assert job["values"]["conflict_archive_low_score"] == pytest.approx(0.75)
    assert job["values"]["conflict_archive_low_layer_score"] == pytest.approx(0.45)
    assert "低分 < 0.75 归档" in job["cadence"]
    assert "跨层 < 0.45" in job["cadence"]
