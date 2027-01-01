from __future__ import annotations

import inspect
import os
import sys
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime
from functools import wraps
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import MCPServer

from app import ai_memory_background as bg
from app import ai_memory_runtime as rt
from app import ai_memory_write as write

# Stable re-exports used by tests and the CLI entrypoint.
_LazyStore = rt._LazyStore
store_lib = rt.store_lib
MemoryStore = rt.store_lib.MemoryStore
_HybridIndexCache = rt._HybridIndexCache
backup_lib = rt.backup_lib
resources = rt.resources
_connect_memory = rt._connect_memory

_find_duplicate = write._find_duplicate
_backfill_ids = bg._backfill_ids
_distill_group = bg._distill_group
_mark_cold_batch = bg._mark_cold_batch
_purge_batch = bg._purge_batch
_backup_loop = bg._backup_loop
next_backup_action = rt.next_backup_action
_next_slot = rt._next_slot
_last_backup_at = rt._last_backup_at
_scheduled_backup = bg._scheduled_backup
_enqueue_distill = rt._enqueue_distill

_BASE_INSTRUCTIONS = (
    "Shared long-term memory for Codex and Claude Code. "
    "Client playbook: memory_brief once at the start of a non-trivial task "
    "(not every turn); "
    "memory_search when durable context is missing; memory_add to store lasting "
    "preferences, decisions, commands, or gotchas verbatim (no LLM rewrite on write; "
    "the default daily write path); "
    "memory_reflect only after a failed or surprising task, once at wrap-up—"
    "never mid-task, never on a successful path just to 'remember something'. "
    "Do not both add and reflect the same sentence. "
    "Pass project as a git remote, SVN URL, or a stable slug, not a machine-local path. "
    "When a new decision replaces an old one, pass supersedes=<old id>. "
    "Pass valid_from when the fact became true earlier or later than the write. "
    "A numbered procedure (1. 2. 3.) is stored whole as category workflow; "
    "category=workflow also keeps a bullet list together. "
    "Repo-local runbooks stay in the repo. "
    "Pass sensitivity=private with a project for text that must stay out of brief, "
    "search, summary, and distill unless include_private=true. "
    "memory_search and memory_brief accept as_of to read what was valid then. "
    "On reflect, pass trajectory, outcome, and cited_ids for memories that "
    "informed the attempt so Evaluator + Self-Reflection can store __self_evo__ lessons. "
    "When a retrieved memory is wrong, call memory_feedback(memory_id, verdict=wrong, "
    "query=<the search query>). It stays stored and ranks lower. verdict=useful records "
    "the opposite. "
    "memory_core_set pins one slot (who, where, or task) that memory_brief always returns. "
    "Replacing or clearing core keeps the previous text; memory_core_restore brings it back. "
    "A daily summary is written at local midnight; call memory_summarize only "
    "when the user asks for one. Never store secrets. "
    "If a write returns redacted=true, pass secret_ref='<vault>: <item>' on that "
    "same call; it appends `→ 真实值：<ref>` so the memory is not a dangling "
    "[REDACTED:key]. Forgotten it? memory_update(id, text=<same>, secret_ref=...) "
    "repairs the row. Without a ref the response carries pointer_required=true."
)


def _core_block(max_chars: int = 1500) -> str:
    """把 core 的 who/where/task 拼进 initialize 的 instructions。

    hook 只覆盖「客户端支持 hook 且装过」的情况；instructions 是 MCP 协议标准字段，
    任何客户端 initialize 时都会注入，所以核心记忆挂在这里才是全客户端生效的兜底。
    """
    try:
        data = write.memory_core_get()
    except Exception:  # noqa: BLE001 —— 取不到就退化成纯 playbook
        rt.logger.debug("core block unavailable", exc_info=True)
        return ""
    slots = data.get("slots") if isinstance(data, dict) else None
    if not isinstance(slots, dict):
        return ""
    labels = {"who": "身份", "where": "环境", "task": "当前任务"}
    parts: list[str] = []
    for name in ("who", "where", "task"):
        item = slots.get(name)
        if not isinstance(item, dict):
            continue
        text = str(item.get("memory") or "").strip()
        if text:
            parts.append(f"- [{labels[name]}] {text[:800]}")
    if not parts:
        return ""
    block = (
        "\n\n常驻核心记忆（who/where/task 已在 initialize 里给过，"
        "不要为这三项再调 memory_core_get）：\n" + "\n".join(parts)
    )
    if len(block) <= max_chars:
        return block
    # 截断时退到最后一个换行，别把一句话从中间切断
    cut = block[:max_chars].rfind("\n")
    return block[: cut if cut > 200 else max_chars]


def _compose_instructions() -> str:
    return _BASE_INSTRUCTIONS + _core_block()


def _start_instructions_refresh(interval: float = 120.0) -> None:
    """core 变更后让新会话拿到新值；老会话已注入的文本不动。"""

    def loop() -> None:
        while True:
            time.sleep(interval)
            try:
                mcp._lowlevel_server.instructions = _compose_instructions()
            except Exception:  # noqa: BLE001
                rt.logger.warning("instructions refresh failed", exc_info=True)

    threading.Thread(target=loop, name="ai-memory-instructions", daemon=True).start()


mcp = MCPServer(name="ai-memory-memory", instructions=_BASE_INSTRUCTIONS)
bg.mcp = mcp

# --- Tool registration (docstrings stay on the feature-module functions) ---

from app.access_tokens import memory_token_create as _memory_token_create  # noqa: E402
from app.access_tokens import memory_token_list as _memory_token_list  # noqa: E402
from app.access_tokens import memory_token_revoke as _memory_token_revoke  # noqa: E402
from app.access_tokens import memory_token_rotate as _memory_token_rotate  # noqa: E402
from app.ai_memory_background import memory_absorb as _memory_absorb  # noqa: E402
from app.ai_memory_background import memory_backup as _memory_backup  # noqa: E402
from app.ai_memory_background import memory_backup_drill as _memory_backup_drill  # noqa: E402
from app.ai_memory_background import memory_backup_gate as _memory_backup_gate  # noqa: E402
from app.ai_memory_background import memory_backup_graphiti as _memory_backup_graphiti  # noqa: E402
from app.ai_memory_background import memory_backup_qdrant as _memory_backup_qdrant  # noqa: E402
from app.ai_memory_background import memory_backup_restore as _memory_backup_restore  # noqa: E402
from app.ai_memory_background import memory_backup_restore_all as _memory_backup_restore_all  # noqa: E402
from app.ai_memory_background import memory_backup_state as _memory_backup_state  # noqa: E402
from app.ai_memory_background import memory_backup_verify as _memory_backup_verify  # noqa: E402
from app.ai_memory_background import memory_export as _memory_export  # noqa: E402
from app.ai_memory_background import memory_health as _memory_health  # noqa: E402
from app.ai_memory_background import memory_import as _memory_import  # noqa: E402
from app.ai_memory_background import memory_restore as _memory_restore  # noqa: E402
from app.ai_memory_background import memory_summarize as _memory_summarize  # noqa: E402
from app.ai_memory_reflect import memory_feedback as _memory_feedback  # noqa: E402
from app.ai_memory_reflect import memory_reflect as _memory_reflect  # noqa: E402
from app.ai_memory_search import memory_brief as _memory_brief  # noqa: E402
from app.ai_memory_search import memory_get as _memory_get  # noqa: E402
from app.ai_memory_search import memory_history as _memory_history  # noqa: E402
from app.ai_memory_search import memory_list as _memory_list  # noqa: E402
from app.ai_memory_search import memory_search as _memory_search  # noqa: E402
from app.ai_memory_write import memory_add as _memory_add  # noqa: E402
from app.ai_memory_write import memory_core_get as _memory_core_get  # noqa: E402
from app.ai_memory_write import memory_core_history as _memory_core_history  # noqa: E402
from app.ai_memory_write import memory_core_restore as _memory_core_restore  # noqa: E402
from app.ai_memory_write import memory_core_set as _memory_core_set  # noqa: E402
from app.ai_memory_write import memory_delete as _memory_delete  # noqa: E402
from app.ai_memory_write import memory_delete_scope as _memory_delete_scope  # noqa: E402
from app.ai_memory_write import memory_migrate_project as _memory_migrate_project  # noqa: E402
from app.ai_memory_write import memory_update as _memory_update  # noqa: E402
from app.cli_bootstrap import memory_cli_bootstrap as _memory_cli_bootstrap  # noqa: E402
from app.document_ingest import memory_ingest_documents as _memory_ingest_documents  # noqa: E402
from app.git_import import memory_import_git as _memory_import_git  # noqa: E402
from app.health_report import memory_health_report as _memory_health_report  # noqa: E402
from app.markdown_export import memory_export_markdown as _memory_export_markdown  # noqa: E402
from app.memory_audit import memory_audit_list as _memory_audit_list  # noqa: E402
from app.memory_digest import memory_digest as _memory_digest  # noqa: E402
from app.review_api import memory_review_decide as _memory_review_decide  # noqa: E402
from app.review_api import memory_review_list as _memory_review_list  # noqa: E402
from app.scope_groups import memory_group_bind as _memory_group_bind  # noqa: E402
from app.scope_groups import memory_group_list as _memory_group_list  # noqa: E402
from app.scope_groups import memory_group_unbind as _memory_group_unbind  # noqa: E402
from app.skill_drafts import memory_skill_drafts as _memory_skill_drafts  # noqa: E402
from app.transcript_import import (  # noqa: E402
    memory_import_transcripts as _memory_import_transcripts,
)


def _guard(fn: Callable[..., dict[str, Any]]) -> Callable[..., dict[str, Any]]:
    """Close memory tools until a language model and an embedding profile exist."""
    signature = inspect.signature(fn)

    @wraps(fn)
    def wrapped(*args: Any, **kwargs: Any) -> dict[str, Any]:
        from app import access_tokens

        grant = access_tokens.current()
        if grant is not None and grant.role != "admin":
            bound = signature.bind(*args, **kwargs)
            bound.apply_defaults()
            denied = access_tokens.narrow(fn.__name__, bound.arguments)
            if denied:
                return {"ok": False, "error": denied}
            args = ()
            kwargs = dict(bound.arguments)
        missing = rt.missing_runtime_config()
        if missing:
            return {"ok": False, "error": "service unavailable", "missing": missing}
        from app import memory_audit

        token = memory_audit.use_client("mcp")
        try:
            return fn(*args, **kwargs)
        finally:
            memory_audit.reset_client(token)

    wrapped.__signature__ = signature  # type: ignore[attr-defined]
    return wrapped


memory_add = mcp.tool()(_guard(_memory_add))
memory_search = mcp.tool()(_guard(_memory_search))
memory_brief = mcp.tool()(_guard(_memory_brief))
memory_digest = mcp.tool()(_guard(_memory_digest))
memory_list = mcp.tool()(_guard(_memory_list))
memory_update = mcp.tool()(_guard(_memory_update))
memory_delete = mcp.tool()(_guard(_memory_delete))
memory_delete_scope = mcp.tool()(_guard(_memory_delete_scope))
memory_get = mcp.tool()(_guard(_memory_get))
memory_history = mcp.tool()(_guard(_memory_history))
memory_reflect = mcp.tool()(_guard(_memory_reflect))
memory_feedback = mcp.tool()(_guard(_memory_feedback))
memory_review_list = mcp.tool()(_guard(_memory_review_list))
memory_review_decide = mcp.tool()(_guard(_memory_review_decide))
memory_migrate_project = mcp.tool()(_guard(_memory_migrate_project))
memory_summarize = mcp.tool()(_guard(_memory_summarize))
memory_core_get = mcp.tool()(_guard(_memory_core_get))
memory_core_set = mcp.tool()(_guard(_memory_core_set))
memory_core_history = mcp.tool()(_guard(_memory_core_history))
memory_core_restore = mcp.tool()(_guard(_memory_core_restore))
memory_backup = mcp.tool()(_guard(_memory_backup))
memory_backup_gate = mcp.tool()(_guard(_memory_backup_gate))
memory_backup_graphiti = mcp.tool()(_guard(_memory_backup_graphiti))
memory_backup_qdrant = mcp.tool()(_guard(_memory_backup_qdrant))
memory_backup_restore = mcp.tool()(_guard(_memory_backup_restore))
memory_backup_restore_all = mcp.tool()(_guard(_memory_backup_restore_all))
memory_backup_state = mcp.tool()(_guard(_memory_backup_state))
memory_backup_verify = mcp.tool()(_guard(_memory_backup_verify))
memory_backup_drill = mcp.tool()(_guard(_memory_backup_drill))
memory_restore = mcp.tool()(_guard(_memory_restore))
memory_export = mcp.tool()(_guard(_memory_export))
memory_export_markdown = mcp.tool()(_guard(_memory_export_markdown))
memory_group_bind = mcp.tool()(_guard(_memory_group_bind))
memory_group_unbind = mcp.tool()(_guard(_memory_group_unbind))
memory_group_list = mcp.tool()(_guard(_memory_group_list))
memory_health_report = mcp.tool()(_guard(_memory_health_report))
memory_audit_list = mcp.tool()(_guard(_memory_audit_list))
memory_import = mcp.tool()(_guard(_memory_import))
memory_ingest_documents = mcp.tool()(_guard(_memory_ingest_documents))
memory_absorb = mcp.tool()(_guard(_memory_absorb))
memory_import_transcripts = mcp.tool()(_guard(_memory_import_transcripts))
memory_import_git = mcp.tool()(_guard(_memory_import_git))
memory_skill_drafts = mcp.tool()(_guard(_memory_skill_drafts))
memory_cli_bootstrap = mcp.tool()(_guard(_memory_cli_bootstrap))
memory_health = mcp.tool()(_memory_health)
memory_token_list = mcp.tool()(_memory_token_list)
memory_token_create = mcp.tool()(_memory_token_create)
memory_token_rotate = mcp.tool()(_memory_token_rotate)
memory_token_revoke = mcp.tool()(_memory_token_revoke)


def main() -> None:
    tls_cert = rt.TLS_CERT
    tls_key = rt.TLS_KEY
    host = rt.HOST
    port = rt.PORT
    access_token = rt.ACCESS_TOKEN
    use_tls = bool(tls_cert and tls_key) and Path(tls_cert).is_file() and Path(tls_key).is_file()
    scheme = "https" if use_tls else "http"
    is_loopback = host in {"127.0.0.1", "localhost", "::1"}
    # Fail fast on auth, bind, and guard mistakes before paying for re-embed.
    rt.load_secret_guard()
    from app import document_parser, http_limits

    if rt.IP_ALLOWLIST or rt.IP_DENYLIST:
        http_limits.parse_ip_networks(rt.IP_ALLOWLIST, setting="AI_MEMORY_IP_ALLOWLIST")
        http_limits.parse_ip_networks(rt.IP_DENYLIST, setting="AI_MEMORY_IP_DENYLIST")
    document_parser.bootstrap()
    if rt.REQUIRE_AUTH_NON_LOOPBACK and not is_loopback and not access_token:
        raise RuntimeError(
            "AI_MEMORY_ACCESS_TOKEN is required when AI_MEMORY_HOST is not a loopback address; "
            "set AI_MEMORY_REQUIRE_AUTH_NON_LOOPBACK=false only for a trusted private network"
        )
    if "--relink" in sys.argv:
        from app.relink import main as relink_main

        raise SystemExit(relink_main())
    missing = rt.missing_service_config()
    if missing:
        rt.logger.error(
            "service unavailable missing=%s; memory tools stay closed",
            ",".join(missing),
        )
        rt.logger.info("Starting MCP server on %s://%s:%s/mcp", scheme, host, port)
        _serve(host, port, use_tls=use_tls, tls_cert=tls_cert, tls_key=tls_key)
        return
    _connect_memory()
    if "--reembed" in sys.argv:
        bg._reembed_collection()
        bg._persist_embed_env()
        bg._save_embed_config()
        return
    bg._ensure_embed_vectors()
    rt.logger.info("Starting MCP server on %s://%s:%s/mcp", scheme, host, port)
    bg._configure_embed_cache()
    bg._configure_distill_queue()
    bg._configure_doc_ingest_queue()
    # Always start: the settings page flips AI_MEMORY_DAILY_SUMMARY and the loop
    # re-reads it every minute, so a toggle must not need a restart.
    threading.Thread(
        target=bg._daily_summary_loop, name="ai-memory-daily-summary", daemon=True
    ).start()
    rt.logger.info(
        "Daily summary %s at %02d:%02d local",
        "on" if rt.DAILY_SUMMARY else "off",
        rt.SUMMARY_AT[0],
        rt.SUMMARY_AT[1],
    )
    rt._DISTILL_ASYNC = True
    threading.Thread(target=bg._distill_loop, name="ai-memory-distill", daemon=True).start()
    rt.logger.info("Fact distillation runs in the background")
    rt._DOC_INGEST_ASYNC = True
    threading.Thread(target=bg._doc_ingest_loop, name="ai-memory-doc-ingest", daemon=True).start()
    rt.logger.info("Document ingest runs in the background")
    bg._configure_graphiti_queue()
    rt._GRAPHITI_OWNER = True
    threading.Thread(
        target=bg._graphiti_loop, name="ai-memory-graphiti-ingest", daemon=True
    ).start()
    threading.Thread(
        target=bg._graphiti_state_loop, name="ai-memory-graphiti-state", daemon=True
    ).start()
    rt.logger.info("Graphiti extraction runs off the distill path")
    from app import parser_schedule

    threading.Thread(
        target=parser_schedule.loop, name="ai-memory-parser-schedule", daemon=True
    ).start()
    rt.logger.info("Parser profiles run at their saved local time")
    from app import baseline_schedule

    threading.Thread(
        target=baseline_schedule.loop, name="ai-memory-baseline-once", daemon=True
    ).start()
    if rt.EVOLVE:
        rt.logger.info("Fact evolution revisits active facts in the background")
    if os.getenv("AI_MEMORY_COLD_THRESHOLD", "").strip():
        rt.logger.warning(
            "AI_MEMORY_COLD_THRESHOLD is ignored; cold age is AI_MEMORY_COLD_AFTER_DAYS=%s",
            rt.COLD_AFTER_DAYS,
        )
    if rt.COLD:
        rt.logger.info(
            "Soft cold storage after=%sd interval=%ss batch=%s",
            rt.COLD_AFTER_DAYS,
            rt.COLD_INTERVAL,
            rt.COLD_BATCH,
        )
    if rt.REFLEXION:
        rt.logger.info("Reflexion memory_reflect enabled (self_evo=%s)", rt.SELF_EVO)
    if rt.RERANK_LEARN:
        rt.logger.info("Learnable rerank weights at %s", rt.RERANK._path)
    backup_at = rt.BACKUP_AT
    backup = rt.BACKUP
    if backup_at is not None:
        threading.Thread(target=_backup_loop, name="ai-memory-backup", daemon=True).start()
        rt.logger.info(
            "Backup daily at %02d:%02d local via %s; catch-up after 24h under %.0f%%/%.0f%% "
            "load, forced after 48h",
            backup_at[0],
            backup_at[1],
            backup.target or "local",
            rt.BACKUP_MAX_CPU,
            rt.BACKUP_MAX_MEM,
        )
    elif backup.interval > 0:
        threading.Thread(target=_backup_loop, name="ai-memory-backup", daemon=True).start()
        rt.logger.info("Backup every %ss via %s", backup.interval, backup.target or "local")
    if rt.ACTIVITY.enabled:
        rt.logger.info("Activity API at /activity/api")
    if access_token:
        rt.logger.info("HTTP bearer authentication is enabled")
    elif not is_loopback:
        rt.logger.warning("HTTP bearer authentication is disabled on a non-loopback interface")
    if rt.PREVIOUS_TOKEN:
        deadline = datetime.fromtimestamp(rt.PREVIOUS_TOKEN_UNTIL, UTC).isoformat(
            timespec="seconds"
        )
        if not access_token:
            rt.logger.warning("AI_MEMORY_PREVIOUS_TOKEN ignored: AI_MEMORY_ACCESS_TOKEN is not set")
        elif rt.PREVIOUS_TOKEN_UNTIL > time.time():
            rt.logger.info("previous bearer token accepted until %s", deadline)
        else:
            rt.logger.warning("previous bearer token is not accepted (grace ended %s)", deadline)
    if rt.IP_ALLOWLIST or rt.IP_DENYLIST:
        rt.logger.info(
            "HTTP IP filter enabled allow=%s deny=%s",
            rt.IP_ALLOWLIST or "-",
            rt.IP_DENYLIST or "-",
        )
    if rt.AUDIT_WEBHOOK is not None:
        rt.logger.info("activity audit webhook -> %s", rt.AUDIT_WEBHOOK.display_url)
    from app import metrics

    alert_target = metrics.start()
    if alert_target:
        rt.logger.info("alert webhook -> %s", alert_target)
    # Warm BM25 / embed after background workers start; never block listen.
    threading.Thread(target=bg._warmup_retrieval, name="ai-memory-warmup", daemon=True).start()
    threading.Thread(target=_warmup_onnx_models, name="ai-memory-warmup-onnx", daemon=True).start()
    _serve(host, port, use_tls=use_tls, tls_cert=tls_cert, tls_key=tls_key)


def _warmup_onnx_models() -> None:
    """Load enabled rerank/injection models once; missing weights stay soft."""
    try:
        from app import onnx_status

        onnx_status.warmup_all()
    except Exception:
        rt.logger.warning("onnx warmup task failed", exc_info=True)


def _start_secret_rotation() -> None:
    def loop() -> None:
        from app import secret_store

        while True:
            try:
                if secret_store.maybe_rotate():
                    rt.logger.info("secrets wrapping key rotated")
            except Exception:
                rt.logger.warning("secrets key rotation failed", exc_info=True)
            time.sleep(3600)

    threading.Thread(target=loop, name="ai-memory-secrets-rotate", daemon=True).start()


def _asgi_app_factory() -> Any:
    """Build the ASGI app inside a spawned Granian worker.

    Granian spawns workers via multiprocessing, so the worker starts with fresh
    module globals: no Qdrant client, secret guard, document parser, embed
    cache, or distill queue. Re-open those before serving. Dictionary sync and
    the consumer threads stay in the parent. This process must open the same
    shared backends, or a write here lands in a private memory cache and queue
    that `memory_health` and the parent consumer never see.
    """
    from app import document_parser

    rt.load_secret_guard()
    document_parser.bootstrap()
    rt._connect_memory()
    bg._configure_embed_cache()
    bg._configure_distill_queue()
    bg._configure_doc_ingest_queue()
    bg._configure_graphiti_queue()
    # 核心记忆随 initialize 注入，是唯一不依赖客户端 hook 的通道。
    try:
        mcp._lowlevel_server.instructions = _compose_instructions()
        _start_instructions_refresh()
    except Exception:  # noqa: BLE001
        rt.logger.warning("dynamic instructions unavailable", exc_info=True)
    return bg._build_asgi_app()


def _serve(host: str, port: int, *, use_tls: bool, tls_cert: str, tls_key: str) -> None:
    try:
        from app import dictionaries

        dictionaries.ensure_synced(rt.DICTIONARY_DB)
        rt.logger.info("dictionaries synced from code")
    except Exception:
        rt.logger.warning("dictionary sync failed", exc_info=True)
    _start_secret_rotation()
    try:
        from granian import Granian
        from granian.constants import Interfaces, SSLProtocols

        options: dict[str, Any] = {
            "interface": Interfaces.ASGI,
            "address": host,
            "port": port,
            "workers": 1,
            "log_level": "info",
            "log_access": True,
            "factory": True,
        }
        if use_tls:
            options.update(
                ssl_cert=Path(tls_cert),
                ssl_key=Path(tls_key),
                # Granian defaults to TLS 1.3; keep TLS 1.2+ client compatibility.
                ssl_protocol_min=SSLProtocols.tls12,
            )
        Granian("app.ai_memory_mcp:_asgi_app_factory", **options).serve()
    except Exception:
        rt.logger.exception("MCP server stopped")
        raise


if __name__ == "__main__":
    main()
