"""Move secret settings out of `.env` and into the encrypted profile store.

Run this before restarting after a deploy, as the same user that runs the
service:

    python -m app.migrate_secrets

The wrapping key is created at `data/secrets.key` (mode 600) when neither
`AI_MEMORY_SECRETS_KEY` nor that file exists. The command prints key names only.
A second run finds the profiles already stored and leaves `.env` alone except
for any secret line that is still present.

`--dry-run` prints the plan and writes nothing.
`--replace` overwrites a profile that already uses the same name.
"""

from __future__ import annotations

import argparse
import os
import re
import secrets
import shutil
import sys
from collections.abc import Mapping
from datetime import datetime
from pathlib import Path

from dotenv import dotenv_values

from app import env as env_config
from app import policy
from app.secret_store import (
    ENV_SECRET_KEYS,
    KINDS,
    ROOT,
    SecretError,
    SecretStore,
    key_path,
    resolve_key,
    secrets_path,
)

_SLUG = re.compile(r"[^A-Za-z0-9._-]+")


def _text(env: Mapping[str, str | None], name: str) -> str:
    raw = env.get(name)
    if raw is None:
        return ""
    return str(raw).strip()


def _slug(value: str, fallback: str) -> str:
    cleaned = _SLUG.sub("-", value.strip()).strip("-._")
    return cleaned[:64] or fallback


def _int(env: Mapping[str, str | None], name: str, default: int) -> int:
    raw = _text(env, name)
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _bool_or_none(env: Mapping[str, str | None], name: str) -> bool | None:
    raw = _text(env, name).lower()
    if raw in {"true", "1", "yes", "on"}:
        return True
    if raw in {"false", "0", "no", "off"}:
        return False
    return None


def _qdrant_draft(env: Mapping[str, str | None], api_key: str) -> tuple[dict, set[str]]:
    """Qdrant 的连接参数。密钥和地址各走各的，缺哪个就补默认。"""
    consumed: set[str] = set()
    public: dict = {}
    host = _text(env, "AI_MEMORY_QDRANT_HOST")
    if host:
        public["host"] = host
        consumed.add("AI_MEMORY_QDRANT_HOST")
    else:
        public["host"] = "127.0.0.1"
    port = _text(env, "AI_MEMORY_QDRANT_PORT")
    public["port"] = _int(env, "AI_MEMORY_QDRANT_PORT", 6333)
    if port:
        consumed.add("AI_MEMORY_QDRANT_PORT")
    collection = _text(env, "AI_MEMORY_COLLECTION")
    if collection:
        public["collection"] = collection
        consumed.add("AI_MEMORY_COLLECTION")
    else:
        public["collection"] = "ai-memory"
    for key, name in (
        ("grpc_port", "AI_MEMORY_QDRANT_GRPC_PORT"),
        ("https", "AI_MEMORY_QDRANT_HTTPS"),
        ("prefer_grpc", "AI_MEMORY_QDRANT_PREFER_GRPC"),
        ("tls_verify_hostname", "AI_MEMORY_QDRANT_TLS_VERIFY_HOSTNAME"),
    ):
        raw = _text(env, name)
        if not raw:
            continue
        if key == "grpc_port":
            public[key] = _int(env, name, 6334)
        else:
            value = _bool_or_none(env, name)
            if value is None:
                continue
            public[key] = value
        consumed.add(name)
    ca = _text(env, "AI_MEMORY_QDRANT_CA")
    if ca:
        public["ca"] = ca
        consumed.add("AI_MEMORY_QDRANT_CA")
    if api_key:
        consumed.add("AI_MEMORY_QDRANT_API_KEY")
    return public, consumed


def _neo4j_draft(env: Mapping[str, str | None]) -> tuple[dict, set[str]] | None:
    """Neo4j 整条连接。URI 留空就当作不连，不写库也不动 .env。"""
    uri = _text(env, "AI_MEMORY_NEO4J_URI")
    if not uri:
        return None
    public: dict = {"uri": uri}
    consumed = {"AI_MEMORY_NEO4J_URI"}
    user = _text(env, "AI_MEMORY_NEO4J_USER")
    if user:
        public["user"] = user
        consumed.add("AI_MEMORY_NEO4J_USER")
    database = _text(env, "AI_MEMORY_NEO4J_DATABASE")
    if database:
        public["database"] = database
        consumed.add("AI_MEMORY_NEO4J_DATABASE")
    return public, consumed


# Deprecated keys from the old layout. Recognized so a re-run removes them from
# .env, and never written into the app profile.
_OBSOLETE_APP_ENV = ("AI_MEMORY_CHROMA_PATH", "AI_MEMORY_HISTORY_DB")

_APP_ENV_FIELDS: tuple[tuple[str, str, str], ...] = (
    ("host", "AI_MEMORY_HOST", "text"),
    ("port", "AI_MEMORY_PORT", "int"),
    ("log_dir", "AI_MEMORY_LOG_DIR", "text"),
    ("tls_cert", "AI_MEMORY_TLS_CERT", "text"),
    ("tls_key", "AI_MEMORY_TLS_KEY", "text"),
    ("telemetry", "AI_MEMORY_TELEMETRY", "bool"),
    ("backup_keep", "AI_MEMORY_BACKUP_KEEP", "int"),
    ("backup_at", "AI_MEMORY_BACKUP_AT", "text"),
    ("allowed_hosts", "AI_MEMORY_ALLOWED_HOSTS", "text"),
    ("allowed_origins", "AI_MEMORY_ALLOWED_ORIGINS", "text"),
    ("guard_dir", "AI_MEMORY_GUARD_DIR", "text"),
)


def _app_draft(env: Mapping[str, str | None]) -> tuple[dict, set[str]] | None:
    """Remaining application settings: listen, TLS, paths, policy, backup timing."""
    public: dict = {}
    consumed: set[str] = set()
    for field, name, cast in _APP_ENV_FIELDS:
        if name not in env:
            continue
        raw = _text(env, name)
        if not raw:
            consumed.add(name)
            continue
        if cast == "int":
            try:
                value = int(raw)
            except ValueError:
                continue
            if value <= 0:
                continue
            public[field] = value
        elif cast == "bool":
            value = _bool_or_none(env, name)
            if value is None:
                continue
            public[field] = value
        else:
            public[field] = raw
        consumed.add(name)
    if not public:
        return None
    return public, consumed


_RUNTIME_KEYS = frozenset(
    {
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
        "AI_MEMORY_BACKFILL_INTERVAL",
        "AI_MEMORY_BACKUP_INTERVAL",
        "AI_MEMORY_ACTIVITY",
        "AI_MEMORY_ACTIVITY_ORIGINS",
        "AI_MEMORY_REVIEW_GATE",
        "AI_MEMORY_REVIEW_SCOPE",
        "AI_MEMORY_REVIEW_TTL_HOURS",
        "AI_MEMORY_TRIAGE",
        "AI_MEMORY_TRIAGE_INTERVAL",
        "AI_MEMORY_TRIAGE_BUCKETS",
        "AI_MEMORY_TRIAGE_LIMIT",
        "AI_MEMORY_TRIAGE_SUGGEST_CONFIDENCE",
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
        "AI_MEMORY_SKILL_DRAFT",
        "AI_MEMORY_SKILL_DRAFT_INTERVAL",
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
    }
)


def _runtime_draft(env: Mapping[str, str | None]) -> dict | None:
    """Runtime switches that used to live alone in `.env`. Every one is optional."""
    public: dict = {}
    raw = _text(env, "AI_MEMORY_SECRET_POLICY")
    if raw:
        public["secret_policy"] = raw
    for key, field in (
        ("AI_MEMORY_EVOLVE", "evolve"),
        ("AI_MEMORY_DAILY_SUMMARY", "daily_summary"),
        ("AI_MEMORY_COLD", "cold"),
        ("AI_MEMORY_PURGE", "purge"),
        ("AI_MEMORY_WORKFLOW_REVIEW_SWEEP", "workflow_review_sweep"),
        ("AI_MEMORY_TALLY", "tally"),
        ("AI_MEMORY_ACTIVITY", "activity"),
    ):
        if key not in env:
            continue
        value = _bool_or_none(env, key)
        if value is None:
            continue
        public[field] = value
    raw = _text(env, "AI_MEMORY_BACKUP_INTERVAL")
    if raw:
        try:
            public["backup_interval"] = int(raw)
        except ValueError:
            pass
    for key, field in (
        ("AI_MEMORY_BACKFILL_INTERVAL", "backfill_interval"),
        ("AI_MEMORY_EVOLVE_INTERVAL", "evolve_interval"),
        ("AI_MEMORY_COLD_INTERVAL", "cold_interval"),
        ("AI_MEMORY_PURGE_INTERVAL", "purge_interval"),
        ("AI_MEMORY_WORKFLOW_REVIEW_SWEEP_INTERVAL", "workflow_review_sweep_interval"),
        ("AI_MEMORY_WORKFLOW_REVIEW_TTL_DAYS", "workflow_review_ttl_days"),
        ("AI_MEMORY_WORKFLOW_REVIEW_BATCH", "workflow_review_batch"),
        ("AI_MEMORY_SCAN_PAGE", "scan_page"),
        ("AI_MEMORY_SCAN_PAGES", "scan_pages"),
        ("AI_MEMORY_SCAN_GAP", "scan_gap"),
        ("AI_MEMORY_TALLY_INTERVAL", "tally_interval"),
        ("AI_MEMORY_HEALTH_REPORT_INTERVAL", "health_report_interval"),
        ("AI_MEMORY_HEALTH_CHECK_INTERVAL", "health_check_interval"),
        ("AI_MEMORY_EVAL_FEEDBACK_INTERVAL", "eval_feedback_interval"),
        ("AI_MEMORY_EVAL_ANSWER_INTERVAL", "eval_answer_interval"),
        ("AI_MEMORY_EVAL_ANSWER_LIMIT", "eval_answer_limit"),
        ("AI_MEMORY_EVAL_ANSWER_TOP_K", "eval_answer_top_k"),
        ("AI_MEMORY_GAP_CLUSTER_INTERVAL", "gap_cluster_interval"),
        ("AI_MEMORY_GAP_CLUSTER_LIMIT", "gap_cluster_limit"),
        ("AI_MEMORY_GAP_CLUSTER_DAYS", "gap_cluster_days"),
        ("AI_MEMORY_CONFLICT_REVIEW_INTERVAL", "conflict_review_interval"),
        ("AI_MEMORY_CONFLICT_REVIEW_LIMIT", "conflict_review_limit"),
        ("AI_MEMORY_DEDUPE_SCAN_INTERVAL", "dedupe_scan_interval"),
    ):
        raw = _text(env, key)
        if not raw:
            continue
        try:
            number = int(raw)
        except ValueError:
            continue
        bounds = {
            "workflow_review_sweep_interval": (3600, 31622400),
            "workflow_review_ttl_days": (1, 3650),
            "workflow_review_batch": (1, 1024),
            "scan_page": (32, 1024),
            "scan_pages": (1, 32),
            "scan_gap": (0, 300),
            "tally_interval": (300, 86400),
            "health_report_interval": (3600, 31622400),
            "health_check_interval": (60, 31622400),
            "eval_feedback_interval": (60, 31622400),
            "eval_answer_interval": (3600, 31622400),
            "eval_answer_limit": (1, 100),
            "eval_answer_top_k": (1, 10),
            "gap_cluster_interval": (3600, 31622400),
            "gap_cluster_limit": (10, 500),
            "gap_cluster_days": (1, 365),
            "conflict_review_interval": (3600, 31622400),
            "conflict_review_limit": (1, 100),
            "dedupe_scan_interval": (3600, 31622400),
        }.get(field)
        if bounds is not None and not bounds[0] <= number <= bounds[1]:
            continue
        public[field] = number
    raw = _text(env, "AI_MEMORY_SUMMARY_AT")
    if raw:
        public["summary_at"] = raw
    raw = _text(env, "AI_MEMORY_ACTIVITY_ORIGINS")
    if raw:
        public["activity_origins"] = raw
    raw = _text(env, "AI_MEMORY_REVIEW_SCOPE").strip().lower().replace("-", "_")
    if raw in policy.REVIEW_SCOPE_CHOICES:
        public["review_scope"] = raw
    raw = _text(env, "AI_MEMORY_REVIEW_TTL_HOURS")
    if raw:
        try:
            hours = float(raw)
        except ValueError:
            pass
        else:
            if 0 <= hours <= 8760:
                public["review_ttl_hours"] = hours
    for key, field in (
        ("AI_MEMORY_REVIEW_GATE", "review_gate"),
        ("AI_MEMORY_RERANK_BUCKET_LEARN", "rerank_bucket_learn"),
        ("AI_MEMORY_TRIAGE", "triage"),
        ("AI_MEMORY_DEDUPE_SCAN", "dedupe_scan"),
        ("AI_MEMORY_DEDUPE_AUTO_MERGE", "dedupe_auto_merge"),
        ("AI_MEMORY_ADVISORY_AUTO_APPLY", "advisory_auto_apply"),
        ("AI_MEMORY_TRIAGE_LLM_REVIEW", "triage_llm_review"),
        ("AI_MEMORY_AUTO_APPLY_CROSS_SCOPE", "auto_apply_cross_scope"),
        ("AI_MEMORY_AUTO_APPLY_DEDUPE", "auto_apply_dedupe"),
        ("AI_MEMORY_AUTO_APPLY_CONFLICT", "auto_apply_conflict"),
        ("AI_MEMORY_CONFLICT_ARCHIVE_LOW", "conflict_archive_low"),
        ("AI_MEMORY_AUTO_APPLY_ENTITY_REVIEW", "auto_apply_entity_review"),
        ("AI_MEMORY_AI_DECISION", "ai_decision"),
        ("AI_MEMORY_SKILL_DRAFT", "skill_draft"),
    ):
        if key not in env:
            continue
        value = _bool_or_none(env, key)
        if value is None:
            continue
        public[field] = value
    raw = _text(env, "AI_MEMORY_TRIAGE_BUCKETS")
    if raw:
        public["triage_buckets"] = raw
    raw = _text(env, "AI_MEMORY_TRIAGE_INTERVAL")
    if raw:
        try:
            interval = int(raw)
        except ValueError:
            pass
        else:
            if 3600 <= interval <= 31622400:
                public["triage_interval"] = interval
    raw = _text(env, "AI_MEMORY_TRIAGE_LIMIT")
    if raw:
        try:
            limit = int(raw)
        except ValueError:
            pass
        else:
            if 0 <= limit <= 1000:
                public["triage_limit"] = limit
    raw = _text(env, "AI_MEMORY_TRIAGE_SUGGEST_CONFIDENCE")
    if raw:
        try:
            confidence = float(raw)
        except ValueError:
            pass
        else:
            if 0.0 <= confidence <= 1.0:
                public["triage_suggest_confidence"] = confidence
    for key, field, low, high in (
        ("AI_MEMORY_TRIAGE_LLM_LIMIT", "triage_llm_limit", 1, 200),
        ("AI_MEMORY_TRIAGE_LLM_BATCH", "triage_llm_batch", 1, 20),
        ("AI_MEMORY_TRIAGE_LLM_TIMEOUT_MS", "triage_llm_timeout_ms", 100, 120000),
        ("AI_MEMORY_AI_DECISION_INTERVAL", "ai_decision_interval", 3600, 31622400),
        ("AI_MEMORY_AI_DECISION_LIMIT", "ai_decision_limit", 1, 200),
        ("AI_MEMORY_SKILL_DRAFT_INTERVAL", "skill_draft_interval", 3600, 31622400),
    ):
        raw = _text(env, key)
        if not raw:
            continue
        try:
            number = int(raw)
        except ValueError:
            continue
        if low <= number <= high:
            public[field] = number
    for key, field in (
        ("AI_MEMORY_AUTO_APPLY_CROSS_SCOPE_CONFIDENCE", "auto_apply_cross_scope_confidence"),
        ("AI_MEMORY_AUTO_APPLY_DEDUPE_COSINE", "auto_apply_dedupe_cosine"),
        ("AI_MEMORY_AUTO_APPLY_CONFLICT_CONFIDENCE", "auto_apply_conflict_confidence"),
        ("AI_MEMORY_CONFLICT_ARCHIVE_LOW_SCORE", "conflict_archive_low_score"),
        ("AI_MEMORY_CONFLICT_ARCHIVE_LOW_LAYER_SCORE", "conflict_archive_low_layer_score"),
        ("AI_MEMORY_AUTO_APPLY_ENTITY_REVIEW_CONFIDENCE", "auto_apply_entity_review_confidence"),
        ("AI_MEMORY_AI_DECISION_CONFIDENCE", "ai_decision_confidence"),
    ):
        raw = _text(env, key)
        if not raw:
            continue
        try:
            number = float(raw)
        except ValueError:
            continue
        if 0.0 <= number <= 1.0:
            public[field] = number
    trust_default = _text(env, "AI_MEMORY_TRUST_DEFAULT")
    if trust_default in policy.TRUST_TIERS:
        public["trust_default"] = trust_default
    for key, field in (
        ("AI_MEMORY_TRUST_LOW", "trust_low"),
        ("AI_MEMORY_TRUST_HIGH", "trust_high"),
    ):
        raw = _text(env, key)
        if raw:
            public[field] = raw
    for key, field in (
        ("AI_MEMORY_GAP_COSINE_MIN", "gap_cosine_min"),
        ("AI_MEMORY_GAP_RRF_MIN", "gap_rrf_min"),
    ):
        raw = _text(env, key)
        if not raw:
            continue
        try:
            number = float(raw)
        except ValueError:
            continue
        if 0 <= number <= 1:
            public[field] = number
    raw = _text(env, "AI_MEMORY_GAP_KEEP_DAYS")
    if raw.isdigit() and int(raw) >= 1:
        public["gap_keep_days"] = int(raw)
    log_level = _text(env, "AI_MEMORY_LOG_LEVEL").upper()
    if log_level in {"CRITICAL", "ERROR", "WARNING", "INFO", "DEBUG"}:
        public["log_level"] = log_level
    for key, field in (
        ("AI_MEMORY_WRITE_LOCK_TIMEOUT", "write_lock_timeout"),
        ("AI_MEMORY_WRITE_LOCK_WARN_S", "write_lock_warn_s"),
    ):
        raw = _text(env, key)
        if not raw:
            continue
        try:
            float(raw)
        except ValueError:
            continue
        public[field] = raw
    return public or None


_RETRIEVAL_KEYS = frozenset(
    {
        "AI_MEMORY_RRF_K",
        "AI_MEMORY_RRF_W_DENSE",
        "AI_MEMORY_RRF_W_BM25",
        "AI_MEMORY_RRF_W_ENTITY",
        "AI_MEMORY_MMR_LAMBDA",
        "AI_MEMORY_DENSE_MIN_SCORE",
        "AI_MEMORY_ABSTAIN_COSINE_MIN",
        "AI_MEMORY_MAX_QUERY_CHARS",
    }
)


def _retrieval_draft(env: Mapping[str, str | None]) -> dict | None:
    """Ranking knobs lifted out of `.env`. Anything out of range keeps the default."""
    public: dict = {}
    raw = _text(env, "AI_MEMORY_RRF_K")
    if raw.isdigit() and 1 <= int(raw) <= 1000:
        public["rrf_k"] = int(raw)
    raw = _text(env, "AI_MEMORY_MAX_QUERY_CHARS")
    if raw.isdigit() and 64 <= int(raw) <= 20000:
        public["max_query_chars"] = int(raw)
    for key, field, high in (
        ("AI_MEMORY_RRF_W_DENSE", "rrf_w_dense", 10.0),
        ("AI_MEMORY_RRF_W_BM25", "rrf_w_bm25", 10.0),
        ("AI_MEMORY_RRF_W_ENTITY", "rrf_w_entity", 10.0),
        ("AI_MEMORY_MMR_LAMBDA", "mmr_lambda", 1.0),
        ("AI_MEMORY_DENSE_MIN_SCORE", "dense_min_score", 1.0),
        ("AI_MEMORY_ABSTAIN_COSINE_MIN", "abstain_cosine_min", 1.0),
    ):
        raw = _text(env, key)
        if not raw:
            continue
        try:
            number = float(raw)
        except ValueError:
            continue
        if 0 <= number <= high:
            public[field] = number
    return public or None


_HYBRID_KEYS = frozenset(
    {
        "AI_MEMORY_HYBRID_ENABLED",
        "AI_MEMORY_HYBRID_POOL",
        "AI_MEMORY_HYBRID_MAX_POOL",
        "AI_MEMORY_HYBRID_MAX_SCOPES",
        "AI_MEMORY_HYBRID_TTL",
        "AI_MEMORY_BM25_CJK_UNIGRAM",
    }
)

_SUMMARY_KEYS = frozenset(
    {
        "AI_MEMORY_SUMMARY_MAX_ITEMS",
        "AI_MEMORY_SUMMARY_MAX_SCOPES",
        "AI_MEMORY_BRIEF_CACHE_TTL",
        "AI_MEMORY_BRIEF_CACHE_MAX",
        "AI_MEMORY_BRIEF_HALF_LIFE_DAYS",
        "AI_MEMORY_ACCESS_HALF_LIFE_DAYS",
    }
)

_INGEST_KEYS = frozenset(
    {
        "AI_MEMORY_DEDUPE_ENABLED",
        "AI_MEMORY_DEDUPE_COSINE",
        "AI_MEMORY_CORE_MAX_CHARS",
        "AI_MEMORY_EMBED_CACHE_TTL",
    }
)


def _knob_draft(
    env: Mapping[str, str | None],
    entries: tuple[tuple[str, str, str, float, float], ...],
) -> dict | None:
    """Lift declared knobs out of `.env`. Malformed or out-of-range ones keep the default."""
    public: dict = {}
    for key, field, cast, low, high in entries:
        if cast == "bool":
            flag = _bool_or_none(env, key)
            if flag is not None:
                public[field] = flag
            continue
        raw = _text(env, key)
        if not raw:
            continue
        try:
            number = float(raw)
        except ValueError:
            continue
        if not low <= number <= high:
            continue
        if cast == "int":
            if number.is_integer():
                public[field] = int(number)
            continue
        public[field] = number
    return public or None


def _hybrid_draft(env: Mapping[str, str | None]) -> dict | None:
    return _knob_draft(
        env,
        (
            ("AI_MEMORY_HYBRID_ENABLED", "hybrid_enabled", "bool", 0, 1),
            ("AI_MEMORY_HYBRID_POOL", "hybrid_pool", "int", 20, 5000),
            ("AI_MEMORY_HYBRID_MAX_POOL", "hybrid_max_pool", "int", 20, 5000),
            ("AI_MEMORY_HYBRID_MAX_SCOPES", "hybrid_max_scopes", "int", 1, 1024),
            ("AI_MEMORY_HYBRID_TTL", "hybrid_ttl", "float", 1, 86400),
            ("AI_MEMORY_BM25_CJK_UNIGRAM", "bm25_cjk_unigram", "bool", 0, 1),
        ),
    )


def _summary_draft(env: Mapping[str, str | None]) -> dict | None:
    return _knob_draft(
        env,
        (
            ("AI_MEMORY_SUMMARY_MAX_ITEMS", "summary_max_items", "int", 1, 500),
            ("AI_MEMORY_SUMMARY_MAX_SCOPES", "summary_max_scopes", "int", 1, 256),
            ("AI_MEMORY_BRIEF_CACHE_TTL", "brief_cache_ttl", "float", 0, 86400),
            ("AI_MEMORY_BRIEF_CACHE_MAX", "brief_cache_max", "int", 8, 100000),
            ("AI_MEMORY_BRIEF_HALF_LIFE_DAYS", "brief_half_life_days", "float", 0.5, 3650),
            ("AI_MEMORY_ACCESS_HALF_LIFE_DAYS", "access_half_life_days", "float", 0.5, 3650),
        ),
    )


def _ingest_draft(env: Mapping[str, str | None]) -> dict | None:
    return _knob_draft(
        env,
        (
            ("AI_MEMORY_DEDUPE_ENABLED", "dedupe_enabled", "bool", 0, 1),
            ("AI_MEMORY_DEDUPE_COSINE", "dedupe_cosine", "float", 0.5, 1),
            ("AI_MEMORY_CORE_MAX_CHARS", "core_max_chars", "int", 200, 20000),
            ("AI_MEMORY_EMBED_CACHE_TTL", "embed_cache_ttl", "float", 0, 2592000),
        ),
    )


def drafts_from_env(env: Mapping[str, str | None]) -> list[tuple[str, str, dict, dict, set[str]]]:
    """Profiles to store, plus the `.env` keys each one consumed."""
    found: list[tuple[str, str, dict, dict, set[str]]] = []
    api_key = _text(env, "AI_MEMORY_API_KEY")
    base_url = _text(env, "AI_MEMORY_BASE_URL")
    model = _text(env, "AI_MEMORY_LLM_MODEL") or "deepseek-v4.1-flash"
    if api_key and base_url:
        found.append(
            (
                "llm",
                _slug(model, "default"),
                {"model": model, "base_url": base_url},
                {"api_key": api_key},
                {"AI_MEMORY_API_KEY", "AI_MEMORY_BASE_URL", "AI_MEMORY_LLM_MODEL"},
            )
        )
    embed_key = _text(env, "AI_MEMORY_EMBED_API_KEY") or api_key
    embed_url = _text(env, "AI_MEMORY_EMBED_BASE_URL") or base_url
    embed_model = _text(env, "AI_MEMORY_EMBED_MODEL") or "text-embedding-v4"
    embed_dims = _int(env, "AI_MEMORY_EMBED_DIMS", 1024)
    if embed_key and embed_url and 1 <= embed_dims <= 8192:
        # dims is valid here or the branch would not have been added.
        consumed = {"AI_MEMORY_EMBED_MODEL", "AI_MEMORY_EMBED_BASE_URL", "AI_MEMORY_EMBED_DIMS"}
        if _text(env, "AI_MEMORY_EMBED_API_KEY"):
            consumed.add("AI_MEMORY_EMBED_API_KEY")
        found.append(
            (
                "embedding",
                _slug(embed_model, "default"),
                {"model": embed_model, "base_url": embed_url, "dims": embed_dims},
                {"api_key": embed_key},
                consumed,
            )
        )
    qdrant_key = _text(env, "AI_MEMORY_QDRANT_API_KEY")
    qdrant_public, qdrant_consumed = _qdrant_draft(env, qdrant_key)
    if qdrant_key or qdrant_consumed:
        found.append(
            (
                "qdrant",
                "default",
                qdrant_public,
                {"api_key": qdrant_key} if qdrant_key else {},
                qdrant_consumed,
            )
        )
    neo4j = _neo4j_draft(env)
    if neo4j is not None:
        neo_public, neo_consumed = neo4j
        neo_password = _text(env, "AI_MEMORY_NEO4J_PASSWORD")
        if neo_password:
            neo_consumed = neo_consumed | {"AI_MEMORY_NEO4J_PASSWORD"}
        found.append(
            (
                "neo4j",
                "default",
                neo_public,
                {"password": neo_password} if neo_password else {},
                neo_consumed,
            )
        )
    app = _app_draft(env)
    if app is not None:
        app_public, app_consumed = app
        found.append(("app", "default", app_public, {}, app_consumed))
    runtime = _runtime_draft(env)
    if runtime is not None:
        found.append(("runtime", "default", runtime, {}, _RUNTIME_KEYS))
    retrieval = _retrieval_draft(env)
    if retrieval is not None:
        found.append(("retrieval", "default", retrieval, {}, _RETRIEVAL_KEYS))
    for kind, draft, keys in (
        ("hybrid", _hybrid_draft(env), _HYBRID_KEYS),
        ("summary", _summary_draft(env), _SUMMARY_KEYS),
        ("ingest", _ingest_draft(env), _INGEST_KEYS),
    ):
        if draft is not None:
            found.append((kind, "default", draft, {}, keys))
    singles: tuple[tuple[str, str, dict[str, str], str], ...] = (
        ("redis", "default", {"url": _text(env, "AI_MEMORY_REDIS_URL")}, "AI_MEMORY_REDIS_URL"),
        ("garnet", "default", {"url": _text(env, "AI_MEMORY_GARNET_URL")}, "AI_MEMORY_GARNET_URL"),
        ("nats", "default", {"url": _text(env, "AI_MEMORY_NATS_URL")}, "AI_MEMORY_NATS_URL"),
        ("backup", "default", {"key": _text(env, "AI_MEMORY_BACKUP_KEY")}, "AI_MEMORY_BACKUP_KEY"),
        (
            "access",
            "default",
            {"token": _text(env, "AI_MEMORY_ACCESS_TOKEN")},
            "AI_MEMORY_ACCESS_TOKEN",
        ),
    )
    for kind, name, secret, source in singles:
        if any(secret.values()):
            found.append((kind, name, {}, secret, {source}))
    pairs: tuple[tuple[str, dict[str, str], dict[str, str]], ...] = (
        (
            "s3",
            {
                "access_key": _text(env, "AI_MEMORY_S3_ACCESS_KEY"),
                "secret_key": _text(env, "AI_MEMORY_S3_SECRET_KEY"),
            },
            {"access_key": "AI_MEMORY_S3_ACCESS_KEY", "secret_key": "AI_MEMORY_S3_SECRET_KEY"},
        ),
        (
            "ftp",
            {
                "user": _text(env, "AI_MEMORY_FTP_USER"),
                "password": _text(env, "AI_MEMORY_FTP_PASSWORD"),
            },
            {"user": "AI_MEMORY_FTP_USER", "password": "AI_MEMORY_FTP_PASSWORD"},
        ),
        (
            "webdav",
            {
                "user": _text(env, "AI_MEMORY_WEBDAV_USER"),
                "password": _text(env, "AI_MEMORY_WEBDAV_PASSWORD"),
            },
            {"user": "AI_MEMORY_WEBDAV_USER", "password": "AI_MEMORY_WEBDAV_PASSWORD"},
        ),
    )
    for kind, secret, sources in pairs:
        if all(secret.values()):
            consumed = {sources[field] for field in secret}
            found.append((kind, "default", {}, secret, consumed))
    return found


def _ensure_key(dry_run: bool) -> str:
    current = resolve_key()
    if current:
        return current
    path = key_path()
    if dry_run:
        print(f"将生成密钥文件 {path}")
        return "dry-run"
    path.parent.mkdir(parents=True, exist_ok=True)
    token = secrets.token_urlsafe(32)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    descriptor = os.open(path, flags, 0o600)
    try:
        os.write(descriptor, token.encode() + b"\n")
    finally:
        os.close(descriptor)
    os.chmod(path, 0o600)
    print(f"已生成密钥文件 {path}")
    return token


def _move_inline_key(env_file: Path, dry_run: bool) -> bool:
    """If `.env` itself holds AI_MEMORY_SECRETS_KEY, copy it to the key file."""
    values = dotenv_values(env_file)
    inline = _text(values, "AI_MEMORY_SECRETS_KEY")
    if not inline:
        return False
    path = key_path()
    if dry_run:
        print(f"将把 AI_MEMORY_SECRETS_KEY 从 {env_file.name} 移到 {path}")
        return True
    if path.is_file() and path.read_text().strip() not in {"", inline}:
        raise SecretError("密钥文件里已有另一把钥匙，没有改动 .env")
    path.parent.mkdir(parents=True, exist_ok=True)
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
    descriptor = os.open(path, flags, 0o600)
    try:
        os.write(descriptor, inline.encode() + b"\n")
    finally:
        os.close(descriptor)
    os.chmod(path, 0o600)
    os.environ["AI_MEMORY_SECRETS_KEY"] = inline
    return True


def migrate(env_file: Path, *, dry_run: bool, replace: bool) -> int:
    if not env_file.is_file():
        print(f"找不到 {env_file}", file=sys.stderr)
        return 1
    moved_inline = _move_inline_key(env_file, dry_run)
    if moved_inline and not dry_run:
        os.environ["AI_MEMORY_SECRETS_KEY"] = key_path().read_text().strip()
    values = dotenv_values(env_file)
    planned = drafts_from_env(values)
    store_file = secrets_path()
    key = resolve_key()
    if not any(item[0] == "llm" for item in planned) and not _store_has(store_file, key, "llm"):
        print("AI_MEMORY_API_KEY 或 AI_MEMORY_BASE_URL 为空，没有改动 .env", file=sys.stderr)
        return 1
    if not any(item[0] == "embedding" for item in planned) and not _store_has(
        store_file, key, "embedding"
    ):
        print("嵌入密钥或地址为空，没有改动 .env", file=sys.stderr)
        return 1
    if not planned:
        if dry_run:
            print("密钥已经在库里，.env 里没有需要搬走的行")
            return 0
        stripped = _strip(
            env_file,
            set(ENV_SECRET_KEYS) | set(_OBSOLETE_APP_ENV) | {"AI_MEMORY_SECRETS_KEY"},
            dry_run=False,
        )
        if stripped:
            print("已从 .env 去掉仍残留的密钥行：" + ", ".join(stripped))
        else:
            print("密钥已经在库里，.env 里没有需要搬走的行")
        return 0
    key = _ensure_key(dry_run)
    consumed: set[str] = set()
    written: list[str] = []
    if dry_run:
        for kind, name, _public, _secret, sources in planned:
            label = KINDS[kind].label
            print(f"将写入 {label} / {name}")
            consumed.update(sources)
        if moved_inline:
            consumed.add("AI_MEMORY_SECRETS_KEY")
        consumed.update(name for name in _OBSOLETE_APP_ENV if name in values)
        if consumed:
            print("将从 .env 移除：" + ", ".join(sorted(consumed)))
        return 0
    store = SecretStore.open(store_file, key)
    try:
        for kind, name, public, secret, sources in planned:
            exists = _exists(store, kind, name)
            if exists:
                if replace and secret:
                    store.save(kind, name, public, secret, select=True)
                    written.append(f"{KINDS[kind].label}/{name}")
                elif public:
                    store.update_public(kind, name, public)
                    written.append(f"{KINDS[kind].label}/{name}（只补公开配置）")
                consumed.update(sources)
                continue
            if not secret and not public:
                consumed.update(sources)
                continue
            store.save(kind, name, public, secret, select=True)
            consumed.update(sources)
            written.append(f"{KINDS[kind].label}/{name}")
    except SecretError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    finally:
        store.close()
    if moved_inline:
        consumed.add("AI_MEMORY_SECRETS_KEY")
    consumed.update(name for name in _OBSOLETE_APP_ENV if name in values)
    backup = _backup_env(env_file)
    removed = _strip(env_file, consumed, dry_run=False)
    print(f"已写入 {store_file}")
    if written:
        print("新增或覆盖：" + ", ".join(written))
    else:
        print("这些配置原来就在，没有覆盖")
    if removed:
        print(f"已备份 {backup}")
        print("已从 .env 移除：" + ", ".join(removed))
    print("请重启服务。解密密钥留在密钥文件或 AI_MEMORY_SECRETS_KEY，不要写回 .env。")
    return 0


def _exists(store: SecretStore, kind: str, name: str) -> bool:
    return any(item["name"] == name for item in store.list_public(kind))


def _store_has(path: Path, key: str, kind: str) -> bool:
    if not path.is_file() or not key or key == "dry-run":
        return False
    try:
        store = SecretStore.open(path, key)
    except SecretError:
        return False
    try:
        return store.has_selected(kind)
    finally:
        store.close()


def _backup_env(path: Path) -> Path:
    stamp = datetime.now().strftime("%Y%m%d%H%M%S")
    target = path.with_name(f"{path.name}.bak-{stamp}")
    shutil.copy2(path, target)
    os.chmod(target, 0o600)
    return target


def _strip(path: Path, keys: set[str], *, dry_run: bool) -> list[str]:
    if dry_run or not keys:
        return []
    return env_config.remove_env_file_keys(path, keys)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="把 .env 里的密钥迁入加密的 SQLite 配置库")
    parser.add_argument("--env", type=Path, default=ROOT / ".env", help="要读取的 dotenv 文件")
    parser.add_argument("--dry-run", action="store_true", help="只打印将要搬走的种类，不写文件")
    parser.add_argument("--replace", action="store_true", help="同名配置已存在时覆盖")
    args = parser.parse_args(argv)
    try:
        return migrate(args.env, dry_run=args.dry_run, replace=args.replace)
    except SecretError as exc:
        print(str(exc), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
