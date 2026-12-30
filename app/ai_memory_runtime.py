from __future__ import annotations

import contextlib
import contextvars
import gzip
import hashlib
import logging
import os
import re
import shutil
import ssl
import threading
import time
from collections.abc import Iterator, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from logging.handlers import TimedRotatingFileHandler
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

try:  # Supports both `python app/ai_memory_mcp.py` and `python -m app.ai_memory_mcp`.
    from app import activity as activity_lib
    from app import audit_webhook as audit_webhook_lib
    from app import backup as backup_lib
    from app import distill_queue as distill_queue_lib
    from app import embed_cache as embed_cache_lib
    from app import env as env_config
    from app import graph as graph_lib
    from app import (
        graph_store,
        policy,
        resources,  # noqa: F401 - re-exported by ai_memory_mcp façade
        retrieval,
    )
    from app import rerank as rerank_lib
    from app import summary as summary_lib
    from app import vectors as vectors_lib
except ModuleNotFoundError:  # pragma: no cover - direct script fallback
    import activity as activity_lib  # type: ignore[no-redef]
    import audit_webhook as audit_webhook_lib  # type: ignore[no-redef]
    import backup as backup_lib  # type: ignore[no-redef]
    import distill_queue as distill_queue_lib  # type: ignore[no-redef]
    import embed_cache as embed_cache_lib  # type: ignore[no-redef]
    import env as env_config  # type: ignore[no-redef]
    import graph as graph_lib  # type: ignore[no-redef]
    import graph_store  # type: ignore[no-redef]
    import policy  # type: ignore[no-redef]
    import rerank as rerank_lib  # type: ignore[no-redef]
    import resources  # type: ignore[no-redef]  # noqa: F401
    import retrieval  # type: ignore[no-redef]
    import summary as summary_lib  # type: ignore[no-redef]
    import vectors as vectors_lib  # type: ignore[no-redef]

_env = env_config.read_str
_env_bool = env_config.read_bool
_env_float = env_config.read_float
_env_int = env_config.read_int
# Created before reload_operator_switches runs: that function sets its level.
logger = logging.getLogger("ai-memory-mcp")
_BM25Index = retrieval.BM25Index
_base_tokenize = retrieval.tokenize
_contains_secret = policy.contains_secret
_screen_secret = policy.screen
_infer_category = policy.infer_category
_is_hidden = policy.is_hidden
_norm_text = policy.norm_text
_parse_ts = policy.parse_ts
_split_memories = policy.split_memories
_text_digest = policy.text_digest

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")


def _prime_secrets() -> None:
    """Copy selected profiles into the environment before the settings below are read."""
    try:
        from app import secret_store
    except ModuleNotFoundError:  # pragma: no cover - direct script fallback
        import secret_store  # type: ignore[no-redef]

    secret_store.overlay_process_environ()


_prime_secrets()

from qdrant_client import QdrantClient, models  # noqa: E402

try:
    from app import store as store_lib  # noqa: E402
except ModuleNotFoundError:  # pragma: no cover - direct script fallback
    import store as store_lib  # type: ignore[no-redef]  # noqa: E402

API_KEY = _env("AI_MEMORY_API_KEY", "")
BASE_URL = _env("AI_MEMORY_BASE_URL", "").rstrip("/")

QDRANT_CLIENT: Any | None = None
LLM_MODEL = _env("AI_MEMORY_LLM_MODEL", "deepseek-v4.1-flash")
EMBED_MODEL = _env("AI_MEMORY_EMBED_MODEL", "text-embedding-v4")
EMBED_DIMS = _env_int("AI_MEMORY_EMBED_DIMS", 1024)
EMBED_BASE_URL = _env("AI_MEMORY_EMBED_BASE_URL", BASE_URL).rstrip("/")
EMBED_API_KEY = _env("AI_MEMORY_EMBED_API_KEY", API_KEY)
VECTOR_STORE = _env("AI_MEMORY_VECTOR_STORE", "qdrant").lower()


def missing_runtime_config() -> list[str]:
    """LLM and embedding must be selected before memory tools run."""
    missing: list[str] = []
    if not API_KEY.strip() or not BASE_URL.strip():
        missing.append("llm")
    if not EMBED_API_KEY.strip() or not EMBED_BASE_URL.strip() or EMBED_DIMS <= 0:
        missing.append("embedding")
    return missing


def missing_service_config() -> list[str]:
    """Everything that has to be present before the process will serve memory."""
    missing = missing_runtime_config()
    if not os.getenv("AI_MEMORY_QDRANT_API_KEY", "").strip():
        missing.append("qdrant")
    return missing


QDRANT_HOST = _env("AI_MEMORY_QDRANT_HOST", "127.0.0.1")
QDRANT_PORT = _env_int("AI_MEMORY_QDRANT_PORT", 6333)
QDRANT_GRPC_PORT = _env_int("AI_MEMORY_QDRANT_GRPC_PORT", 6334)
QDRANT_HTTPS = _env_bool("AI_MEMORY_QDRANT_HTTPS", False)
QDRANT_CA = _env("AI_MEMORY_QDRANT_CA", str(ROOT / "certs" / "qdrant-ca.pem"))
QDRANT_PREFER_GRPC = _env_bool("AI_MEMORY_QDRANT_PREFER_GRPC", True)
QDRANT_TLS_VERIFY_HOSTNAME = _env_bool("AI_MEMORY_QDRANT_TLS_VERIFY_HOSTNAME", True)
COLLECTION = _env("AI_MEMORY_COLLECTION", "ai-memory")
HOST = _env("AI_MEMORY_HOST", "127.0.0.1")
PORT = _env_int("AI_MEMORY_PORT", 8765)
TLS_CERT = os.getenv("AI_MEMORY_TLS_CERT", "").strip()
TLS_KEY = os.getenv("AI_MEMORY_TLS_KEY", "").strip()
ACCESS_TOKEN = os.getenv("AI_MEMORY_ACCESS_TOKEN", "").strip()
TOKEN_GRACE_SECONDS_DEFAULT = 24 * 3600


def _previous_token_deadline(raw: str, *, now: float) -> float:
    """Epoch seconds when the previous token stops working.

    Unset means 24 hours from process start; an unparseable timestamp disables the
    previous token instead of silently accepting it forever.
    """
    text = raw.strip()
    if not text:
        return now + TOKEN_GRACE_SECONDS_DEFAULT
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        logger.error("AI_MEMORY_PREVIOUS_TOKEN_UNTIL is not ISO-8601; previous token disabled")
        return 0.0
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment.timestamp()


PREVIOUS_TOKEN = os.getenv("AI_MEMORY_PREVIOUS_TOKEN", "").strip()
PREVIOUS_TOKEN_UNTIL = _previous_token_deadline(
    os.getenv("AI_MEMORY_PREVIOUS_TOKEN_UNTIL", ""), now=time.time()
)
if PREVIOUS_TOKEN == ACCESS_TOKEN:
    PREVIOUS_TOKEN = ""
IP_ALLOWLIST = os.getenv("AI_MEMORY_IP_ALLOWLIST", "").strip()
IP_DENYLIST = os.getenv("AI_MEMORY_IP_DENYLIST", "").strip()
WEB_DIST = Path(_env("AI_MEMORY_WEB_DIST", str(ROOT / "web" / "dist")))
LOG_DIR = Path(_env("AI_MEMORY_LOG_DIR", str(ROOT / "logs")))
REQUIRE_AUTH_NON_LOOPBACK = _env_bool("AI_MEMORY_REQUIRE_AUTH_NON_LOOPBACK", True)
MAX_HTTP_CONTENT_LENGTH = max(1024, _env_int("AI_MEMORY_MAX_HTTP_CONTENT_LENGTH", 65536))
RATE_LIMIT = _env_bool("AI_MEMORY_RATE_LIMIT", True)
RATE_LIMIT_PER_SEC = max(0.1, _env_float("AI_MEMORY_RATE_LIMIT_PER_SEC", 30.0))
RATE_LIMIT_BURST = max(1.0, _env_float("AI_MEMORY_RATE_LIMIT_BURST", 60.0))

HYBRID_ENABLED = _env_bool("AI_MEMORY_HYBRID_ENABLED", True)
# RRF smoothing constant, not a row limit -- the pool size lives in HYBRID_POOL.
# k=60 flattens rank differences into noise: dense rank 1 is 1/61=0.0164 and
# rank 20 is 1/80=0.0125, so any 0.4-weighted BM25 hit (0.0066) outranks 20
# dense positions. Measured on the 200-question ruler: top1 0.44 at k=60,
# 0.655 at k=20, 0.755 at k=10, 0.795 at k=5. k=5 is 8 questions better on
# top1 but its p99 is 650ms worse, so 10 is the default.
HYBRID_RRF_K = _env_int("AI_MEMORY_RRF_K", 10)
# Per-channel RRF weights. Dense is the reference. BM25 is down-weighted because
# paraphrase queries give it mostly coincidental token hits, and Graphiti's
# related() is fuzzy, so an entity hit must not tie a first-place dense hit.
# Measured on the 200-question ruler: equal weights cost 0.24 top1; BM25 at 0.2
# or 1.0 both score below 0.4; entity above 0.1 costs another 0.05. At k=10 the
# entity channel scores identically to weight 0, so it stays low rather than off.
HYBRID_W_DENSE = max(0.0, _env_float("AI_MEMORY_RRF_W_DENSE", 1.0))
HYBRID_W_BM25 = max(0.0, _env_float("AI_MEMORY_RRF_W_BM25", 0.4))
HYBRID_W_ENTITY = max(0.0, _env_float("AI_MEMORY_RRF_W_ENTITY", 0.1))
HYBRID_POOL = max(20, _env_int("AI_MEMORY_HYBRID_POOL", 200))
HYBRID_MAX_POOL = max(HYBRID_POOL, _env_int("AI_MEMORY_HYBRID_MAX_POOL", 256))
HYBRID_MAX_SCOPES = max(1, _env_int("AI_MEMORY_HYBRID_MAX_SCOPES", 32))

# Writes are always verbatim. Background distill extracts facts offline.
DEDUPE_ENABLED = _env_bool("AI_MEMORY_DEDUPE_ENABLED", True)
# Same-scope cosine at or above this reuses the existing memory. 0 disables it.
# A strict superset still stores and supersedes; see ai_memory_write._extends.
DEDUPE_COSINE = _env_float("AI_MEMORY_DEDUPE_COSINE", 0.92)
# Daily stock scan. Auto-merge stays off: hiding a near pair needs a person.
DEDUPE_SCAN = _env_bool("AI_MEMORY_DEDUPE_SCAN", True)
DEDUPE_SCAN_INTERVAL = 86400
DEDUPE_AUTO_MERGE = _env_bool("AI_MEMORY_DEDUPE_AUTO_MERGE", False)
# Scheduled AI pre-review of pending near-duplicate pairs. Off by default; it
# only writes suggestions and never merges or hides a memory.
DEDUPE_REVIEW = _env_bool("AI_MEMORY_DEDUPE_REVIEW", False)
DEDUPE_REVIEW_INTERVAL = 86400
# Scheduled tag/category suggestions for untagged memories. Off by default; it
# only writes advisory suggestions and never changes a memory by itself.
TAG_SUGGEST = _env_bool("AI_MEMORY_TAG_SUGGEST", False)
TAG_SUGGEST_INTERVAL = 86400
TAG_SUGGEST_LIMIT = 30
# Master switch: auto-accept safe advisory suggestions (tags, entity alias) via
# each task's decide. Off by default; a person still decides everything else.
ADVISORY_AUTO_APPLY = _env_bool("AI_MEMORY_ADVISORY_AUTO_APPLY", False)
# LLM review of triage hold / low-confidence suggest rows. Off by default;
# when off the rule verdicts and apply path stay exactly as they are.
TRIAGE_LLM_REVIEW = _env_bool("AI_MEMORY_TRIAGE_LLM_REVIEW", False)
TRIAGE_LLM_LIMIT = 20
TRIAGE_LLM_BATCH = 8
TRIAGE_LLM_TIMEOUT_MS = 15000
# Per-class advisory auto-apply. All default off; each class still goes
# through that task's decide() and its own safety predicate.
AUTO_APPLY_CROSS_SCOPE = _env_bool("AI_MEMORY_AUTO_APPLY_CROSS_SCOPE", False)
AUTO_APPLY_CROSS_SCOPE_CONFIDENCE = 0.6
AUTO_APPLY_DEDUPE = _env_bool("AI_MEMORY_AUTO_APPLY_DEDUPE", False)
AUTO_APPLY_DEDUPE_COSINE = 0.92
AUTO_APPLY_CONFLICT = _env_bool("AI_MEMORY_AUTO_APPLY_CONFLICT", False)
AUTO_APPLY_CONFLICT_CONFIDENCE = 0.8
CONFLICT_ARCHIVE_LOW = _env_bool("AI_MEMORY_CONFLICT_ARCHIVE_LOW", False)
CONFLICT_ARCHIVE_LOW_SCORE = 0.8
CONFLICT_ARCHIVE_LOW_LAYER_SCORE = 0.5
AUTO_APPLY_ENTITY_REVIEW = _env_bool("AI_MEMORY_AUTO_APPLY_ENTITY_REVIEW", False)
AUTO_APPLY_ENTITY_REVIEW_CONFIDENCE = 0.8
# Unified AI decision summary. Off by default; high-impact writes stay on the
# review list even when this task is on.
AI_DECISION = _env_bool("AI_MEMORY_AI_DECISION", False)
AI_DECISION_INTERVAL = 86400
AI_DECISION_LIMIT = 30
AI_DECISION_CONFIDENCE = 0.8
# Scheduled skill-draft generation. Off by default; it only writes local
# unconfirmed Markdown and never publishes a skill or writes back to memory.
SKILL_DRAFT = _env_bool("AI_MEMORY_SKILL_DRAFT", False)
SKILL_DRAFT_INTERVAL = 86400
SKILL_PUBLISH_DIR = ""
# Scheduled entity alias suggestions. Off by default; it only writes advisory
# suggestions and never edits or merges a graph entity on its own.
ENTITY_ALIGN = _env_bool("AI_MEMORY_ENTITY_ALIGN", False)
ENTITY_ALIGN_INTERVAL = 86400
ENTITY_ALIGN_LIMIT = 20
# Scheduled scanning for personal information that should be marked private.
# Off by default; it only queues a review row and never edits a memory.
PII_SUGGEST = _env_bool("AI_MEMORY_PII_SUGGEST", False)
PII_SUGGEST_INTERVAL = 86400
PII_SUGGEST_LIMIT = 30
# Scheduled fact consistency audit. Off by default; it only marks suspect facts
# and queues a review row, never edits, hides or deletes a memory.
FACT_AUDIT = _env_bool("AI_MEMORY_FACT_AUDIT", False)
FACT_AUDIT_INTERVAL = 86400
FACT_AUDIT_LIMIT = 30
# Local NLI for fact audit. Off by default; missing weights fall back to chat.
FACT_AUDIT_NLI = _env_bool("AI_MEMORY_FACT_AUDIT_NLI", False)
NLI_DIR = ""
NLI_THREADS = 4
NLI_MAX_LENGTH = 256
NLI_TIMEOUT_MS = 1500
# Scheduled retrieval-parameter sweep. Off by default; it only writes an
# advisory report and never changes runtime values by itself.
TUNING_SUGGEST = _env_bool("AI_MEMORY_TUNING_SUGGEST", False)
TUNING_SUGGEST_INTERVAL = 86400
TUNING_SUGGEST_LIMIT = 8
# Scheduled gap-to-question list. Off by default; read-only, never writes memory.
GAP_QUESTIONS = _env_bool("AI_MEMORY_GAP_QUESTIONS", False)
GAP_QUESTIONS_INTERVAL = 86400
GAP_QUESTIONS_LIMIT = 10
# Client-facing gap questions. Off by default; SessionStart stays core-only.
GAP_QUESTIONS_CLIENT = _env_bool("AI_MEMORY_GAP_QUESTIONS_CLIENT", False)
# Read-only graph Q&A. Off by default; never writes a memory.
GRAPH_ASK = _env_bool("AI_MEMORY_GRAPH_ASK", False)
GRAPH_ASK_TIMEOUT_MS = 8000
# Extract a workflow from a successful absorb transcript. Off by default.
ABSORB_WORKFLOW = _env_bool("AI_MEMORY_ABSORB_WORKFLOW", False)
# Git commit/diff import tool. Off by default; only exposes the read-only
# staging import path when explicitly enabled.
GIT_IMPORT = _env_bool("AI_MEMORY_GIT_IMPORT", False)
# On-demand scope knowledge digest (tool memory_digest). Off by default; when
# off or generation fails it falls back to the existing brief.
DIGEST = _env_bool("AI_MEMORY_DIGEST", False)
DIGEST_TTL = 300.0
# Scheduled cross-project transfer suggestions. Off by default; advisory only,
# accepting a suggestion writes a staged candidate in the target project.
CROSS_SCOPE = _env_bool("AI_MEMORY_CROSS_SCOPE", False)
CROSS_SCOPE_INTERVAL = 86400
CROSS_SCOPE_LIMIT = 20
# 1 keeps pure relevance. Lower values push near-copy hits down the search list.
MMR_LAMBDA = _env_float("AI_MEMORY_MMR_LAMBDA", 0.7)
BM25_CJK_UNIGRAM = _env_bool("AI_MEMORY_BM25_CJK_UNIGRAM", False)
# Query vectors are stable for one model and width. 0 disables the cache.
EMBED_CACHE_TTL = _env_float("AI_MEMORY_EMBED_CACHE_TTL", 86400.0)
EMBED_CACHE_MAX = max(1, _env_int("AI_MEMORY_EMBED_CACHE_MAX", 256))
EMBED_CACHE: embed_cache_lib.EmbedCache = embed_cache_lib.MemoryEmbedCache(
    maxsize=EMBED_CACHE_MAX,
    ttl=lambda: EMBED_CACHE_TTL,
)
# Document chunk vectors use the same cache backend with a different prefix.
DOC_EMBED_CACHE: embed_cache_lib.EmbedCache = embed_cache_lib.MemoryEmbedCache(
    maxsize=EMBED_CACHE_MAX,
    ttl=lambda: EMBED_CACHE_TTL,
)
DENSE_MIN_SCORE = _env_float("AI_MEMORY_DENSE_MIN_SCORE", 0.1)
# Relevance floor for answering versus abstaining. Below this raw dense cosine no
# page is returned and the caller gets note=no_relevant_match instead of `limit`
# fake neighbours. 0 disables the cut.
#
# Measured on the 200-question ruler plus 30 questions with no answer in the store:
# answerable top cosine is min 0.495 / p10 0.650, unanswerable is p50 0.547 / max
# 0.644, so the two distributions overlap and no floor separates them cleanly.
# 0.55 blocks 17 of 30 unanswerable questions and costs 1 of 200 answerable ones;
# 0.66 blocks all 30 but costs 25. The generated questions sit closer to their
# source memory than real user queries do, so this is deliberately conservative:
# raise it only against measured production traffic. Scale is specific to
# text-embedding-v4; re-measure before reusing the number with another model.
ABSTAIN_COSINE_MIN = _env_float("AI_MEMORY_ABSTAIN_COSINE_MIN", 0.55)


def _clamp01(value: float) -> float:
    """Cosine-like knobs live in [0, 1]; a stray 1.4 must not silently win."""
    return min(1.0, max(0.0, value))


def read_log_level() -> tuple[str, int]:
    """`AI_MEMORY_LOG_LEVEL` as (name, level). An unknown name raises like a bad boolean."""
    name = _env("AI_MEMORY_LOG_LEVEL", "INFO").strip().upper()
    level = logging.getLevelNamesMapping().get(name)
    if not isinstance(level, int):
        raise RuntimeError(
            "AI_MEMORY_LOG_LEVEL must be one of CRITICAL, ERROR, WARNING, INFO, DEBUG; "
            f"got {name!r}"
        )
    return name, level


def _bounded_switch(name: str, default: int, low: int, high: int) -> int:
    """Clamp an operator integer. The page rejects the same range before save."""
    return min(high, max(low, _env_int(name, default)))


def parse_rewrite_eval_modes(raw: str | None) -> tuple[str, ...]:
    """Parse the comma-separated eval strategies, keeping valid choices in order."""
    allowed = {"rewrite", "hyde", "multi"}
    text = (raw or "").strip()
    if not text:
        return ("rewrite", "hyde", "multi")
    found: list[str] = []
    for item in text.split(","):
        value = item.strip().lower()
        if value in allowed and value not in found:
            found.append(value)
    if not found:
        logger.warning("AI_MEMORY_REWRITE_EVAL_MODES=%r is invalid; using all", raw)
        return ("rewrite", "hyde", "multi")
    return tuple(found)


SMALL_LLM_TASK_NAMES = (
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
    "fact_audit",
    "gap_questions",
    "digest",
    "cross_scope",
    "triage",
    "ai_decision",
    "graph_ask",
    "absorb_workflow",
)
_SMALL_LLM_DEFAULT_TASKS = (
    "summary",
    "distill",
    "evolve",
    "topic_card",
    "absorb",
    "relink",
    "reflect",
)


def parse_small_llm_tasks(raw: str | None) -> tuple[str, ...]:
    text = (raw or "").strip()
    if not text:
        return _SMALL_LLM_DEFAULT_TASKS
    allowed = set(SMALL_LLM_TASK_NAMES)
    found: list[str] = []
    for item in text.split(","):
        value = item.strip().lower()
        if value in allowed and value not in found:
            found.append(value)
    if not found:
        logger.warning("AI_MEMORY_SMALL_LLM_TASKS=%r is invalid; using defaults", raw)
        return _SMALL_LLM_DEFAULT_TASKS
    return tuple(found)


def reload_operator_switches() -> None:
    """Re-read the runtime-profile switches that the settings page can change.

    Missing keys keep the code defaults. A bad trust default raises; the caller
    restores the previous environment when a live save fails this check.
    """
    global REVIEW_GATE, REVIEW_SCOPE, REVIEW_TTL_HOURS, GAP_COSINE_MIN, GAP_RRF_MIN
    global TRIAGE, TRIAGE_INTERVAL, TRIAGE_BUCKETS, TRIAGE_LIMIT
    global TRIAGE_SUGGEST_CONFIDENCE
    global TRIAGE_LLM_REVIEW, TRIAGE_LLM_LIMIT, TRIAGE_LLM_BATCH, TRIAGE_LLM_TIMEOUT_MS
    global AUTO_APPLY_CROSS_SCOPE, AUTO_APPLY_CROSS_SCOPE_CONFIDENCE
    global AUTO_APPLY_DEDUPE, AUTO_APPLY_DEDUPE_COSINE
    global AUTO_APPLY_CONFLICT, AUTO_APPLY_CONFLICT_CONFIDENCE
    global CONFLICT_ARCHIVE_LOW, CONFLICT_ARCHIVE_LOW_SCORE, CONFLICT_ARCHIVE_LOW_LAYER_SCORE
    global AUTO_APPLY_ENTITY_REVIEW, AUTO_APPLY_ENTITY_REVIEW_CONFIDENCE
    global AI_DECISION, AI_DECISION_INTERVAL, AI_DECISION_LIMIT, AI_DECISION_CONFIDENCE
    global GAP_KEEP_DAYS
    global TRUST_LOW, TRUST_HIGH, TRUST_DEFAULT, RERANK_BUCKET_LEARN
    global EVOLVE, DAILY_SUMMARY, COLD, PURGE, SUMMARY_AT
    global BACKFILL_INTERVAL, EVOLVE_INTERVAL, COLD_INTERVAL, PURGE_INTERVAL
    global STAGGER_MINUTES
    global WORKFLOW_REVIEW_SWEEP, WORKFLOW_REVIEW_SWEEP_INTERVAL
    global WORKFLOW_REVIEW_TTL_DAYS, WORKFLOW_REVIEW_BATCH
    global SCAN_PAGE, SCAN_PAGES, SCAN_GAP, TALLY, TALLY_INTERVAL, HEALTH_REPORT_INTERVAL
    global HEALTH_CHECK_INTERVAL
    global EVAL_RECALL, EVAL_RECALL_INTERVAL, EVAL_RECALL_QUESTIONS
    global EVAL_FEEDBACK_INTERVAL
    global EVAL_ANSWER, EVAL_ANSWER_INTERVAL, EVAL_ANSWER_LIMIT, EVAL_ANSWER_TOP_K
    global GAP_CLUSTER, GAP_CLUSTER_INTERVAL, GAP_CLUSTER_LIMIT, GAP_CLUSTER_DAYS
    global GAP_CLUSTER_DRAFT
    global CONFLICT_REVIEW, CONFLICT_REVIEW_INTERVAL, CONFLICT_REVIEW_LIMIT
    global ONNX_RERANK, ONNX_RERANK_DIR, ONNX_RERANK_TOP_N, ONNX_RERANK_TIMEOUT_MS
    global ONNX_RERANK_MAX_LENGTH, ONNX_RERANK_THREADS
    global RERANK_PROVIDER, RERANK_MODEL, RERANK_BASE_URL, RERANK_API_KEY, RERANK_TIMEOUT_MS
    global INJECTION_WRITE, INJECTION_SEARCH, INJECTION_DIR, INJECTION_THRESHOLD
    global INJECTION_HIGH, INJECTION_TIMEOUT_MS, INJECTION_MAX_LENGTH, INJECTION_THREADS
    global QUERY_REWRITE, QUERY_REWRITE_MODE, QUERY_REWRITE_COUNT, QUERY_REWRITE_TIMEOUT_MS
    global BRIEF_COMPRESS, BRIEF_COMPRESS_TIMEOUT_MS, BRIEF_COMPRESS_CACHE_TTL
    global BRIEF_COMPRESS_MAX_TOKENS
    global SKILL_DRAFT, SKILL_DRAFT_INTERVAL
    global SKILL_DRAFT_LLM, SKILL_DRAFT_TIMEOUT_MS, SKILL_DRAFT_MIN, SKILL_DRAFT_DIR
    global SKILL_PUBLISH_DIR
    global REWRITE_EVAL, REWRITE_EVAL_INTERVAL, REWRITE_EVAL_LIMIT, REWRITE_EVAL_MODES
    global INJECTION_EVAL, INJECTION_EVAL_INTERVAL
    global SMALL_LLM, SMALL_LLM_RATIO, SMALL_LLM_TASKS, SMALL_LLM_TIMEOUT_MS
    global SMALL_LLM_FALLBACK, SMALL_LLM_MAX_TOKENS
    global SMALL_LLM_PROVIDER, SMALL_LLM_MODEL, SMALL_LLM_BASE_URL, SMALL_LLM_API_KEY
    global SMALL_LLM_DIR, SMALL_LLM_CHAT_FORMAT
    global DEDUPE_SCAN, DEDUPE_SCAN_INTERVAL, DEDUPE_AUTO_MERGE
    global DEDUPE_REVIEW, DEDUPE_REVIEW_INTERVAL
    global TAG_SUGGEST, TAG_SUGGEST_INTERVAL, TAG_SUGGEST_LIMIT
    global ADVISORY_AUTO_APPLY
    global ENTITY_ALIGN, ENTITY_ALIGN_INTERVAL, ENTITY_ALIGN_LIMIT
    global PII_REDACT, PII_SUGGEST, PII_SUGGEST_INTERVAL, PII_SUGGEST_LIMIT
    global FACT_AUDIT, FACT_AUDIT_INTERVAL, FACT_AUDIT_LIMIT
    global FACT_AUDIT_NLI, NLI_DIR, NLI_THREADS, NLI_MAX_LENGTH, NLI_TIMEOUT_MS
    global TUNING_SUGGEST, TUNING_SUGGEST_INTERVAL, TUNING_SUGGEST_LIMIT
    global GAP_QUESTIONS, GAP_QUESTIONS_INTERVAL, GAP_QUESTIONS_LIMIT
    global GAP_QUESTIONS_CLIENT, GRAPH_ASK, GRAPH_ASK_TIMEOUT_MS, ABSORB_WORKFLOW
    global GIT_IMPORT
    global DIGEST, DIGEST_TTL
    global CROSS_SCOPE, CROSS_SCOPE_INTERVAL, CROSS_SCOPE_LIMIT
    global LOG_LEVEL, WRITE_LOCK_TIMEOUT, WRITE_LOCK_WARN_S
    global HYBRID_RRF_K, HYBRID_W_DENSE, HYBRID_W_BM25, HYBRID_W_ENTITY
    global MMR_LAMBDA, DENSE_MIN_SCORE, ABSTAIN_COSINE_MIN, MAX_QUERY_CHARS
    global HYBRID_ENABLED, HYBRID_POOL, HYBRID_MAX_POOL, HYBRID_MAX_SCOPES
    global BM25_CJK_UNIGRAM, DEDUPE_ENABLED, DEDUPE_COSINE, CORE_MAX_CHARS
    global SUMMARY_MAX_ITEMS, SUMMARY_MAX_SCOPES, BRIEF_CACHE_TTL, BRIEF_CACHE_MAX
    global BRIEF_HALF_LIFE_DAYS, ACCESS_HALF_LIFE, EMBED_CACHE_TTL
    REVIEW_GATE = env_config.read_bool("AI_MEMORY_REVIEW_GATE", False)
    # `low_trust` is the default: only products that write-time staging already
    # held back wait for a human. `all` restores queueing every product.
    REVIEW_SCOPE = policy.parse_review_scope(_env("AI_MEMORY_REVIEW_SCOPE", "low_trust"))
    # Hours a pending row may sit before the sweep archives it. 0 turns it off.
    REVIEW_TTL_HOURS = max(0.0, _env_float("AI_MEMORY_REVIEW_TTL_HOURS", 24.0))
    # Interval triage: judge the pending queue, decide the buckets listed here.
    # `suggest` puts memories into ranked search (accept clears staging), so it
    # is off unless an operator adds it. Default is two hours.
    TRIAGE = _env_bool("AI_MEMORY_TRIAGE", True)
    TRIAGE_INTERVAL = _bounded_switch("AI_MEMORY_TRIAGE_INTERVAL", 7200, 3600, 31622400)
    TRIAGE_BUCKETS = policy.parse_triage_buckets(_env("AI_MEMORY_TRIAGE_BUCKETS", "reject,accept"))
    TRIAGE_LIMIT = max(0, _env_int("AI_MEMORY_TRIAGE_LIMIT", 0))
    # When `suggest` is in TRIAGE_BUCKETS, a novel-fact row is auto-accepted only
    # if its tool is safe to accept unread, or its provenance_confidence is at
    # least this. Lower-confidence rows stay pending for a person.
    TRIAGE_SUGGEST_CONFIDENCE = _clamp01(_env_float("AI_MEMORY_TRIAGE_SUGGEST_CONFIDENCE", 0.6))
    TRIAGE_LLM_REVIEW = _env_bool("AI_MEMORY_TRIAGE_LLM_REVIEW", False)
    TRIAGE_LLM_LIMIT = _bounded_switch("AI_MEMORY_TRIAGE_LLM_LIMIT", 20, 1, 200)
    TRIAGE_LLM_BATCH = _bounded_switch("AI_MEMORY_TRIAGE_LLM_BATCH", 8, 1, 20)
    TRIAGE_LLM_TIMEOUT_MS = _bounded_switch("AI_MEMORY_TRIAGE_LLM_TIMEOUT_MS", 15000, 100, 120000)
    GAP_COSINE_MIN = _env_float("AI_MEMORY_GAP_COSINE_MIN", 0.35)
    GAP_RRF_MIN = env_config.read_optional_float("AI_MEMORY_GAP_RRF_MIN")
    GAP_KEEP_DAYS = max(1, _env_int("AI_MEMORY_GAP_KEEP_DAYS", 90))
    low = policy.TRUST_LOW_BUILTIN | policy.parse_trust_names(os.getenv("AI_MEMORY_TRUST_LOW"))
    high = policy.TRUST_HIGH_BUILTIN | policy.parse_trust_names(os.getenv("AI_MEMORY_TRUST_HIGH"))
    # Low wins when a name is listed twice, so a deny cannot be undone by the high list.
    TRUST_LOW = low
    TRUST_HIGH = high - low
    TRUST_DEFAULT = policy.parse_trust_default(os.getenv("AI_MEMORY_TRUST_DEFAULT"))
    RERANK_BUCKET_LEARN = _env_bool("AI_MEMORY_RERANK_BUCKET_LEARN", False)
    rerank = globals().get("RERANK")
    if isinstance(rerank, rerank_lib.RerankStore):
        rerank.bucket_learn = RERANK_BUCKET_LEARN
    # Idle loops read these every pass, so a page save changes the next tick.
    EVOLVE = _env_bool("AI_MEMORY_EVOLVE", True)
    DAILY_SUMMARY = _env_bool("AI_MEMORY_DAILY_SUMMARY", True)
    COLD = _env_bool("AI_MEMORY_COLD", True)
    PURGE = _env_bool("AI_MEMORY_PURGE", True)
    # Cadences and the summary clock. The loop stamps are monotonic deadlines
    # computed from these, so a longer interval waits out the old deadline once
    # and applies from the following tick; a shorter one applies immediately.
    BACKFILL_INTERVAL = max(60, _env_int("AI_MEMORY_BACKFILL_INTERVAL", 600))
    EVOLVE_INTERVAL = max(300, _env_int("AI_MEMORY_EVOLVE_INTERVAL", 1800))
    COLD_INTERVAL = max(300, _env_int("AI_MEMORY_COLD_INTERVAL", 3600))
    PURGE_INTERVAL = max(3600, _env_int("AI_MEMORY_PURGE_INTERVAL", 30 * 24 * 3600))
    # Spacing between staggered periodic jobs, in minutes. Read per scheduling
    # decision so a page save changes the next slot without a restart.
    STAGGER_MINUTES = _bounded_switch("AI_MEMORY_STAGGER_MINUTES", 10, 0, 1440)
    # Unset keys keep these defaults. A page save rewrites the globals here.
    WORKFLOW_REVIEW_SWEEP = _env_bool("AI_MEMORY_WORKFLOW_REVIEW_SWEEP", True)
    WORKFLOW_REVIEW_SWEEP_INTERVAL = _bounded_switch(
        "AI_MEMORY_WORKFLOW_REVIEW_SWEEP_INTERVAL", 86400, 3600, 31622400
    )
    WORKFLOW_REVIEW_TTL_DAYS = _bounded_switch("AI_MEMORY_WORKFLOW_REVIEW_TTL_DAYS", 30, 1, 3650)
    WORKFLOW_REVIEW_BATCH = _bounded_switch("AI_MEMORY_WORKFLOW_REVIEW_BATCH", 64, 1, 1024)
    # Shared by purge, workflow review, the daily summary walk, and the tally.
    SCAN_PAGE = _bounded_switch("AI_MEMORY_SCAN_PAGE", 256, 32, 1024)
    SCAN_PAGES = _bounded_switch("AI_MEMORY_SCAN_PAGES", 4, 1, 32)
    SCAN_GAP = _bounded_switch("AI_MEMORY_SCAN_GAP", 2, 0, 300)
    TALLY = _env_bool("AI_MEMORY_TALLY", True)
    TALLY_INTERVAL = _bounded_switch("AI_MEMORY_TALLY_INTERVAL", 3600, 300, 86400)
    HEALTH_REPORT_INTERVAL = _bounded_switch(
        "AI_MEMORY_HEALTH_REPORT_INTERVAL", 86400, 3600, 31622400
    )
    HEALTH_CHECK_INTERVAL = _bounded_switch("AI_MEMORY_HEALTH_CHECK_INTERVAL", 3600, 60, 31622400)
    # Off until the page turns it on. The clock reruns saved questions only.
    EVAL_RECALL = _env_bool("AI_MEMORY_EVAL_RECALL", False)
    EVAL_RECALL_INTERVAL = _bounded_switch("AI_MEMORY_EVAL_RECALL_INTERVAL", 86400, 3600, 31622400)
    EVAL_RECALL_QUESTIONS = _bounded_switch("AI_MEMORY_EVAL_RECALL_QUESTIONS", 200, 20, 400)
    EVAL_FEEDBACK_INTERVAL = _bounded_switch("AI_MEMORY_EVAL_FEEDBACK_INTERVAL", 3600, 60, 31622400)
    # Answer-level eval and the two advisory passes. Off until the page turns
    # them on; each writes only under data/ and never changes a memory by itself.
    EVAL_ANSWER = _env_bool("AI_MEMORY_EVAL_ANSWER", False)
    EVAL_ANSWER_INTERVAL = _bounded_switch("AI_MEMORY_EVAL_ANSWER_INTERVAL", 86400, 3600, 31622400)
    EVAL_ANSWER_LIMIT = _bounded_switch("AI_MEMORY_EVAL_ANSWER_LIMIT", 30, 1, 100)
    EVAL_ANSWER_TOP_K = _bounded_switch("AI_MEMORY_EVAL_ANSWER_TOP_K", 5, 1, 10)
    GAP_CLUSTER = _env_bool("AI_MEMORY_GAP_CLUSTER", False)
    GAP_CLUSTER_INTERVAL = _bounded_switch("AI_MEMORY_GAP_CLUSTER_INTERVAL", 86400, 3600, 31622400)
    GAP_CLUSTER_LIMIT = _bounded_switch("AI_MEMORY_GAP_CLUSTER_LIMIT", 100, 10, 500)
    GAP_CLUSTER_DAYS = _bounded_switch("AI_MEMORY_GAP_CLUSTER_DAYS", 30, 1, 365)
    GAP_CLUSTER_DRAFT = _env_bool("AI_MEMORY_GAP_CLUSTER_DRAFT", False)
    CONFLICT_REVIEW = _env_bool("AI_MEMORY_CONFLICT_REVIEW", False)
    CONFLICT_REVIEW_INTERVAL = _bounded_switch(
        "AI_MEMORY_CONFLICT_REVIEW_INTERVAL", 86400, 3600, 31622400
    )
    CONFLICT_REVIEW_LIMIT = _bounded_switch("AI_MEMORY_CONFLICT_REVIEW_LIMIT", 20, 1, 100)
    # Local ONNX rerank and prompt-injection marking. Both default off.
    ONNX_RERANK = _env_bool("AI_MEMORY_ONNX_RERANK", False)
    ONNX_RERANK_DIR = _env("AI_MEMORY_ONNX_RERANK_DIR", "")
    ONNX_RERANK_TOP_N = _bounded_switch("AI_MEMORY_ONNX_RERANK_TOP_N", 20, 2, 20)
    ONNX_RERANK_TIMEOUT_MS = _bounded_switch("AI_MEMORY_ONNX_RERANK_TIMEOUT_MS", 1500, 50, 60000)
    ONNX_RERANK_MAX_LENGTH = _bounded_switch("AI_MEMORY_ONNX_RERANK_MAX_LENGTH", 512, 64, 8192)
    ONNX_RERANK_THREADS = _bounded_switch("AI_MEMORY_ONNX_RERANK_THREADS", 4, 1, 64)
    rerank_provider = _env("AI_MEMORY_RERANK_PROVIDER", "onnx").strip().lower()
    RERANK_PROVIDER = (
        rerank_provider if rerank_provider in {"onnx", "moark", "dashscope"} else "onnx"
    )
    RERANK_MODEL = _env("AI_MEMORY_RERANK_MODEL", "")
    RERANK_BASE_URL = _env("AI_MEMORY_RERANK_BASE_URL", "").rstrip("/")
    RERANK_API_KEY = _env("AI_MEMORY_RERANK_API_KEY", "")
    RERANK_TIMEOUT_MS = _bounded_switch("AI_MEMORY_RERANK_TIMEOUT_MS", 3000, 100, 60000)
    INJECTION_WRITE = _env_bool("AI_MEMORY_INJECTION_WRITE", False)
    INJECTION_SEARCH = _env_bool("AI_MEMORY_INJECTION_SEARCH", False)
    INJECTION_DIR = _env("AI_MEMORY_INJECTION_DIR", "")
    INJECTION_THRESHOLD = _clamp01(_env_float("AI_MEMORY_INJECTION_THRESHOLD", 0.5))
    INJECTION_HIGH = _clamp01(_env_float("AI_MEMORY_INJECTION_HIGH", 0.9))
    INJECTION_TIMEOUT_MS = _bounded_switch("AI_MEMORY_INJECTION_TIMEOUT_MS", 1500, 50, 60000)
    INJECTION_MAX_LENGTH = _bounded_switch("AI_MEMORY_INJECTION_MAX_LENGTH", 2048, 64, 8192)
    INJECTION_THREADS = _bounded_switch("AI_MEMORY_INJECTION_THREADS", 4, 1, 64)
    QUERY_REWRITE = _env_bool("AI_MEMORY_QUERY_REWRITE", False)
    rewrite_mode = _env("AI_MEMORY_QUERY_REWRITE_MODE", "rewrite").strip().lower()
    if rewrite_mode not in {"rewrite", "hyde", "multi"}:
        logger.warning("AI_MEMORY_QUERY_REWRITE_MODE=%r is invalid; using rewrite", rewrite_mode)
        rewrite_mode = "rewrite"
    QUERY_REWRITE_MODE = rewrite_mode
    QUERY_REWRITE_COUNT = _bounded_switch("AI_MEMORY_QUERY_REWRITE_COUNT", 3, 2, 5)
    QUERY_REWRITE_TIMEOUT_MS = _bounded_switch(
        "AI_MEMORY_QUERY_REWRITE_TIMEOUT_MS", 5000, 100, 60000
    )
    BRIEF_COMPRESS = _env_bool("AI_MEMORY_BRIEF_COMPRESS", False)
    BRIEF_COMPRESS_TIMEOUT_MS = _bounded_switch(
        "AI_MEMORY_BRIEF_COMPRESS_TIMEOUT_MS", 15000, 100, 60000
    )
    BRIEF_COMPRESS_CACHE_TTL = max(0.0, _env_float("AI_MEMORY_BRIEF_COMPRESS_CACHE_TTL", 3600.0))
    BRIEF_COMPRESS_MAX_TOKENS = _bounded_switch(
        "AI_MEMORY_BRIEF_COMPRESS_MAX_TOKENS", 4096, 256, 8192
    )
    SKILL_DRAFT = _env_bool("AI_MEMORY_SKILL_DRAFT", False)
    SKILL_DRAFT_INTERVAL = _bounded_switch("AI_MEMORY_SKILL_DRAFT_INTERVAL", 86400, 3600, 31622400)
    SKILL_DRAFT_LLM = _env_bool("AI_MEMORY_SKILL_DRAFT_LLM", False)
    SKILL_DRAFT_TIMEOUT_MS = _bounded_switch("AI_MEMORY_SKILL_DRAFT_TIMEOUT_MS", 5000, 100, 60000)
    SKILL_DRAFT_MIN = _bounded_switch("AI_MEMORY_SKILL_DRAFT_MIN", 3, 1, 100)
    SKILL_DRAFT_DIR = _env("AI_MEMORY_SKILL_DRAFT_DIR", "")
    SKILL_PUBLISH_DIR = _env("AI_MEMORY_SKILL_PUBLISH_DIR", "")
    REWRITE_EVAL = _env_bool("AI_MEMORY_REWRITE_EVAL", False)
    REWRITE_EVAL_INTERVAL = _bounded_switch(
        "AI_MEMORY_REWRITE_EVAL_INTERVAL", 86400, 3600, 31622400
    )
    REWRITE_EVAL_LIMIT = _bounded_switch("AI_MEMORY_REWRITE_EVAL_LIMIT", 200, 1, 200)
    REWRITE_EVAL_MODES = parse_rewrite_eval_modes(os.getenv("AI_MEMORY_REWRITE_EVAL_MODES"))
    INJECTION_EVAL = _env_bool("AI_MEMORY_INJECTION_EVAL", False)
    INJECTION_EVAL_INTERVAL = _bounded_switch(
        "AI_MEMORY_INJECTION_EVAL_INTERVAL", 86400, 3600, 31622400
    )
    SMALL_LLM = _env_bool("AI_MEMORY_SMALL_LLM", False)
    SMALL_LLM_RATIO = _clamp01(_env_float("AI_MEMORY_SMALL_LLM_RATIO", 0.25))
    SMALL_LLM_TASKS = parse_small_llm_tasks(os.getenv("AI_MEMORY_SMALL_LLM_TASKS"))
    SMALL_LLM_TIMEOUT_MS = _bounded_switch("AI_MEMORY_SMALL_LLM_TIMEOUT_MS", 30000, 100, 120000)
    SMALL_LLM_FALLBACK = _env_bool("AI_MEMORY_SMALL_LLM_FALLBACK", True)
    SMALL_LLM_MAX_TOKENS = _bounded_switch("AI_MEMORY_SMALL_LLM_MAX_TOKENS", 512, 32, 4096)
    small_provider = _env("AI_MEMORY_SMALL_LLM_PROVIDER", "openai").strip().lower()
    SMALL_LLM_PROVIDER = small_provider if small_provider in {"openai", "onnx"} else "openai"
    SMALL_LLM_MODEL = _env("AI_MEMORY_SMALL_LLM_MODEL", "")
    SMALL_LLM_BASE_URL = _env("AI_MEMORY_SMALL_LLM_BASE_URL", "").rstrip("/")
    SMALL_LLM_API_KEY = _env("AI_MEMORY_SMALL_LLM_API_KEY", "")
    SMALL_LLM_DIR = _env("AI_MEMORY_SMALL_LLM_DIR", "")
    chat_format = _env("AI_MEMORY_SMALL_LLM_CHAT_FORMAT", "auto").strip().lower()
    SMALL_LLM_CHAT_FORMAT = chat_format if chat_format in {"auto", "chatml", "plain"} else "auto"
    # On by default. The pass writes a report and candidate rows. Auto-merge
    # stays off unless the page turns it on, and then only contains pairs.
    DEDUPE_SCAN = _env_bool("AI_MEMORY_DEDUPE_SCAN", True)
    DEDUPE_SCAN_INTERVAL = _bounded_switch("AI_MEMORY_DEDUPE_SCAN_INTERVAL", 86400, 3600, 31622400)
    DEDUPE_AUTO_MERGE = _env_bool("AI_MEMORY_DEDUPE_AUTO_MERGE", False)
    DEDUPE_REVIEW = _env_bool("AI_MEMORY_DEDUPE_REVIEW", False)
    DEDUPE_REVIEW_INTERVAL = _bounded_switch(
        "AI_MEMORY_DEDUPE_REVIEW_INTERVAL", 86400, 3600, 31622400
    )
    TAG_SUGGEST = _env_bool("AI_MEMORY_TAG_SUGGEST", False)
    TAG_SUGGEST_INTERVAL = _bounded_switch("AI_MEMORY_TAG_SUGGEST_INTERVAL", 86400, 3600, 31622400)
    TAG_SUGGEST_LIMIT = _bounded_switch("AI_MEMORY_TAG_SUGGEST_LIMIT", 30, 1, 200)
    ADVISORY_AUTO_APPLY = _env_bool("AI_MEMORY_ADVISORY_AUTO_APPLY", False)
    AUTO_APPLY_CROSS_SCOPE = _env_bool("AI_MEMORY_AUTO_APPLY_CROSS_SCOPE", False)
    AUTO_APPLY_CROSS_SCOPE_CONFIDENCE = _clamp01(
        _env_float("AI_MEMORY_AUTO_APPLY_CROSS_SCOPE_CONFIDENCE", 0.6)
    )
    AUTO_APPLY_DEDUPE = _env_bool("AI_MEMORY_AUTO_APPLY_DEDUPE", False)
    AUTO_APPLY_DEDUPE_COSINE = _clamp01(_env_float("AI_MEMORY_AUTO_APPLY_DEDUPE_COSINE", 0.92))
    AUTO_APPLY_CONFLICT = _env_bool("AI_MEMORY_AUTO_APPLY_CONFLICT", False)
    AUTO_APPLY_CONFLICT_CONFIDENCE = _clamp01(
        _env_float("AI_MEMORY_AUTO_APPLY_CONFLICT_CONFIDENCE", 0.8)
    )
    CONFLICT_ARCHIVE_LOW = _env_bool("AI_MEMORY_CONFLICT_ARCHIVE_LOW", False)
    CONFLICT_ARCHIVE_LOW_SCORE = _clamp01(_env_float("AI_MEMORY_CONFLICT_ARCHIVE_LOW_SCORE", 0.8))
    CONFLICT_ARCHIVE_LOW_LAYER_SCORE = _clamp01(
        _env_float("AI_MEMORY_CONFLICT_ARCHIVE_LOW_LAYER_SCORE", 0.5)
    )
    AUTO_APPLY_ENTITY_REVIEW = _env_bool("AI_MEMORY_AUTO_APPLY_ENTITY_REVIEW", False)
    AUTO_APPLY_ENTITY_REVIEW_CONFIDENCE = _clamp01(
        _env_float("AI_MEMORY_AUTO_APPLY_ENTITY_REVIEW_CONFIDENCE", 0.8)
    )
    AI_DECISION = _env_bool("AI_MEMORY_AI_DECISION", False)
    AI_DECISION_INTERVAL = _bounded_switch("AI_MEMORY_AI_DECISION_INTERVAL", 86400, 3600, 31622400)
    AI_DECISION_LIMIT = _bounded_switch("AI_MEMORY_AI_DECISION_LIMIT", 30, 1, 200)
    AI_DECISION_CONFIDENCE = _clamp01(_env_float("AI_MEMORY_AI_DECISION_CONFIDENCE", 0.8))
    ENTITY_ALIGN = _env_bool("AI_MEMORY_ENTITY_ALIGN", False)
    ENTITY_ALIGN_INTERVAL = _bounded_switch(
        "AI_MEMORY_ENTITY_ALIGN_INTERVAL", 86400, 3600, 31622400
    )
    ENTITY_ALIGN_LIMIT = _bounded_switch("AI_MEMORY_ENTITY_ALIGN_LIMIT", 20, 1, 100)
    PII_REDACT = _env_bool("AI_MEMORY_PII_REDACT", False)
    PII_SUGGEST = _env_bool("AI_MEMORY_PII_SUGGEST", False)
    PII_SUGGEST_INTERVAL = _bounded_switch("AI_MEMORY_PII_SUGGEST_INTERVAL", 86400, 3600, 31622400)
    PII_SUGGEST_LIMIT = _bounded_switch("AI_MEMORY_PII_SUGGEST_LIMIT", 30, 1, 200)
    FACT_AUDIT = _env_bool("AI_MEMORY_FACT_AUDIT", False)
    FACT_AUDIT_INTERVAL = _bounded_switch("AI_MEMORY_FACT_AUDIT_INTERVAL", 86400, 3600, 31622400)
    FACT_AUDIT_LIMIT = _bounded_switch("AI_MEMORY_FACT_AUDIT_LIMIT", 30, 1, 200)
    FACT_AUDIT_NLI = _env_bool("AI_MEMORY_FACT_AUDIT_NLI", False)
    NLI_DIR = _env("AI_MEMORY_NLI_DIR", "")
    NLI_THREADS = _bounded_switch("AI_MEMORY_NLI_THREADS", 4, 1, 64)
    NLI_MAX_LENGTH = _bounded_switch("AI_MEMORY_NLI_MAX_LENGTH", 256, 32, 2048)
    NLI_TIMEOUT_MS = _bounded_switch("AI_MEMORY_NLI_TIMEOUT_MS", 1500, 50, 60000)
    TUNING_SUGGEST = _env_bool("AI_MEMORY_TUNING_SUGGEST", False)
    TUNING_SUGGEST_INTERVAL = _bounded_switch(
        "AI_MEMORY_TUNING_SUGGEST_INTERVAL", 86400, 3600, 31622400
    )
    TUNING_SUGGEST_LIMIT = _bounded_switch("AI_MEMORY_TUNING_SUGGEST_LIMIT", 8, 1, 50)
    GAP_QUESTIONS = _env_bool("AI_MEMORY_GAP_QUESTIONS", False)
    GAP_QUESTIONS_INTERVAL = _bounded_switch(
        "AI_MEMORY_GAP_QUESTIONS_INTERVAL", 86400, 3600, 31622400
    )
    GAP_QUESTIONS_LIMIT = _bounded_switch("AI_MEMORY_GAP_QUESTIONS_LIMIT", 10, 1, 50)
    GAP_QUESTIONS_CLIENT = _env_bool("AI_MEMORY_GAP_QUESTIONS_CLIENT", False)
    GRAPH_ASK = _env_bool("AI_MEMORY_GRAPH_ASK", False)
    GRAPH_ASK_TIMEOUT_MS = _bounded_switch("AI_MEMORY_GRAPH_ASK_TIMEOUT_MS", 8000, 100, 60000)
    ABSORB_WORKFLOW = _env_bool("AI_MEMORY_ABSORB_WORKFLOW", False)
    GIT_IMPORT = _env_bool("AI_MEMORY_GIT_IMPORT", False)
    DIGEST = _env_bool("AI_MEMORY_DIGEST", False)
    DIGEST_TTL = max(0.0, _env_float("AI_MEMORY_DIGEST_TTL", 300.0))
    CROSS_SCOPE = _env_bool("AI_MEMORY_CROSS_SCOPE", False)
    CROSS_SCOPE_INTERVAL = _bounded_switch("AI_MEMORY_CROSS_SCOPE_INTERVAL", 86400, 3600, 31622400)
    CROSS_SCOPE_LIMIT = _bounded_switch("AI_MEMORY_CROSS_SCOPE_LIMIT", 20, 1, 100)
    summary_raw = _env("AI_MEMORY_SUMMARY_AT", "")
    SUMMARY_AT = policy.parse_clock(summary_raw, (0, 0))
    if summary_raw.strip() and policy.parse_clock(summary_raw, (-1, -1)) == (-1, -1):
        logger.warning("AI_MEMORY_SUMMARY_AT=%r is not HH:MM; using 00:00", summary_raw)
    LOG_LEVEL, level = read_log_level()
    logger.setLevel(level)
    WRITE_LOCK_TIMEOUT = _env_float("AI_MEMORY_WRITE_LOCK_TIMEOUT", 120.0)
    WRITE_LOCK_WARN_S = _env_float("AI_MEMORY_WRITE_LOCK_WARN_S", 2.0)
    # Ranking. ai_memory_search reads these off `rt.` on every query, so a save on the
    # settings page changes the next search. All-zero weights would collapse the
    # hybrid order into whatever the pool happened to be, so that raises instead.
    HYBRID_RRF_K = max(1, _env_int("AI_MEMORY_RRF_K", 10))
    HYBRID_W_DENSE = max(0.0, _env_float("AI_MEMORY_RRF_W_DENSE", 1.0))
    HYBRID_W_BM25 = max(0.0, _env_float("AI_MEMORY_RRF_W_BM25", 0.4))
    HYBRID_W_ENTITY = max(0.0, _env_float("AI_MEMORY_RRF_W_ENTITY", 0.1))
    if HYBRID_W_DENSE + HYBRID_W_BM25 + HYBRID_W_ENTITY <= 0.0:
        raise RuntimeError(
            "AI_MEMORY_RRF_W_DENSE, AI_MEMORY_RRF_W_BM25 and AI_MEMORY_RRF_W_ENTITY cannot all be 0"
        )
    MMR_LAMBDA = _clamp01(_env_float("AI_MEMORY_MMR_LAMBDA", 0.7))
    DENSE_MIN_SCORE = _clamp01(_env_float("AI_MEMORY_DENSE_MIN_SCORE", 0.1))
    ABSTAIN_COSINE_MIN = _clamp01(_env_float("AI_MEMORY_ABSTAIN_COSINE_MIN", 0.55))
    MAX_QUERY_CHARS = max(64, _env_int("AI_MEMORY_MAX_QUERY_CHARS", 2000))
    # Hybrid pool and the BM25 index. Flipping the tokenizer leaves indexes built
    # with the old one, so those are dropped as soon as the setting changes.
    previous_unigram = BM25_CJK_UNIGRAM
    HYBRID_ENABLED = _env_bool("AI_MEMORY_HYBRID_ENABLED", True)
    HYBRID_POOL = max(20, _env_int("AI_MEMORY_HYBRID_POOL", 200))
    HYBRID_MAX_POOL = max(HYBRID_POOL, _env_int("AI_MEMORY_HYBRID_MAX_POOL", 256))
    HYBRID_MAX_SCOPES = max(1, _env_int("AI_MEMORY_HYBRID_MAX_SCOPES", 32))
    BM25_CJK_UNIGRAM = _env_bool("AI_MEMORY_BM25_CJK_UNIGRAM", False)
    # Startup runs this before HYBRID_CACHE exists; its __init__ reads the same key.
    cache = globals().get("HYBRID_CACHE")
    if cache is not None:
        if previous_unigram != BM25_CJK_UNIGRAM:
            cache.invalidate()
        cache._ttl = max(1.0, _env_float("AI_MEMORY_HYBRID_TTL", 60.0))
    # Write path: dedupe threshold, core slot budget, embedding cache lifetime.
    DEDUPE_ENABLED = _env_bool("AI_MEMORY_DEDUPE_ENABLED", True)
    DEDUPE_COSINE = _clamp01(_env_float("AI_MEMORY_DEDUPE_COSINE", 0.92))
    CORE_MAX_CHARS = max(200, _env_int("AI_MEMORY_CORE_MAX_CHARS", 2000))
    EMBED_CACHE_TTL = max(0.0, _env_float("AI_MEMORY_EMBED_CACHE_TTL", 86400.0))
    # Summary and brief. Half-lives divide an age, so 0 would be a ZeroDivisionError.
    SUMMARY_MAX_ITEMS = max(1, _env_int("AI_MEMORY_SUMMARY_MAX_ITEMS", 40))
    SUMMARY_MAX_SCOPES = max(1, _env_int("AI_MEMORY_SUMMARY_MAX_SCOPES", 16))
    BRIEF_CACHE_TTL = max(0.0, _env_float("AI_MEMORY_BRIEF_CACHE_TTL", 60.0))
    BRIEF_CACHE_MAX = max(8, _env_int("AI_MEMORY_BRIEF_CACHE_MAX", 256))
    BRIEF_HALF_LIFE_DAYS = max(0.5, _env_float("AI_MEMORY_BRIEF_HALF_LIFE_DAYS", 21.0))
    ACCESS_HALF_LIFE = max(0.5, _env_float("AI_MEMORY_ACCESS_HALF_LIFE_DAYS", 14.0))
    activity_log = globals().get("ACTIVITY")
    if isinstance(activity_log, activity_lib.ActivityLog):
        activity_log.enabled = _env_bool("AI_MEMORY_ACTIVITY", True)


# Extra low-trust names for the current call. Empty unless an import absorb
# unions `import` in. Startup TRUST_LOW is left as the operator configured it.
_TRUST_LOW_EXTRA: contextvars.ContextVar[frozenset[str]] = contextvars.ContextVar(
    "ai-memory_trust_low_extra",
    default=frozenset(),
)
# Set only on the one-shot baseline thread. Search stays read-only: no access
# stamp and no query-gap row.
QUIET_READ: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "ai-memory_quiet_read",
    default=False,
)


def trust_low_names() -> frozenset[str]:
    """Startup low-trust names plus any names added for this call."""
    return TRUST_LOW | _TRUST_LOW_EXTRA.get()


@contextlib.contextmanager
def trust_low_extra(names: frozenset[str]) -> Iterator[None]:
    """Union `names` into the low-trust set until the block exits.

    The token restores the previous set, including when the block raises.
    An empty set changes nothing. This does not rewrite TRUST_LOW.
    """
    token = _TRUST_LOW_EXTRA.set(_TRUST_LOW_EXTRA.get() | names)
    try:
        yield
    finally:
        _TRUST_LOW_EXTRA.reset(token)


# Off until an operator turns it on. On: pending and rejected review rows leave
# default search and brief. The write path does not read this flag.
# Placeholders so reload_operator_switches can assign them. The call below
# replaces these with the environment (or the code defaults).
REVIEW_GATE = False
# What the queue accepts. `low_trust` = only what staging already held back.
REVIEW_SCOPE = "low_trust"
# Hours before a pending row is archived. 0 keeps rows forever.
REVIEW_TTL_HOURS = 24.0
# 审核归档在 distill 循环里的扫描间隔；页面用它估算下次运行。
REVIEW_SWEEP_SECONDS = 300
# Interval triage of the review queue. `accept` only ever touches daily
# summaries; `reject` never clears staging; `suggest` is opt-in.
TRIAGE = True
TRIAGE_INTERVAL = 7200
TRIAGE_BUCKETS: tuple[str, ...] = ("reject", "accept")
TRIAGE_LIMIT = 0
# Minimum provenance_confidence to auto-accept a non-safe-tool `suggest` row.
TRIAGE_SUGGEST_CONFIDENCE = 0.6
TRIAGE_LLM_REVIEW = False
TRIAGE_LLM_LIMIT = 20
TRIAGE_LLM_BATCH = 8
TRIAGE_LLM_TIMEOUT_MS = 15000
AUTO_APPLY_CROSS_SCOPE = False
AUTO_APPLY_CROSS_SCOPE_CONFIDENCE = 0.6
AUTO_APPLY_DEDUPE = False
AUTO_APPLY_DEDUPE_COSINE = 0.92
AUTO_APPLY_CONFLICT = False
AUTO_APPLY_CONFLICT_CONFIDENCE = 0.8
CONFLICT_ARCHIVE_LOW = False
CONFLICT_ARCHIVE_LOW_SCORE = 0.8
CONFLICT_ARCHIVE_LOW_LAYER_SCORE = 0.5
AUTO_APPLY_ENTITY_REVIEW = False
AUTO_APPLY_ENTITY_REVIEW_CONFIDENCE = 0.8
AI_DECISION = False
AI_DECISION_INTERVAL = 86400
AI_DECISION_LIMIT = 30
AI_DECISION_CONFIDENCE = 0.8
GAP_COSINE_MIN = 0.35
GAP_RRF_MIN: float | None = None
GAP_KEEP_DAYS = 90
TRUST_LOW = policy.TRUST_LOW_BUILTIN
TRUST_HIGH = policy.TRUST_HIGH_BUILTIN
TRUST_DEFAULT = "normal"
RERANK_BUCKET_LEARN = False
reload_operator_switches()
BRIEF_HALF_LIFE_DAYS = _env_float("AI_MEMORY_BRIEF_HALF_LIFE_DAYS", 21.0)
LOG_BACKUP_DAYS = max(1, _env_int("AI_MEMORY_LOG_BACKUP_DAYS", 30))
AUDIT_WEBHOOK = audit_webhook_lib.open_webhook(
    os.getenv("AI_MEMORY_AUDIT_WEBHOOK_URL", "").strip(),
    secret=os.getenv("AI_MEMORY_AUDIT_WEBHOOK_SECRET", "").strip(),
)


def reload_audit_webhook() -> str:
    """Point the activity sink at the webhook just saved. An empty URL turns it off."""
    global AUDIT_WEBHOOK
    url = os.getenv("AI_MEMORY_AUDIT_WEBHOOK_URL", "").strip()
    secret = os.getenv("AI_MEMORY_AUDIT_WEBHOOK_SECRET", "").strip()
    opened = audit_webhook_lib.open_webhook(url, secret=secret)
    previous = AUDIT_WEBHOOK
    AUDIT_WEBHOOK = opened
    ACTIVITY.sink = opened.submit if opened is not None else None
    if previous is not None and previous is not opened:
        previous.close()
    return opened.display_url if opened is not None else ""


ACTIVITY = activity_lib.ActivityLog(
    Path(_env("AI_MEMORY_ACTIVITY_DIR", str(ROOT / "data" / "activity"))),
    keep_days=max(1, _env_int("AI_MEMORY_ACTIVITY_KEEP_DAYS", LOG_BACKUP_DAYS)),
    enabled=_env_bool("AI_MEMORY_ACTIVITY", True),
    sink=AUDIT_WEBHOOK.submit if AUDIT_WEBHOOK is not None else None,
)
SECRET_POLICY = policy.parse_secret_policy(os.getenv("AI_MEMORY_SECRET_POLICY"))
GUARD_DIR = os.getenv("AI_MEMORY_GUARD_DIR", "").strip()
GUARD: policy.SecretDetector | None = None
ACTIVITY_ORIGINS = tuple(
    item.strip().rstrip("/")
    for item in _env(
        "AI_MEMORY_ACTIVITY_ORIGINS",
        "http://localhost:5173,http://127.0.0.1:5173",
    ).split(",")
    if item.strip()
)
MAX_ADD_CHARS = 4000
MAX_QUERY_CHARS = max(64, _env_int("AI_MEMORY_MAX_QUERY_CHARS", 2000))

LOG_DIR.mkdir(parents=True, exist_ok=True)
# Level comes from AI_MEMORY_LOG_LEVEL; reload_operator_switches set it above and
# re-applies it when the settings page saves.
# The ASGI server installs a StreamHandler on the root logger at startup. Without
# this, every record is emitted twice into service.out.log (once by our handlers,
# once via propagation to root), once with a timestamp and once without.
logger.propagate = False
_formatter = logging.Formatter("%(asctime)s %(levelname)s %(message)s")


def load_secret_guard() -> None:
    """Open the local guard when this policy needs it. Missing files refuse startup."""
    global GUARD
    try:
        from app import guard as guard_lib
    except ModuleNotFoundError:  # pragma: no cover - direct script fallback
        import guard as guard_lib  # type: ignore[no-redef]

    GUARD = guard_lib.open_guard(GUARD_DIR, SECRET_POLICY)
    if GUARD is None:
        # nosemgrep
        logger.info("secret policy=%s model=off", SECRET_POLICY)
        return
    # nosemgrep
    logger.info("secret policy=%s model=astrlink-guard dir=%s", SECRET_POLICY, GUARD_DIR)


def screen_secret(text: str, tool: str) -> policy.ScreenResult:
    """Run the configured policy and write the comparison log. Never log the text."""
    result = policy.screen(text, SECRET_POLICY, GUARD, pii=bool(PII_REDACT))
    policy.log_screen(tool, result)
    return result


class _GzipTimedRotatingFileHandler(TimedRotatingFileHandler):
    """Daily log rotation with gzip archives; compression runs only at rollover."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.namer = lambda name: name + ".gz"
        self.rotator = self._gzip_rotator

    @staticmethod
    def _gzip_rotator(source: str, destination: str) -> None:
        with open(source, "rb") as src, gzip.open(destination, "wb", compresslevel=6) as dst:
            shutil.copyfileobj(src, dst, length=1024 * 1024)
        os.remove(source)

    def getFilesToDelete(self) -> list[str]:  # noqa: N802 - stdlib override
        # TimedRotatingFileHandler's stock matcher expects no extra suffix;
        # account for our .gz extension so backupCount actually prunes archives.
        prefix = Path(self.baseFilename).name + "."
        candidates: list[tuple[str, str]] = []
        for filename in os.listdir(Path(self.baseFilename).parent):
            if not filename.startswith(prefix) or not filename.endswith(".gz"):
                continue
            date_suffix = filename[len(prefix) : -3]
            if self.extMatch.match(date_suffix):
                candidates.append((date_suffix, str(Path(self.baseFilename).parent / filename)))
        candidates.sort()
        excess = len(candidates) - self.backupCount
        return [path for _, path in candidates[: max(0, excess)]]


_file_handler = _GzipTimedRotatingFileHandler(
    LOG_DIR / "ai-memory-mcp.log",
    when="midnight",
    interval=1,
    backupCount=LOG_BACKUP_DAYS,
    encoding="utf-8",
    delay=True,
    utc=False,
)
_file_handler.setFormatter(_formatter)
logger.addHandler(_file_handler)
_stream_handler = logging.StreamHandler()
_stream_handler.setFormatter(_formatter)
logger.addHandler(_stream_handler)


def _open_qdrant() -> Any:
    """Build the shared Qdrant client and assign QDRANT_CLIENT."""
    if VECTOR_STORE != "qdrant":
        raise RuntimeError(
            f"Unsupported AI_MEMORY_VECTOR_STORE={VECTOR_STORE!r}; only qdrant is supported"
        )
    qdrant_api_key = _env("AI_MEMORY_QDRANT_API_KEY")
    grpc_options = None
    verify: bool | ssl.SSLContext = True
    if QDRANT_HTTPS and Path(QDRANT_CA).is_file():
        grpc_options = {"root_certificates": Path(QDRANT_CA).read_bytes()}
        verify = ssl.create_default_context(cafile=QDRANT_CA)
        if not QDRANT_TLS_VERIFY_HOSTNAME:
            logger.warning(
                "Qdrant TLS hostname verification is disabled "
                "(AI_MEMORY_QDRANT_TLS_VERIFY_HOSTNAME=false); "
                "a certificate for another name from this CA will be accepted"
            )
            verify.check_hostname = False
    qdrant_client = QdrantClient(
        host=QDRANT_HOST,
        port=QDRANT_PORT,
        grpc_port=QDRANT_GRPC_PORT,
        prefer_grpc=QDRANT_PREFER_GRPC,
        api_key=qdrant_api_key,
        https=QDRANT_HTTPS,
        verify=verify,
        grpc_options=grpc_options,
        check_compatibility=False,
        timeout=30,
    )
    global QDRANT_CLIENT
    QDRANT_CLIENT = qdrant_client
    vectors_lib.require_dims(qdrant_client, COLLECTION, EMBED_DIMS)
    logger.info(
        "Qdrant ready at %s:%s (grpc, https=%s, collection=%s)",
        QDRANT_HOST,
        QDRANT_PORT,
        QDRANT_HTTPS,
        COLLECTION,
    )
    return qdrant_client


def _build_store(client: Any) -> store_lib.MemoryStore:
    embedder = store_lib.OpenAICompatEmbedder(
        base_url=EMBED_BASE_URL,
        api_key=EMBED_API_KEY,
        model=EMBED_MODEL,
        dims=EMBED_DIMS,
    )
    llm = store_lib.OpenAICompatLLM(
        base_url=BASE_URL,
        api_key=API_KEY,
        model=LLM_MODEL,
    )
    return store_lib.MemoryStore(
        client=client,
        collection=COLLECTION,
        embedder=embedder,
        llm=llm,
    )


class _LazyStore:
    """MemoryStore built on first use so import stays socket-free for tests."""

    def __init__(self) -> None:
        self._inner: store_lib.MemoryStore | None = None
        self._lock = threading.Lock()

    def _ensure(self) -> store_lib.MemoryStore:
        if self._inner is not None:
            return self._inner
        with self._lock:
            if self._inner is None:
                client = QDRANT_CLIENT if QDRANT_CLIENT is not None else _open_qdrant()
                self._inner = _build_store(client)
                logger.info("memory store ready")
        return self._inner

    def reset(self) -> None:
        """Drop the built store so the next call reads the refreshed model settings."""
        with self._lock:
            self._inner = None

    def __getattr__(self, name: str) -> Any:
        return getattr(self._ensure(), name)


memory = _LazyStore()


def _connect_memory() -> None:
    """Open Qdrant and the memory store before the server listens."""
    if QDRANT_CLIENT is None:
        _open_qdrant()
    memory._ensure()


# Mutations are serialized. Reads are not — the Qdrant client is thread-safe.
WRITE_LOCK = threading.Lock()
WRITE_LOCK_TIMEOUT = _env_float("AI_MEMORY_WRITE_LOCK_TIMEOUT", 120.0)
# A writer that had to queue is the signal that an embed call is holding the lock.
WRITE_LOCK_WARN_S = _env_float("AI_MEMORY_WRITE_LOCK_WARN_S", 2.0)
BACKUP_LOCK = threading.Lock()
BACKUP_LOCK_TIMEOUT = _env_float("AI_MEMORY_BACKUP_LOCK_TIMEOUT", 30.0)

CATEGORY_WEIGHT = {
    "decision": 1.35,
    "gotcha": 1.35,
    "preference": 1.20,
    "workflow": 1.15,
    "command": 1.10,
    "summary": 1.05,
    "fact": 1.00,
}

DAILY_SUMMARY = _env_bool("AI_MEMORY_DAILY_SUMMARY", True)
# Local clock time the daily summary runs. Midnight keeps the old behaviour and
# still names the day that just ended, which is the last complete local day.
SUMMARY_AT = (0, 0)
SUMMARY_MAX_SCOPES = max(1, _env_int("AI_MEMORY_SUMMARY_MAX_SCOPES", 16))
SUMMARY_MAX_ITEMS = max(1, _env_int("AI_MEMORY_SUMMARY_MAX_ITEMS", 40))
ACCESS_HALF_LIFE = _env_float("AI_MEMORY_ACCESS_HALF_LIFE_DAYS", 14.0)
CORE_MAX_CHARS = max(200, _env_int("AI_MEMORY_CORE_MAX_CHARS", 2000))
# Backfill picks up distill ids that a restart dropped. It is not a user switch:
# it only repairs missed work, so it has no on/off, only a cadence.
BACKFILL_INTERVAL = max(60, _env_int("AI_MEMORY_BACKFILL_INTERVAL", 600))
EVOLVE = _env_bool("AI_MEMORY_EVOLVE", True)
EVOLVE_BATCH = max(2, _env_int("AI_MEMORY_EVOLVE_BATCH", 4))
EVOLVE_INTERVAL = max(300, _env_int("AI_MEMORY_EVOLVE_INTERVAL", 1800))
COLD = _env_bool("AI_MEMORY_COLD", True)
# Days since last use, independent of ACCESS_HALF_LIFE. 64 keeps the old
# default: access factor 0.35 at a 14-day half-life is about 64 days.
COLD_AFTER_DAYS = max(1, _env_int("AI_MEMORY_COLD_AFTER_DAYS", 64))
COLD_INTERVAL = max(300, _env_int("AI_MEMORY_COLD_INTERVAL", 3600))
COLD_BATCH = max(1, _env_int("AI_MEMORY_COLD_BATCH", 32))
COLD_SCROLL_PAGES = max(1, _env_int("AI_MEMORY_COLD_SCROLL_PAGES", 8))
PURGE = _env_bool("AI_MEMORY_PURGE", True)
PURGE_AFTER_DAYS = max(1, _env_int("AI_MEMORY_PURGE_AFTER_DAYS", 90))
PURGE_INTERVAL = max(3600, _env_int("AI_MEMORY_PURGE_INTERVAL", 30 * 24 * 3600))
PURGE_BATCH = max(1, _env_int("AI_MEMORY_PURGE_BATCH", 64))
WORKFLOW_REVIEW_SWEEP = _env_bool("AI_MEMORY_WORKFLOW_REVIEW_SWEEP", True)
WORKFLOW_REVIEW_SWEEP_INTERVAL = _bounded_switch(
    "AI_MEMORY_WORKFLOW_REVIEW_SWEEP_INTERVAL", 86400, 3600, 31622400
)
WORKFLOW_REVIEW_TTL_DAYS = _bounded_switch("AI_MEMORY_WORKFLOW_REVIEW_TTL_DAYS", 30, 1, 3650)
WORKFLOW_REVIEW_BATCH = _bounded_switch("AI_MEMORY_WORKFLOW_REVIEW_BATCH", 64, 1, 1024)
SCAN_PAGE = _bounded_switch("AI_MEMORY_SCAN_PAGE", 256, 32, 1024)
SCAN_PAGES = _bounded_switch("AI_MEMORY_SCAN_PAGES", 4, 1, 32)
SCAN_GAP = _bounded_switch("AI_MEMORY_SCAN_GAP", 2, 0, 300)
TALLY = _env_bool("AI_MEMORY_TALLY", True)
TALLY_INTERVAL = _bounded_switch("AI_MEMORY_TALLY_INTERVAL", 3600, 300, 86400)
HEALTH_REPORT_INTERVAL = _bounded_switch("AI_MEMORY_HEALTH_REPORT_INTERVAL", 86400, 3600, 31622400)
HEALTH_CHECK_INTERVAL = _bounded_switch("AI_MEMORY_HEALTH_CHECK_INTERVAL", 3600, 60, 31622400)
EVAL_RECALL = _env_bool("AI_MEMORY_EVAL_RECALL", False)
EVAL_RECALL_INTERVAL = _bounded_switch("AI_MEMORY_EVAL_RECALL_INTERVAL", 86400, 3600, 31622400)
EVAL_RECALL_QUESTIONS = _bounded_switch("AI_MEMORY_EVAL_RECALL_QUESTIONS", 200, 20, 400)
EVAL_FEEDBACK_INTERVAL = _bounded_switch("AI_MEMORY_EVAL_FEEDBACK_INTERVAL", 3600, 60, 31622400)
EVAL_ANSWER = _env_bool("AI_MEMORY_EVAL_ANSWER", False)
EVAL_ANSWER_INTERVAL = _bounded_switch("AI_MEMORY_EVAL_ANSWER_INTERVAL", 86400, 3600, 31622400)
EVAL_ANSWER_LIMIT = _bounded_switch("AI_MEMORY_EVAL_ANSWER_LIMIT", 30, 1, 100)
EVAL_ANSWER_TOP_K = _bounded_switch("AI_MEMORY_EVAL_ANSWER_TOP_K", 5, 1, 10)
GAP_CLUSTER = _env_bool("AI_MEMORY_GAP_CLUSTER", False)
GAP_CLUSTER_INTERVAL = _bounded_switch("AI_MEMORY_GAP_CLUSTER_INTERVAL", 86400, 3600, 31622400)
GAP_CLUSTER_LIMIT = _bounded_switch("AI_MEMORY_GAP_CLUSTER_LIMIT", 100, 10, 500)
GAP_CLUSTER_DAYS = _bounded_switch("AI_MEMORY_GAP_CLUSTER_DAYS", 30, 1, 365)
GAP_CLUSTER_DRAFT = _env_bool("AI_MEMORY_GAP_CLUSTER_DRAFT", False)
CONFLICT_REVIEW = _env_bool("AI_MEMORY_CONFLICT_REVIEW", False)
CONFLICT_REVIEW_INTERVAL = _bounded_switch(
    "AI_MEMORY_CONFLICT_REVIEW_INTERVAL", 86400, 3600, 31622400
)
CONFLICT_REVIEW_LIMIT = _bounded_switch("AI_MEMORY_CONFLICT_REVIEW_LIMIT", 20, 1, 100)
ONNX_RERANK = _env_bool("AI_MEMORY_ONNX_RERANK", False)
ONNX_RERANK_DIR = _env("AI_MEMORY_ONNX_RERANK_DIR", "")
ONNX_RERANK_TOP_N = _bounded_switch("AI_MEMORY_ONNX_RERANK_TOP_N", 20, 2, 20)
ONNX_RERANK_TIMEOUT_MS = _bounded_switch("AI_MEMORY_ONNX_RERANK_TIMEOUT_MS", 1500, 50, 60000)
ONNX_RERANK_MAX_LENGTH = _bounded_switch("AI_MEMORY_ONNX_RERANK_MAX_LENGTH", 512, 64, 8192)
ONNX_RERANK_THREADS = _bounded_switch("AI_MEMORY_ONNX_RERANK_THREADS", 4, 1, 64)
_rerank_provider = _env("AI_MEMORY_RERANK_PROVIDER", "onnx").strip().lower()
RERANK_PROVIDER = _rerank_provider if _rerank_provider in {"onnx", "moark", "dashscope"} else "onnx"
RERANK_MODEL = _env("AI_MEMORY_RERANK_MODEL", "")
RERANK_BASE_URL = _env("AI_MEMORY_RERANK_BASE_URL", "").rstrip("/")
RERANK_API_KEY = _env("AI_MEMORY_RERANK_API_KEY", "")
RERANK_TIMEOUT_MS = _bounded_switch("AI_MEMORY_RERANK_TIMEOUT_MS", 3000, 100, 60000)
INJECTION_WRITE = _env_bool("AI_MEMORY_INJECTION_WRITE", False)
INJECTION_SEARCH = _env_bool("AI_MEMORY_INJECTION_SEARCH", False)
INJECTION_DIR = _env("AI_MEMORY_INJECTION_DIR", "")
INJECTION_THRESHOLD = _clamp01(_env_float("AI_MEMORY_INJECTION_THRESHOLD", 0.5))
INJECTION_HIGH = _clamp01(_env_float("AI_MEMORY_INJECTION_HIGH", 0.9))
INJECTION_TIMEOUT_MS = _bounded_switch("AI_MEMORY_INJECTION_TIMEOUT_MS", 1500, 50, 60000)
INJECTION_MAX_LENGTH = _bounded_switch("AI_MEMORY_INJECTION_MAX_LENGTH", 2048, 64, 8192)
INJECTION_THREADS = _bounded_switch("AI_MEMORY_INJECTION_THREADS", 4, 1, 64)
QUERY_REWRITE = _env_bool("AI_MEMORY_QUERY_REWRITE", False)
_rewrite_mode = _env("AI_MEMORY_QUERY_REWRITE_MODE", "rewrite").strip().lower()
QUERY_REWRITE_MODE = _rewrite_mode if _rewrite_mode in {"rewrite", "hyde", "multi"} else "rewrite"
QUERY_REWRITE_COUNT = _bounded_switch("AI_MEMORY_QUERY_REWRITE_COUNT", 3, 2, 5)
QUERY_REWRITE_TIMEOUT_MS = _bounded_switch("AI_MEMORY_QUERY_REWRITE_TIMEOUT_MS", 5000, 100, 60000)
BRIEF_COMPRESS = _env_bool("AI_MEMORY_BRIEF_COMPRESS", False)
BRIEF_COMPRESS_TIMEOUT_MS = _bounded_switch(
    "AI_MEMORY_BRIEF_COMPRESS_TIMEOUT_MS", 15000, 100, 60000
)
BRIEF_COMPRESS_CACHE_TTL = max(0.0, _env_float("AI_MEMORY_BRIEF_COMPRESS_CACHE_TTL", 3600.0))
BRIEF_COMPRESS_MAX_TOKENS = _bounded_switch("AI_MEMORY_BRIEF_COMPRESS_MAX_TOKENS", 4096, 256, 8192)
SKILL_DRAFT = _env_bool("AI_MEMORY_SKILL_DRAFT", False)
SKILL_DRAFT_INTERVAL = _bounded_switch("AI_MEMORY_SKILL_DRAFT_INTERVAL", 86400, 3600, 31622400)
SKILL_DRAFT_LLM = _env_bool("AI_MEMORY_SKILL_DRAFT_LLM", False)
SKILL_DRAFT_TIMEOUT_MS = _bounded_switch("AI_MEMORY_SKILL_DRAFT_TIMEOUT_MS", 5000, 100, 60000)
SKILL_DRAFT_MIN = _bounded_switch("AI_MEMORY_SKILL_DRAFT_MIN", 3, 1, 100)
SKILL_DRAFT_DIR = _env("AI_MEMORY_SKILL_DRAFT_DIR", "")
SKILL_PUBLISH_DIR = _env("AI_MEMORY_SKILL_PUBLISH_DIR", "")
REWRITE_EVAL = _env_bool("AI_MEMORY_REWRITE_EVAL", False)
REWRITE_EVAL_INTERVAL = _bounded_switch("AI_MEMORY_REWRITE_EVAL_INTERVAL", 86400, 3600, 31622400)
REWRITE_EVAL_LIMIT = _bounded_switch("AI_MEMORY_REWRITE_EVAL_LIMIT", 200, 1, 200)
REWRITE_EVAL_MODES = parse_rewrite_eval_modes(os.getenv("AI_MEMORY_REWRITE_EVAL_MODES"))
INJECTION_EVAL = _env_bool("AI_MEMORY_INJECTION_EVAL", False)
INJECTION_EVAL_INTERVAL = _bounded_switch(
    "AI_MEMORY_INJECTION_EVAL_INTERVAL", 86400, 3600, 31622400
)
SMALL_LLM = _env_bool("AI_MEMORY_SMALL_LLM", False)
SMALL_LLM_RATIO = _clamp01(_env_float("AI_MEMORY_SMALL_LLM_RATIO", 0.25))
SMALL_LLM_TASKS = parse_small_llm_tasks(os.getenv("AI_MEMORY_SMALL_LLM_TASKS"))
SMALL_LLM_TIMEOUT_MS = _bounded_switch("AI_MEMORY_SMALL_LLM_TIMEOUT_MS", 30000, 100, 120000)
SMALL_LLM_FALLBACK = _env_bool("AI_MEMORY_SMALL_LLM_FALLBACK", True)
SMALL_LLM_MAX_TOKENS = _bounded_switch("AI_MEMORY_SMALL_LLM_MAX_TOKENS", 512, 32, 4096)
_small_provider = _env("AI_MEMORY_SMALL_LLM_PROVIDER", "openai").strip().lower()
SMALL_LLM_PROVIDER = _small_provider if _small_provider in {"openai", "onnx"} else "openai"
SMALL_LLM_MODEL = _env("AI_MEMORY_SMALL_LLM_MODEL", "")
SMALL_LLM_BASE_URL = _env("AI_MEMORY_SMALL_LLM_BASE_URL", "").rstrip("/")
SMALL_LLM_API_KEY = _env("AI_MEMORY_SMALL_LLM_API_KEY", "")
SMALL_LLM_DIR = _env("AI_MEMORY_SMALL_LLM_DIR", "")
_small_chat = _env("AI_MEMORY_SMALL_LLM_CHAT_FORMAT", "auto").strip().lower()
SMALL_LLM_CHAT_FORMAT = _small_chat if _small_chat in {"auto", "chatml", "plain"} else "auto"
DEDUPE_SCAN = _env_bool("AI_MEMORY_DEDUPE_SCAN", True)
DEDUPE_SCAN_INTERVAL = _bounded_switch("AI_MEMORY_DEDUPE_SCAN_INTERVAL", 86400, 3600, 31622400)
DEDUPE_AUTO_MERGE = _env_bool("AI_MEMORY_DEDUPE_AUTO_MERGE", False)
DEDUPE_REVIEW = _env_bool("AI_MEMORY_DEDUPE_REVIEW", False)
DEDUPE_REVIEW_INTERVAL = _bounded_switch("AI_MEMORY_DEDUPE_REVIEW_INTERVAL", 86400, 3600, 31622400)
TAG_SUGGEST = _env_bool("AI_MEMORY_TAG_SUGGEST", False)
TAG_SUGGEST_INTERVAL = _bounded_switch("AI_MEMORY_TAG_SUGGEST_INTERVAL", 86400, 3600, 31622400)
TAG_SUGGEST_LIMIT = _bounded_switch("AI_MEMORY_TAG_SUGGEST_LIMIT", 30, 1, 200)
ADVISORY_AUTO_APPLY = _env_bool("AI_MEMORY_ADVISORY_AUTO_APPLY", False)
AUTO_APPLY_CROSS_SCOPE = _env_bool("AI_MEMORY_AUTO_APPLY_CROSS_SCOPE", False)
AUTO_APPLY_CROSS_SCOPE_CONFIDENCE = _clamp01(
    _env_float("AI_MEMORY_AUTO_APPLY_CROSS_SCOPE_CONFIDENCE", 0.6)
)
AUTO_APPLY_DEDUPE = _env_bool("AI_MEMORY_AUTO_APPLY_DEDUPE", False)
AUTO_APPLY_DEDUPE_COSINE = _clamp01(_env_float("AI_MEMORY_AUTO_APPLY_DEDUPE_COSINE", 0.92))
AUTO_APPLY_CONFLICT = _env_bool("AI_MEMORY_AUTO_APPLY_CONFLICT", False)
AUTO_APPLY_CONFLICT_CONFIDENCE = _clamp01(
    _env_float("AI_MEMORY_AUTO_APPLY_CONFLICT_CONFIDENCE", 0.8)
)
CONFLICT_ARCHIVE_LOW = _env_bool("AI_MEMORY_CONFLICT_ARCHIVE_LOW", False)
CONFLICT_ARCHIVE_LOW_SCORE = _clamp01(_env_float("AI_MEMORY_CONFLICT_ARCHIVE_LOW_SCORE", 0.8))
CONFLICT_ARCHIVE_LOW_LAYER_SCORE = _clamp01(
    _env_float("AI_MEMORY_CONFLICT_ARCHIVE_LOW_LAYER_SCORE", 0.5)
)
AUTO_APPLY_ENTITY_REVIEW = _env_bool("AI_MEMORY_AUTO_APPLY_ENTITY_REVIEW", False)
AUTO_APPLY_ENTITY_REVIEW_CONFIDENCE = _clamp01(
    _env_float("AI_MEMORY_AUTO_APPLY_ENTITY_REVIEW_CONFIDENCE", 0.8)
)
AI_DECISION = _env_bool("AI_MEMORY_AI_DECISION", False)
AI_DECISION_INTERVAL = _bounded_switch("AI_MEMORY_AI_DECISION_INTERVAL", 86400, 3600, 31622400)
AI_DECISION_LIMIT = _bounded_switch("AI_MEMORY_AI_DECISION_LIMIT", 30, 1, 200)
AI_DECISION_CONFIDENCE = _clamp01(_env_float("AI_MEMORY_AI_DECISION_CONFIDENCE", 0.8))
ENTITY_ALIGN = _env_bool("AI_MEMORY_ENTITY_ALIGN", False)
ENTITY_ALIGN_INTERVAL = _bounded_switch("AI_MEMORY_ENTITY_ALIGN_INTERVAL", 86400, 3600, 31622400)
ENTITY_ALIGN_LIMIT = _bounded_switch("AI_MEMORY_ENTITY_ALIGN_LIMIT", 20, 1, 100)
PII_REDACT = _env_bool("AI_MEMORY_PII_REDACT", False)
PII_SUGGEST = _env_bool("AI_MEMORY_PII_SUGGEST", False)
PII_SUGGEST_INTERVAL = _bounded_switch("AI_MEMORY_PII_SUGGEST_INTERVAL", 86400, 3600, 31622400)
PII_SUGGEST_LIMIT = _bounded_switch("AI_MEMORY_PII_SUGGEST_LIMIT", 30, 1, 200)
FACT_AUDIT = _env_bool("AI_MEMORY_FACT_AUDIT", False)
FACT_AUDIT_INTERVAL = _bounded_switch("AI_MEMORY_FACT_AUDIT_INTERVAL", 86400, 3600, 31622400)
FACT_AUDIT_LIMIT = _bounded_switch("AI_MEMORY_FACT_AUDIT_LIMIT", 30, 1, 200)
FACT_AUDIT_NLI = _env_bool("AI_MEMORY_FACT_AUDIT_NLI", False)
NLI_DIR = _env("AI_MEMORY_NLI_DIR", "")
NLI_THREADS = _bounded_switch("AI_MEMORY_NLI_THREADS", 4, 1, 64)
NLI_MAX_LENGTH = _bounded_switch("AI_MEMORY_NLI_MAX_LENGTH", 256, 32, 2048)
NLI_TIMEOUT_MS = _bounded_switch("AI_MEMORY_NLI_TIMEOUT_MS", 1500, 50, 60000)
TUNING_SUGGEST = _env_bool("AI_MEMORY_TUNING_SUGGEST", False)
TUNING_SUGGEST_INTERVAL = _bounded_switch(
    "AI_MEMORY_TUNING_SUGGEST_INTERVAL", 86400, 3600, 31622400
)
TUNING_SUGGEST_LIMIT = _bounded_switch("AI_MEMORY_TUNING_SUGGEST_LIMIT", 8, 1, 50)
GAP_QUESTIONS = _env_bool("AI_MEMORY_GAP_QUESTIONS", False)
GAP_QUESTIONS_INTERVAL = _bounded_switch("AI_MEMORY_GAP_QUESTIONS_INTERVAL", 86400, 3600, 31622400)
GAP_QUESTIONS_LIMIT = _bounded_switch("AI_MEMORY_GAP_QUESTIONS_LIMIT", 10, 1, 50)
GAP_QUESTIONS_CLIENT = _env_bool("AI_MEMORY_GAP_QUESTIONS_CLIENT", False)
GRAPH_ASK = _env_bool("AI_MEMORY_GRAPH_ASK", False)
GRAPH_ASK_TIMEOUT_MS = _bounded_switch("AI_MEMORY_GRAPH_ASK_TIMEOUT_MS", 8000, 100, 60000)
ABSORB_WORKFLOW = _env_bool("AI_MEMORY_ABSORB_WORKFLOW", False)
GIT_IMPORT = _env_bool("AI_MEMORY_GIT_IMPORT", False)
DIGEST = _env_bool("AI_MEMORY_DIGEST", False)
DIGEST_TTL = max(0.0, _env_float("AI_MEMORY_DIGEST_TTL", 300.0))
CROSS_SCOPE = _env_bool("AI_MEMORY_CROSS_SCOPE", False)
CROSS_SCOPE_INTERVAL = _bounded_switch("AI_MEMORY_CROSS_SCOPE_INTERVAL", 86400, 3600, 31622400)
CROSS_SCOPE_LIMIT = _bounded_switch("AI_MEMORY_CROSS_SCOPE_LIMIT", 20, 1, 100)
VERSION_CHAIN_MAX = 32
_COLD_SCROLL_OFFSET: Any = None
# Backfill and evolve resume here so a quiet collection is not reread from the first id.
_BACKFILL_SCROLL_OFFSET: Any = None
_EVOLVE_UNSTAMPED_OFFSET: Any = None
_EVOLVE_STAMPED_AFTER: str | None = None
# Named scroll cursors for collection_scan. Missing key means "start at the beginning".
_SCAN_CURSORS: dict[str, Any] = {}
BRIEF_CACHE_TTL = max(0.0, _env_float("AI_MEMORY_BRIEF_CACHE_TTL", 60.0))
BRIEF_CACHE_MAX = max(8, _env_int("AI_MEMORY_BRIEF_CACHE_MAX", 256))
_BRIEF_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_BRIEF_CACHE_LOCK = threading.Lock()
# Bumped whenever stored memories change; other read caches (digest, ...) key on it.
_BRIEF_CACHE_EPOCH = 0
REFLEXION = _env_bool("AI_MEMORY_REFLEXION", True)
SELF_EVO = _env_bool("AI_MEMORY_SELF_EVO", True)
RERANK_LEARN = _env_bool("AI_MEMORY_RERANK_LEARN", True)
RERANK_LR = min(0.5, max(0.01, _env_float("AI_MEMORY_RERANK_LR", 0.05)))
RERANK_BUCKET_MIN_SAMPLES = max(
    1, _env_int("AI_MEMORY_RERANK_BUCKET_MIN_SAMPLES", rerank_lib.DEFAULT_MIN_SAMPLES)
)
RERANK_BUCKET_MAX = max(1, _env_int("AI_MEMORY_RERANK_BUCKET_MAX", rerank_lib.DEFAULT_MAX_BUCKETS))
RERANK = rerank_lib.RerankStore(
    Path(_env("AI_MEMORY_RERANK_PATH", str(ROOT / "data" / "rerank.json"))),
    bucket_learn=RERANK_BUCKET_LEARN,
    min_samples=RERANK_BUCKET_MIN_SAMPLES,
    max_buckets=RERANK_BUCKET_MAX,
)
_SUMMARY_STOP = threading.Event()
_DISTILL_QUEUE: distill_queue_lib.DistillQueue = distill_queue_lib.MemoryDistillQueue(256)
_DISTILL_STOP = threading.Event()
# True only while the distill thread is the consumer. Topic jobs enqueue then.
# Otherwise the distill call writes the card itself so the task is not dropped.
_DISTILL_ASYNC = False
_DOC_INGEST_QUEUE: distill_queue_lib.DistillQueue = distill_queue_lib.SwitchableDistillQueue(
    distill_queue_lib.MemoryDistillQueue(100_000)
)
_DOC_INGEST_STOP = threading.Event()
_DOC_INGEST_ASYNC = False
# Graphiti extraction runs off the distill path. The item is
# (user_id, episode_id, anchor_id, text, when); text is carried so the consumer
# does not re-read Qdrant and cannot drift from what distill handed over.
_GRAPHITI_QUEUE: distill_queue_lib.DistillQueue = distill_queue_lib.MemoryDistillQueue(4096)
_GRAPHITI_STOP = threading.Event()
_GRAPHITI_LOCK = threading.Lock()
# Only the process that runs the consumer owns the counters. The Granian worker
# can enqueue into the same shared queue but must not publish its own zeros.
_GRAPHITI_OWNER = False
_GRAPHITI_STATS: dict[str, int] = {
    "submitted": 0,
    "added": 0,
    "exists": 0,
    "failed": 0,
    "dropped": 0,
}
_GRAPHITI_ASYNC = False
# The parent process owns the queue and the consumer. The Granian worker that
# answers HTTP starts with fresh globals and would report an empty queue there,
# so the parent publishes its counters to this file for the worker to read.
_GRAPHITI_STATE_PATH = ROOT / "data" / "graphiti_queue.json"
_BACKUP_STOP = threading.Event()
_PARSER_SCHEDULE_STOP = threading.Event()
_PARSER_SCHEDULE_WAKE = threading.Event()
BACKUP = backup_lib.load_settings(os.environ, directory=str(ROOT / "data" / "backups"))
try:
    BACKUP_AT = backup_lib.parse_daily_at(_env("AI_MEMORY_BACKUP_AT", ""))
except backup_lib.BackupError as exc:
    raise RuntimeError(str(exc)) from exc
# Catch-up budget: 24h means "make one up", 48h means "do it even under load".
BACKUP_MAX_CPU = _env_float("AI_MEMORY_BACKUP_MAX_CPU", 50.0)
BACKUP_MAX_MEM = _env_float("AI_MEMORY_BACKUP_MAX_MEM", 50.0)
BACKUP_CATCH_UP_AFTER = 24 * 3600.0
BACKUP_OVERDUE_AFTER = 48 * 3600.0
BACKUP_TICK = 300.0
BACKUP_RETRY = 900.0
BACKUP_STATE = Path(_env("AI_MEMORY_BACKUP_STATE", str(ROOT / "data" / "backup-state.json")))
QDRANT_SNAPSHOT_DAYS = max(0, _env_int("AI_MEMORY_QDRANT_SNAPSHOT_DAYS", 7))
QDRANT_SNAPSHOT_KEEP = max(1, _env_int("AI_MEMORY_QDRANT_SNAPSHOT_KEEP", 2))
QDRANT_SNAPSHOT_STATE = Path(
    _env("AI_MEMORY_QDRANT_SNAPSHOT_STATE", str(ROOT / "data" / "qdrant-snapshot-state.json"))
)
QDRANT_SNAPSHOT_DIR = Path(
    _env("AI_MEMORY_QDRANT_SNAPSHOT_DIR", str(ROOT / "data" / "backups" / "qdrant"))
)
# Backup audit rows share the auxiliary SQLite file with the cache and queue.
BACKUP_HISTORY_DB = Path(_env("AI_MEMORY_SQLITE_PATH", str(ROOT / "data" / "ai-memory.sqlite")))
# Dictionaries are display metadata; tests override this to keep the repo clean.
DICTIONARY_DB = Path(
    _env(
        "AI_MEMORY_DICTIONARY_DB",
        _env("AI_MEMORY_SQLITE_PATH", str(ROOT / "data" / "ai-memory.sqlite")),
    )
)
DISTILL_BATCH = 8
# Projection is retired. The gate stays closed; Graphiti is the graph store.
GRAPH = graph_store.ProjectionGate(
    graph_lib.MemoryGraph(
        _env("AI_MEMORY_NEO4J_URI", ""),
        _env("AI_MEMORY_NEO4J_USER", "neo4j"),
        os.getenv("AI_MEMORY_NEO4J_PASSWORD", ""),
        _env("AI_MEMORY_NEO4J_DATABASE", "neo4j"),
    )
)


def _read_scopes(
    project: str | None, *, include_global: bool, group: str | None = None
) -> tuple[list[tuple[str, str]], policy.ProjectRef | None, str | None]:
    """Scopes to read. Path projects also include the old case-folded user id.

    A bound group, or an explicit group slug, is inserted after the project
    scopes and before the caller finishes. Global stays where it already was.
    """
    ref, error = policy.resolve_project(project)
    if error:
        return [], None, error
    group_key, group_error = policy.resolve_group(group)
    if group_error:
        return [], None, group_error
    if ref is None and group_key is None and not include_global:
        return [], None, "project is required when include_global is false"
    scopes: list[tuple[str, str]] = []
    if include_global or (ref is None and group_key is None):
        scopes.append(("global", "global"))
    if ref is not None:
        current = policy.project_user_id(ref.key)
        scopes.append((current, "project"))
        if ref.legacy_key:
            legacy = policy.project_user_id(ref.legacy_key)
            if legacy != current:
                scopes.append((legacy, "project"))
    names: list[str] = []
    if group_key:
        names.append(group_key)
    if ref is not None:
        from app import scope_groups

        bound = scope_groups.bound_group(ref.key)
        if bound and bound not in names:
            names.append(bound)
    for name in names:
        scopes.append((policy.group_user_id(name), "group"))
    return scopes, ref, None


def _write_scope(
    project: str | None,
    group: str | None = None,
) -> tuple[str, str | None, str, policy.ProjectRef | None, str | None]:
    """Write target. A project wins over a group so existing project writes stay put."""
    ref, error = policy.resolve_project(project)
    if error:
        return "global", None, "global", None, error
    if ref is not None:
        return policy.project_user_id(ref.key), ref.label, "project", ref, None
    group_key, group_error = policy.resolve_group(group)
    if group_error:
        return "global", None, "global", None, group_error
    if group_key is not None:
        return policy.group_user_id(group_key), group_key, "group", None, None
    return "global", None, "global", None, None


def _dedupe_user_ids(user_id: str, ref: policy.ProjectRef | None) -> list[str]:
    """User ids that should count as the same project for exact-text dedupe."""
    if ref is None or not ref.legacy_key:
        return [user_id]
    legacy = policy.project_user_id(ref.legacy_key)
    if legacy == user_id:
        return [user_id]
    return [user_id, legacy]


def _result_list(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, dict):
        results = payload.get("results", [])
    elif isinstance(payload, list):
        results = payload
    else:
        results = []
    return [item for item in results if isinstance(item, dict)]


def _annotation_fields(payload: Mapping[str, Any]) -> dict[str, Any]:
    extra: dict[str, Any] = {}
    for key in (
        "expiration_date",
        "supersedes",
        "superseded_by",
        "invalid_at",
        "valid_from",
        "valid_to",
        "last_accessed_at",
        "kind",
        "episode_id",
        "storage_tier",
        "provenance_writer",
        "provenance_method",
        "provenance_confidence",
        "provenance_ref",
        "provenance_scope",
        "document_path",
        "eval_verdict",
        "eval_score",
        "sensitivity",
        "pointer_missing",
        "staging",
        "staging_reason",
        "workflow_review",
        "workflow_review_at",
        "protected",
        "group",
        "injection_risk",
        "injection_score",
        "injection_model",
    ):
        value = payload.get(key)
        if value:
            extra[key] = value
    evidence = payload.get("evidence_ids")
    if isinstance(evidence, list):
        ids = [item.strip() for item in evidence if isinstance(item, str) and item.strip()]
        if ids:
            extra["evidence_ids"] = ids
    if policy.is_core(payload):
        extra["core"] = True
        extra["slot"] = policy.core_slot_of(payload)
    if payload.get("access_count") not in (None, ""):
        extra["access_count"] = payload.get("access_count")
    if payload.get("cite_count") not in (None, ""):
        extra["cite_count"] = payload.get("cite_count")
    if payload.get("reject_count") not in (None, ""):
        extra["reject_count"] = payload.get("reject_count")
    for key in ("used_count", "success_count", "fail_count"):
        if payload.get(key) not in (None, ""):
            extra[key] = payload.get(key)
    return extra


def _confidence_fields(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Search and brief explain a hit with `confidence` and, when known, `grounded_in`."""
    raw = payload.get("provenance_confidence")
    confidence: float | None
    if raw in (None, ""):
        confidence = None
    else:
        try:
            confidence = float(raw)
        except (TypeError, ValueError):
            confidence = None
    fields: dict[str, Any] = {"confidence": confidence}
    episode = payload.get("episode_id")
    if isinstance(episode, str) and episode.strip():
        fields["grounded_in"] = episode.strip()
    return fields


def _review_held(memory_id: str | None) -> bool:
    """Pending or rejected review rows. Ignored while AI_MEMORY_REVIEW_GATE is off."""
    if not REVIEW_GATE or not memory_id:
        return False
    from app import review_queue

    return review_queue.is_held(BACKUP_HISTORY_DB, memory_id)


def _skip_for_retrieval(
    payload: Mapping[str, Any],
    *,
    as_of: datetime | None = None,
    include_cold: bool = False,
    include_private: bool = False,
    include_staged: bool = False,
    memory_id: str | None = None,
) -> bool:
    """True when a point must not appear in search / brief / list / BM25.

    Private memories stay out unless the caller passed include_private. Brief
    never does. Cold memories stay out unless include_cold. Staged facts stay
    out unless include_staged. When AI_MEMORY_REVIEW_GATE is on, a pending or
    rejected review row stays out as well. memory_get does not use this filter.
    """
    if _is_hidden(payload, as_of=as_of):
        return True
    if policy.is_private(payload) and not include_private:
        return True
    if not include_staged and policy.is_staged(payload):
        return True
    if _review_held(memory_id):
        return True
    return (not include_cold) and policy.is_cold(payload)


def _public_item(item: dict[str, Any], scope: str) -> dict[str, Any]:
    metadata = item.get("metadata") or {}
    public = {
        "id": item.get("id"),
        "memory": item.get("memory") or item.get("data") or "",
        "score": item.get("score"),
        "scope": scope,
        "project": metadata.get("project"),
        "category": metadata.get("category"),
        "source": metadata.get("source"),
        "created_at": item.get("created_at"),
        "updated_at": item.get("updated_at"),
    }
    public.update(_annotation_fields(metadata))
    public.update(_annotation_fields(item))
    public.update(_confidence_fields(public))
    return public


def _public_item_if_active(
    item: dict[str, Any],
    scope: str,
    as_of: datetime | None = None,
    *,
    include_cold: bool = False,
    include_private: bool = False,
) -> dict[str, Any] | None:
    """Normalize a store result, dropping expired, superseded, cold, and private memories."""
    metadata = item.get("metadata") or {}
    point_id = item.get("id")
    if _skip_for_retrieval(
        item,
        as_of=as_of,
        include_cold=include_cold,
        include_private=include_private,
        memory_id=str(point_id) if point_id else None,
    ):
        return None
    if _skip_for_retrieval(
        metadata, as_of=as_of, include_cold=include_cold, include_private=include_private
    ):
        return None
    return _public_item(item, scope)


def _payload_text(payload: Mapping[str, Any]) -> str:
    for key in ("data", "memory", "text"):
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return value
    return ""


def _scope_of(payload: Mapping[str, Any]) -> str:
    user_id = str(payload.get("user_id") or "global")
    if user_id == "global":
        return "global"
    if user_id.startswith("group:"):
        return "group"
    return "project"


def _payload_item(
    point_id: str, score: float | None, payload: Mapping[str, Any], scope: str
) -> dict[str, Any]:
    item = {
        "id": point_id,
        "memory": _payload_text(payload),
        "score": None if score is None else round(float(score), 6),
        "scope": scope,
        "project": payload.get("project"),
        "category": payload.get("category"),
        "source": payload.get("source"),
        "created_at": payload.get("created_at"),
        "updated_at": payload.get("updated_at"),
        # Private: used by _reinforce; stripped in _finish before the client sees it.
        "_user_id": str(payload.get("user_id") or "global"),
        **_annotation_fields(payload),
        **_confidence_fields(payload),
    }
    tags = payload.get("tags")
    if isinstance(tags, list) and tags:
        item["tags"] = [str(tag) for tag in tags]
    return item


def _strip_private_fields(value: Any) -> Any:
    """Drop keys that start with '_' from nested tool payloads."""
    if isinstance(value, dict):
        for key in list(value):
            if isinstance(key, str) and key.startswith("_"):
                value.pop(key, None)
            else:
                _strip_private_fields(value[key])
    elif isinstance(value, list):
        for item in value:
            _strip_private_fields(item)
    return value


def _dedupe(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    by_id: dict[str, dict[str, Any]] = {}
    for item in items:
        key = str(item.get("id") or item.get("memory"))
        previous = by_id.get(key)
        if previous is None or float(item.get("score") or 0) > float(previous.get("score") or 0):
            by_id[key] = item
    return list(by_id.values())


def _dedupe_by_text(items: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """Drop paraphrase duplicates that share the exact same text."""
    seen: set[str] = set()
    ordered: list[dict[str, Any]] = []
    for item in items:
        key = _norm_text(item.get("memory") or "")
        if key:
            if key in seen:
                continue
            seen.add(key)
        ordered.append(item)
    return ordered


def _elapsed_ms(started: float) -> float:
    return round((time.perf_counter() - started) * 1000.0, 1)


def _log_error(value: Any) -> str:
    """One-line form of a tool error. Codes are ours; truncate against surprises."""
    text = " ".join(str(value or "").split())
    return text[:200]


def _acquire_write_lock(scope: str) -> bool:
    """Take the mutation lock, logging a slow or failed wait.

    Without this a blocked writer and a busy response look identical to an
    ordinary failure in the log. `scope` is the caller's function name.
    """
    started = time.monotonic()
    acquired = WRITE_LOCK.acquire(timeout=WRITE_LOCK_TIMEOUT)
    waited = round(time.monotonic() - started, 2)
    if not acquired:
        logger.warning(
            "write lock timeout scope=%s waited=%ss limit=%ss",
            scope,
            waited,
            WRITE_LOCK_TIMEOUT,
        )
    elif waited >= WRITE_LOCK_WARN_S:
        logger.warning("write lock slow scope=%s waited=%ss", scope, waited)
    return acquired


def _finish(payload: dict[str, Any], started: float, label: str) -> dict[str, Any]:
    payload["elapsed_ms"] = _elapsed_ms(started)
    _strip_private_fields(payload)
    try:
        ACTIVITY.record(label, payload)
    except Exception:
        logger.debug("activity record failed", exc_info=True)
    error = "" if payload.get("ok") else _log_error(payload.get("error"))
    logger.info(
        "%s ok=%s count=%s elapsed_ms=%s%s",
        label,
        payload.get("ok"),
        payload.get("count"),
        payload.get("elapsed_ms"),
        f" error={error}" if error else "",
    )
    return payload


def _internal_error(started: float, label: str) -> dict[str, Any]:
    """Log diagnostics server-side without exposing provider details to MCP clients."""
    logger.exception("%s failed", label)
    return _finish({"ok": False, "error": "internal error; see service logs"}, started, label)


def _bounded_int(value: Any, *, default: int, minimum: int, maximum: int) -> int | None:
    """Coerce a tool argument, returning None when it is not an integer."""
    if value is None:
        return default
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return max(minimum, min(number, maximum))


# Retrieval responses budget the memory text. Out of range is an error, not a clamp.
MAX_TOKENS_DEFAULT = 1000
MAX_TOKENS_CAP = 1200


def _parse_max_tokens(value: Any) -> tuple[int | None, str | None]:
    """Accept a search/brief text budget. None uses the default."""
    if value is None:
        return MAX_TOKENS_DEFAULT, None
    if isinstance(value, bool) or not isinstance(value, int):
        return None, f"max_tokens must be an integer between 1 and {MAX_TOKENS_CAP}"
    if value < 1 or value > MAX_TOKENS_CAP:
        return None, f"max_tokens must be an integer between 1 and {MAX_TOKENS_CAP}"
    return value, None


def _text_tokens(total_chars: int) -> int:
    """Same estimate as eval injection_tokens: character count floor-divided by 4."""
    return total_chars // 4


def _tokenize(text: str) -> list[str]:
    return _base_tokenize(text, cjk_unigram=BM25_CJK_UNIGRAM)


class _HybridIndexCache:
    """Per-scope BM25 indexes over Qdrant payloads.

    Index objects are immutable and swapped by reference, so a rebuild never blocks a
    running query and writes update the owning scope incrementally (no full re-scroll).
    """

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._ttl = _env_float("AI_MEMORY_HYBRID_TTL", 60.0)
        self._docs: dict[str, dict[str, tuple[str, ...]]] = {}
        self._indexes: dict[str, _BM25Index] = {}
        self._built_at: dict[str, float] = {}
        self._accessed_at: dict[str, float] = {}
        self._owner: dict[str, str] = {}
        self._building: set[str] = set()
        self._dirty: set[str] = set()
        self._rebuilds = 0

    def _drop_scope_locked(self, user_id: str) -> None:
        docs = self._docs.pop(user_id, {})
        self._indexes.pop(user_id, None)
        self._built_at.pop(user_id, None)
        self._accessed_at.pop(user_id, None)
        self._dirty.discard(user_id)
        for point_id in docs:
            if self._owner.get(point_id) == user_id:
                self._owner.pop(point_id, None)

    def _evict_locked(self, exclude: str) -> None:
        """Bound cache memory without evicting a scope currently rebuilding."""
        while len(self._indexes) >= HYBRID_MAX_SCOPES:
            candidates = [
                user_id
                for user_id in self._indexes
                if user_id != exclude and user_id not in self._building
            ]
            if not candidates:
                return
            oldest = min(candidates, key=lambda user_id: self._accessed_at.get(user_id, 0.0))
            self._drop_scope_locked(oldest)

    # --- build ---

    def _scroll_scope(self, user_id: str) -> list[tuple[str, str]]:
        if QDRANT_CLIENT is None:
            return []
        scroll_filter = models.Filter(
            must=[models.FieldCondition(key="user_id", match=models.MatchValue(value=user_id))]
        )
        rows: list[tuple[str, str]] = []
        offset = None
        while True:
            points, offset = QDRANT_CLIENT.scroll(
                collection_name=COLLECTION,
                scroll_filter=scroll_filter,
                limit=256,
                offset=offset,
                with_payload=True,
                with_vectors=False,
            )
            for point in points:
                payload = point.payload or {}
                if _skip_for_retrieval(payload, memory_id=str(point.id)):
                    continue
                text = _payload_text(payload)
                if text:
                    rows.append((str(point.id), text))
            if offset is None:
                break
        return rows

    def _build(self, user_id: str) -> _BM25Index | None:
        with self._lock:
            if user_id in self._building:
                # Someone else is rebuilding: serve the previous snapshot, do not block.
                return self._indexes.get(user_id)
            cached = self._indexes.get(user_id)
            built = self._built_at.get(user_id)
            if built is not None and (time.monotonic() - built) <= self._ttl:
                self._accessed_at[user_id] = time.monotonic()
                return cached
            if user_id not in self._indexes:
                self._evict_locked(user_id)
            self._building.add(user_id)
        try:
            rows = self._scroll_scope(user_id)
            docs = {point_id: tuple(_tokenize(text)) for point_id, text in rows}
            index = _BM25Index(docs)
            with self._lock:
                # Remove deleted IDs from the ownership map before publishing the new
                # snapshot; otherwise repeated rebuilds retain stale cache entries.
                previous = self._docs.get(user_id, {})
                for point_id in previous.keys() - docs.keys():
                    if self._owner.get(point_id) == user_id:
                        self._owner.pop(point_id, None)
                self._docs[user_id] = docs
                self._indexes[user_id] = index
                self._accessed_at[user_id] = time.monotonic()
                self._rebuilds += 1
                for point_id in docs:
                    self._owner[point_id] = user_id
                if user_id in self._dirty:
                    # A write landed mid-build: the snapshot may be stale, so force the
                    # next query to rebuild instead of trusting it for a full TTL.
                    self._dirty.discard(user_id)
                    self._built_at.pop(user_id, None)
                else:
                    self._built_at[user_id] = time.monotonic()
        except Exception:
            logger.exception("hybrid index build failed for scope %s", user_id)
            with self._lock:
                # Back off for half a TTL instead of hammering a failing store.
                self._built_at[user_id] = time.monotonic() - self._ttl / 2
            return self._indexes.get(user_id)
        finally:
            with self._lock:
                self._building.discard(user_id)
        logger.info("hybrid index built: scope=%s docs=%d", user_id, len(docs))
        return index

    # --- reads ---

    def is_fresh(self, user_id: str) -> bool:
        """True when index_for can return without scrolling this scope."""
        with self._lock:
            if user_id in self._building:
                return True
            built = self._built_at.get(user_id)
            return (
                built is not None
                and user_id in self._indexes
                and (time.monotonic() - built) <= self._ttl
            )

    def index_for(self, user_id: str) -> _BM25Index | None:
        if not HYBRID_ENABLED or QDRANT_CLIENT is None:
            return None
        return self._build(user_id)

    def stats(self) -> dict[str, Any]:
        with self._lock:
            now = time.monotonic()
            return {
                "scopes": len(self._indexes),
                "docs": sum(len(docs) for docs in self._docs.values()),
                "max_scopes": HYBRID_MAX_SCOPES,
                "rebuilds": self._rebuilds,
                "ages_s": {scope: round(now - built, 1) for scope, built in self._built_at.items()},
            }

    # --- writes ---

    def upsert(self, user_id: str, point_id: str, text: str) -> None:
        if not HYBRID_ENABLED or QDRANT_CLIENT is None or not point_id:
            return
        tokens = tuple(_tokenize(text or ""))
        with self._lock:
            self._owner[point_id] = user_id
            if user_id in self._building:
                # Mid-rebuild: mark dirty so the build finishes stale and retries.
                self._dirty.add(user_id)
                self._built_at.pop(user_id, None)
                return
            docs = self._docs.get(user_id)
            index = self._indexes.get(user_id)
            if docs is None or index is None:
                # Not indexed yet: force a fresh build on next query.
                self._built_at.pop(user_id, None)
                return
            previous = docs.get(point_id)
            if previous == tokens:
                self._accessed_at[user_id] = time.monotonic()
                return
            docs[point_id] = tokens
            self._indexes[user_id] = index.with_upsert(point_id, tokens)
            self._built_at[user_id] = time.monotonic()
            self._accessed_at[user_id] = time.monotonic()

    def touch(self, point_id: str, text: str) -> None:
        """Apply an update whose owning scope is unknown to the caller."""
        with self._lock:
            user_id = self._owner.get(point_id)
        if user_id is None:
            # Not in a built index. Clearing every scope TTL would force unrelated
            # projects to rescan on the next search; the next rebuild of this
            # point's scope reads the new text from Qdrant.
            return
        self.upsert(user_id, point_id, text)

    def remove(self, point_id: str) -> None:
        with self._lock:
            user_id = self._owner.pop(point_id, None)
            if user_id is None:
                # Unknown point: cheapest safe move is a lazy rebuild on next query.
                if self._indexes:
                    self._built_at.clear()
                return
            docs = self._docs.get(user_id)
            index = self._indexes.get(user_id)
            if docs is None or index is None:
                self._built_at.pop(user_id, None)
                return
            if user_id in self._building:
                self._dirty.add(user_id)
                self._built_at.pop(user_id, None)
                return
            if point_id not in docs:
                return
            docs.pop(point_id, None)
            self._indexes[user_id] = index.with_remove(point_id)
            self._built_at[user_id] = time.monotonic()
            self._accessed_at[user_id] = time.monotonic()

    def invalidate(self) -> None:
        with self._lock:
            self._built_at.clear()

    def invalidate_scope(self, user_id: str) -> None:
        with self._lock:
            self._built_at.pop(user_id, None)


HYBRID_CACHE = _HybridIndexCache()


# --- Dense retrieval ---


def _embed_query(text: str) -> list[float] | None:
    """Embed once and reuse the vector for the same model, width, and text."""
    key = embed_cache_lib.cache_key(EMBED_MODEL, EMBED_DIMS, text)
    cached = EMBED_CACHE.get(key)
    if cached is not None:
        return cached
    try:
        vector = memory.embedding_model.embed(text, "search")
    except Exception:
        logger.exception("query embedding failed")
        return None
    if vector is None:
        return None
    if not isinstance(vector, list):
        try:
            vector = [float(value) for value in vector]
        except (TypeError, ValueError):
            return None
    if not vector:
        return None
    EMBED_CACHE.put(key, vector)
    return vector


def _user_filter(user_ids: Sequence[str]) -> models.FieldCondition:
    if len(user_ids) == 1:
        return models.FieldCondition(key="user_id", match=models.MatchValue(value=user_ids[0]))
    return models.FieldCondition(key="user_id", match=models.MatchAny(any=list(user_ids)))


def _text_match_filter(text: str) -> models.Filter:
    """Nested so the hash OR stays mandatory on Qdrant versions that treat a
    top-level `should` as optional whenever `must` is also set."""
    digest = _text_digest(text)
    # Exact-text payload fingerprint kept compatible with stored filters.
    # nosemgrep: ai-memory-weak-hash
    raw_hash = hashlib.md5(text.encode("utf-8")).hexdigest()
    return models.Filter(
        should=[
            models.FieldCondition(key="norm_hash", match=models.MatchValue(value=digest)),
            models.FieldCondition(key="hash", match=models.MatchValue(value=raw_hash)),
        ]
    )


_POINT_ID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)


def usable_point_id(memory_id: Any) -> bool:
    """Qdrant only accepts unsigned ints and UUIDs.

    One bad id rejects the whole `retrieve` call with a 400, which used to turn a
    single junk queue row into twenty tracebacks and an empty page. Filter here.
    """
    text = str(memory_id or "").strip()
    if not text:
        return False
    return bool(_POINT_ID_RE.match(text)) or text.isdigit()


def _load_point(memory_id: str) -> Any | None:
    if QDRANT_CLIENT is None or not memory_id:
        return None
    try:
        points = QDRANT_CLIENT.retrieve(
            collection_name=COLLECTION,
            ids=[memory_id],
            with_payload=True,
            with_vectors=False,
        )
    except Exception:
        logger.exception("point retrieve failed for %s", memory_id)
        return None
    return points[0] if points else None


def _load_points(memory_ids: Sequence[str]) -> dict[str, Any]:
    """Batch retrieve payloads; one round trip per 128 ids.

    Qdrant rejects the whole call when a single id cannot be parsed (400), so a
    failed batch is retried one by one: the unreadable id is dropped, the rest of
    the page still gets its text.
    """
    if QDRANT_CLIENT is None or not memory_ids:
        return {}
    found: dict[str, Any] = {}
    ids = [str(memory_id) for memory_id in memory_ids if memory_id]
    for start in range(0, len(ids), 128):
        batch = ids[start : start + 128]
        try:
            points = QDRANT_CLIENT.retrieve(
                collection_name=COLLECTION,
                ids=batch,
                with_payload=True,
                with_vectors=False,
            )
        except Exception:
            logger.warning(
                "batch point retrieve failed for %d ids, retrying one by one", len(batch)
            )
            for single in batch:
                try:
                    points = QDRANT_CLIENT.retrieve(
                        collection_name=COLLECTION,
                        ids=[single],
                        with_payload=True,
                        with_vectors=False,
                    )
                except Exception:
                    logger.warning("skipping point id %s: Qdrant cannot parse it", single)
                    continue
                for point in points:
                    found[str(point.id)] = point
            continue
        for point in points:
            found[str(point.id)] = point
    return found


def _uuid_prefix(memory_id: Any) -> str | None:
    """Normalized hex prefix of a UUID-shaped id, or None when not prefix-shaped.

    Requires 4–31 hex chars (a full UUID is 32 without dashes) and at least one
    a–f letter so purely numeric ids stay on the integer-id path.
    """
    prefix = str(memory_id or "").strip().lower().replace("-", "")
    if len(prefix) < 4 or len(prefix) >= 32:
        return None
    if not all(c in "0123456789abcdef" for c in prefix):
        return None
    if not any(c in "abcdef" for c in prefix):
        return None
    return prefix


def is_uuid_prefix(memory_id: Any) -> bool:
    return _uuid_prefix(memory_id) is not None


def resolve_id_prefix(memory_id: str, cap: int = 8) -> tuple[str | None, list[str]]:
    """Resolve a short UUID prefix to the unique full point id.

    Cross-references inside memory bodies sometimes cite an 8-char id prefix
    (e.g. ``06a18bae``). Qdrant only accepts full UUIDs / unsigned ints, so scan
    the collection for ids whose normalized form starts with the prefix.

    Returns ``(full_id, candidates)``: ``full_id`` is set only when exactly one
    point matches; ``candidates`` lists up to ``cap`` matching full ids so the
    caller can report ambiguity. Only hex UUID prefixes participate — integer
    ids are already usable and never reach this path.
    """
    if QDRANT_CLIENT is None:
        return None, []
    prefix = _uuid_prefix(memory_id)
    if prefix is None:
        return None, []
    matches: list[str] = []
    offset = None
    while True:
        points, offset = QDRANT_CLIENT.scroll(
            collection_name=COLLECTION,
            limit=256,
            offset=offset,
            with_payload=False,
            with_vectors=False,
        )
        for point in points:
            pid = str(point.id)
            if pid.lower().replace("-", "").startswith(prefix):
                matches.append(pid)
                if len(matches) >= cap:
                    return None, matches
        if offset is None:
            break
    if len(matches) == 1:
        return matches[0], matches
    return None, matches


def _payload_identity(payload: Mapping[str, Any]) -> str:
    norm_hash = payload.get("norm_hash")
    if isinstance(norm_hash, str) and norm_hash:
        return f"n:{norm_hash}"
    text = _payload_text(payload)
    if text:
        return f"t:{_text_digest(text)}"
    raw_hash = payload.get("hash")
    if isinstance(raw_hash, str) and raw_hash:
        return f"h:{raw_hash}"
    return ""


def _scroll_collection() -> list[Any]:
    if QDRANT_CLIENT is None:
        return []
    rows: list[Any] = []
    offset = None
    while True:
        points, offset = QDRANT_CLIENT.scroll(
            collection_name=COLLECTION,
            limit=256,
            offset=offset,
            with_payload=True,
            with_vectors=False,
        )
        rows.extend(points)
        if offset is None:
            return rows


def _scroll_user(user_id: str) -> list[Any]:
    if QDRANT_CLIENT is None:
        return []
    scroll_filter = models.Filter(
        must=[models.FieldCondition(key="user_id", match=models.MatchValue(value=user_id))]
    )
    rows: list[Any] = []
    offset = None
    while True:
        points, offset = QDRANT_CLIENT.scroll(
            collection_name=COLLECTION,
            scroll_filter=scroll_filter,
            limit=256,
            offset=offset,
            with_payload=True,
            with_vectors=False,
        )
        rows.extend(points)
        if offset is None:
            return rows


def _optional_category(category: str | None) -> tuple[str | None, str | None]:
    if not category or not str(category).strip():
        return None, None
    wanted = str(category).strip().lower()
    if wanted not in policy.CATEGORIES:
        allowed = ", ".join(sorted(policy.CATEGORIES))
        return None, f"category must be one of: {allowed}"
    return wanted, None


MAX_TAGS = 12
MAX_TAG_CHARS = 32


def _optional_tags(tags: Any) -> tuple[list[str] | None, str | None]:
    """Normalize `tags` to lowercase, de-duplicated, order-preserving; None means no filter.

    A single string is accepted as a one-element list so CLI/MCP callers cannot
    accidentally iterate characters.
    """
    if tags is None:
        return None, None
    if isinstance(tags, str):
        tags = [tags]
    if not isinstance(tags, (list, tuple)):
        return None, "tags must be a list of strings"
    clean: list[str] = []
    for raw in tags:
        if not isinstance(raw, str):
            return None, "tags must be a list of strings"
        tag = raw.strip().lower()
        if not tag:
            continue
        if len(tag) > MAX_TAG_CHARS:
            return None, f"tag too long (max {MAX_TAG_CHARS} chars)"
        if tag not in clean:
            clean.append(tag)
    if len(clean) > MAX_TAGS:
        return None, f"too many tags (max {MAX_TAGS})"
    return (clean or None), None


def _item_tags(item: Mapping[str, Any]) -> list[str]:
    raw = item.get("tags")
    return [str(tag) for tag in raw] if isinstance(raw, list) else []


def _filter_category(items: Sequence[dict[str, Any]], category: str | None) -> list[dict[str, Any]]:
    if not category:
        return list(items)
    return [item for item in items if item.get("category") == category]


def _rescore(item: dict[str, Any], key: str) -> None:
    """Step 5: blend access × quality × cite with optional learned weights."""
    if item.get(key) is None:
        return
    base = float(item[key])
    if QUIET_READ.get():
        item["access_factor"] = 1.0
        item["quality_factor"] = 1.0
        item["cite_factor"] = 1.0
        item[key] = round(base, 6)
        return
    stamp = _parse_ts(
        item.get("last_accessed_at") or item.get("updated_at") or item.get("created_at")
    )
    access = policy.access_factor(stamp, half_life_days=ACCESS_HALF_LIFE)
    quality = policy.quality_factor(item)
    cite = rerank_lib.cite_factor(item)
    item["access_factor"] = round(access, 3)
    item["quality_factor"] = round(quality, 3)
    item["cite_factor"] = round(cite, 3)
    # _payload_item stores user_id as the private _user_id field; item.get("user_id")
    # would be None and collapse every scope into the "global" bucket.
    weights = RERANK.bucket_weights(
        item.get("_user_id") or item.get("user_id"), item.get("category")
    )
    if weights is None:
        weights = RERANK.weights
    item[key] = round(
        rerank_lib.blend(
            base,
            access=access,
            quality=quality,
            cite=cite,
            weights=weights,
        ),
        6,
    )


def _invalidate_brief_cache() -> None:
    global _BRIEF_CACHE_EPOCH
    with _BRIEF_CACHE_LOCK:
        _BRIEF_CACHE.clear()
        _BRIEF_CACHE_EPOCH += 1


def cache_epoch() -> int:
    """Generation counter bumped by every memory mutation that invalidates briefs."""
    with _BRIEF_CACHE_LOCK:
        return _BRIEF_CACHE_EPOCH


def _reinforce(items: Sequence[dict[str, Any]]) -> None:
    """Remember that these hits were returned. Failure does not affect the response."""
    if QUIET_READ.get() or QDRANT_CLIENT is None or not items:
        return
    now = datetime.now(UTC).isoformat()
    prepared: list[tuple[dict[str, Any], str, int, str, str]] = []
    for item in items:
        point_id = item.get("id")
        if not point_id:
            continue
        try:
            count = int(item.get("access_count") or 0) + 1
        except (TypeError, ValueError):
            count = 1
        text = str(item.get("memory") or "")
        user_id = str(item.get("_user_id") or item.get("user_id") or "")
        if not user_id:
            point = _load_point(str(point_id))
            if point is not None:
                user_id = str((point.payload or {}).get("user_id") or "global")
                if not text:
                    text = _payload_text(point.payload or {})
        prepared.append((item, str(point_id), count, text, user_id))

    if not prepared:
        return
    try:
        operations = [
            models.SetPayloadOperation(
                set_payload=models.SetPayload(
                    payload={
                        "last_accessed_at": now,
                        "access_count": count,
                        "storage_tier": policy.STORAGE_HOT,
                    },
                    points=[point_id],
                )
            )
            for _item, point_id, count, _text, _user_id in prepared
        ]
        if hasattr(QDRANT_CLIENT, "batch_update_points"):
            # Access stamps are best-effort. Do not add a write acknowledgement
            # to search latency; a later read may still see the previous count.
            QDRANT_CLIENT.batch_update_points(
                collection_name=COLLECTION,
                update_operations=operations,
                wait=False,
            )
        else:
            for _item, point_id, count, _text, _user_id in prepared:
                QDRANT_CLIENT.set_payload(
                    collection_name=COLLECTION,
                    payload={
                        "last_accessed_at": now,
                        "access_count": count,
                        "storage_tier": policy.STORAGE_HOT,
                    },
                    points=[point_id],
                    wait=False,
                )
    except Exception:
        logger.debug("batched access stamp failed; falling back", exc_info=True)
        for _item, point_id, count, _text, _user_id in prepared:
            try:
                QDRANT_CLIENT.set_payload(
                    collection_name=COLLECTION,
                    payload={
                        "last_accessed_at": now,
                        "access_count": count,
                        "storage_tier": policy.STORAGE_HOT,
                    },
                    points=[point_id],
                    wait=False,
                )
            except Exception:
                logger.debug("access stamp failed for %s", point_id, exc_info=True)

    for item, point_id, count, text, user_id in prepared:
        if text and user_id:
            HYBRID_CACHE.upsert(user_id, point_id, text)
        item["storage_tier"] = policy.STORAGE_HOT
        item["access_count"] = count
        item["last_accessed_at"] = now


def retrieval_switches() -> dict[str, Any]:
    """Snapshot the live retrieval-path switches for evaluation reports."""
    return {
        "query_rewrite": bool(QUERY_REWRITE),
        "query_rewrite_mode": str(QUERY_REWRITE_MODE),
        "onnx_rerank": bool(ONNX_RERANK),
        "rerank_provider": str(RERANK_PROVIDER),
    }


def _llm_summary(
    prompt: str,
    system: str | None = None,
    *,
    task: str = "",
    options: Mapping[str, Any] | None = None,
) -> str:
    messages = [
        {"role": "system", "content": system or summary_lib.SYSTEM_PROMPT},
        {"role": "user", "content": prompt},
    ]
    if task:
        from app import small_llm

        routed = small_llm.maybe_generate(messages, task=task)
        if routed is not None:
            return routed
    from app import llm_observe

    return llm_observe.invoke(
        memory.llm,
        messages,
        task=task or "unknown",
        options=options,
    )


def _enqueue_distill(user_id: str, memory_id: str) -> None:
    """Best-effort enqueue. A Redis blip must not fail an already-committed add."""
    try:
        if not _DISTILL_QUEUE.put(user_id, memory_id):
            logger.info("distill queue is full; idle backfill will retry")
    except Exception:
        logger.warning("distill enqueue failed; idle backfill will retry", exc_info=True)


def _next_slot(now: datetime) -> datetime:
    """Next local AI_MEMORY_BACKUP_AT occurrence after `now`."""
    return now + timedelta(seconds=backup_lib.seconds_until_local_at(now, *BACKUP_AT))


def _last_backup_at() -> datetime | None:
    recorded = backup_lib.last_success(BACKUP_STATE)
    if recorded is not None:
        return recorded
    # Before the state file existed, the newest local archive is the best evidence.
    return backup_lib.newest_archive_time(Path(BACKUP.directory))


def next_backup_action(
    now: datetime,
    last_ok: datetime | None,
    slot: datetime,
    skipped_for_load: bool,
) -> str:
    """first | overdue | daily | catch-up | idle.

    `overdue` wins over everything: 48 hours without a backup is not negotiable.
    `daily` wins over `catch-up` so the scheduled run never waits on the load probe.
    """
    if last_ok is None:
        return "first"
    age = (now - last_ok).total_seconds()
    if age >= BACKUP_OVERDUE_AFTER:
        return "overdue"
    if now >= slot:
        return "daily"
    if age >= BACKUP_CATCH_UP_AFTER and not skipped_for_load:
        return "catch-up"
    return "idle"
