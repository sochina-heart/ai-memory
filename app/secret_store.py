"""Encrypted configuration profiles.

Each kind can grow new rows without a schema change. `llm` and `embedding`
are meant to have several rows; the selected row is the one the process uses
after a restart. The wrapping key stays in the environment or in
`data/secrets.key`. SQLite stores ciphertext only. A new store uses
X25519 + AES-256-GCM-SIV; an existing store stays on SM4 until switched.
"""

from __future__ import annotations

import fcntl
import json
import logging
import math
import os
import re
import secrets
import sqlite3
import threading
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from app import cipher_suite, document_parser, gm_cipher, policy

logger = logging.getLogger("ai-memory-mcp")

ROOT = Path(__file__).resolve().parent.parent
_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_KIND = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
_CACHE_BACKEND_CHOICES = ("memory", "redis", "garnet", "sqlite")
_QUEUE_BACKEND_CHOICES = ("memory", "redis", "nats", "sqlite")
_CACHE_BACKENDS = frozenset(_CACHE_BACKEND_CHOICES)
_QUEUE_BACKENDS = frozenset(_QUEUE_BACKEND_CHOICES)
_URL_BACKENDS = frozenset({"redis", "garnet", "nats"})
# 表单里代表「密码不显示」的占位，保存和测试连接时用它还原真实密码
URL_MASK = "***"


class SecretError(Exception):
    """A profile could not be saved or opened. The message names no secret."""


@dataclass(frozen=True)
class FieldSpec:
    name: str
    label: str
    env: str = ""
    input: str = "text"
    providers: tuple[str, ...] = ()
    optional: bool = False
    choices: tuple[str, ...] = ()
    # Bounds for `float` and bounded `int` inputs. None keeps the old behaviour.
    low: float | None = None
    high: float | None = None
    # Section heading in the settings dialog. Empty means "no grouping", so kinds
    # that never set it keep rendering as one flat form.
    group: str = ""
    # Kept in the saved row and exported to the process, but not shown as an input.
    hidden: bool = False
    # Shown in the dialog, and saved back as-is. The server writes the value.
    readonly: bool = False


@dataclass(frozen=True)
class KindSpec:
    kind: str
    label: str
    multiple: bool
    required: bool
    public: tuple[FieldSpec, ...]
    secret: tuple[FieldSpec, ...]
    deprecated: bool = False
    retired: bool = False


def _field(name: str, label: str, env: str = "") -> FieldSpec:
    return FieldSpec(name, label, env)


KINDS: dict[str, KindSpec] = {
    "llm": KindSpec(
        "llm",
        "语言模型",
        True,
        True,
        (
            _field("model", "模型", "AI_MEMORY_LLM_MODEL"),
            _field("base_url", "接口地址", "AI_MEMORY_BASE_URL"),
            FieldSpec("eval_generate", "测评造题", input="bool", optional=True),
        ),
        (_field("api_key", "密钥", "AI_MEMORY_API_KEY"),),
    ),
    "rerank": KindSpec(
        "rerank",
        "重排",
        True,
        False,
        (
            FieldSpec("model", "模型", "AI_MEMORY_RERANK_MODEL", optional=True),
            FieldSpec("base_url", "接口地址", "AI_MEMORY_RERANK_BASE_URL", optional=True),
        ),
        (FieldSpec("api_key", "密钥", "AI_MEMORY_RERANK_API_KEY", optional=True),),
    ),
    "small_llm": KindSpec(
        "small_llm",
        "本地小模型",
        True,
        False,
        (
            FieldSpec(
                "provider",
                "提供方",
                "AI_MEMORY_SMALL_LLM_PROVIDER",
                choices=("openai", "onnx"),
                optional=True,
            ),
            FieldSpec("model", "模型", "AI_MEMORY_SMALL_LLM_MODEL", optional=True),
            FieldSpec(
                "base_url",
                "接口地址",
                "AI_MEMORY_SMALL_LLM_BASE_URL",
                optional=True,
            ),
            FieldSpec(
                "model_dir",
                "ONNX 模型目录",
                "AI_MEMORY_SMALL_LLM_DIR",
                optional=True,
            ),
            FieldSpec(
                "chat_format",
                "聊天格式",
                "AI_MEMORY_SMALL_LLM_CHAT_FORMAT",
                choices=("auto", "chatml", "plain"),
                optional=True,
            ),
        ),
        (FieldSpec("api_key", "密钥", "AI_MEMORY_SMALL_LLM_API_KEY", optional=True),),
    ),
    "embedding": KindSpec(
        "embedding",
        "嵌入",
        True,
        True,
        (
            _field("model", "模型", "AI_MEMORY_EMBED_MODEL"),
            _field("base_url", "接口地址", "AI_MEMORY_EMBED_BASE_URL"),
            _field("dims", "向量维度", "AI_MEMORY_EMBED_DIMS"),
        ),
        (_field("api_key", "密钥", "AI_MEMORY_EMBED_API_KEY"),),
    ),
    "qdrant": KindSpec(
        "qdrant",
        "Qdrant",
        False,
        True,
        (
            _field("host", "主机", "AI_MEMORY_QDRANT_HOST"),
            FieldSpec("port", "端口", "AI_MEMORY_QDRANT_PORT", input="int"),
            FieldSpec(
                "grpc_port", "gRPC 端口", "AI_MEMORY_QDRANT_GRPC_PORT", input="int", optional=True
            ),
            FieldSpec("https", "HTTPS", "AI_MEMORY_QDRANT_HTTPS", input="bool", optional=True),
            FieldSpec("ca", "CA 证书路径", "AI_MEMORY_QDRANT_CA", optional=True),
            FieldSpec(
                "prefer_grpc",
                "优先 gRPC",
                "AI_MEMORY_QDRANT_PREFER_GRPC",
                input="bool",
                optional=True,
            ),
            FieldSpec(
                "tls_verify_hostname",
                "校验证书主机名",
                "AI_MEMORY_QDRANT_TLS_VERIFY_HOSTNAME",
                input="bool",
                optional=True,
            ),
            _field("collection", "集合", "AI_MEMORY_COLLECTION"),
        ),
        (_field("api_key", "密钥", "AI_MEMORY_QDRANT_API_KEY"),),
    ),
    "neo4j": KindSpec(
        "neo4j",
        "Neo4j 投影（已弃用）",
        False,
        False,
        (
            FieldSpec("uri", "连接串", "AI_MEMORY_NEO4J_URI", optional=True),
            FieldSpec("user", "用户", "AI_MEMORY_NEO4J_USER", optional=True),
            FieldSpec("database", "数据库", "AI_MEMORY_NEO4J_DATABASE", optional=True),
        ),
        (FieldSpec("password", "密码", "AI_MEMORY_NEO4J_PASSWORD", optional=True),),
        deprecated=True,
        retired=True,
    ),
    "graphiti": KindSpec(
        "graphiti",
        "Graphiti",
        False,
        False,
        (
            FieldSpec("uri", "连接串", "AI_MEMORY_GRAPHITI_URI", optional=True),
            FieldSpec("user", "用户", "AI_MEMORY_GRAPHITI_USER", optional=True),
            FieldSpec("database", "数据库", "AI_MEMORY_GRAPHITI_DATABASE", optional=True),
            FieldSpec("backup_host", "备份主机", "AI_MEMORY_GRAPHITI_BACKUP_HOST", optional=True),
            FieldSpec(
                "backup_port",
                "备份 SSH 端口",
                "AI_MEMORY_GRAPHITI_BACKUP_PORT",
                input="int",
                low=1,
                high=65535,
                optional=True,
            ),
            FieldSpec(
                "backup_user", "备份 SSH 用户", "AI_MEMORY_GRAPHITI_BACKUP_USER", optional=True
            ),
            FieldSpec(
                "backup_key",
                "备份 SSH 私钥路径",
                "AI_MEMORY_GRAPHITI_BACKUP_KEY",
                optional=True,
            ),
            FieldSpec(
                "backup_root", "远端备份目录", "AI_MEMORY_GRAPHITI_BACKUP_ROOT", optional=True
            ),
            FieldSpec(
                "restore_root",
                "远端恢复暂存目录",
                "AI_MEMORY_GRAPHITI_RESTORE_ROOT",
                optional=True,
            ),
            FieldSpec(
                "restore_home",
                "隔离恢复实例目录",
                "AI_MEMORY_GRAPHITI_RESTORE_HOME",
                optional=True,
            ),
        ),
        (FieldSpec("password", "密码", "AI_MEMORY_GRAPHITI_PASSWORD", optional=True),),
    ),
    "redis": KindSpec(
        "redis",
        "Redis",
        False,
        False,
        (),
        (_field("url", "地址", "AI_MEMORY_REDIS_URL"),),
    ),
    "garnet": KindSpec(
        "garnet",
        "Garnet",
        False,
        False,
        (),
        (_field("url", "地址", "AI_MEMORY_GARNET_URL"),),
    ),
    "nats": KindSpec(
        "nats",
        "NATS",
        False,
        False,
        (),
        (_field("url", "地址", "AI_MEMORY_NATS_URL"),),
    ),
    "backup": KindSpec(
        "backup",
        "备份密钥",
        False,
        False,
        (),
        (_field("key", "密钥", "AI_MEMORY_BACKUP_KEY"),),
    ),
    "s3": KindSpec(
        "s3",
        "对象存储",
        False,
        False,
        (),
        (
            _field("access_key", "访问键", "AI_MEMORY_S3_ACCESS_KEY"),
            _field("secret_key", "私密键", "AI_MEMORY_S3_SECRET_KEY"),
        ),
    ),
    "ftp": KindSpec(
        "ftp",
        "FTP",
        False,
        False,
        (),
        (
            _field("user", "用户", "AI_MEMORY_FTP_USER"),
            _field("password", "密码", "AI_MEMORY_FTP_PASSWORD"),
        ),
    ),
    "webdav": KindSpec(
        "webdav",
        "WebDAV",
        False,
        False,
        (),
        (
            _field("user", "用户", "AI_MEMORY_WEBDAV_USER"),
            _field("password", "密码", "AI_MEMORY_WEBDAV_PASSWORD"),
        ),
    ),
    "storage": KindSpec(
        "storage",
        "对象存储",
        True,
        False,
        (
            FieldSpec("provider", "实现"),
            FieldSpec("secondary", "从副本", input="bool", optional=True),
            FieldSpec("https", "HTTPS", input="bool", optional=True),
            FieldSpec("endpoint", "端点", providers=("s3", "oss", "minio")),
            FieldSpec("bucket", "桶", providers=("s3", "oss", "minio")),
            FieldSpec("region", "区域", providers=("s3", "oss", "minio"), optional=True),
            FieldSpec("prefix", "前缀", providers=("s3", "oss", "minio"), optional=True),
            FieldSpec(
                "path_style",
                "路径风格",
                input="bool",
                providers=("s3", "oss", "minio"),
                optional=True,
            ),
            FieldSpec("host", "主机", providers=("ftp",)),
            FieldSpec("port", "端口", input="int", providers=("ftp",), optional=True),
            FieldSpec("directory", "目录", providers=("ftp",), optional=True),
            FieldSpec("passive", "被动模式", input="bool", providers=("ftp",), optional=True),
            FieldSpec("url", "地址", providers=("webdav",)),
        ),
        (
            FieldSpec("access_key", "访问键", providers=("s3", "oss", "minio")),
            FieldSpec("secret_key", "私密键", providers=("s3", "oss", "minio")),
            FieldSpec("user", "用户", providers=("ftp", "webdav")),
            FieldSpec("password", "密码", providers=("ftp", "webdav")),
        ),
    ),
    "app": KindSpec(
        "app",
        "应用配置",
        False,
        False,
        (
            FieldSpec("host", "监听地址", "AI_MEMORY_HOST", optional=True),
            FieldSpec("port", "端口", "AI_MEMORY_PORT", input="int", optional=True),
            FieldSpec("log_dir", "日志目录", "AI_MEMORY_LOG_DIR", optional=True),
            FieldSpec("tls_cert", "TLS 证书", "AI_MEMORY_TLS_CERT", optional=True),
            FieldSpec("tls_key", "TLS 私钥路径", "AI_MEMORY_TLS_KEY", optional=True),
            FieldSpec("telemetry", "遥测", "AI_MEMORY_TELEMETRY", input="bool", optional=True),
            FieldSpec(
                "backup_keep", "备份保留份数", "AI_MEMORY_BACKUP_KEEP", input="int", optional=True
            ),
            FieldSpec("backup_at", "备份时刻", "AI_MEMORY_BACKUP_AT", optional=True),
            FieldSpec("allowed_hosts", "Host 白名单", "AI_MEMORY_ALLOWED_HOSTS", optional=True),
            FieldSpec(
                "allowed_origins", "Origin 白名单", "AI_MEMORY_ALLOWED_ORIGINS", optional=True
            ),
            FieldSpec("ip_allowlist", "IP 白名单", "AI_MEMORY_IP_ALLOWLIST", optional=True),
            FieldSpec("ip_denylist", "IP 黑名单", "AI_MEMORY_IP_DENYLIST", optional=True),
            FieldSpec("guard_dir", "Guard 目录", "AI_MEMORY_GUARD_DIR", optional=True),
        ),
        (),
    ),
    # Single row of boolean / string runtime switches that used to live in `.env`.
    # export_environ writes every public field with an `env` binding back into os.environ,
    # so ai_memory_runtime.py's module-level read of AI_MEMORY_SECRET_POLICY (which comes *after*
    # _prime_secrets()) will see the overlaid value correctly.
    "runtime": KindSpec(
        "runtime",
        "运行时开关",
        False,
        False,
        (
            # 四组按「日常会改」到「基本不动」排列。组名同时是弹窗里的小标题，
            # 顺序即渲染顺序，所以这张表要按组连续写。
            FieldSpec(
                "stagger_minutes",
                "任务错峰间隔（分钟，默认 10）",
                "AI_MEMORY_STAGGER_MINUTES",
                input="int",
                low=0,
                high=1440,
                optional=True,
                group="定时任务",
            ),
            FieldSpec(
                "evolve",
                "自动复查",
                "AI_MEMORY_EVOLVE",
                input="bool",
                optional=True,
                group="定时任务",
            ),
            FieldSpec(
                "evolve_interval",
                "自动复查间隔秒数",
                "AI_MEMORY_EVOLVE_INTERVAL",
                input="int",
                low=300,
                high=86400,
                optional=True,
                group="定时任务",
            ),
            FieldSpec(
                "daily_summary",
                "日终总结",
                "AI_MEMORY_DAILY_SUMMARY",
                input="bool",
                optional=True,
                group="定时任务",
            ),
            FieldSpec(
                "summary_at",
                "日终总结时间",
                "AI_MEMORY_SUMMARY_AT",
                optional=True,
                group="定时任务",
            ),
            FieldSpec(
                "cold", "冷存储", "AI_MEMORY_COLD", input="bool", optional=True, group="定时任务"
            ),
            FieldSpec(
                "cold_interval",
                "冷存储间隔秒数",
                "AI_MEMORY_COLD_INTERVAL",
                input="int",
                low=300,
                high=86400,
                optional=True,
                group="定时任务",
            ),
            FieldSpec(
                "purge",
                "自动清理",
                "AI_MEMORY_PURGE",
                input="bool",
                optional=True,
                group="定时任务",
            ),
            FieldSpec(
                "purge_interval",
                "自动清理间隔秒数",
                "AI_MEMORY_PURGE_INTERVAL",
                input="int",
                low=3600,
                high=31622400,
                optional=True,
                group="定时任务",
            ),
            FieldSpec(
                "workflow_review_sweep",
                "工作流复查清理（默认开）",
                "AI_MEMORY_WORKFLOW_REVIEW_SWEEP",
                input="bool",
                optional=True,
                group="定时任务",
            ),
            FieldSpec(
                "workflow_review_sweep_interval",
                "工作流复查间隔秒数（默认 86400）",
                "AI_MEMORY_WORKFLOW_REVIEW_SWEEP_INTERVAL",
                input="int",
                low=3600,
                high=31622400,
                optional=True,
                group="定时任务",
            ),
            FieldSpec(
                "workflow_review_ttl_days",
                "工作流复查保留天数（默认 30）",
                "AI_MEMORY_WORKFLOW_REVIEW_TTL_DAYS",
                input="int",
                low=1,
                high=3650,
                optional=True,
                group="定时任务",
            ),
            FieldSpec(
                "workflow_review_batch",
                "工作流复查每轮条数（默认 64）",
                "AI_MEMORY_WORKFLOW_REVIEW_BATCH",
                input="int",
                low=1,
                high=1024,
                optional=True,
                group="定时任务",
            ),
            FieldSpec(
                "backfill_interval",
                "补蒸馏间隔秒数",
                "AI_MEMORY_BACKFILL_INTERVAL",
                input="int",
                low=60,
                high=86400,
                optional=True,
                group="定时任务",
            ),
            FieldSpec(
                "scan_page",
                "滚动每页条数",
                "AI_MEMORY_SCAN_PAGE",
                input="int",
                low=32,
                high=1024,
                optional=True,
                group="定时任务",
            ),
            FieldSpec(
                "scan_pages",
                "滚动每轮页数",
                "AI_MEMORY_SCAN_PAGES",
                input="int",
                low=1,
                high=32,
                optional=True,
                group="定时任务",
            ),
            FieldSpec(
                "scan_gap",
                "未扫完续扫间隔秒数",
                "AI_MEMORY_SCAN_GAP",
                input="int",
                low=0,
                high=300,
                optional=True,
                group="定时任务",
            ),
            FieldSpec(
                "tally",
                "库盘点",
                "AI_MEMORY_TALLY",
                input="bool",
                optional=True,
                group="定时任务",
            ),
            FieldSpec(
                "tally_interval",
                "库盘点间隔秒数",
                "AI_MEMORY_TALLY_INTERVAL",
                input="int",
                low=300,
                high=86400,
                optional=True,
                group="定时任务",
            ),
            FieldSpec(
                "health_report_interval",
                "记忆巡检间隔秒数（默认 86400）",
                "AI_MEMORY_HEALTH_REPORT_INTERVAL",
                input="int",
                low=3600,
                high=31622400,
                optional=True,
                group="定时任务",
            ),
            FieldSpec(
                "health_check_interval",
                "服务健康检查间隔秒数（默认 3600）",
                "AI_MEMORY_HEALTH_CHECK_INTERVAL",
                input="int",
                low=60,
                high=31622400,
                optional=True,
                group="定时任务",
            ),
            FieldSpec(
                "eval_recall",
                "召回测评",
                "AI_MEMORY_EVAL_RECALL",
                input="bool",
                optional=True,
                group="定时任务",
            ),
            FieldSpec(
                "eval_recall_interval",
                "召回测评间隔秒数（默认 86400）",
                "AI_MEMORY_EVAL_RECALL_INTERVAL",
                input="int",
                low=3600,
                high=31622400,
                optional=True,
                group="定时任务",
            ),
            FieldSpec(
                "eval_recall_questions",
                "造题条数（默认 200）",
                "AI_MEMORY_EVAL_RECALL_QUESTIONS",
                input="int",
                low=20,
                high=400,
                optional=True,
                group="定时任务",
            ),
            FieldSpec(
                "eval_feedback_interval",
                "负反馈回归间隔秒数（默认 3600）",
                "AI_MEMORY_EVAL_FEEDBACK_INTERVAL",
                input="int",
                low=60,
                high=31622400,
                optional=True,
                group="定时任务",
            ),
            FieldSpec(
                "eval_answer",
                "答案级评测",
                "AI_MEMORY_EVAL_ANSWER",
                input="bool",
                optional=True,
                group="定时任务",
            ),
            FieldSpec(
                "eval_answer_interval",
                "答案级评测间隔秒数（默认 86400）",
                "AI_MEMORY_EVAL_ANSWER_INTERVAL",
                input="int",
                low=3600,
                high=31622400,
                optional=True,
                group="定时任务",
            ),
            FieldSpec(
                "eval_answer_limit",
                "答案级评测题数（默认 30）",
                "AI_MEMORY_EVAL_ANSWER_LIMIT",
                input="int",
                low=1,
                high=100,
                optional=True,
                group="定时任务",
            ),
            FieldSpec(
                "eval_answer_top_k",
                "答案级评测取前几条（默认 5）",
                "AI_MEMORY_EVAL_ANSWER_TOP_K",
                input="int",
                low=1,
                high=10,
                optional=True,
                group="定时任务",
            ),
            FieldSpec(
                "gap_cluster",
                "检索缺口聚类",
                "AI_MEMORY_GAP_CLUSTER",
                input="bool",
                optional=True,
                group="定时任务",
            ),
            FieldSpec(
                "gap_cluster_interval",
                "检索缺口聚类间隔秒数（默认 86400）",
                "AI_MEMORY_GAP_CLUSTER_INTERVAL",
                input="int",
                low=3600,
                high=31622400,
                optional=True,
                group="定时任务",
            ),
            FieldSpec(
                "gap_cluster_limit",
                "缺口聚类取样上限（默认 100）",
                "AI_MEMORY_GAP_CLUSTER_LIMIT",
                input="int",
                low=10,
                high=500,
                optional=True,
                group="定时任务",
            ),
            FieldSpec(
                "gap_cluster_days",
                "缺口聚类回看天数（默认 30）",
                "AI_MEMORY_GAP_CLUSTER_DAYS",
                input="int",
                low=1,
                high=365,
                optional=True,
                group="定时任务",
            ),
            FieldSpec(
                "gap_cluster_draft",
                "缺口聚类生成候选记忆草稿（默认关闭，人工触发）",
                "AI_MEMORY_GAP_CLUSTER_DRAFT",
                input="bool",
                optional=True,
                group="测评",
            ),
            FieldSpec(
                "conflict_review",
                "冲突与失效建议",
                "AI_MEMORY_CONFLICT_REVIEW",
                input="bool",
                optional=True,
                group="定时任务",
            ),
            FieldSpec(
                "conflict_review_interval",
                "冲突与失效建议间隔秒数（默认 86400）",
                "AI_MEMORY_CONFLICT_REVIEW_INTERVAL",
                input="int",
                low=3600,
                high=31622400,
                optional=True,
                group="定时任务",
            ),
            FieldSpec(
                "conflict_review_limit",
                "冲突与失效建议每轮对数（默认 20）",
                "AI_MEMORY_CONFLICT_REVIEW_LIMIT",
                input="int",
                low=1,
                high=100,
                optional=True,
                group="定时任务",
            ),
            FieldSpec(
                "rewrite_eval",
                "查询改写评测",
                "AI_MEMORY_REWRITE_EVAL",
                input="bool",
                optional=True,
                group="定时任务",
            ),
            FieldSpec(
                "rewrite_eval_interval",
                "查询改写评测间隔秒数（默认 86400）",
                "AI_MEMORY_REWRITE_EVAL_INTERVAL",
                input="int",
                low=3600,
                high=31622400,
                optional=True,
                group="定时任务",
            ),
            FieldSpec(
                "rewrite_eval_limit",
                "查询改写评测题数（默认 200，0/满题同时跑完全部弃答题）",
                "AI_MEMORY_REWRITE_EVAL_LIMIT",
                input="int",
                low=1,
                high=200,
                optional=True,
                group="定时任务",
            ),
            FieldSpec(
                "rewrite_eval_modes",
                "查询改写评测策略（rewrite,hyde,multi）",
                "AI_MEMORY_REWRITE_EVAL_MODES",
                optional=True,
                group="定时任务",
            ),
            FieldSpec(
                "injection_eval",
                "注入评测定时任务",
                "AI_MEMORY_INJECTION_EVAL",
                input="bool",
                optional=True,
                group="定时任务",
            ),
            FieldSpec(
                "injection_eval_interval",
                "注入评测间隔秒数（默认 86400）",
                "AI_MEMORY_INJECTION_EVAL_INTERVAL",
                input="int",
                low=3600,
                high=31622400,
                optional=True,
                group="定时任务",
            ),
            FieldSpec(
                "dedupe_scan",
                "存量近重扫描",
                "AI_MEMORY_DEDUPE_SCAN",
                input="bool",
                optional=True,
                group="定时任务",
            ),
            FieldSpec(
                "dedupe_scan_interval",
                "存量近重间隔秒数（默认 86400）",
                "AI_MEMORY_DEDUPE_SCAN_INTERVAL",
                input="int",
                low=3600,
                high=31622400,
                optional=True,
                group="定时任务",
            ),
            FieldSpec(
                "dedupe_auto_merge",
                "存量近重自动合并包含对",
                "AI_MEMORY_DEDUPE_AUTO_MERGE",
                input="bool",
                optional=True,
                group="定时任务",
            ),
            FieldSpec(
                "dedupe_review",
                "近重 AI 预审",
                "AI_MEMORY_DEDUPE_REVIEW",
                input="bool",
                optional=True,
                group="定时任务",
            ),
            FieldSpec(
                "dedupe_review_interval",
                "近重 AI 预审间隔秒数（默认 86400）",
                "AI_MEMORY_DEDUPE_REVIEW_INTERVAL",
                input="int",
                low=3600,
                high=31622400,
                optional=True,
                group="定时任务",
            ),
            FieldSpec(
                "tag_suggest",
                "标签与类别建议",
                "AI_MEMORY_TAG_SUGGEST",
                input="bool",
                optional=True,
                group="定时任务",
            ),
            FieldSpec(
                "tag_suggest_interval",
                "标签与类别建议间隔秒数（默认 86400）",
                "AI_MEMORY_TAG_SUGGEST_INTERVAL",
                input="int",
                low=3600,
                high=31622400,
                optional=True,
                group="定时任务",
            ),
            FieldSpec(
                "tag_suggest_limit",
                "标签与类别建议每轮最多处理条数（默认 30）",
                "AI_MEMORY_TAG_SUGGEST_LIMIT",
                input="int",
                low=1,
                high=200,
                optional=True,
                group="定时任务",
            ),
            FieldSpec(
                "entity_align",
                "实体对齐建议",
                "AI_MEMORY_ENTITY_ALIGN",
                input="bool",
                optional=True,
                group="定时任务",
            ),
            FieldSpec(
                "entity_align_interval",
                "实体对齐建议间隔秒数（默认 86400）",
                "AI_MEMORY_ENTITY_ALIGN_INTERVAL",
                input="int",
                low=3600,
                high=31622400,
                optional=True,
                group="定时任务",
            ),
            FieldSpec(
                "entity_align_limit",
                "实体对齐建议每轮最多候选对数（默认 20）",
                "AI_MEMORY_ENTITY_ALIGN_LIMIT",
                input="int",
                low=1,
                high=100,
                optional=True,
                group="定时任务",
            ),
            FieldSpec(
                "pii_suggest",
                "隐私建议扫描",
                "AI_MEMORY_PII_SUGGEST",
                input="bool",
                optional=True,
                group="定时任务",
            ),
            FieldSpec(
                "pii_suggest_interval",
                "隐私建议扫描间隔秒数（默认 86400）",
                "AI_MEMORY_PII_SUGGEST_INTERVAL",
                input="int",
                low=3600,
                high=31622400,
                optional=True,
                group="定时任务",
            ),
            FieldSpec(
                "pii_suggest_limit",
                "隐私建议每轮最多入队条数（默认 30）",
                "AI_MEMORY_PII_SUGGEST_LIMIT",
                input="int",
                low=1,
                high=200,
                optional=True,
                group="定时任务",
            ),
            FieldSpec(
                "fact_audit",
                "事实一致性校验",
                "AI_MEMORY_FACT_AUDIT",
                input="bool",
                optional=True,
                group="定时任务",
            ),
            FieldSpec(
                "fact_audit_interval",
                "事实一致性校验间隔秒数（默认 86400）",
                "AI_MEMORY_FACT_AUDIT_INTERVAL",
                input="int",
                low=3600,
                high=31622400,
                optional=True,
                group="定时任务",
            ),
            FieldSpec(
                "fact_audit_limit",
                "事实一致性校验每轮最多条数（默认 30）",
                "AI_MEMORY_FACT_AUDIT_LIMIT",
                input="int",
                low=1,
                high=200,
                optional=True,
                group="定时任务",
            ),
            FieldSpec(
                "tuning_suggest",
                "检索参数调优建议",
                "AI_MEMORY_TUNING_SUGGEST",
                input="bool",
                optional=True,
                group="定时任务",
            ),
            FieldSpec(
                "tuning_suggest_interval",
                "检索参数调优间隔秒数（默认 86400）",
                "AI_MEMORY_TUNING_SUGGEST_INTERVAL",
                input="int",
                low=3600,
                high=31622400,
                optional=True,
                group="定时任务",
            ),
            FieldSpec(
                "tuning_suggest_limit",
                "检索参数调优每轮最多候选数（默认 8）",
                "AI_MEMORY_TUNING_SUGGEST_LIMIT",
                input="int",
                low=1,
                high=50,
                optional=True,
                group="定时任务",
            ),
            FieldSpec(
                "gap_questions",
                "缺口主动提问清单",
                "AI_MEMORY_GAP_QUESTIONS",
                input="bool",
                optional=True,
                group="定时任务",
            ),
            FieldSpec(
                "gap_questions_interval",
                "缺口主动提问间隔秒数（默认 86400）",
                "AI_MEMORY_GAP_QUESTIONS_INTERVAL",
                input="int",
                low=3600,
                high=31622400,
                optional=True,
                group="定时任务",
            ),
            FieldSpec(
                "gap_questions_limit",
                "缺口主动提问每轮最多簇数（默认 10）",
                "AI_MEMORY_GAP_QUESTIONS_LIMIT",
                input="int",
                low=1,
                high=50,
                optional=True,
                group="定时任务",
            ),
            FieldSpec(
                "backup_interval",
                "备份间隔秒数",
                "AI_MEMORY_BACKUP_INTERVAL",
                input="int",
                optional=True,
                group="定时任务",
            ),
            FieldSpec(
                "backup_memory",
                "记忆正文备份",
                "AI_MEMORY_BACKUP_MEMORY",
                input="bool",
                optional=True,
                group="定时任务",
            ),
            FieldSpec(
                "backup_qdrant",
                "Qdrant 快照备份",
                "AI_MEMORY_BACKUP_QDRANT",
                input="bool",
                optional=True,
                group="定时任务",
            ),
            FieldSpec(
                "backup_state",
                "状态与配置归档",
                "AI_MEMORY_BACKUP_STATE",
                input="bool",
                optional=True,
                group="定时任务",
            ),
            FieldSpec(
                "backup_graphiti",
                "Graphiti 备份上传",
                "AI_MEMORY_BACKUP_GRAPHITI",
                input="bool",
                optional=True,
                group="定时任务",
            ),
            FieldSpec(
                "review_gate",
                "审核门禁",
                "AI_MEMORY_REVIEW_GATE",
                input="bool",
                optional=True,
                group="审核队列",
            ),
            FieldSpec(
                "review_scope",
                "审核范围",
                "AI_MEMORY_REVIEW_SCOPE",
                choices=policy.REVIEW_SCOPE_CHOICES,
                optional=True,
                group="审核队列",
            ),
            FieldSpec(
                "review_ttl_hours",
                "审核过期小时",
                "AI_MEMORY_REVIEW_TTL_HOURS",
                input="float",
                low=0,
                high=8760,
                optional=True,
                group="审核队列",
            ),
            FieldSpec(
                "triage",
                "自动分类",
                "AI_MEMORY_TRIAGE",
                input="bool",
                optional=True,
                group="审核队列",
            ),
            FieldSpec(
                "triage_interval",
                "自动分类间隔秒数",
                "AI_MEMORY_TRIAGE_INTERVAL",
                input="int",
                low=3600,
                high=31622400,
                optional=True,
                group="审核队列",
            ),
            FieldSpec(
                "triage_buckets",
                "自动分类范围",
                "AI_MEMORY_TRIAGE_BUCKETS",
                optional=True,
                group="审核队列",
            ),
            FieldSpec(
                "triage_limit",
                "自动分类每桶上限",
                "AI_MEMORY_TRIAGE_LIMIT",
                input="int",
                low=0,
                high=1000,
                optional=True,
                group="审核队列",
            ),
            FieldSpec(
                "triage_suggest_confidence",
                "新事实自动接受置信度门槛",
                "AI_MEMORY_TRIAGE_SUGGEST_CONFIDENCE",
                input="float",
                low=0.0,
                high=1.0,
                optional=True,
                group="审核队列",
            ),
            FieldSpec(
                "advisory_auto_apply",
                "建议自动应用（标签 / 实体别名）",
                "AI_MEMORY_ADVISORY_AUTO_APPLY",
                input="bool",
                optional=True,
                group="审核队列",
            ),
            FieldSpec(
                "triage_llm_review",
                "审核队列 LLM 复核",
                "AI_MEMORY_TRIAGE_LLM_REVIEW",
                input="bool",
                optional=True,
                group="审核队列",
            ),
            FieldSpec(
                "triage_llm_limit",
                "审核队列 LLM 复核每轮条数（默认 20）",
                "AI_MEMORY_TRIAGE_LLM_LIMIT",
                input="int",
                low=1,
                high=200,
                optional=True,
                group="审核队列",
            ),
            FieldSpec(
                "triage_llm_batch",
                "审核队列 LLM 复核每批条数（默认 8）",
                "AI_MEMORY_TRIAGE_LLM_BATCH",
                input="int",
                low=1,
                high=20,
                optional=True,
                group="审核队列",
            ),
            FieldSpec(
                "triage_llm_timeout_ms",
                "审核队列 LLM 复核超时毫秒（默认 15000）",
                "AI_MEMORY_TRIAGE_LLM_TIMEOUT_MS",
                input="int",
                low=100,
                high=120000,
                optional=True,
                group="审核队列",
            ),
            FieldSpec(
                "auto_apply_cross_scope",
                "跨项目迁移建议自动采纳",
                "AI_MEMORY_AUTO_APPLY_CROSS_SCOPE",
                input="bool",
                optional=True,
                group="审核队列",
            ),
            FieldSpec(
                "auto_apply_cross_scope_confidence",
                "跨项目迁移自动采纳分数门槛",
                "AI_MEMORY_AUTO_APPLY_CROSS_SCOPE_CONFIDENCE",
                input="float",
                low=0.0,
                high=1.0,
                optional=True,
                group="审核队列",
            ),
            FieldSpec(
                "auto_apply_dedupe",
                "近重预审自动合并",
                "AI_MEMORY_AUTO_APPLY_DEDUPE",
                input="bool",
                optional=True,
                group="审核队列",
            ),
            FieldSpec(
                "auto_apply_dedupe_cosine",
                "近重预审自动合并余弦门槛",
                "AI_MEMORY_AUTO_APPLY_DEDUPE_COSINE",
                input="float",
                low=0.0,
                high=1.0,
                optional=True,
                group="审核队列",
            ),
            FieldSpec(
                "auto_apply_conflict",
                "冲突建议自动失效",
                "AI_MEMORY_AUTO_APPLY_CONFLICT",
                input="bool",
                optional=True,
                group="审核队列",
            ),
            FieldSpec(
                "auto_apply_conflict_confidence",
                "冲突建议自动失效分数门槛",
                "AI_MEMORY_AUTO_APPLY_CONFLICT_CONFIDENCE",
                input="float",
                low=0.0,
                high=1.0,
                optional=True,
                group="审核队列",
            ),
            FieldSpec(
                "conflict_archive_low",
                "冲突低分建议定时归档",
                "AI_MEMORY_CONFLICT_ARCHIVE_LOW",
                input="bool",
                optional=True,
                group="审核队列",
            ),
            FieldSpec(
                "conflict_archive_low_score",
                "冲突低分归档分数门槛",
                "AI_MEMORY_CONFLICT_ARCHIVE_LOW_SCORE",
                input="float",
                low=0.0,
                high=1.0,
                optional=True,
                group="审核队列",
            ),
            FieldSpec(
                "conflict_archive_low_layer_score",
                "跨层低分归档词重叠门槛",
                "AI_MEMORY_CONFLICT_ARCHIVE_LOW_LAYER_SCORE",
                input="float",
                low=0.0,
                high=1.0,
                optional=True,
                group="审核队列",
            ),
            FieldSpec(
                "auto_apply_entity_review",
                "实体对齐 review 建议自动确认",
                "AI_MEMORY_AUTO_APPLY_ENTITY_REVIEW",
                input="bool",
                optional=True,
                group="审核队列",
            ),
            FieldSpec(
                "auto_apply_entity_review_confidence",
                "实体对齐 review 自动确认分数门槛",
                "AI_MEMORY_AUTO_APPLY_ENTITY_REVIEW_CONFIDENCE",
                input="float",
                low=0.0,
                high=1.0,
                optional=True,
                group="审核队列",
            ),
            FieldSpec(
                "ai_decision",
                "AI 决策汇总",
                "AI_MEMORY_AI_DECISION",
                input="bool",
                optional=True,
                group="定时任务",
            ),
            FieldSpec(
                "ai_decision_interval",
                "AI 决策汇总间隔秒数（默认 86400）",
                "AI_MEMORY_AI_DECISION_INTERVAL",
                input="int",
                low=3600,
                high=31622400,
                optional=True,
                group="定时任务",
            ),
            FieldSpec(
                "ai_decision_limit",
                "AI 决策汇总每轮最多自动处理条数（默认 30）",
                "AI_MEMORY_AI_DECISION_LIMIT",
                input="int",
                low=1,
                high=200,
                optional=True,
                group="定时任务",
            ),
            FieldSpec(
                "ai_decision_confidence",
                "AI 决策汇总自动处理置信度门槛",
                "AI_MEMORY_AI_DECISION_CONFIDENCE",
                input="float",
                low=0.0,
                high=1.0,
                optional=True,
                group="定时任务",
            ),
            FieldSpec(
                "skill_draft",
                "技能草稿",
                "AI_MEMORY_SKILL_DRAFT",
                input="bool",
                optional=True,
                group="定时任务",
            ),
            FieldSpec(
                "skill_draft_interval",
                "技能草稿间隔秒数（默认 86400）",
                "AI_MEMORY_SKILL_DRAFT_INTERVAL",
                input="int",
                low=3600,
                high=31622400,
                optional=True,
                group="定时任务",
            ),
            FieldSpec(
                "secret_policy",
                "脱敏策略",
                "AI_MEMORY_SECRET_POLICY",
                choices=policy.SECRET_POLICY_CHOICES,
                optional=True,
                group="记忆与检索",
            ),
            FieldSpec(
                "pii_redact",
                "PII 脱敏（邮箱 / 手机 / 证件号）",
                "AI_MEMORY_PII_REDACT",
                input="bool",
                optional=True,
                group="记忆与检索",
            ),
            FieldSpec(
                "git_import",
                "Git 变更决策接入（memory_import_git）",
                "AI_MEMORY_GIT_IMPORT",
                input="bool",
                optional=True,
                group="记忆与检索",
            ),
            FieldSpec(
                "digest",
                "知识全景（memory_digest）",
                "AI_MEMORY_DIGEST",
                input="bool",
                optional=True,
                group="记忆与检索",
            ),
            FieldSpec(
                "cross_scope",
                "跨项目经验迁移建议",
                "AI_MEMORY_CROSS_SCOPE",
                input="bool",
                optional=True,
                group="定时任务",
            ),
            FieldSpec(
                "cross_scope_interval",
                "跨项目经验迁移建议间隔秒数（默认 86400）",
                "AI_MEMORY_CROSS_SCOPE_INTERVAL",
                input="int",
                low=3600,
                high=31622400,
                optional=True,
                group="定时任务",
            ),
            FieldSpec(
                "cross_scope_limit",
                "跨项目经验迁移建议每轮最多建议条数（默认 20）",
                "AI_MEMORY_CROSS_SCOPE_LIMIT",
                input="int",
                low=1,
                high=100,
                optional=True,
                group="定时任务",
            ),
            FieldSpec(
                "rerank_bucket_learn",
                "分桶学习重排",
                "AI_MEMORY_RERANK_BUCKET_LEARN",
                input="bool",
                optional=True,
                group="记忆与检索",
            ),
            FieldSpec(
                "trust_default",
                "默认信任",
                "AI_MEMORY_TRUST_DEFAULT",
                choices=policy.TRUST_TIERS,
                optional=True,
                group="记忆与检索",
            ),
            FieldSpec(
                "trust_low",
                "低信誉写入者",
                "AI_MEMORY_TRUST_LOW",
                optional=True,
                group="记忆与检索",
            ),
            FieldSpec(
                "trust_high",
                "高信誉写入者",
                "AI_MEMORY_TRUST_HIGH",
                optional=True,
                group="记忆与检索",
            ),
            FieldSpec(
                "gap_cosine_min",
                "查询缺口余弦",
                "AI_MEMORY_GAP_COSINE_MIN",
                optional=True,
                group="记忆与检索",
            ),
            FieldSpec(
                "gap_rrf_min",
                "查询缺口混合分",
                "AI_MEMORY_GAP_RRF_MIN",
                optional=True,
                group="记忆与检索",
            ),
            FieldSpec(
                "gap_keep_days",
                "查询缺口保留天数",
                "AI_MEMORY_GAP_KEEP_DAYS",
                input="int",
                optional=True,
                group="记忆与检索",
            ),
            FieldSpec(
                "onnx_rerank",
                "本地 ONNX 重排（默认关闭）",
                "AI_MEMORY_ONNX_RERANK",
                input="bool",
                optional=True,
                group="本地模型",
            ),
            FieldSpec(
                "onnx_rerank_dir",
                "重排模型目录",
                "AI_MEMORY_ONNX_RERANK_DIR",
                optional=True,
                group="本地模型",
            ),
            FieldSpec(
                "onnx_rerank_top_n",
                "重排候选条数（默认 20）",
                "AI_MEMORY_ONNX_RERANK_TOP_N",
                input="int",
                low=2,
                high=20,
                optional=True,
                group="本地模型",
            ),
            FieldSpec(
                "onnx_rerank_timeout_ms",
                "重排超时毫秒（默认 1500）",
                "AI_MEMORY_ONNX_RERANK_TIMEOUT_MS",
                input="int",
                low=50,
                high=60000,
                optional=True,
                group="本地模型",
            ),
            FieldSpec(
                "onnx_rerank_max_length",
                "重排最大 token（默认 512）",
                "AI_MEMORY_ONNX_RERANK_MAX_LENGTH",
                input="int",
                low=64,
                high=8192,
                optional=True,
                group="本地模型",
            ),
            FieldSpec(
                "onnx_rerank_threads",
                "重排推理线程（默认 4）",
                "AI_MEMORY_ONNX_RERANK_THREADS",
                input="int",
                low=1,
                high=64,
                optional=True,
                group="本地模型",
            ),
            FieldSpec(
                "rerank_provider",
                "重排提供方（默认 onnx）",
                "AI_MEMORY_RERANK_PROVIDER",
                choices=("onnx", "moark", "dashscope"),
                optional=True,
                group="本地模型",
            ),
            FieldSpec(
                "rerank_timeout_ms",
                "远程重排超时毫秒（默认 3000）",
                "AI_MEMORY_RERANK_TIMEOUT_MS",
                input="int",
                low=100,
                high=60000,
                optional=True,
                group="本地模型",
            ),
            FieldSpec(
                "rerank_cache",
                "重排缓存（默认关闭）",
                "AI_MEMORY_RERANK_CACHE",
                input="bool",
                optional=True,
                group="本地模型",
            ),
            FieldSpec(
                "rerank_cache_ttl",
                "重排缓存有效期秒（默认 60）",
                "AI_MEMORY_RERANK_CACHE_TTL",
                input="int",
                low=1,
                high=3600,
                optional=True,
                group="本地模型",
            ),
            FieldSpec(
                "rerank_cache_max",
                "重排缓存条数（默认 128）",
                "AI_MEMORY_RERANK_CACHE_MAX",
                input="int",
                low=1,
                high=4096,
                optional=True,
                group="本地模型",
            ),
            FieldSpec(
                "rerank_keepalive",
                "远程重排连接复用（默认关闭）",
                "AI_MEMORY_RERANK_KEEPALIVE",
                input="bool",
                optional=True,
                group="本地模型",
            ),
            FieldSpec(
                "injection_write",
                "写入时注入检测（只标记）",
                "AI_MEMORY_INJECTION_WRITE",
                input="bool",
                optional=True,
                group="本地模型",
            ),
            FieldSpec(
                "injection_search",
                "检索时注入检测（只标记）",
                "AI_MEMORY_INJECTION_SEARCH",
                input="bool",
                optional=True,
                group="本地模型",
            ),
            FieldSpec(
                "injection_dir",
                "注入检测模型目录",
                "AI_MEMORY_INJECTION_DIR",
                optional=True,
                group="本地模型",
            ),
            FieldSpec(
                "injection_threshold",
                "注入命中阈值（默认 0.5）",
                "AI_MEMORY_INJECTION_THRESHOLD",
                input="float",
                low=0.0,
                high=1.0,
                optional=True,
                group="本地模型",
            ),
            FieldSpec(
                "injection_high",
                "注入高风险阈值（默认 0.9）",
                "AI_MEMORY_INJECTION_HIGH",
                input="float",
                low=0.0,
                high=1.0,
                optional=True,
                group="本地模型",
            ),
            FieldSpec(
                "injection_timeout_ms",
                "注入检测超时毫秒（默认 1500）",
                "AI_MEMORY_INJECTION_TIMEOUT_MS",
                input="int",
                low=50,
                high=60000,
                optional=True,
                group="本地模型",
            ),
            FieldSpec(
                "injection_max_length",
                "注入检测单窗 token（默认 2048）",
                "AI_MEMORY_INJECTION_MAX_LENGTH",
                input="int",
                low=64,
                high=8192,
                optional=True,
                group="本地模型",
            ),
            FieldSpec(
                "injection_threads",
                "注入检测推理线程（默认 4）",
                "AI_MEMORY_INJECTION_THREADS",
                input="int",
                low=1,
                high=64,
                optional=True,
                group="本地模型",
            ),
            FieldSpec(
                "query_rewrite",
                "查询改写（默认关闭）",
                "AI_MEMORY_QUERY_REWRITE",
                input="bool",
                optional=True,
                group="查询改写",
            ),
            FieldSpec(
                "query_rewrite_mode",
                "改写策略",
                "AI_MEMORY_QUERY_REWRITE_MODE",
                choices=("rewrite", "hyde", "multi"),
                optional=True,
                group="查询改写",
            ),
            FieldSpec(
                "query_rewrite_count",
                "多查询条数（默认 3）",
                "AI_MEMORY_QUERY_REWRITE_COUNT",
                input="int",
                low=2,
                high=5,
                optional=True,
                group="查询改写",
            ),
            FieldSpec(
                "query_rewrite_timeout_ms",
                "改写超时毫秒（默认 5000）",
                "AI_MEMORY_QUERY_REWRITE_TIMEOUT_MS",
                input="int",
                low=100,
                high=60000,
                optional=True,
                group="查询改写",
            ),
            FieldSpec(
                "brief_compress",
                "简报超预算时压缩（默认关闭）",
                "AI_MEMORY_BRIEF_COMPRESS",
                input="bool",
                optional=True,
                group="简报压缩",
            ),
            FieldSpec(
                "brief_compress_timeout_ms",
                "简报压缩超时毫秒（默认 15000）",
                "AI_MEMORY_BRIEF_COMPRESS_TIMEOUT_MS",
                input="int",
                low=100,
                high=60000,
                optional=True,
                group="简报压缩",
            ),
            FieldSpec(
                "brief_compress_cache_ttl",
                "简报压缩缓存秒数（默认 3600）",
                "AI_MEMORY_BRIEF_COMPRESS_CACHE_TTL",
                input="float",
                low=0.0,
                high=86400.0,
                optional=True,
                group="简报压缩",
            ),
            FieldSpec(
                "brief_compress_max_tokens",
                "简报压缩输出 token（默认 4096）",
                "AI_MEMORY_BRIEF_COMPRESS_MAX_TOKENS",
                input="int",
                low=256,
                high=8192,
                optional=True,
                group="简报压缩",
            ),
            FieldSpec(
                "skill_draft_llm",
                "技能草稿 LLM 增强（默认关闭）",
                "AI_MEMORY_SKILL_DRAFT_LLM",
                input="bool",
                optional=True,
                group="技能草稿",
            ),
            FieldSpec(
                "skill_draft_timeout_ms",
                "技能草稿增强超时毫秒（默认 5000）",
                "AI_MEMORY_SKILL_DRAFT_TIMEOUT_MS",
                input="int",
                low=100,
                high=60000,
                optional=True,
                group="技能草稿",
            ),
            FieldSpec(
                "skill_draft_min",
                "技能草稿最少成功或检索次数（默认 3）",
                "AI_MEMORY_SKILL_DRAFT_MIN",
                input="int",
                low=1,
                high=100,
                optional=True,
                group="技能草稿",
            ),
            FieldSpec(
                "skill_draft_dir",
                "技能草稿目录",
                "AI_MEMORY_SKILL_DRAFT_DIR",
                optional=True,
                group="技能草稿",
            ),
            FieldSpec(
                "small_llm",
                "本地小模型路由（默认关闭）",
                "AI_MEMORY_SMALL_LLM",
                input="bool",
                optional=True,
                group="本地小模型",
            ),
            FieldSpec(
                "small_llm_ratio",
                "小模型分流比例（0-1，默认 0.25）",
                "AI_MEMORY_SMALL_LLM_RATIO",
                input="float",
                low=0.0,
                high=1.0,
                optional=True,
                group="本地小模型",
            ),
            FieldSpec(
                "small_llm_tasks",
                "小模型任务（逗号分隔）",
                "AI_MEMORY_SMALL_LLM_TASKS",
                optional=True,
                group="本地小模型",
            ),
            FieldSpec(
                "small_llm_timeout_ms",
                "小模型超时毫秒（默认 30000）",
                "AI_MEMORY_SMALL_LLM_TIMEOUT_MS",
                input="int",
                low=100,
                high=120000,
                optional=True,
                group="本地小模型",
            ),
            FieldSpec(
                "small_llm_fallback",
                "小模型失败回退主模型",
                "AI_MEMORY_SMALL_LLM_FALLBACK",
                input="bool",
                optional=True,
                group="本地小模型",
            ),
            FieldSpec(
                "small_llm_max_tokens",
                "小模型最大输出 token（默认 512）",
                "AI_MEMORY_SMALL_LLM_MAX_TOKENS",
                input="int",
                low=32,
                high=4096,
                optional=True,
                group="本地小模型",
            ),
            FieldSpec(
                "activity",
                "请求记录",
                "AI_MEMORY_ACTIVITY",
                input="bool",
                optional=True,
                group="请求与日志",
            ),
            FieldSpec(
                "activity_origins",
                "跨域来源",
                "AI_MEMORY_ACTIVITY_ORIGINS",
                optional=True,
                group="请求与日志",
            ),
            FieldSpec(
                "log_level",
                "日志级别",
                "AI_MEMORY_LOG_LEVEL",
                choices=("CRITICAL", "ERROR", "WARNING", "INFO", "DEBUG"),
                optional=True,
                group="请求与日志",
            ),
            FieldSpec(
                "write_lock_timeout",
                "写锁等待上限（秒）",
                "AI_MEMORY_WRITE_LOCK_TIMEOUT",
                optional=True,
                group="请求与日志",
            ),
            FieldSpec(
                "write_lock_warn_s",
                "写锁慢等待提示（秒）",
                "AI_MEMORY_WRITE_LOCK_WARN_S",
                optional=True,
                group="请求与日志",
            ),
        ),
        (),
    ),
    # Ranking knobs. Every reader takes these off `rt.` at call time, so a save
    # here changes the next query without a restart. Blank keeps the code default.
    "retrieval": KindSpec(
        "retrieval",
        "检索调参",
        False,
        False,
        (
            FieldSpec(
                "rrf_k",
                "混合分名次常数（默认 10）",
                "AI_MEMORY_RRF_K",
                input="int",
                optional=True,
                low=1,
                high=1000,
            ),
            FieldSpec(
                "rrf_w_dense",
                "稠密通道权重（默认 1.0）",
                "AI_MEMORY_RRF_W_DENSE",
                input="float",
                optional=True,
                low=0.0,
                high=10.0,
            ),
            FieldSpec(
                "rrf_w_bm25",
                "关键词通道权重（默认 0.4）",
                "AI_MEMORY_RRF_W_BM25",
                input="float",
                optional=True,
                low=0.0,
                high=10.0,
            ),
            FieldSpec(
                "rrf_w_entity",
                "实体通道权重（默认 0.1）",
                "AI_MEMORY_RRF_W_ENTITY",
                input="float",
                optional=True,
                low=0.0,
                high=10.0,
            ),
            FieldSpec(
                "mmr_lambda",
                "多样性系数（lambda，默认 0.7）",
                "AI_MEMORY_MMR_LAMBDA",
                input="float",
                optional=True,
                low=0.0,
                high=1.0,
            ),
            FieldSpec(
                "dense_min_score",
                "稠密最低分（默认 0.1）",
                "AI_MEMORY_DENSE_MIN_SCORE",
                input="float",
                optional=True,
                low=0.0,
                high=1.0,
            ),
            FieldSpec(
                "abstain_cosine_min",
                "弃答余弦门槛（默认 0.55）",
                "AI_MEMORY_ABSTAIN_COSINE_MIN",
                input="float",
                optional=True,
                low=0.0,
                high=1.0,
            ),
            FieldSpec(
                "max_query_chars",
                "查询长度上限（默认 2000）",
                "AI_MEMORY_MAX_QUERY_CHARS",
                input="int",
                optional=True,
                low=64,
                high=20000,
            ),
        ),
        (),
    ),
    "hybrid": KindSpec(
        "hybrid",
        "混合检索池",
        False,
        False,
        (
            FieldSpec(
                "hybrid_enabled",
                "混合检索（BM25 + 稠密）",
                "AI_MEMORY_HYBRID_ENABLED",
                input="bool",
                optional=True,
            ),
            FieldSpec(
                "hybrid_pool",
                "每通道候选池（默认 200）",
                "AI_MEMORY_HYBRID_POOL",
                input="int",
                optional=True,
                low=20,
                high=5000,
            ),
            FieldSpec(
                "hybrid_max_pool",
                "候选池上限（默认 256）",
                "AI_MEMORY_HYBRID_MAX_POOL",
                input="int",
                optional=True,
                low=20,
                high=5000,
            ),
            FieldSpec(
                "hybrid_max_scopes",
                "BM25 索引 scope 上限（默认 32）",
                "AI_MEMORY_HYBRID_MAX_SCOPES",
                input="int",
                optional=True,
                low=1,
                high=1024,
            ),
            FieldSpec(
                "hybrid_ttl",
                "索引重建间隔秒（默认 60，最小 1）",
                "AI_MEMORY_HYBRID_TTL",
                input="float",
                optional=True,
                low=1.0,
                high=86400.0,
            ),
            FieldSpec(
                "bm25_cjk_unigram",
                "中文按单字切词（改后会清空索引）",
                "AI_MEMORY_BM25_CJK_UNIGRAM",
                input="bool",
                optional=True,
            ),
        ),
        (),
    ),
    "summary": KindSpec(
        "summary",
        "摘要与简报",
        False,
        False,
        (
            FieldSpec(
                "summary_max_items",
                "摘要条目上限（默认 40）",
                "AI_MEMORY_SUMMARY_MAX_ITEMS",
                input="int",
                optional=True,
                low=1,
                high=500,
            ),
            FieldSpec(
                "summary_max_scopes",
                "摘要 scope 上限（默认 16）",
                "AI_MEMORY_SUMMARY_MAX_SCOPES",
                input="int",
                optional=True,
                low=1,
                high=256,
            ),
            FieldSpec(
                "brief_cache_ttl",
                "简报缓存有效期秒（默认 60，0 关闭）",
                "AI_MEMORY_BRIEF_CACHE_TTL",
                input="float",
                optional=True,
                low=0.0,
                high=86400.0,
            ),
            FieldSpec(
                "brief_cache_max",
                "简报缓存条数（默认 256）",
                "AI_MEMORY_BRIEF_CACHE_MAX",
                input="int",
                optional=True,
                low=8,
                high=100000,
            ),
            FieldSpec(
                "brief_half_life_days",
                "简报半衰期天（默认 21）",
                "AI_MEMORY_BRIEF_HALF_LIFE_DAYS",
                input="float",
                optional=True,
                low=0.5,
                high=3650.0,
            ),
            FieldSpec(
                "access_half_life_days",
                "访问衰减半衰期天（默认 14）",
                "AI_MEMORY_ACCESS_HALF_LIFE_DAYS",
                input="float",
                optional=True,
                low=0.5,
                high=3650.0,
            ),
        ),
        (),
    ),
    "ingest": KindSpec(
        "ingest",
        "写入与缓存",
        False,
        False,
        (
            FieldSpec(
                "dedupe_enabled",
                "写入前去重",
                "AI_MEMORY_DEDUPE_ENABLED",
                input="bool",
                optional=True,
            ),
            FieldSpec(
                "dedupe_cosine",
                "去重余弦门槛（默认 0.92）",
                "AI_MEMORY_DEDUPE_COSINE",
                input="float",
                optional=True,
                low=0.5,
                high=1.0,
            ),
            FieldSpec(
                "core_max_chars",
                "核心槽字数上限（默认 2000）",
                "AI_MEMORY_CORE_MAX_CHARS",
                input="int",
                optional=True,
                low=200,
                high=20000,
            ),
            FieldSpec(
                "embed_cache_ttl",
                "嵌入缓存有效期秒（默认 86400，0 关闭）",
                "AI_MEMORY_EMBED_CACHE_TTL",
                input="float",
                optional=True,
                low=0.0,
                high=2592000.0,
            ),
        ),
        (),
    ),
    "access": KindSpec(
        "access",
        "访问令牌",
        False,
        False,
        (
            FieldSpec(
                "grace_hours",
                "旧令牌宽限小时",
                input="int",
                low=1,
                high=168,
                optional=True,
            ),
            FieldSpec(
                "previous_until",
                "旧令牌可用到",
                "AI_MEMORY_PREVIOUS_TOKEN_UNTIL",
                optional=True,
                readonly=True,
            ),
        ),
        (
            _field("token", "令牌", "AI_MEMORY_ACCESS_TOKEN"),
            FieldSpec(
                "previous_token",
                "旧令牌",
                "AI_MEMORY_PREVIOUS_TOKEN",
                hidden=True,
            ),
        ),
    ),
    "alert": KindSpec(
        "alert",
        "告警",
        False,
        False,
        (
            FieldSpec("webhook_url", "Webhook 地址", "AI_MEMORY_ALERT_WEBHOOK_URL", optional=True),
            FieldSpec(
                "search_ms",
                "慢检索毫秒",
                "AI_MEMORY_ALERT_SEARCH_MS",
                input="int",
                low=1,
                high=600_000,
                optional=True,
            ),
            FieldSpec(
                "abstain_min",
                "拒答最少样本",
                "AI_MEMORY_ALERT_ABSTAIN_MIN",
                input="int",
                low=1,
                high=50,
                optional=True,
            ),
            FieldSpec(
                "abstain_ratio",
                "拒答比例",
                "AI_MEMORY_ALERT_ABSTAIN_RATIO",
                input="float",
                low=0,
                high=1,
                optional=True,
            ),
            FieldSpec(
                "queue_depth",
                "队列深度",
                "AI_MEMORY_ALERT_QUEUE_DEPTH",
                input="int",
                low=1,
                high=1_000_000,
                optional=True,
            ),
            FieldSpec(
                "cooldown_s",
                "冷却秒数",
                "AI_MEMORY_ALERT_COOLDOWN_S",
                input="int",
                low=0,
                high=86_400,
                optional=True,
            ),
        ),
        (FieldSpec("webhook_secret", "签名密钥", "AI_MEMORY_ALERT_WEBHOOK_SECRET"),),
    ),
    "audit": KindSpec(
        "audit",
        "审计外送",
        False,
        False,
        (FieldSpec("webhook_url", "Webhook 地址", "AI_MEMORY_AUDIT_WEBHOOK_URL", optional=True),),
        (FieldSpec("webhook_secret", "签名密钥", "AI_MEMORY_AUDIT_WEBHOOK_SECRET"),),
    ),
    "cache": KindSpec(
        "cache",
        "查询向量缓存",
        True,
        False,
        (
            FieldSpec(
                "backend",
                "后端",
                "AI_MEMORY_EMBED_CACHE_BACKEND",
                choices=_CACHE_BACKEND_CHOICES,
            ),
        ),
        (_field("url", "地址"),),
    ),
    "queue": KindSpec(
        "queue",
        "整理队列",
        True,
        False,
        (
            FieldSpec(
                "backend",
                "后端",
                "AI_MEMORY_DISTILL_BACKEND",
                choices=_QUEUE_BACKEND_CHOICES,
            ),
            FieldSpec("stream", "流名称", "AI_MEMORY_NATS_STREAM", optional=True),
            FieldSpec("subject", "主题", "AI_MEMORY_NATS_SUBJECT", optional=True),
            FieldSpec("durable", "消费者名", "AI_MEMORY_NATS_DURABLE", optional=True),
        ),
        (_field("url", "地址"),),
    ),
    "parser": KindSpec(
        "parser",
        "文档解析",
        True,
        False,
        (
            FieldSpec(
                "strategy",
                "策略",
                "AI_MEMORY_DOC_PARSER",
                choices=document_parser.STRATEGY_VALUES,
            ),
            FieldSpec("doc_dir", "文档目录", "AI_MEMORY_DOC_DIR"),
            FieldSpec("suffixes", "文件类型", "AI_MEMORY_DOC_SUFFIXES", optional=True),
            FieldSpec(
                "run_mode",
                "执行策略",
                choices=document_parser.RUN_MODE_VALUES,
                optional=True,
            ),
            FieldSpec("run_at", "执行时间", input="time", optional=True),
        ),
        (),
    ),
}

# Rows saved while Chroma was still in the layout may still carry these keys.
# They are dropped on read and on the next save. The ciphertext is opened with
# the stored public JSON before that drop, so existing rows still decrypt.
_RETIRED_PUBLIC: dict[str, frozenset[str]] = {
    "app": frozenset({"chroma_path", "history_db"}),
    # The daily clock became an interval. Old rows may still store the HH:MM.
    "runtime": frozenset({"triage_at"}),
}


def _without_retired(kind: str, public: Mapping[str, Any]) -> dict[str, Any]:
    retired = _RETIRED_PUBLIC.get(kind)
    if not retired:
        return dict(public)
    return {key: value for key, value in public.items() if key not in retired}


_STORAGE_PROVIDERS = (
    ("s3", "S3"),
    ("oss", "OSS"),
    ("minio", "MinIO"),
    ("ftp", "FTP"),
    ("webdav", "WebDAV"),
)
_STORAGE_TARGET = {"s3": "s3", "oss": "oss", "minio": "s3", "ftp": "ftp", "webdav": "webdav"}
# One default across the whole page: cache with its connections, queue with NATS,
# and every object-storage implementation including the older single-purpose rows.
_DEFAULT_GROUPS = (
    ("cache", "redis", "garnet"),
    ("queue", "nats"),
    ("storage", "s3", "ftp", "webdav"),
)


# Keys the migration script is allowed to lift out of `.env`.
ENV_SECRET_KEYS = tuple(
    field.env
    for spec in KINDS.values()
    for field in (*spec.public, *spec.secret)
    if field.env and field.name not in {"model", "base_url", "dims", "backend"}
)


def secrets_path() -> Path:
    raw = os.getenv("AI_MEMORY_SECRETS_PATH", "").strip()
    return Path(raw) if raw else ROOT / "data" / "secrets.sqlite"


def key_path() -> Path:
    raw = os.getenv("AI_MEMORY_SECRETS_KEY_FILE", "").strip()
    return Path(raw) if raw else ROOT / "data" / "secrets.key"


def resolve_key() -> str:
    """The wrapping key. The environment wins over the key file."""
    env = os.getenv("AI_MEMORY_SECRETS_KEY", "").strip()
    if env:
        return env
    path = key_path()
    if not path.is_file():
        return ""
    return path.read_text().strip()


def overlay_disabled() -> bool:
    return os.getenv("AI_MEMORY_SECRETS_OVERLAY", "1").strip().lower() in {
        "0",
        "false",
        "no",
        "off",
    }


def _tighten(path: Path) -> None:
    for suffix in ("", "-wal", "-shm"):
        sibling = Path(f"{path}{suffix}")
        if sibling.exists():
            os.chmod(sibling, 0o600)


def _connect(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path, timeout=5, check_same_thread=False, isolation_level=None)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("PRAGMA synchronous=FULL")
    connection.execute("PRAGMA busy_timeout=5000")
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        )
        """
    )
    _ensure_profile_table(connection)
    _tighten(path)
    return connection


def _create_profile_table(connection: sqlite3.Connection) -> None:
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS profile (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            kind TEXT NOT NULL,
            name TEXT NOT NULL,
            selected INTEGER NOT NULL,
            public_json TEXT NOT NULL,
            suite TEXT NOT NULL DEFAULT 'sm4-hmac-sm3',
            salt BLOB NOT NULL DEFAULT X'',
            iv BLOB NOT NULL,
            ciphertext BLOB NOT NULL,
            mac BLOB NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            deleted_at TEXT NOT NULL DEFAULT '',
            UNIQUE (kind, name)
        )
        """
    )


def _ensure_profile_table(connection: sqlite3.Connection) -> None:
    """Add the auto-increment id and logical-delete marker to old stores."""
    _create_profile_table(connection)
    columns = {row[1] for row in connection.execute("PRAGMA table_info(profile)")}
    if "suite" not in columns:
        connection.execute(
            "ALTER TABLE profile ADD COLUMN suite TEXT NOT NULL DEFAULT 'sm4-hmac-sm3'"
        )
    if "salt" not in columns:
        connection.execute("ALTER TABLE profile ADD COLUMN salt BLOB NOT NULL DEFAULT X''")
    if "deleted_at" not in columns:
        connection.execute("ALTER TABLE profile ADD COLUMN deleted_at TEXT NOT NULL DEFAULT ''")
    if "id" in columns:
        return
    connection.execute("BEGIN IMMEDIATE")
    try:
        columns = {row[1] for row in connection.execute("PRAGMA table_info(profile)")}
        if "id" in columns:
            connection.execute("COMMIT")
            return
        connection.execute("ALTER TABLE profile RENAME TO profile_legacy")
        _create_profile_table(connection)
        connection.execute(
            """
            INSERT INTO profile (
                kind, name, selected, public_json, suite, salt, iv, ciphertext, mac,
                created_at, updated_at, deleted_at
            )
            SELECT kind, name, selected, public_json, suite, salt, iv, ciphertext, mac,
                   created_at, updated_at, deleted_at
            FROM profile_legacy
            ORDER BY rowid
            """
        )
        connection.execute("DROP TABLE profile_legacy")
        connection.execute("COMMIT")
    except Exception:
        connection.execute("ROLLBACK")
        raise


def _canonical(public: Mapping[str, Any]) -> str:
    return json.dumps(public, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _aad(kind: str, name: str, public: Mapping[str, Any]) -> bytes:
    return f"{kind}\n{name}\n{_canonical(public)}".encode()


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _meta_get(connection: sqlite3.Connection, key: str) -> str | None:
    row = connection.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return None if row is None else str(row["value"])


def _meta_set(connection: sqlite3.Connection, key: str, value: str) -> None:
    connection.execute(
        """
        INSERT INTO meta (key, value) VALUES (?, ?)
        ON CONFLICT(key) DO UPDATE SET value = excluded.value
        """,
        (key, value),
    )


def _load_or_create_salt(connection: sqlite3.Connection) -> bytes:
    raw = _meta_get(connection, "salt")
    if raw is None:
        salt = os.urandom(32)
        _meta_set(connection, "salt", salt.hex())
        return salt
    try:
        salt = bytes.fromhex(raw)
    except ValueError as exc:
        raise SecretError("密钥库已损坏") from exc
    if len(salt) < 16:
        raise SecretError("密钥库已损坏")
    return salt


def _ensure_policy(connection: sqlite3.Connection) -> None:
    """A store with rows keeps SM4. An empty store starts on the international suite."""
    raw = _meta_get(connection, "suite")
    if not raw or not cipher_suite.known(raw):
        count = connection.execute("SELECT COUNT(*) FROM profile").fetchone()[0]
        chosen = cipher_suite.NEW_STORE if count == 0 else cipher_suite.SM4
        _meta_set(connection, "suite", chosen)
    if _meta_get(connection, "rotate_days") is None:
        _meta_set(connection, "rotate_days", "90")
    if _meta_get(connection, "rotated_at") is None:
        _meta_set(connection, "rotated_at", _now())


def _aad_for(suite: str, kind: str, name: str, public: Mapping[str, Any]) -> bytes:
    body = _aad(kind, name, public)
    if suite == cipher_suite.SM4:
        return body
    return suite.encode() + b"\n" + body


def _seal_bytes(
    suite: str,
    key: bytes,
    store_salt: bytes,
    kind: str,
    name: str,
    public: Mapping[str, Any],
    payload: bytes,
) -> tuple[bytes, bytes, bytes, bytes]:
    try:
        return cipher_suite.seal(
            suite, key, store_salt, payload, _aad_for(suite, kind, name, public)
        )
    except gm_cipher.CryptoError as exc:
        raise SecretError("没能写入这条配置") from exc


def _row_suite(row: sqlite3.Row) -> str:
    if "suite" not in row.keys():
        return cipher_suite.SM4
    raw = str(row["suite"] or "")
    if not cipher_suite.known(raw):
        raise SecretError("密钥库已损坏")
    return raw


def _row_bytes(row: sqlite3.Row, column: str) -> bytes:
    if column not in row.keys() or row[column] is None:
        return b""
    return bytes(row[column])


def _parse_time(value: str) -> datetime | None:
    if not value:
        return None
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        return None
    if moment.tzinfo is None:
        return moment.replace(tzinfo=UTC)
    return moment


def _next_rotate(rotated_at: str, days: int) -> str | None:
    moment = _parse_time(rotated_at)
    if moment is None or days <= 0:
        return None
    return (moment + timedelta(days=days)).isoformat()


def _read_key(path: Path) -> str:
    if not path.is_file():
        return ""
    return path.read_text().strip()


def _write_secret_file(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = Path(f"{path}.tmp")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(descriptor, text.encode() + b"\n")
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
    os.chmod(temporary, 0o600)
    os.replace(temporary, path)
    os.chmod(path, 0o600)


def _promote_next() -> None:
    current = key_path()
    pending = Path(f"{current}.next")
    previous = Path(f"{current}.prev")
    if current.is_file():
        os.chmod(current, 0o600)
        os.replace(current, previous)
        os.chmod(previous, 0o600)
    os.replace(pending, current)
    os.chmod(current, 0o600)


def _open_or_raise(path: Path, key: str) -> SecretStore:
    try:
        return SecretStore.open(path, key)
    except SecretError:
        raise
    except Exception as exc:
        raise SecretError("打不开密钥库") from exc


@contextmanager
def _key_file_lock() -> Iterator[None]:
    path = Path(f"{key_path()}.lock")
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    os.chmod(path, 0o600)
    fcntl.flock(descriptor, fcntl.LOCK_EX)
    try:
        yield
    finally:
        fcntl.flock(descriptor, fcntl.LOCK_UN)
        os.close(descriptor)


class SecretStore:
    """One secrets file. Public fields can be listed; secret fields stay sealed."""

    def __init__(self, connection: sqlite3.Connection, wrapping_key: bytes, salt: bytes) -> None:
        self._conn = connection
        self._key = wrapping_key
        self._salt = salt
        self._lock = threading.RLock()

    @classmethod
    def open(cls, path: Path, wrapping_key: str) -> SecretStore:
        key = wrapping_key.strip().encode()
        if not key:
            raise SecretError("还没有解密密钥")
        connection = _connect(path)
        try:
            salt = _load_or_create_salt(connection)
            _ensure_policy(connection)
            store = cls(connection, key, salt)
            row = connection.execute(
                """
                SELECT kind, name, public_json, suite, salt, iv, ciphertext, mac
                FROM profile LIMIT 1
                """
            ).fetchone()
            if row is not None:
                _open_row(store, str(row["kind"]), row)
        except Exception:
            connection.close()
            raise
        return store

    def close(self) -> None:
        self._conn.close()

    def list_public(self, kind: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT id, name, selected, public_json, suite, salt, iv, ciphertext, mac
                FROM profile WHERE kind = ? AND deleted_at = '' ORDER BY name
                """,
                (kind,),
            ).fetchall()
        found: list[dict[str, Any]] = []
        for row in rows:
            try:
                public = json.loads(row["public_json"])
            except json.JSONDecodeError:
                public = {}
            if not isinstance(public, dict):
                public = {}
            public = _without_retired(kind, public)
            item: dict[str, Any] = {
                "id": int(row["id"]),
                "name": row["name"],
                "selected": bool(row["selected"]),
                "public": public,
            }
            masked = self._masked_urls(kind, row)
            if masked:
                item["masked"] = masked
            found.append(item)
        return found

    def _masked_urls(self, kind: str, row: sqlite3.Row) -> dict[str, str]:
        """Addresses are secrets; the settings page still needs to show where they point."""
        spec = KINDS.get(kind)
        if spec is None or not any(field.name == "url" for field in spec.secret):
            return {}
        try:
            _, secret = _open_row(self, kind, row)
        except SecretError:
            return {}
        masked: dict[str, str] = {}
        for field in spec.secret:
            if field.name != "url":
                continue
            value = _mask_url(secret.get(field.name, ""))
            if value:
                masked[field.name] = value
        return masked

    def has_selected(self, kind: str) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM profile WHERE kind = ? AND selected = 1 AND deleted_at = ''",
                (kind,),
            ).fetchone()
        return row is not None

    def get_selected(self, kind: str) -> tuple[dict[str, Any], dict[str, str]] | None:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT name, public_json, suite, salt, iv, ciphertext, mac
                FROM profile WHERE kind = ? AND selected = 1 AND deleted_at = ''
                """,
                (kind,),
            ).fetchone()
        if row is None:
            return None
        public, secret = _open_row(self, kind, row)
        return _without_retired(kind, public), secret

    def get_profile(self, kind: str, name: str) -> tuple[dict[str, Any], dict[str, str]] | None:
        """One saved row with its decrypted secrets. Missing rows return None."""
        with self._lock:
            row = self._conn.execute(
                """
                SELECT name, public_json, suite, salt, iv, ciphertext, mac
                FROM profile WHERE kind = ? AND name = ? AND deleted_at = ''
                """,
                (kind, name),
            ).fetchone()
        if row is None:
            return None
        public, secret = _open_row(self, kind, row)
        return _without_retired(kind, public), secret

    def save(
        self,
        kind: str,
        name: str,
        public: Mapping[str, Any],
        secret: Mapping[str, str],
        *,
        select: bool,
    ) -> None:
        spec = KINDS.get(kind)
        merged_secret = dict(secret)
        stored_public, stored = self._stored_profile(kind, name)
        for key, value in stored.items():
            if key not in merged_secret or not str(merged_secret[key] or "").strip():
                merged_secret[key] = value
        for key, value in list(merged_secret.items()):
            if key != "url" or URL_MASK not in str(value):
                continue
            # 表单把脱敏地址原样交回来时，只换掉密码那一段
            restored = unmask_url(str(value), str(stored.get(key, "")))
            if URL_MASK in restored:
                raise SecretError("地址里的密码还是 ***，请填写真实密码")
            merged_secret[key] = restored
        checked_public, checked_secret = _validate(spec, kind, name, public, merged_secret)
        if kind == "llm" and checked_public.get("eval_generate") is not True:
            checked_public.pop("eval_generate", None)
        if kind == "access":
            _rotate_access_token(stored, stored_public, checked_public, checked_secret)
        payload = json.dumps(
            checked_secret, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode()
        stamp = _now()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                existing = self._conn.execute(
                    "SELECT name FROM profile WHERE kind = ? AND deleted_at = ''",
                    (kind,),
                ).fetchall()
                names = {str(row["name"]) for row in existing}
                if spec is not None and not spec.multiple and names and name not in names:
                    current = next(iter(names))
                    raise SecretError(f"这个种类只能有一条，请沿用「{current}」")
                suite = self.suite()
                record_salt, iv, ciphertext, mac = _seal_bytes(
                    suite, self._key, self._salt, kind, name, checked_public, payload
                )
                already = name in names and _row_selected(self._conn, kind, name)
                chosen = select or already or not _group_has_selected(self._conn, kind)
                if len(_default_group(kind)) == 1:
                    chosen = select or not names or already
                if chosen:
                    _clear_selected(self._conn, kind)
                self._conn.execute(
                    """
                    INSERT INTO profile (
                        kind, name, selected, public_json, suite, salt, iv, ciphertext, mac,
                        created_at, updated_at, deleted_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '')
                    ON CONFLICT (kind, name) DO UPDATE SET
                        selected = excluded.selected,
                        public_json = excluded.public_json,
                        suite = excluded.suite,
                        salt = excluded.salt,
                        iv = excluded.iv,
                        ciphertext = excluded.ciphertext,
                        mac = excluded.mac,
                        updated_at = excluded.updated_at,
                        deleted_at = ''
                    """,
                    (
                        kind,
                        name,
                        1 if chosen else 0,
                        _canonical(checked_public),
                        suite,
                        record_salt,
                        iv,
                        ciphertext,
                        mac,
                        stamp,
                        stamp,
                    ),
                )
                if kind == "llm" and checked_public.get("eval_generate") is True:
                    _clear_other_eval_generate(self, name)
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def _stored_profile(self, kind: str, name: str) -> tuple[dict[str, Any], dict[str, str]]:
        """Public fields and secrets already saved, so a partial edit keeps them."""
        with self._lock:
            row = self._conn.execute(
                """
                SELECT name, selected, public_json, suite, salt, iv, ciphertext, mac
                FROM profile WHERE kind = ? AND name = ? AND deleted_at = ''
                """,
                (kind, name),
            ).fetchone()
        if row is None:
            return {}, {}
        try:
            public = json.loads(row["public_json"])
        except json.JSONDecodeError:
            public = {}
        if not isinstance(public, dict):
            public = {}
        _, secret = _open_row(self, kind, row)
        return public, secret

    def update_public(self, kind: str, name: str, public: Mapping[str, Any]) -> None:
        """Rewrite the public fields of one row, keeping its secrets and default flag."""
        with self._lock:
            row = self._conn.execute(
                """
                SELECT name, selected, public_json, suite, salt, iv, ciphertext, mac
                FROM profile WHERE kind = ? AND name = ? AND deleted_at = ''
                """,
                (kind, name),
            ).fetchone()
        if row is None:
            raise SecretError("这条配置不存在")
        _, secret = _open_row(self, kind, row)
        self.save(kind, name, public, secret, select=bool(row["selected"]))

    def select(self, kind: str, name: str) -> None:
        if kind not in KINDS and not _KIND.fullmatch(kind):
            raise SecretError("种类无效")
        if not _NAME.fullmatch(name):
            raise SecretError("名字无效")
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                row = self._conn.execute(
                    "SELECT 1 FROM profile WHERE kind = ? AND name = ? AND deleted_at = ''",
                    (kind, name),
                ).fetchone()
                if row is None:
                    raise SecretError("没有这条配置")
                _clear_selected(self._conn, kind)
                self._conn.execute(
                    """
                    UPDATE profile SET selected = 1, updated_at = ?
                    WHERE kind = ? AND name = ? AND deleted_at = ''
                    """,
                    (_now(), kind, name),
                )
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def delete(self, kind: str, name: str) -> None:
        """Mark one saved row deleted. A selected parser row can go; other kinds cannot."""
        if kind not in KINDS and not _KIND.fullmatch(kind):
            raise SecretError("种类无效")
        if not _NAME.fullmatch(name):
            raise SecretError("名字无效")
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                row = self._conn.execute(
                    """
                    SELECT selected FROM profile
                    WHERE kind = ? AND name = ? AND deleted_at = ''
                    """,
                    (kind, name),
                ).fetchone()
                if row is None:
                    raise SecretError("没有这条配置")
                stamp = _now()
                if bool(row["selected"]) and kind != "parser":
                    raise SecretError("这是当前默认配置，请先把其他配置设为默认再删除")
                if bool(row["selected"]) and kind == "parser":
                    successor = self._conn.execute(
                        """
                        SELECT name FROM profile
                        WHERE kind = ? AND name != ? AND deleted_at = ''
                        ORDER BY updated_at DESC, name
                        LIMIT 1
                        """,
                        (kind, name),
                    ).fetchone()
                    _clear_selected(self._conn, kind)
                    if successor is not None:
                        self._conn.execute(
                            """
                            UPDATE profile SET selected = 1, updated_at = ?
                            WHERE kind = ? AND name = ? AND deleted_at = ''
                            """,
                            (stamp, kind, str(successor["name"])),
                        )
                self._conn.execute(
                    """
                    UPDATE profile SET selected = 0, updated_at = ?, deleted_at = ?
                    WHERE kind = ? AND name = ? AND deleted_at = ''
                    """,
                    (stamp, stamp, kind, name),
                )
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def suite(self) -> str:
        with self._lock:
            raw = _meta_get(self._conn, "suite")
        if raw and cipher_suite.known(raw):
            return raw
        return cipher_suite.SM4

    def rotate_days(self) -> int:
        with self._lock:
            raw = _meta_get(self._conn, "rotate_days")
        try:
            days = int(raw) if raw is not None else 90
        except ValueError:
            return 90
        if days < 0 or days > 3650:
            return 90
        return days

    def rotation_due(self) -> bool:
        days = self.rotate_days()
        if days <= 0:
            return False
        with self._lock:
            raw = _meta_get(self._conn, "rotated_at")
        moment = _parse_time(raw or "")
        if moment is None:
            return False
        return datetime.now(UTC) >= moment + timedelta(days=days)

    def crypto_view(self) -> dict[str, Any]:
        """Public description of the cipher. The private key is not included."""
        suite = self.suite()
        days = self.rotate_days()
        with self._lock:
            rotated = _meta_get(self._conn, "rotated_at") or ""
            key = self._key
            salt = self._salt
        return {
            "suite": suite,
            "suites": cipher_suite.describe(),
            "rotate_days": days,
            "rotated_at": rotated,
            "next_rotate_at": _next_rotate(rotated, days),
            "public_key": cipher_suite.public_key(suite, key, salt),
            "key_in_environment": bool(os.getenv("AI_MEMORY_SECRETS_KEY", "").strip()),
            "due": self.rotation_due(),
        }

    def apply_crypto(self, *, suite: str | None, rotate_days: int | None, rotate_now: bool) -> None:
        if suite is None and rotate_days is None and not rotate_now:
            raise SecretError("没有要改的加密策略")
        if suite is not None and not cipher_suite.known(suite):
            raise SecretError("加密策略无效")
        if rotate_days is not None:
            if isinstance(rotate_days, bool) or not isinstance(rotate_days, int):
                raise SecretError("轮换天数无效")
            if not 0 <= rotate_days <= 3650:
                raise SecretError("轮换天数要在 0 到 3650 之间，0 表示不自动轮换")
            with self._lock:
                _meta_set(self._conn, "rotate_days", str(rotate_days))
        target = suite if suite is not None else self.suite()
        if rotate_now or (suite is not None and suite != self.suite()):
            self.rotate(target)

    def rotate(self, suite: str | None = None) -> None:
        """New wrapping key, store salt, and X25519 key. Every row gets a new nonce."""
        if os.getenv("AI_MEMORY_SECRETS_KEY", "").strip():
            raise SecretError(
                "解密密钥来自环境变量 AI_MEMORY_SECRETS_KEY，不能轮换。"
                "去掉它，只保留密钥文件之后再轮换。"
            )
        target = self.suite() if suite is None else suite
        if not cipher_suite.known(target):
            raise SecretError("加密策略无效")
        new_text = secrets.token_urlsafe(32)
        new_salt = os.urandom(32)
        pending = Path(f"{key_path()}.next")
        with _key_file_lock():
            _write_secret_file(pending, new_text)
            try:
                self._rewrap(target, new_text.encode(), new_salt)
            except Exception:
                pending.unlink(missing_ok=True)
                raise
            _promote_next()

    def _rewrap(self, suite: str, new_key: bytes, new_salt: bytes) -> None:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                rows = self._conn.execute(
                    """
                    SELECT kind, name, public_json, suite, salt, iv, ciphertext, mac
                    FROM profile
                    """
                ).fetchall()
                opened: list[tuple[Any, dict[str, Any], dict[str, str]]] = []
                for row in rows:
                    public, secret = _open_row(self, str(row["kind"]), row)
                    opened.append((row, public, secret))
                old_key, old_salt = self._key, self._salt
                self._key, self._salt = new_key, new_salt
                try:
                    stamp = _now()
                    for row, public, secret in opened:
                        payload = json.dumps(
                            secret,
                            ensure_ascii=False,
                            sort_keys=True,
                            separators=(",", ":"),
                        ).encode()
                        record_salt, iv, ciphertext, mac = _seal_bytes(
                            suite,
                            new_key,
                            new_salt,
                            str(row["kind"]),
                            str(row["name"]),
                            public,
                            payload,
                        )
                        self._conn.execute(
                            """
                            UPDATE profile
                            SET suite = ?, salt = ?, iv = ?, ciphertext = ?, mac = ?,
                                updated_at = ?
                            WHERE kind = ? AND name = ?
                            """,
                            (
                                suite,
                                record_salt,
                                iv,
                                ciphertext,
                                mac,
                                stamp,
                                row["kind"],
                                row["name"],
                            ),
                        )
                    _meta_set(self._conn, "salt", new_salt.hex())
                    _meta_set(self._conn, "suite", suite)
                    _meta_set(self._conn, "rotated_at", stamp)
                    self._conn.execute("COMMIT")
                except Exception:
                    self._key, self._salt = old_key, old_salt
                    raise
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def export_environ(self) -> dict[str, str]:
        """Selected profiles as environment assignments. Empty when the key is wrong."""
        values: dict[str, str] = {}
        storage = self.get_selected("storage")
        skip = {"cache", "queue", "storage"}
        if storage is not None:
            skip.update({"s3", "ftp", "webdav"})
        for kind, spec in KINDS.items():
            if kind in skip or spec.retired:
                continue
            opened = self.get_selected(kind)
            if opened is None:
                continue
            public, secret = opened
            if kind == "neo4j" and not str(public.get("uri") or "").strip():
                continue
            for field in spec.public:
                if kind == "parser" and field.name == "suffixes" and field.env:
                    raw = public.get(field.name, "")
                    text = str(raw).strip() if raw is not None else ""
                    values[field.env] = text or "md"
                    continue
                if not field.env or field.name not in public:
                    continue
                value = public[field.name]
                if field.optional and (value is None or value == ""):
                    continue
                values[field.env] = _env_text(value)
            for field in spec.secret:
                if field.env and field.name in secret and secret[field.name]:
                    values[field.env] = secret[field.name]
        if storage is not None:
            _export_storage(storage[0], storage[1], values)
        if storage is not None and "AI_MEMORY_BACKUP_TARGET" in values:
            replicas: list[dict[str, Any]] = []
            for profile in self.list_public("storage"):
                if profile.get("selected"):
                    continue
                public = profile.get("public") or {}
                if public.get("secondary") is not True:
                    continue
                opened = self.get_profile("storage", str(profile["name"]))
                if opened is None:
                    continue
                item = _storage_replica(opened[0], opened[1])
                if item is not None:
                    replicas.append(item)
            if replicas:
                values["AI_MEMORY_BACKUP_REPLICAS_JSON"] = json.dumps(
                    replicas, ensure_ascii=False, separators=(",", ":")
                )
        _export_endpoint(self, "cache", "AI_MEMORY_EMBED_CACHE_BACKEND", values)
        _export_endpoint(self, "queue", "AI_MEMORY_DISTILL_BACKEND", values)
        _export_queue_names(self, values)
        _export_connection_backend(
            self,
            "cache",
            "AI_MEMORY_EMBED_CACHE_BACKEND",
            (("redis", "redis"), ("garnet", "garnet")),
            values,
        )
        _export_connection_backend(
            self, "queue", "AI_MEMORY_DISTILL_BACKEND", (("nats", "nats"),), values
        )
        return values


def _default_group(kind: str) -> tuple[str, ...]:
    for group in _DEFAULT_GROUPS:
        if kind in group:
            return group
    return (kind,)


def _clear_other_eval_generate(store: SecretStore, keep: str) -> None:
    """One llm row is the question-generation model. Drop the mark on the others.

    The public fields are part of the encryption tag, so a cleared row is sealed again.
    """
    rows = store._conn.execute(
        """
        SELECT name, public_json, suite, salt, iv, ciphertext, mac
        FROM profile
        WHERE kind = 'llm' AND name != ? AND deleted_at = ''
        """,
        (keep,),
    ).fetchall()
    stamp = _now()
    for row in rows:
        public, secret = _open_row(store, "llm", row)
        if public.get("eval_generate") is not True:
            continue
        public.pop("eval_generate", None)
        payload = json.dumps(
            secret, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode()
        suite = _row_suite(row)
        record_salt, iv, ciphertext, mac = _seal_bytes(
            suite, store._key, store._salt, "llm", str(row["name"]), public, payload
        )
        store._conn.execute(
            """
            UPDATE profile
            SET public_json = ?, suite = ?, salt = ?, iv = ?, ciphertext = ?, mac = ?,
                updated_at = ?
            WHERE kind = 'llm' AND name = ? AND deleted_at = ''
            """,
            (
                _canonical(public),
                suite,
                record_salt,
                iv,
                ciphertext,
                mac,
                stamp,
                str(row["name"]),
            ),
        )


def eval_generate_profile() -> tuple[str, dict[str, Any], dict[str, str]] | None:
    """The llm row marked for question generation. None means use the default llm."""
    store = open_default()
    try:
        with store._lock:
            rows = store._conn.execute(
                """
                SELECT name, public_json, suite, salt, iv, ciphertext, mac, updated_at
                FROM profile
                WHERE kind = 'llm' AND deleted_at = ''
                ORDER BY updated_at DESC, name
                """
            ).fetchall()
        marked: list[tuple[str, dict[str, Any], dict[str, str]]] = []
        for row in rows:
            public, secret = _open_row(store, "llm", row)
            if public.get("eval_generate") is True:
                marked.append((str(row["name"]), public, secret))
        if not marked:
            return None
        return marked[0]
    finally:
        store.close()


def _clear_selected(connection: sqlite3.Connection, kind: str) -> None:
    for sibling in _default_group(kind):
        connection.execute("UPDATE profile SET selected = 0 WHERE kind = ?", (sibling,))


def _group_has_selected(connection: sqlite3.Connection, kind: str) -> bool:
    for sibling in _default_group(kind):
        row = connection.execute(
            "SELECT 1 FROM profile WHERE kind = ? AND selected = 1 AND deleted_at = ''",
            (sibling,),
        ).fetchone()
        if row is not None:
            return True
    return False


def _row_selected(connection: sqlite3.Connection, kind: str, name: str) -> bool:
    row = connection.execute(
        """
        SELECT selected FROM profile
        WHERE kind = ? AND name = ? AND deleted_at = ''
        """,
        (kind, name),
    ).fetchone()
    return row is not None and bool(row["selected"])


def _storage_replica(public: Mapping[str, Any], secret: Mapping[str, str]) -> dict[str, Any] | None:
    """One storage profile as a serializable backup target."""
    provider = str(public.get("provider") or "")
    target = _STORAGE_TARGET.get(provider)
    if target is None:
        return None
    item: dict[str, Any] = {
        "target": target,
        "tls": bool(public.get("https", True)),
    }
    if provider in {"s3", "oss", "minio"}:
        item.update(
            {
                "s3_endpoint": str(public.get("endpoint") or ""),
                "s3_bucket": str(public.get("bucket") or ""),
                "s3_region": str(public.get("region") or "us-east-1"),
                "s3_prefix": str(public.get("prefix") or "ai-memory"),
                "s3_path_style": bool(public.get("path_style")),
                "s3_access_key": str(secret.get("access_key") or ""),
                "s3_secret_key": str(secret.get("secret_key") or ""),
            }
        )
        return item
    if provider == "ftp":
        item.update(
            {
                "ftp_host": str(public.get("host") or ""),
                "ftp_port": int(public.get("port") or 21),
                "ftp_dir": str(public.get("directory") or "/"),
                "ftp_passive": bool(public.get("passive", True)),
                "ftp_user": str(secret.get("user") or ""),
                "ftp_password": str(secret.get("password") or ""),
            }
        )
        return item
    item.update(
        {
            "webdav_url": str(public.get("url") or ""),
            "webdav_user": str(secret.get("user") or ""),
            "webdav_password": str(secret.get("password") or ""),
        }
    )
    return item


def _export_storage(
    public: Mapping[str, Any],
    secret: Mapping[str, str],
    values: dict[str, str],
) -> None:
    """Export the primary storage profile, plus optional independent replicas."""
    item = _storage_replica(public, secret)
    if item is None:
        return
    provider = str(public.get("provider") or "")
    target = item["target"]
    values["AI_MEMORY_BACKUP_TARGET"] = target
    values["AI_MEMORY_BACKUP_TLS"] = "true" if item["tls"] else "false"
    if provider in {"s3", "oss", "minio"}:
        values["AI_MEMORY_S3_ENDPOINT"] = item["s3_endpoint"]
        values["AI_MEMORY_S3_BUCKET"] = item["s3_bucket"]
        values["AI_MEMORY_S3_REGION"] = item["s3_region"]
        values["AI_MEMORY_S3_PREFIX"] = item["s3_prefix"]
        values["AI_MEMORY_S3_PATH_STYLE"] = "true" if item["s3_path_style"] else "false"
        if item["s3_access_key"]:
            values["AI_MEMORY_S3_ACCESS_KEY"] = item["s3_access_key"]
        if item["s3_secret_key"]:
            values["AI_MEMORY_S3_SECRET_KEY"] = item["s3_secret_key"]
    elif provider == "ftp":
        values["AI_MEMORY_FTP_HOST"] = item["ftp_host"]
        values["AI_MEMORY_FTP_PORT"] = str(item["ftp_port"])
        values["AI_MEMORY_FTP_DIR"] = item["ftp_dir"]
        values["AI_MEMORY_FTP_PASSIVE"] = "true" if item["ftp_passive"] else "false"
        if item["ftp_user"]:
            values["AI_MEMORY_FTP_USER"] = item["ftp_user"]
        if item["ftp_password"]:
            values["AI_MEMORY_FTP_PASSWORD"] = item["ftp_password"]
    else:
        values["AI_MEMORY_WEBDAV_URL"] = item["webdav_url"]
        if item["webdav_user"]:
            values["AI_MEMORY_WEBDAV_USER"] = item["webdav_user"]
        if item["webdav_password"]:
            values["AI_MEMORY_WEBDAV_PASSWORD"] = item["webdav_password"]


def _export_connection_backend(
    store: SecretStore,
    primary: str,
    env_name: str,
    fallbacks: tuple[tuple[str, str], ...],
    values: dict[str, str],
) -> None:
    """A selected Redis, Garnet, or NATS row is the default when the list has none."""
    if store.get_selected(primary) is not None or env_name in values:
        return
    for kind, backend in fallbacks:
        if store.get_selected(kind) is not None:
            values[env_name] = backend
            return


def _export_queue_names(store: SecretStore, values: dict[str, str]) -> None:
    """Stream, subject and durable live on the queue profile, not on .env."""
    opened = store.get_selected("queue")
    if opened is None:
        return
    public, _secret = opened
    for field in KINDS["queue"].public:
        if field.name == "backend" or not field.env:
            continue
        raw = public.get(field.name)
        text = "" if raw is None else str(raw).strip()
        if text:
            values[field.env] = text


def _export_endpoint(store: SecretStore, kind: str, env_name: str, values: dict[str, str]) -> None:
    opened = store.get_selected(kind)
    if opened is None:
        return
    public, secret = opened
    backend = str(public.get("backend") or "").strip()
    if backend:
        values[env_name] = backend
    url = str(secret.get("url") or "").strip()
    if not url:
        return
    if backend == "redis":
        values["AI_MEMORY_REDIS_URL"] = url
    elif backend == "garnet":
        values["AI_MEMORY_GARNET_URL"] = url
    elif backend == "nats":
        values["AI_MEMORY_NATS_URL"] = url


def _open_row(
    self: SecretStore, kind: str, row: sqlite3.Row
) -> tuple[dict[str, Any], dict[str, str]]:
    try:
        public = json.loads(row["public_json"])
    except json.JSONDecodeError as exc:
        raise SecretError("密钥库已损坏") from exc
    if not isinstance(public, dict):
        raise SecretError("密钥库已损坏")
    suite = _row_suite(row)
    try:
        raw = cipher_suite.open_record(
            suite,
            self._key,
            self._salt,
            _row_bytes(row, "salt"),
            _row_bytes(row, "iv"),
            _row_bytes(row, "ciphertext"),
            _row_bytes(row, "mac"),
            _aad_for(suite, kind, str(row["name"]), public),
        )
        secret = json.loads(raw)
    except (gm_cipher.CryptoError, json.JSONDecodeError) as exc:
        raise SecretError("解密密钥打不开这份配置") from exc
    if not isinstance(secret, dict):
        raise SecretError("密钥库已损坏")
    cleaned = {str(key): str(value) for key, value in secret.items() if isinstance(value, str)}
    return public, cleaned


def _url_password(value: str) -> str:
    text = value.strip()
    if "://" in text:
        netloc = urlsplit(text).netloc
        userinfo = netloc.rpartition("@")[0] if "@" in netloc else ""
    else:
        userinfo = text.rpartition("@")[0] if "@" in text else ""
    return userinfo.partition(":")[2] if ":" in userinfo else ""


def unmask_url(new: str, old: str) -> str:
    """Put the saved password back where the form left the mask."""
    if URL_MASK not in new:
        return new
    password = _url_password(old)
    if not password:
        return new
    return new.replace(URL_MASK, password, 1)


def _mask_url(value: str) -> str:
    """Keep an address readable while dropping the password."""
    text = value.strip()
    if not text:
        return ""
    if "://" not in text:
        return text.rpartition("@")[2]
    try:
        parts = urlsplit(text)
    except ValueError:
        return ""
    netloc = parts.netloc
    if "@" in netloc:
        userinfo, _, host = netloc.rpartition("@")
        if ":" in userinfo:
            user = userinfo.split(":", 1)[0]
            netloc = f"{user}:{URL_MASK}@{host}" if user else f"{URL_MASK}@{host}"
    return urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))


def _storage_default(provider: str, field: FieldSpec) -> Any:
    if field.name == "secondary":
        return False
    if field.name == "https":
        return True
    if field.name == "region":
        return "us-east-1"
    if field.name == "prefix":
        return "ai-memory"
    if field.name == "path_style":
        return provider != "s3"
    if field.name == "port":
        return 21
    if field.name == "directory":
        return "/"
    if field.name == "passive":
        return True
    raise SecretError(f"缺少{field.label}")


def _storage_text(label: str, value: Any) -> str:
    if not isinstance(value, str):
        raise SecretError(f"{label}无效")
    text = value.strip()
    if not text:
        raise SecretError(f"缺少{label}")
    if policy.contains_secret(text) or "@" in text:
        raise SecretError(f"{label}里不能放密钥或账号口令")
    return text


def _storage_value(field: FieldSpec, value: Any) -> Any:
    if field.input == "bool":
        if not isinstance(value, bool):
            raise SecretError(f"{field.label}无效")
        return value
    if field.input == "int":
        if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 65535:
            raise SecretError(f"{field.label}必须是 1 到 65535 的整数")
        return value
    text = _storage_text(field.label, value)
    if field.name == "endpoint":
        if "://" in text and not text.startswith(("http://", "https://")):
            raise SecretError("端点要以 http:// 或 https:// 开头")
        if "://" not in text and (any(char.isspace() for char in text) or "/" in text):
            raise SecretError("端点无效")
        return text.rstrip("/")
    if field.name == "url":
        if not text.startswith(("http://", "https://")):
            raise SecretError("地址要以 http:// 或 https:// 开头")
        return text.rstrip("/")
    if field.name == "host" and (
        "://" in text or "/" in text or ":" in text or any(char.isspace() for char in text)
    ):
        raise SecretError("主机无效")
    if field.name == "bucket" and (
        "://" in text or "/" in text or any(char.isspace() for char in text)
    ):
        raise SecretError("桶无效")
    if field.name in {"region", "prefix"} and any(char.isspace() for char in text):
        raise SecretError(f"{field.label}无效")
    return text


def _field_applies(field: FieldSpec, provider: str) -> bool:
    return not field.providers or provider in field.providers


def _validate_storage(
    spec: KindSpec, public: Mapping[str, Any], secret: Mapping[str, str]
) -> tuple[dict[str, Any], dict[str, str]]:
    raw_provider = public.get("provider")
    if not isinstance(raw_provider, str) or raw_provider.strip() not in _STORAGE_TARGET:
        raise SecretError("实现无效")
    provider = raw_provider.strip()
    checked_public: dict[str, Any] = {"provider": provider}
    for field in spec.public:
        if field.name == "provider":
            continue
        if not _field_applies(field, provider):
            if field.name in public and public[field.name] not in ("", None):
                raise SecretError(f"不能保存 {field.name}")
            continue
        if field.name not in public or public[field.name] in ("", None):
            if field.optional:
                checked_public[field.name] = _storage_default(provider, field)
                continue
            raise SecretError(f"缺少{field.label}")
        checked_public[field.name] = _storage_value(field, public[field.name])
    checked_secret: dict[str, str] = {}
    for field in spec.secret:
        raw = secret.get(field.name, "")
        if not isinstance(raw, str):
            raise SecretError(f"{field.label}无效")
        value = raw.strip()
        if not _field_applies(field, provider):
            if value:
                raise SecretError(f"不能保存 {field.name}")
            continue
        if not value:
            raise SecretError(f"缺少{field.label}")
        checked_secret[field.name] = value
    return checked_public, checked_secret


def _validate(
    spec: KindSpec | None,
    kind: str,
    name: str,
    public: Mapping[str, Any],
    secret: Mapping[str, str],
) -> tuple[dict[str, Any], dict[str, str]]:
    if not _KIND.fullmatch(kind):
        raise SecretError("种类无效")
    if not _NAME.fullmatch(name):
        raise SecretError("名字无效")
    if spec is None:
        return _validate_custom(public, secret)
    public = _without_retired(kind, public)
    public_names = {field.name for field in spec.public}
    secret_names = {field.name for field in spec.secret}
    unknown = [key for key in public if key not in public_names]
    unknown += [key for key in secret if key not in secret_names]
    if unknown:
        raise SecretError(f"不能保存 {unknown[0]}")
    if kind == "storage":
        return _validate_storage(spec, public, secret)
    checked_public: dict[str, Any] = {}
    for field in spec.public:
        raw = public.get(field.name)
        empty = raw is None or (isinstance(raw, str) and not raw.strip())
        if empty:
            if not field.optional:
                raise SecretError(f"缺少{field.label}")
            default = _public_default(kind, field.name)
            if default is not None:
                checked_public[field.name] = default
            continue
        checked_public[field.name] = _public_value(kind, field.name, raw, field)
    checked_secret: dict[str, str] = {}
    for field in spec.secret:
        raw = secret.get(field.name, "")
        if not isinstance(raw, str):
            raise SecretError(f"{field.label}无效")
        value = raw.strip()
        if _secret_required(kind, field.name, checked_public) and not value:
            raise SecretError(f"缺少{field.label}")
        if value:
            checked_secret[field.name] = value
    if kind == "parser":
        mode = str(checked_public.get("run_mode") or "")
        if mode == "now":
            checked_public.pop("run_at", None)
        elif mode in {"daily", "once"} and "run_at" not in checked_public:
            raise SecretError("执行时间要写成 HH:MM")
    if kind == "hybrid":
        # The reader lowers max_pool to pool on its own, but that would leave the
        # page showing a number the running process never used. Refuse it here,
        # counting an omitted field as its code default (ai_memory_runtime: 200 / 256).
        pool = checked_public.get("hybrid_pool", 200)
        cap = checked_public.get("hybrid_max_pool", 256)
        if isinstance(pool, int) and isinstance(cap, int) and cap < pool:
            raise SecretError("候选池上限不能小于每通道候选池")
    return checked_public, checked_secret


def _validate_custom(
    public: Mapping[str, Any], secret: Mapping[str, str]
) -> tuple[dict[str, Any], dict[str, str]]:
    if not secret:
        raise SecretError("至少要有一项密钥")
    checked_public: dict[str, Any] = {}
    for key, value in public.items():
        if not isinstance(key, str) or not _NAME.fullmatch(key):
            raise SecretError("字段名无效")
        if isinstance(value, bool) or not isinstance(value, (str, int)):
            raise SecretError(f"{key} 无效")
        if isinstance(value, str):
            text = value.strip()
            if policy.contains_secret(text):
                raise SecretError(f"{key} 里不能放密钥")
            checked_public[key] = text
        else:
            checked_public[key] = value
    checked_secret: dict[str, str] = {}
    for key, value in secret.items():
        if not isinstance(key, str) or not _NAME.fullmatch(key) or not isinstance(value, str):
            raise SecretError("密钥字段无效")
        text = value.strip()
        if not text:
            raise SecretError(f"缺少 {key}")
        checked_secret[key] = text
    return checked_public, checked_secret


def _public_value(kind: str, name: str, value: Any, field: FieldSpec | None = None) -> Any:
    if field is not None and field.input == "bool":
        return _as_bool(name, value)
    if field is not None and field.input == "float":
        return _bounded_number(field, value)
    if field is not None and field.input == "int":
        if field.low is not None or field.high is not None:
            # Declared bounds win: 1..1000 for rrf_k is not a port.
            return _bounded_int(field, value)
        if name == "backup_interval":
            # 0 means disabled; value is seconds, not a port.
            return _non_negative_int(name, value)
        if name == "gap_keep_days":
            days = _non_negative_int(name, value)
            if days < 1:
                raise SecretError("查询缺口保留天数要是正整数")
            return days
        return _as_port(name, value)
    if name in {"ip_allowlist", "ip_denylist"}:
        if not isinstance(value, str):
            raise SecretError("IP 名单要写成逗号分隔的地址或网段")
        from app import http_limits

        setting = "AI_MEMORY_IP_ALLOWLIST" if name == "ip_allowlist" else "AI_MEMORY_IP_DENYLIST"
        try:
            networks = http_limits.parse_ip_networks(value, setting=setting)
        except ValueError as exc:
            raise SecretError(str(exc)) from exc
        return ",".join(str(item) for item in networks)
    if name == "webhook_url":
        if not isinstance(value, str):
            raise SecretError("Webhook 地址无效")
        text = value.strip()
        parsed = urlsplit(text)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise SecretError("Webhook 地址要写成 http 或 https")
        if "@" in text or policy.contains_secret(text):
            raise SecretError("Webhook 地址里不能放账号口令")
        return text
    if name == "dims":
        if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 8192:
            raise SecretError("向量维度必须是 1 到 8192 的整数")
        return value
    if name == "suffixes":
        if not isinstance(value, str):
            raise SecretError("文件类型要写成 md 或 md,txt")
        try:
            found = document_parser.normalize_suffixes(value)
        except document_parser.ParserError as exc:
            raise SecretError(str(exc)) from exc
        return ",".join(found)
    if name == "run_at":
        if not isinstance(value, str):
            raise SecretError("执行时间要写成 HH:MM")
        clock = value.strip()
        if len(clock) == 8 and clock[5] == ":":
            clock = clock[:5]
        if not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", clock):
            raise SecretError("执行时间要写成 HH:MM")
        return clock
    if name in {"gap_cosine_min", "gap_rrf_min"}:
        return _unit_float(name, value)
    if name in {"trust_low", "trust_high"}:
        if not isinstance(value, str):
            raise SecretError(f"{field.label if field is not None else name}无效")
        text = value.strip()
        if not text:
            raise SecretError("字段不能为空")
        if policy.contains_secret(text) or "@" in text:
            raise SecretError("公开字段里不能放密钥或账号口令")
        return text
    if not isinstance(value, str):
        raise SecretError("字段无效")
    text = value.strip()
    if not text:
        raise SecretError("字段不能为空")
    if field is not None and field.choices and text not in field.choices:
        raise SecretError(f"{field.label}无效")
    if name == "backup_at" and not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", text):
        raise SecretError("备份时刻要写成 HH:MM")
    if policy.contains_secret(text) or "@" in text:
        raise SecretError("公开字段里不能放密钥或账号口令")
    if name == "base_url" and not text.startswith(("http://", "https://")):
        raise SecretError("接口地址要以 http:// 或 https:// 开头")
    if name == "backend":
        allowed = _CACHE_BACKENDS if kind == "cache" else _QUEUE_BACKENDS
        if text not in allowed:
            raise SecretError("后端无效")
    if name == "doc_dir":
        try:
            return str(document_parser.validate_doc_dir(text))
        except document_parser.ParserError as exc:
            raise SecretError(str(exc)) from exc
    return text.rstrip("/") if name == "base_url" else text


def _as_bool(name: str, value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        text = value.strip().lower()
        if text in {"true", "1", "on", "yes"}:
            return True
        if text in {"false", "0", "off", "no"}:
            return False
    raise SecretError(f"字段 {name} 必须是布尔值")


def _non_negative_int(name: str, value: Any) -> int:
    if isinstance(value, bool):
        raise SecretError(f"字段 {name} 必须是非负整数")
    if isinstance(value, int):
        number = value
    elif isinstance(value, str) and value.strip().isdigit():
        number = int(value.strip())
    else:
        raise SecretError(f"字段 {name} 必须是非负整数")
    if number < 0:
        raise SecretError(f"字段 {name} 必须 >= 0")
    return number


def _bounded_number(field: FieldSpec, value: Any) -> float:
    """A finite number inside the field's declared bounds."""
    # Labels carry the default in parentheses for the page; errors read better bare.
    label = field.label.split("（", 1)[0].strip()
    if isinstance(value, bool):
        raise SecretError(f"{label}要是数字")
    if isinstance(value, (int, float)):
        number = float(value)
    elif isinstance(value, str):
        try:
            number = float(value.strip())
        except ValueError as exc:
            raise SecretError(f"{label}要是数字") from exc
    else:
        raise SecretError(f"{label}要是数字")
    if not math.isfinite(number):
        raise SecretError(f"{label}要是数字")
    if field.low is not None and number < field.low:
        raise SecretError(f"{label}不能小于 {field.low:g}")
    if field.high is not None and number > field.high:
        raise SecretError(f"{label}不能大于 {field.high:g}")
    return number


def _bounded_int(field: FieldSpec, value: Any) -> int:
    number = _bounded_number(field, value)
    if not number.is_integer():
        raise SecretError(f"{field.label.split('（', 1)[0].strip()}要是整数")
    return int(number)


def _unit_float(name: str, value: Any) -> float:
    """A score in 0..1. Blank is rejected; callers omit the field instead."""
    if isinstance(value, bool):
        raise SecretError(f"字段 {name} 必须是 0 到 1 的数字")
    if isinstance(value, (int, float)):
        number = float(value)
    elif isinstance(value, str):
        try:
            number = float(value.strip())
        except ValueError as exc:
            raise SecretError(f"字段 {name} 必须是 0 到 1 的数字") from exc
    else:
        raise SecretError(f"字段 {name} 必须是 0 到 1 的数字")
    if number != number or not 0 <= number <= 1:
        raise SecretError(f"字段 {name} 必须是 0 到 1 的数字")
    return number


def _as_port(name: str, value: Any) -> int:
    if isinstance(value, bool):
        raise SecretError(f"字段 {name} 必须是端口号")
    if isinstance(value, int):
        port = value
    elif isinstance(value, str) and value.strip().isdigit():
        port = int(value.strip())
    else:
        raise SecretError(f"字段 {name} 必须是端口号")
    if not 1 <= port <= 65535:
        raise SecretError(f"字段 {name} 必须在 1 到 65535 之间")
    return port


def _public_default(kind: str, name: str) -> Any:
    """Value used when an optional field is left empty on the settings page."""
    defaults: dict[tuple[str, str], Any] = {
        ("qdrant", "grpc_port"): 6334,
        ("qdrant", "https"): True,
        ("qdrant", "prefer_grpc"): True,
        ("qdrant", "tls_verify_hostname"): True,
        ("neo4j", "user"): "neo4j",
        ("neo4j", "database"): "neo4j",
        ("parser", "suffixes"): "md",
        ("queue", "stream"): "ai-memory-distill",
        ("queue", "subject"): "ai-memory.distill",
        ("queue", "durable"): "ai-memory-distill",
        ("access", "grace_hours"): 24,
    }
    return defaults.get((kind, name))


def _env_text(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def _rotate_access_token(
    stored: Mapping[str, str],
    stored_public: Mapping[str, Any],
    public: dict[str, Any],
    secret: dict[str, str],
) -> None:
    """Keep the previous admin token until the grace deadline when the token changes."""
    old = str(stored.get("token") or "")
    new = str(secret.get("token") or "")
    if new and old and new != old:
        hours = public.get("grace_hours", 24)
        if isinstance(hours, bool) or not isinstance(hours, int):
            hours = 24
        hours = min(168, max(1, hours))
        until = datetime.now(UTC) + timedelta(hours=hours)
        secret["previous_token"] = old
        public["previous_until"] = until.isoformat(timespec="seconds")
        return
    if not secret.get("previous_token") and stored.get("previous_token"):
        secret["previous_token"] = str(stored["previous_token"])
    if "previous_until" not in public and stored_public.get("previous_until"):
        public["previous_until"] = str(stored_public["previous_until"])


def _secret_required(kind: str, field: str, public: Mapping[str, Any]) -> bool:
    if kind == "access" and field == "previous_token":
        return False
    if kind in {"alert", "audit"} and field == "webhook_secret":
        return False
    if kind == "small_llm" and field == "api_key":
        return False
    if kind == "rerank" and field == "api_key":
        return False
    if kind == "neo4j" and field == "password":
        return bool(str(public.get("uri") or "").strip())
    if field != "url" or kind not in {"cache", "queue"}:
        return True
    return str(public.get("backend") or "") in _URL_BACKENDS


def open_default() -> SecretStore:
    """Open the store. A half-finished rotation is finished or rolled back here."""
    path = secrets_path()
    env = os.getenv("AI_MEMORY_SECRETS_KEY", "").strip()
    if env:
        return _open_or_raise(path, env)
    with _key_file_lock():
        current = _read_key(key_path())
        if current:
            try:
                return SecretStore.open(path, current)
            except SecretError:
                pass
        pending = _read_key(Path(f"{key_path()}.next"))
        if pending:
            try:
                store = SecretStore.open(path, pending)
            except SecretError:
                pass
            else:
                _promote_next()
                return store
        previous = _read_key(Path(f"{key_path()}.prev"))
        if previous:
            try:
                store = SecretStore.open(path, previous)
            except SecretError:
                pass
            else:
                _write_secret_file(key_path(), previous)
                return store
        if current or pending or previous:
            raise SecretError("解密密钥打不开这份配置")
    raise SecretError("还没有解密密钥。先运行 python -m app.migrate_secrets")


def export_selected() -> dict[str, str] | None:
    """Selected profiles as environment assignments. None when the store cannot be read."""
    if overlay_disabled():
        return None
    key = resolve_key()
    path = secrets_path()
    if not key or not path.is_file():
        return None
    try:
        store = SecretStore.open(path, key)
        try:
            return store.export_environ()
        finally:
            store.close()
    except SecretError:
        logger.warning("secrets store was not applied")
        return None


def overlay_process_environ() -> bool:
    """Copy the selected profiles into the process environment. Failures stay quiet."""
    values = export_selected()
    if values is None:
        return False
    for name, value in values.items():
        os.environ[name] = value
    return True


def catalog() -> dict[str, Any]:
    """Public view for the settings page. Secret values are not included."""
    key_ready = bool(resolve_key())
    profiles: dict[str, list[dict[str, Any]]] = {kind: [] for kind in KINDS}
    store: SecretStore | None = None
    crypto: dict[str, Any] | None = None
    if key_ready and secrets_path().is_file():
        try:
            store = open_default()
        except SecretError:
            logger.warning("secrets store was not listed")
            store = None
    try:
        if store is not None:
            for kind in KINDS:
                profiles[kind] = store.list_public(kind)
            crypto = store.crypto_view()
    finally:
        if store is not None:
            store.close()
    kinds = []
    for spec in KINDS.values():
        item = {
            "kind": spec.kind,
            "label": spec.label,
            "multiple": spec.multiple,
            "required": spec.required,
            "public_fields": [_field_view(field) for field in spec.public if not field.hidden],
            "secret_fields": [_field_view(field) for field in spec.secret if not field.hidden],
            "profiles": profiles[spec.kind],
        }
        if spec.kind == "storage":
            item["providers"] = [{"id": key, "label": label} for key, label in _STORAGE_PROVIDERS]
        if spec.deprecated:
            item["deprecated"] = True
        if spec.retired:
            item["retired"] = True
        kinds.append(item)
    return {"key_ready": key_ready, "kinds": kinds, "crypto": crypto}


def _field_view(field: FieldSpec) -> dict[str, Any]:
    view: dict[str, Any] = {"name": field.name, "label": field.label}
    if field.input != "text":
        view["input"] = field.input
    if field.low is not None:
        view["low"] = field.low
    if field.high is not None:
        view["high"] = field.high
    if field.providers:
        view["providers"] = list(field.providers)
    if field.optional:
        view["optional"] = True
    if field.choices:
        view["choices"] = list(field.choices)
    if field.group:
        view["group"] = field.group
    if field.readonly:
        view["readonly"] = True
    return view


def field_views(kind: str, names: Sequence[str]) -> list[dict[str, Any]]:
    """Public metadata for a subset of one kind's fields.

    The schedules page shows one job's few knobs, so it wants the same shape the
    settings page gets without rendering the other twenty-nine.
    """
    spec = KINDS.get(kind)
    if spec is None:
        return []
    wanted = set(names)
    return [_field_view(field) for field in spec.public if field.name in wanted]


def write_profile(body: Mapping[str, Any]) -> None:
    kind = body.get("kind")
    name = body.get("name")
    public = body.get("public", {})
    secret = body.get("secret", {})
    select = body.get("select", True)
    if not isinstance(kind, str) or not isinstance(name, str):
        raise SecretError("种类和名字都要填写")
    if not isinstance(public, dict) or not isinstance(secret, dict):
        raise SecretError("配置格式无效")
    if not isinstance(select, bool):
        raise SecretError("select 无效")
    for value in secret.values():
        if not isinstance(value, str):
            raise SecretError("密钥必须是字符串")
    store = open_default()
    try:
        store.save(kind, name.strip(), public, secret, select=select)
    finally:
        store.close()


def choose_profile(kind: str, name: str) -> None:
    store = open_default()
    try:
        store.select(kind, name.strip())
    finally:
        store.close()


def delete_profile(kind: str, name: str) -> None:
    store = open_default()
    try:
        store.delete(kind.strip(), name.strip())
    finally:
        store.close()


def apply_crypto(*, suite: str | None, rotate_days: int | None, rotate_now: bool) -> None:
    store = open_default()
    try:
        store.apply_crypto(suite=suite, rotate_days=rotate_days, rotate_now=rotate_now)
    finally:
        store.close()


_env_key_noted = False


def maybe_rotate() -> bool:
    """Rotate when the saved interval has elapsed. Tests leave this off."""
    global _env_key_noted
    if os.getenv("AI_MEMORY_SECRETS_ROTATE", "1").strip().lower() in {"0", "false", "no", "off"}:
        return False
    if os.getenv("AI_MEMORY_SECRETS_KEY", "").strip():
        if not _env_key_noted:
            logger.warning("secrets rotation skipped because AI_MEMORY_SECRETS_KEY is set")
            _env_key_noted = True
        return False
    if not secrets_path().is_file():
        return False
    if not resolve_key():
        return False
    try:
        store = open_default()
    except SecretError:
        logger.warning("secrets rotation skipped because the store did not open")
        return False
    try:
        if not store.rotation_due():
            return False
        store.rotate()
        return True
    finally:
        store.close()
