"""JSON API for the memory dashboard.

Browsers call these routes instead of MCP. Read routes return the tool payload.
Write routes accept only the tools the dashboard is allowed to expose, and the
response keeps counts and ids rather than memory text.
"""

from __future__ import annotations

import copy
import logging
import re
import threading
import time
from collections import Counter
from collections.abc import Callable, Mapping
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from app import (
    api_params,
    backup_history,
    dictionaries,
    onnx_eval,
    policy,
    schedule_plan,
    scope_field,
    secret_store,
)
from app.activity import ActivityLog
from app.ai_memory_background import (
    apply_live_config,
    memory_backup,
    memory_backup_drill,
    memory_backup_gate,
    memory_backup_graphiti,
    memory_backup_qdrant,
    memory_backup_restore,
    memory_backup_restore_all,
    memory_backup_state,
    memory_backup_verify,
    memory_export,
    memory_health,
    memory_import,
    memory_restore,
    run_schedule_now,
)
from app.ai_memory_reflect import memory_feedback
from app.ai_memory_runtime import MAX_HTTP_CONTENT_LENGTH
from app.ai_memory_search import (
    memory_brief,
    memory_get,
    memory_graph,
    memory_graph_overview,
    memory_history,
    memory_list,
    memory_search,
    memory_timeline,
)
from app.ai_memory_write import (
    memory_add,
    memory_core_get,
    memory_core_history,
    memory_core_restore,
    memory_core_set,
    memory_delete,
    memory_delete_scope,
    memory_migrate_project,
    memory_update,
)
from app.config_test import probe
from app.entity_admin import delete_orphan, list_admin, merge_entities, save_alias
from app.health_report import memory_health_report
from app.markdown_export import memory_export_markdown
from app.scope_groups import memory_group_bind, memory_group_list, memory_group_unbind
from app.secret_store import (
    SecretError,
    apply_crypto,
    catalog,
    choose_profile,
    delete_profile,
    open_default,
    write_profile,
)
from app.skill_drafts import memory_skill_drafts

MAX_BODY = MAX_HTTP_CONTENT_LENGTH
logger = logging.getLogger("ai-memory-mcp")

# Public config metadata only. Secret values must never enter this cache.
_CONFIG_CACHE_TTL = 5.0
_CONFIG_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_CONFIG_LOCK = threading.Lock()
_CONFIG_GENERATION = 0


def _config_cache_key() -> str:
    from app import ai_memory_runtime as rt

    with _CONFIG_LOCK:
        generation = _CONFIG_GENERATION
    return (
        f"{secret_store.secrets_path()}|{rt.DICTIONARY_DB}|{generation}|{dictionaries.revision()}"
    )


def _config_cached(key: str) -> dict[str, Any] | None:
    with _CONFIG_LOCK:
        found = _CONFIG_CACHE.get(key)
        if found is None:
            return None
        expires, payload = found
        if expires <= time.monotonic():
            _CONFIG_CACHE.pop(key, None)
            return None
        return payload


def _config_remember(key: str, payload: dict[str, Any]) -> None:
    with _CONFIG_LOCK:
        _CONFIG_CACHE[key] = (time.monotonic() + _CONFIG_CACHE_TTL, payload)


def _config_invalidate() -> None:
    global _CONFIG_GENERATION
    with _CONFIG_LOCK:
        _CONFIG_GENERATION += 1
        _CONFIG_CACHE.clear()


_GET = "GET, OPTIONS"
_POST = "POST, OPTIONS"
_ID_BREAKS = frozenset("/\\\n\r\t ")
_SEARCH_MODES = frozenset({"hybrid", "semantic", "keyword"})
_HEALTH_KEYS = (
    "ok",
    "error",
    "elapsed_ms",
    "collection",
    "embed_model",
    "embed_dims",
    "embed_cache",
    "vector_store",
    "qdrant_host",
    "qdrant_port",
    "hybrid_enabled",
    "neo4j",
    "neo4j_connected",
    "distill_queue",
    "distill_queued",
    "available",
    "missing",
    "qdrant_points",
    "qdrant_indexed",
    "backup",
    "backup_at",
    "backup_last_ok",
)
_WRITE_KEYS = frozenset(
    {
        "ok",
        "error",
        "elapsed_ms",
        "id",
        "ids",
        "scope",
        "project",
        "project_kind",
        "category",
        "count",
        "expiration_date",
        "sensitivity",
        "supersedes",
        "superseded",
        "supersede_error",
        "secret_policy",
        "redacted",
        "redactions",
        "pointer",
        "pointer_required",
        "slot",
        "limit",
        "chars",
        "action",
        "cleared",
        "retired_id",
        "cite_count",
        "reject_count",
        "used_count",
        "success_count",
        "fail_count",
        "workflow_review",
        "protected",
        "group",
        "invalid",
        "verdict",
        "target",
        "name",
        "bytes",
        "collection",
        "imported",
        "skipped",
        "failed",
        "added",
        "deduped",
        "updated",
        "moved",
        "folded",
        "note",
        "source_kind",
        "target_kind",
        "graph_nodes",
        "graph_relationships",
    }
)

Field = tuple[type, bool]
_ADD: dict[str, Field] = {
    "text": (str, True),
    "project": (str, False),
    "category": (str, False),
    "source": (str, False),
    "split": (bool, False),
    "dedupe": (bool, False),
    "expiration_date": (str, False),
    "supersedes": (str, False),
    "valid_from": (str, False),
    "sensitivity": (str, False),
    "provenance_writer": (str, False),
    "provenance_method": (str, False),
    "provenance_confidence": (float, False),
    "provenance_ref": (str, False),
    "secret_ref": (str, False),
    "protected": (bool, False),
    "group": (str, False),
}
_UPDATE: dict[str, Field] = {
    "memory_id": (str, True),
    "text": (str, False),
    "category": (str, False),
    "expiration_date": (str, False),
    "clear_expiration": (bool, False),
    "secret_ref": (str, False),
    "protected": (bool, False),
}
_DELETE: dict[str, Field] = {"memory_id": (str, True)}
_FEEDBACK: dict[str, Field] = {
    "memory_id": (str, True),
    "verdict": (str, False),
    "project": (str, False),
    "query": (str, False),
}
_CORE_SET: dict[str, Field] = {
    "text": (str, True),
    "project": (str, False),
    "category": (str, False),
    "slot": (str, False),
    "secret_ref": (str, False),
}
_CORE_RESTORE: dict[str, Field] = {"memory_id": (str, True), "project": (str, False)}
_RESTORE: dict[str, Field] = {"name": (str, False)}
_EXPORT: dict[str, Field] = {"path": (str, False)}
_EXPORT_MD: dict[str, Field] = {
    "path": (str, False),
    "project": (str, False),
    "group": (str, False),
    "include_global": (bool, False),
}
_GROUP_BIND: dict[str, Field] = {"project": (str, True), "group": (str, True)}
_GROUP_UNBIND: dict[str, Field] = {"project": (str, True)}
_ARCHIVE: dict[str, Field] = {"name": (str, True)}
_RESTORE_KIND: dict[str, Field] = {
    "kind": (str, True),
    "name": (str, False),
    "confirm": (bool, False),
}
_RESTORE_ALL: dict[str, Field] = {"confirm": (bool, False)}
_HEALTH_REPORT: dict[str, Field] = {"refresh": (bool, False)}
_IMPORT: dict[str, Field] = {"path": (str, True)}
_MIGRATE: dict[str, Field] = {"source": (str, True), "target": (str, True)}
_DELETE_SCOPE: dict[str, Field] = {"project": (str, True)}

Tool = Callable[..., dict[str, Any]]
_TOOLS: dict[str, tuple[Tool, dict[str, Field]]] = {
    "memory_add": (memory_add, _ADD),
    "memory_update": (memory_update, _UPDATE),
    "memory_delete": (memory_delete, _DELETE),
    "memory_delete_scope": (memory_delete_scope, _DELETE_SCOPE),
    "memory_feedback": (memory_feedback, _FEEDBACK),
    "memory_core_set": (memory_core_set, _CORE_SET),
    "memory_core_restore": (memory_core_restore, _CORE_RESTORE),
    "memory_backup": (memory_backup, {}),
    "memory_backup_gate": (memory_backup_gate, {}),
    "memory_backup_qdrant": (memory_backup_qdrant, {}),
    "memory_backup_graphiti": (memory_backup_graphiti, {}),
    "memory_backup_state": (memory_backup_state, {}),
    "memory_backup_restore": (memory_backup_restore, _RESTORE_KIND),
    "memory_backup_restore_all": (memory_backup_restore_all, _RESTORE_ALL),
    "memory_backup_verify": (memory_backup_verify, _ARCHIVE),
    "memory_backup_drill": (memory_backup_drill, _ARCHIVE),
    "memory_restore": (memory_restore, _RESTORE),
    "memory_export": (memory_export, _EXPORT),
    "memory_export_markdown": (memory_export_markdown, _EXPORT_MD),
    "memory_group_bind": (memory_group_bind, _GROUP_BIND),
    "memory_group_unbind": (memory_group_unbind, _GROUP_UNBIND),
    "memory_health_report": (memory_health_report, _HEALTH_REPORT),
    "memory_import": (memory_import, _IMPORT),
    "memory_migrate_project": (memory_migrate_project, _MIGRATE),
    "memory_skill_drafts": (memory_skill_drafts, {}),
}


def methods_for(path: str) -> str | None:
    """CORS methods for a dashboard path, or None when the path is not served."""
    if path in {
        "/dashboard/summary",
        "/dashboard/memories",
        "/dashboard/timeline",
        "/dashboard/entities",
        "/dashboard/core",
        "/dashboard/graph",
        "/dashboard/graph/view",
        "/dashboard/projects",
        "/dashboard/feedback",
        "/dashboard/workflows",
        "/dashboard/memory-health",
        "/dashboard/health-report",
        "/dashboard/audit",
        "/dashboard/groups",
        "/dashboard/search-gaps",
        "/dashboard/activity/trend",
        "/dashboard/injections",
        "/dashboard/rerank-eval",
        "/dashboard/brief-compress-eval",
        "/dashboard/client-nodes",
    }:
        return _GET
    if path == "/dashboard/review-queue":
        return "GET, POST, OPTIONS"
    if path == "/dashboard/dedupe-candidates":
        return "GET, POST, OPTIONS"
    if path == "/dashboard/tag-suggest":
        return "GET, POST, OPTIONS"
    if path == "/dashboard/tag-suggest/decide":
        return _POST
    if path == "/dashboard/entity-align":
        return "GET, POST, OPTIONS"
    if path == "/dashboard/entity-align/decide":
        return _POST
    if path == "/dashboard/pii-suggest":
        return "GET, POST, OPTIONS"
    if path in {
        "/dashboard/fact-audit",
        "/dashboard/tuning-suggest",
        "/dashboard/gap-questions",
        "/dashboard/cross-scope",
        "/dashboard/ai-decision",
    }:
        return "GET, POST, OPTIONS"
    if path == "/dashboard/cross-scope/decide":
        return _POST
    if path == "/dashboard/health-check":
        return "GET, POST, OPTIONS"
    if path == "/dashboard/eval-feedback":
        return "GET, POST, OPTIONS"
    if path == "/dashboard/retention":
        return "GET, POST, OPTIONS"
    if path in {
        "/dashboard/retention/rules",
        "/dashboard/retention/rules/delete",
        "/dashboard/retention/preview",
        "/dashboard/retention/apply",
    }:
        return _POST
    if path == "/dashboard/review-queue/batch":
        return _POST
    if path == "/dashboard/review-archive":
        return _GET
    if path in {"/dashboard/review-archive/restore", "/dashboard/review-archive/forget"}:
        return _POST
    if path.startswith("/dashboard/memories/"):
        memory_id = path.removeprefix("/dashboard/memories/")
        if memory_id and "/" not in memory_id:
            return _GET
        return None
    if path == "/dashboard/skill-drafts":
        return _GET
    if path.startswith("/dashboard/skill-drafts/"):
        draft_id = path.removeprefix("/dashboard/skill-drafts/")
        if draft_id and "/" not in draft_id:
            return _GET
        return None
    if path == "/dashboard/search":
        return _POST
    if path in {
        "/dashboard/entities/alias",
        "/dashboard/entities/merge",
        "/dashboard/entities/orphan",
    }:
        return _POST
    if path == "/dashboard/dicts":
        return _GET
    if path == "/dashboard/dicts/item":
        return _POST
    if path == "/dashboard/backups":
        return _GET
    if path.startswith("/dashboard/backups/"):
        record_id = path.removeprefix("/dashboard/backups/")
        if record_id.isdigit() and len(record_id) <= 18:
            return _GET
        return None
    if path == "/dashboard/doc-ingests":
        return _GET
    if path == "/dashboard/parser-schedules":
        return _GET
    if path == "/dashboard/parser-runs":
        return _POST
    if path.startswith("/dashboard/doc-ingests/"):
        record_id = path.removeprefix("/dashboard/doc-ingests/")
        if record_id.isdigit() and len(record_id) <= 18:
            return _GET
        return None
    if path == "/dashboard/config":
        return "GET, POST, OPTIONS"
    if path == "/dashboard/config/env-map":
        return "GET, OPTIONS"
    if path == "/dashboard/config/select":
        return _POST
    if path == "/dashboard/config/delete":
        return _POST
    if path == "/dashboard/config/crypto":
        return _POST
    if path == "/dashboard/config/test":
        return _POST
    if path == "/dashboard/schedules":
        return "GET, POST, OPTIONS"
    if path == "/dashboard/schedules/run":
        return _POST
    if path in {"/dashboard/schedules/logs", "/dashboard/schedules/log"}:
        return _GET
    if path == "/dashboard/eval-recall":
        return "GET, POST, OPTIONS"
    if path in {"/dashboard/eval-recall/questions", "/dashboard/eval-recall/runs"}:
        return _GET
    if path in {
        "/dashboard/eval-answer",
        "/dashboard/gap-clusters",
        "/dashboard/conflict-review",
        "/dashboard/rewrite-eval",
        "/dashboard/injection-eval",
    }:
        return "GET, POST, OPTIONS"
    if path in {"/dashboard/conflict-review/decide", "/dashboard/conflict-review/decide-batch"}:
        return _POST
    if path in {"/dashboard/gap-clusters/draft", "/dashboard/gap-clusters/revoke"}:
        return _POST
    if path == "/dashboard/injections/review":
        return _POST
    if path == "/dashboard/tokens":
        return "GET, POST, OPTIONS"
    if path in {"/dashboard/tokens/rotate", "/dashboard/tokens/revoke"}:
        return _POST
    if path.startswith("/dashboard/tools/"):
        name = path.removeprefix("/dashboard/tools/")
        if name in _TOOLS and "/" not in name:
            return _POST
        return None
    return None


def handle(
    _method: str,
    path: str,
    query: Mapping[str, str],
    body: Mapping[str, Any] | None,
    *,
    journal: ActivityLog,
) -> tuple[int, dict[str, Any]]:
    """Run one dashboard call. The HTTP method is already known to be allowed."""
    from app import access_tokens

    query = dict(query)
    if body is not None:
        body = dict(body)
    denied = access_tokens.constrain(_method, path, query, body)
    if denied:
        return 403, {"ok": False, "error": denied}
    if path == "/dashboard/tokens" or path.startswith("/dashboard/tokens/"):
        return access_tokens.dashboard_route(_method, path, body)
    if path == "/dashboard/summary":
        return _summary(query, journal)
    if path == "/dashboard/activity/trend":
        return _activity_trend(query, journal)
    if path == "/dashboard/memories":
        return _memories(query)
    if path == "/dashboard/timeline":
        return _timeline(query)
    if path == "/dashboard/entities":
        return _entities()
    if path == "/dashboard/entities/alias":
        return _entity_alias(body or {})
    if path == "/dashboard/entities/merge":
        return _entity_merge(body or {})
    if path == "/dashboard/entities/orphan":
        return _entity_orphan(body or {})
    if path.startswith("/dashboard/memories/"):
        return _memory(path.removeprefix("/dashboard/memories/"))
    if path == "/dashboard/skill-drafts":
        from app.skill_drafts import list_drafts

        return 200, list_drafts()
    if path.startswith("/dashboard/skill-drafts/"):
        from app.skill_drafts import read_draft

        return read_draft(path.removeprefix("/dashboard/skill-drafts/"))
    if path == "/dashboard/search":
        return _search(body or {})
    if path == "/dashboard/dicts":
        return _dicts()
    if path == "/dashboard/dicts/item":
        return _dict_write(body or {})
    if path == "/dashboard/backups":
        return _backups(query)
    if path.startswith("/dashboard/backups/"):
        return _backup(path.removeprefix("/dashboard/backups/"))
    if path == "/dashboard/doc-ingests":
        return _doc_ingests(query)
    if path == "/dashboard/parser-schedules":
        return _parser_schedules()
    if path == "/dashboard/parser-runs":
        return _parser_run(body or {})
    if path.startswith("/dashboard/doc-ingests/"):
        return _doc_ingest(path.removeprefix("/dashboard/doc-ingests/"))
    if path == "/dashboard/config":
        if _method == "POST":
            return _config_write(body or {})
        return _config_read()
    if path == "/dashboard/config/env-map":
        from app import env_map

        return 200, env_map.build_view()
    if path == "/dashboard/config/select":
        return _config_select(body or {})
    if path == "/dashboard/config/delete":
        return _config_delete(body or {})
    if path == "/dashboard/config/crypto":
        return _config_crypto(body or {})
    if path == "/dashboard/config/test":
        return _config_test(body or {})
    if path == "/dashboard/schedules":
        if _method == "POST":
            return _schedules_config(body or {})
        return _schedules_read()
    if path == "/dashboard/schedules/run":
        return _schedules_run(body or {})
    if path == "/dashboard/schedules/logs":
        return _schedules_logs(query)
    if path == "/dashboard/schedules/log":
        return _schedules_log(query)
    if path == "/dashboard/health-check":
        if _method == "POST":
            return _health_check_run(body or {})
        return _health_check_read()
    if path == "/dashboard/eval-feedback":
        if _method == "POST":
            return _eval_feedback_run(body or {})
        return _eval_feedback_read()
    if path == "/dashboard/eval-recall":
        if _method == "POST":
            return _eval_recall_post(body or {})
        return _eval_recall_read()
    if path == "/dashboard/eval-recall/questions":
        return _eval_question_sets()
    if path == "/dashboard/eval-recall/runs":
        return _eval_runs()
    if path == "/dashboard/eval-answer":
        if _method == "POST":
            return _eval_answer_post(body or {})
        return _eval_answer_read()
    if path == "/dashboard/rewrite-eval":
        if _method == "POST":
            return _rewrite_eval_post(body or {})
        return _rewrite_eval_read()
    if path == "/dashboard/gap-clusters":
        if _method == "POST":
            return _gap_cluster_post(body or {})
        return _gap_cluster_read()
    if path == "/dashboard/gap-clusters/draft":
        return _gap_cluster_draft_action(body or {}, "draft")
    if path == "/dashboard/gap-clusters/revoke":
        return _gap_cluster_draft_action(body or {}, "revoke")
    if path == "/dashboard/conflict-review":
        if _method == "POST":
            return _conflict_review_post(body or {})
        return _conflict_review_read(query)
    if path == "/dashboard/conflict-review/decide":
        return _conflict_review_decide(body or {})
    if path == "/dashboard/conflict-review/decide-batch":
        return _conflict_review_decide_batch(body or {})
    if path == "/dashboard/injections":
        return _injections(query)
    if path == "/dashboard/rerank-eval":
        return 200, onnx_eval.snapshot("rerank")
    if path == "/dashboard/injection-eval":
        if _method == "POST":
            return _injection_eval_post(body or {})
        return _injection_eval_read()
    if path == "/dashboard/brief-compress-eval":
        from app import brief_eval

        return 200, brief_eval.snapshot()
    if path == "/dashboard/client-nodes":
        from app import client_nodes

        return client_nodes.handle_listing(query)
    if path == "/dashboard/injections/review":
        return _injection_review(body or {})
    if path == "/dashboard/graph":
        return _graph(query)
    if path == "/dashboard/graph/view":
        return _graph_view(query)
    if path == "/dashboard/core":
        return _core(query)
    if path == "/dashboard/projects":
        return _projects()
    if path == "/dashboard/feedback":
        return _feedback()
    if path == "/dashboard/search-gaps":
        return _search_gaps(query)
    if path == "/dashboard/review-queue":
        from app import review_api

        if _method == "POST":
            return review_api.decide(body or {})
        return review_api.queue_listing(query)
    if path == "/dashboard/dedupe-candidates":
        from app import dedupe_api

        if _method == "POST":
            return dedupe_api.decide(body or {})
        return dedupe_api.listing(query)
    if path == "/dashboard/tag-suggest":
        if _method == "POST":
            return _tag_suggest_post(body or {})
        return _tag_suggest_read(query)
    if path == "/dashboard/tag-suggest/decide":
        return _tag_suggest_decide(body or {})
    if path == "/dashboard/entity-align":
        if _method == "POST":
            return _entity_align_post(body or {})
        return _entity_align_read(query)
    if path == "/dashboard/entity-align/decide":
        return _entity_align_decide(body or {})
    if path == "/dashboard/pii-suggest":
        if _method == "POST":
            return _pii_suggest_post(body or {})
        return _pii_suggest_read(query)
    if path == "/dashboard/fact-audit":
        if _method == "POST":
            return _fact_audit_post(body or {})
        return _fact_audit_read(query)
    if path == "/dashboard/tuning-suggest":
        if _method == "POST":
            return _tuning_suggest_post(body or {})
        return _tuning_suggest_read(query)
    if path == "/dashboard/gap-questions":
        if _method == "POST":
            return _gap_questions_post(body or {})
        return _gap_questions_read(query)
    if path == "/dashboard/cross-scope":
        if _method == "POST":
            return _cross_scope_post(body or {})
        return _cross_scope_read(query)
    if path == "/dashboard/cross-scope/decide":
        return _cross_scope_decide(body or {})
    if path == "/dashboard/ai-decision":
        if _method == "POST":
            return _ai_decision_post(body or {})
        return _ai_decision_read(query)
    if path == "/dashboard/retention" or path.startswith("/dashboard/retention/"):
        from app import retention_api

        return retention_api.handle(_method, path, body or {})
    if path == "/dashboard/review-queue/batch":
        from app import review_api

        return review_api.decide_batch(body or {})
    if path.startswith("/dashboard/review-archive"):
        from app import review_api

        if path == "/dashboard/review-archive":
            return review_api.archive_listing(query)
        if path == "/dashboard/review-archive/restore":
            return review_api.restore(body or {})
        if path == "/dashboard/review-archive/forget":
            return review_api.forget(body or {})
    if path == "/dashboard/workflows":
        return _workflows()
    if path == "/dashboard/memory-health":
        return _memory_board()
    if path == "/dashboard/health-report":
        return _health_report(query)
    if path == "/dashboard/audit":
        return _audit_rows(query)
    if path == "/dashboard/groups":
        result = memory_group_list()
        return _status(result), result
    if path.startswith("/dashboard/tools/"):
        return _write(path.removeprefix("/dashboard/tools/"), body or {})
    return 404, {"ok": False, "error": "not found"}


def _config_read() -> tuple[int, dict[str, Any]]:
    from app import ai_memory_runtime as rt

    key = _config_cache_key()
    cached = _config_cached(key)
    if cached is not None:
        return 200, copy.deepcopy(cached)
    view = catalog()
    _apply_dictionary_labels(view, dictionaries.entries(rt.DICTIONARY_DB))
    missing = rt.missing_service_config()
    payload = {
        "ok": True,
        "available": not missing,
        "missing": missing,
        "key_ready": view["key_ready"],
        "kinds": view["kinds"],
        "crypto": view.get("crypto"),
    }
    _config_remember(key, payload)
    return 200, copy.deepcopy(payload)


_SORT_MAX = 10**9


def _apply_dictionary_labels(
    view: dict[str, Any],
    entries: Mapping[str, Mapping[str, Mapping[str, Any]]],
) -> None:
    """Overlay labels/order/enabled flags without touching code-defined values."""
    kind_meta = entries.get("config_kind", {})
    provider_meta = entries.get("storage_provider", {})
    for kind in view.get("kinds", []):
        code = str(kind.get("kind") or "")
        meta = kind_meta.get(code)
        if meta and meta.get("active"):
            kind["label"] = meta["label"]
        for provider in kind.get("providers", []):
            meta = provider_meta.get(str(provider.get("id") or ""))
            if meta and meta.get("active"):
                provider["label"] = meta["label"]
        for field in kind.get("public_fields", []):
            namespace = dictionaries.CHOICE_TYPES.get((code, str(field.get("name") or "")))
            choices = field.get("choices")
            if not namespace or not isinstance(choices, list):
                continue
            items = entries.get(namespace, {})
            if not items:
                continue
            original = {str(value): index for index, value in enumerate(choices)}
            kept = [
                str(value)
                for value in choices
                if str(value) not in items or items[str(value)]["active"]
            ]
            kept.sort(
                key=lambda value: (
                    items[value]["sort_order"] if value in items else _SORT_MAX,
                    original[value],
                )
            )
            field["choices"] = kept
            field["choice_labels"] = {
                value: items[value]["label"] for value in kept if value in items
            }
            disabled = [value for value in kept if value in items and not items[value]["enabled"]]
            if disabled:
                field["choice_disabled"] = disabled


def _dicts() -> tuple[int, dict[str, Any]]:
    from app import ai_memory_runtime as rt

    dictionaries.ensure_synced(rt.DICTIONARY_DB)
    _config_invalidate()
    return 200, {"ok": True, "types": dictionaries.catalog(rt.DICTIONARY_DB)}


def _dict_write(body: Mapping[str, Any]) -> tuple[int, dict[str, Any]]:
    from app import ai_memory_runtime as rt

    unknown = set(body) - {"type", "value", "label", "sort_order", "enabled"}
    if unknown:
        return 400, {"ok": False, "error": f"unknown parameter: {sorted(unknown)[0]}"}
    type_code = body.get("type")
    value = body.get("value")
    if not isinstance(type_code, str) or not type_code.strip():
        return 400, {"ok": False, "error": "字典类型要填写"}
    if not isinstance(value, str) or not value.strip():
        return 400, {"ok": False, "error": "码值要填写"}
    label = body.get("label")
    if label is not None and not isinstance(label, str):
        return 400, {"ok": False, "error": "显示名必须是字符串"}
    sort_order = body.get("sort_order")
    if sort_order is not None and (isinstance(sort_order, bool) or not isinstance(sort_order, int)):
        return 400, {"ok": False, "error": "排序要是整数"}
    enabled = body.get("enabled")
    if enabled is not None and not isinstance(enabled, bool):
        return 400, {"ok": False, "error": "启用状态无效"}
    try:
        item = dictionaries.update_item(
            rt.DICTIONARY_DB,
            type_code.strip(),
            value.strip(),
            label=label,
            sort_order=sort_order,
            enabled=enabled,
        )
    except dictionaries.DictionaryError as exc:
        status = 404 if "没有这条字典项" in str(exc) else 400
        return status, {"ok": False, "error": str(exc)}
    _config_invalidate()
    return 200, {"ok": True, "item": item}


def _config_status(exc: SecretError) -> tuple[int, dict[str, Any]]:
    text = str(exc)
    status = 503 if "解密密钥" in text or "打不开" in text else 400
    return status, {"ok": False, "error": text}


def _apply_live(kind: Any) -> tuple[bool, str | None]:
    """Apply a saved kind in this process, or say a restart is still needed."""
    if not isinstance(kind, str):
        return False, None
    try:
        return apply_live_config(kind)
    except Exception:
        logger.exception("live config apply failed for %s", kind)
        return False, "配置已保存，但热切换失败，需要重启"


def _config_write(body: Mapping[str, Any]) -> tuple[int, dict[str, Any]]:
    try:
        write_profile(body)
    except SecretError as exc:
        return _config_status(exc)
    _config_invalidate()
    if body.get("kind") == "parser" and isinstance(body.get("name"), str):
        from app import parser_schedule

        parser_schedule.arm_saved(body["name"])
        note = parser_schedule.start_now(body["name"])
    else:
        note = ""
    applied, error = _apply_live(body.get("kind"))
    status, view = _config_read()
    view["restart_required"] = not applied
    if error:
        view["apply_error"] = error
    if note:
        view["parser_note"] = note
    return status, view


def _config_select(body: Mapping[str, Any]) -> tuple[int, dict[str, Any]]:
    kind = body.get("kind")
    name = body.get("name")
    if not isinstance(kind, str) or not isinstance(name, str):
        return 400, {"ok": False, "error": "种类和名字都要填写"}
    try:
        choose_profile(kind, name)
    except SecretError as exc:
        return _config_status(exc)
    _config_invalidate()
    applied, error = _apply_live(kind)
    status, view = _config_read()
    view["restart_required"] = not applied
    if error:
        view["apply_error"] = error
    return status, view


def _config_delete(body: Mapping[str, Any]) -> tuple[int, dict[str, Any]]:
    kind = body.get("kind")
    name = body.get("name")
    if not isinstance(kind, str) or not isinstance(name, str):
        return 400, {"ok": False, "error": "种类和名字都要填写"}
    try:
        delete_profile(kind, name)
    except SecretError as exc:
        return _config_status(exc)
    _config_invalidate()
    if kind == "parser" and isinstance(name, str):
        from app import parser_schedule

        parser_schedule.drop(name)
        _release_parser_if_idle()
        applied, error = _apply_live("parser")
        status, view = _config_read()
        view["restart_required"] = not applied
        if error:
            view["apply_error"] = error
        return status, view
    status, view = _config_read()
    view["restart_required"] = True
    return status, view


def _release_parser_if_idle() -> None:
    """Drop the live directory when the last parser profile is gone."""
    import os

    from app import document_parser

    try:
        store = secret_store.open_default()
        try:
            selected = store.get_selected("parser")
        finally:
            store.close()
    except SecretError:
        return
    if selected is not None:
        return
    os.environ.pop("AI_MEMORY_DOC_PARSER", None)
    os.environ.pop("AI_MEMORY_DOC_DIR", None)
    os.environ.pop("AI_MEMORY_DOC_SUFFIXES", None)
    document_parser.clear_doc_dir()
    document_parser.set_suffixes("")


def _parser_schedules() -> tuple[int, dict[str, Any]]:
    from app import parser_schedule

    return 200, {"ok": True, "profiles": parser_schedule.describe()}


def _parser_run(body: Mapping[str, Any]) -> tuple[int, dict[str, Any]]:
    """Scan one saved parser profile now. Changed files are reparsed."""
    from app import ai_memory_runtime as rt
    from app import doc_ingest_history, document_ingest

    name = body.get("name")
    if not isinstance(name, str) or not name.strip():
        return 400, {"ok": False, "error": "名字要填写"}
    cleaned = name.strip()
    try:
        store = secret_store.open_default()
        try:
            opened = store.get_profile("parser", cleaned)
        finally:
            store.close()
    except SecretError as exc:
        return _config_status(exc)
    if opened is None:
        return 404, {"ok": False, "error": "没有这条配置"}
    if doc_ingest_history.open_profile(rt.BACKUP_HISTORY_DB, cleaned):
        return 409, {"ok": False, "error": "这一条还在解析，等它结束再试"}
    public, _secret = opened
    result = document_ingest.ingest_documents(
        strategy=str(public.get("strategy") or ""),
        doc_dir=str(public.get("doc_dir") or ""),
        suffixes=str(public.get("suffixes") or ""),
        profile=cleaned,
        trigger="manual",
    )
    if not result.get("ingest_id"):
        return 400, {"ok": False, "error": str(result.get("error") or "解析没有开始")}
    status = str(result.get("status") or ("done" if result.get("ok") else "failed"))
    payload: dict[str, Any] = {
        "ok": True,
        "ingest_id": result.get("ingest_id"),
        "status": status,
        "error": str(result.get("error") or ""),
    }
    return 200, payload


def _config_crypto(body: Mapping[str, Any]) -> tuple[int, dict[str, Any]]:
    suite = body.get("suite")
    days = body.get("rotate_days")
    rotate_now = body.get("rotate_now", False)
    if suite is not None and not isinstance(suite, str):
        return 400, {"ok": False, "error": "加密策略无效"}
    if days is not None and (isinstance(days, bool) or not isinstance(days, int)):
        return 400, {"ok": False, "error": "轮换天数无效"}
    if not isinstance(rotate_now, bool):
        return 400, {"ok": False, "error": "rotate_now 无效"}
    try:
        apply_crypto(suite=suite, rotate_days=days, rotate_now=rotate_now)
    except SecretError as exc:
        return _config_status(exc)
    _config_invalidate()
    status, view = _config_read()
    view["restart_required"] = False
    return status, view


def _config_test(body: Mapping[str, Any]) -> tuple[int, dict[str, Any]]:
    """Probe one saved row or a draft drawn from the form. Only a verdict returns."""
    kind = body.get("kind")
    name = body.get("name")
    public = body.get("public", {})
    secret = body.get("secret", {})
    if not isinstance(kind, str) or not kind.strip():
        return 400, {"ok": False, "message": "种类要填写"}
    if not isinstance(public, Mapping) or not isinstance(secret, Mapping):
        return 400, {"ok": False, "message": "配置格式无效"}
    public_values: dict[str, Any] = {str(key): value for key, value in public.items()}
    secret_values = {
        str(key): str(value) for key, value in secret.items() if isinstance(value, str) and value
    }
    if isinstance(name, str) and name.strip():
        try:
            store = open_default()
            try:
                saved = store.get_profile(kind.strip(), name.strip())
            finally:
                store.close()
        except SecretError as exc:
            return _config_status(exc)
        if saved is None:
            return 404, {"ok": False, "message": "这条配置不存在"}
        saved_public, saved_secret = saved
        public_values = {**saved_public, **public_values}
        secret_values = {**saved_secret, **secret_values}
        for key, value in list(secret_values.items()):
            if key != "url" or secret_store.URL_MASK not in value:
                continue
            # 表单交回脱敏地址时，用库里存的密码还原后再探测
            restored = secret_store.unmask_url(value, saved_secret.get(key, ""))
            if secret_store.URL_MASK in restored:
                return 400, {"ok": False, "message": "地址里的密码还是 ***，请填写真实密码"}
            secret_values[key] = restored
    return 200, probe(kind.strip(), public_values, secret_values)


_SCHEDULE_JOBS: tuple[dict[str, Any], ...] = (
    {
        "key": "backfill",
        "label": "补蒸馏",
        "group": "维护",
        "switch": None,
        "fields": ("backfill_interval",),
    },
    {
        "key": "evolve",
        "label": "自动复查",
        "group": "维护",
        "switch": "evolve",
        "fields": ("evolve_interval",),
    },
    {
        "key": "cold",
        "label": "冷存储",
        "group": "维护",
        "switch": "cold",
        "fields": ("cold_interval",),
    },
    {
        "key": "purge",
        "label": "自动清理",
        "group": "维护",
        "switch": "purge",
        "fields": ("purge_interval", "scan_page", "scan_pages", "scan_gap"),
    },
    {
        "key": "workflow_review",
        "label": "工作流复查清理",
        "group": "维护",
        "switch": "workflow_review_sweep",
        "fields": (
            "workflow_review_sweep_interval",
            "workflow_review_ttl_days",
            "workflow_review_batch",
            "scan_page",
            "scan_pages",
            "scan_gap",
        ),
    },
    {
        "key": "tally",
        "label": "库盘点",
        "group": "维护",
        "switch": "tally",
        "fields": ("tally_interval", "scan_page", "scan_pages", "scan_gap"),
    },
    {
        "key": "health_report",
        "label": "记忆巡检",
        "group": "维护",
        "switch": None,
        "fields": ("health_report_interval",),
    },
    {
        "key": "health_check",
        "label": "服务健康检查",
        "group": "维护",
        "switch": None,
        "fields": ("health_check_interval",),
    },
    {
        "key": "review",
        "label": "审核归档",
        "group": "审核",
        "switch": None,
        "fields": ("review_ttl_hours",),
    },
    {
        "key": "triage",
        "label": "自动分类",
        "group": "审核",
        "switch": "triage",
        "fields": (
            "triage_interval",
            "triage_buckets",
            "triage_limit",
            "triage_suggest_confidence",
            "triage_llm_review",
            "triage_llm_limit",
            "triage_llm_batch",
            "triage_llm_timeout_ms",
        ),
    },
    {
        "key": "dedupe_scan",
        "label": "存量近重",
        "group": "审核",
        "switch": "dedupe_scan",
        "fields": ("dedupe_scan_interval", "dedupe_auto_merge"),
    },
    {
        "key": "dedupe_review",
        "label": "近重 AI 预审",
        "group": "审核",
        "switch": "dedupe_review",
        "fields": ("dedupe_review_interval",),
    },
    {
        "key": "tag_suggest",
        "label": "标签与类别建议",
        "group": "审核",
        "switch": "tag_suggest",
        "fields": ("tag_suggest_interval", "tag_suggest_limit"),
    },
    {
        "key": "entity_align",
        "label": "实体对齐建议",
        "group": "审核",
        "switch": "entity_align",
        "fields": ("entity_align_interval", "entity_align_limit"),
    },
    {
        "key": "pii_suggest",
        "label": "隐私建议",
        "group": "审核",
        "switch": "pii_suggest",
        "fields": ("pii_suggest_interval", "pii_suggest_limit"),
    },
    {
        "key": "fact_audit",
        "label": "事实一致性校验",
        "group": "审核",
        "switch": "fact_audit",
        "fields": ("fact_audit_interval", "fact_audit_limit"),
    },
    {
        "key": "tuning_suggest",
        "label": "检索参数调优",
        "group": "测评",
        "switch": "tuning_suggest",
        "fields": ("tuning_suggest_interval", "tuning_suggest_limit"),
    },
    {
        "key": "gap_questions",
        "label": "缺口主动提问",
        "group": "测评",
        "switch": "gap_questions",
        "fields": ("gap_questions_interval", "gap_questions_limit"),
    },
    {
        "key": "cross_scope",
        "label": "跨项目迁移建议",
        "group": "审核",
        "switch": "cross_scope",
        "fields": ("cross_scope_interval", "cross_scope_limit"),
    },
    {
        "key": "summary",
        "label": "日终总结",
        "group": "生成",
        "switch": "daily_summary",
        "fields": ("summary_at", "scan_page", "scan_pages", "scan_gap"),
    },
    {
        "key": "backup",
        "label": "每日备份",
        "group": "备份",
        "switch": None,
        "fields": ("backup_at", "backup_interval"),
    },
    {
        "key": "eval_recall",
        "label": "召回测评",
        "group": "测评",
        "switch": "eval_recall",
        "fields": ("eval_recall_interval", "eval_recall_questions"),
    },
    {
        "key": "eval_feedback",
        "label": "负反馈回归",
        "group": "测评",
        "switch": None,
        "fields": ("eval_feedback_interval",),
    },
    {
        "key": "eval_answer",
        "label": "答案级评测",
        "group": "测评",
        "switch": "eval_answer",
        "fields": (
            "eval_answer_interval",
            "eval_answer_limit",
            "eval_answer_top_k",
        ),
    },
    {
        "key": "rewrite_eval",
        "label": "查询改写评测",
        "group": "测评",
        "switch": "rewrite_eval",
        "fields": (
            "rewrite_eval_interval",
            "rewrite_eval_limit",
            "rewrite_eval_modes",
        ),
    },
    {
        "key": "injection_eval",
        "label": "注入评测",
        "group": "测评",
        "switch": "injection_eval",
        "fields": ("injection_eval_interval",),
    },
    {
        "key": "gap_cluster",
        "label": "检索缺口聚类",
        "group": "测评",
        "switch": "gap_cluster",
        "fields": (
            "gap_cluster_interval",
            "gap_cluster_limit",
            "gap_cluster_days",
        ),
    },
    {
        "key": "conflict_review",
        "label": "冲突与失效建议",
        "group": "审核",
        "switch": "conflict_review",
        "fields": (
            "conflict_review_interval",
            "conflict_review_limit",
            "conflict_archive_low",
            "conflict_archive_low_score",
            "conflict_archive_low_layer_score",
        ),
    },
    {
        "key": "ai_decision",
        "label": "AI 决策汇总",
        "group": "审核",
        "switch": "ai_decision",
        "fields": (
            "ai_decision_interval",
            "ai_decision_limit",
            "ai_decision_confidence",
        ),
    },
    {
        "key": "skill_draft",
        "label": "技能草稿",
        "group": "审核",
        "switch": "skill_draft",
        "fields": ("skill_draft_interval",),
    },
)
_SCHEDULE_BY_KEY = {job["key"]: job for job in _SCHEDULE_JOBS}


def _clock_text(value: tuple[int, int] | None) -> str:
    return f"{value[0]:02d}:{value[1]:02d}" if value else ""


def _duration(seconds: float) -> str:
    """Eyeballed units for a cadence: minutes below an hour, then hours + minutes, then days."""
    seconds = float(seconds)
    if seconds < 3600:
        return f"{max(1, round(seconds / 60))} 分钟"
    if seconds < 86400:
        minutes = round(seconds / 60)
        hours, minutes = divmod(minutes, 60)
        return f"{hours} 小时" if not minutes else f"{hours} 小时 {minutes} 分钟"
    return f"{seconds / 86400:g} 天"


def _next_clock(now: datetime, hour: int, minute: int) -> datetime:
    target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    return target if target > now else target + timedelta(days=1)


def _scan_values() -> dict[str, int]:
    from app import ai_memory_runtime as rt

    return {"scan_page": rt.SCAN_PAGE, "scan_pages": rt.SCAN_PAGES, "scan_gap": rt.SCAN_GAP}


def _schedule_values(key: str) -> dict[str, Any]:
    """Current live values, read off the runtime globals the loops use."""
    from app import ai_memory_runtime as rt

    if key == "backfill":
        return {"backfill_interval": rt.BACKFILL_INTERVAL}
    if key == "evolve":
        return {"evolve_interval": rt.EVOLVE_INTERVAL}
    if key == "cold":
        return {"cold_interval": rt.COLD_INTERVAL}
    if key == "purge":
        return {"purge_interval": rt.PURGE_INTERVAL, **_scan_values()}
    if key == "workflow_review":
        return {
            "workflow_review_sweep_interval": rt.WORKFLOW_REVIEW_SWEEP_INTERVAL,
            "workflow_review_ttl_days": rt.WORKFLOW_REVIEW_TTL_DAYS,
            "workflow_review_batch": rt.WORKFLOW_REVIEW_BATCH,
            **_scan_values(),
        }
    if key == "tally":
        return {"tally_interval": rt.TALLY_INTERVAL, **_scan_values()}
    if key == "health_report":
        return {"health_report_interval": rt.HEALTH_REPORT_INTERVAL}
    if key == "health_check":
        return {"health_check_interval": rt.HEALTH_CHECK_INTERVAL}
    if key == "review":
        return {"review_ttl_hours": rt.REVIEW_TTL_HOURS}
    if key == "triage":
        return {
            "triage_interval": rt.TRIAGE_INTERVAL,
            "triage_buckets": ",".join(rt.TRIAGE_BUCKETS),
            "triage_limit": rt.TRIAGE_LIMIT,
            "triage_suggest_confidence": rt.TRIAGE_SUGGEST_CONFIDENCE,
            "triage_llm_review": rt.TRIAGE_LLM_REVIEW,
            "triage_llm_limit": rt.TRIAGE_LLM_LIMIT,
            "triage_llm_batch": rt.TRIAGE_LLM_BATCH,
            "triage_llm_timeout_ms": rt.TRIAGE_LLM_TIMEOUT_MS,
        }
    if key == "dedupe_scan":
        return {
            "dedupe_scan_interval": rt.DEDUPE_SCAN_INTERVAL,
            "dedupe_auto_merge": rt.DEDUPE_AUTO_MERGE,
        }
    if key == "dedupe_review":
        return {"dedupe_review_interval": rt.DEDUPE_REVIEW_INTERVAL}
    if key == "tag_suggest":
        return {
            "tag_suggest_interval": rt.TAG_SUGGEST_INTERVAL,
            "tag_suggest_limit": rt.TAG_SUGGEST_LIMIT,
        }
    if key == "entity_align":
        return {
            "entity_align_interval": rt.ENTITY_ALIGN_INTERVAL,
            "entity_align_limit": rt.ENTITY_ALIGN_LIMIT,
        }
    if key == "pii_suggest":
        return {
            "pii_suggest_interval": rt.PII_SUGGEST_INTERVAL,
            "pii_suggest_limit": rt.PII_SUGGEST_LIMIT,
        }
    if key == "fact_audit":
        return {
            "fact_audit_interval": rt.FACT_AUDIT_INTERVAL,
            "fact_audit_limit": rt.FACT_AUDIT_LIMIT,
        }
    if key == "tuning_suggest":
        return {
            "tuning_suggest_interval": rt.TUNING_SUGGEST_INTERVAL,
            "tuning_suggest_limit": rt.TUNING_SUGGEST_LIMIT,
        }
    if key == "gap_questions":
        return {
            "gap_questions_interval": rt.GAP_QUESTIONS_INTERVAL,
            "gap_questions_limit": rt.GAP_QUESTIONS_LIMIT,
        }
    if key == "cross_scope":
        return {
            "cross_scope_interval": rt.CROSS_SCOPE_INTERVAL,
            "cross_scope_limit": rt.CROSS_SCOPE_LIMIT,
        }
    if key == "summary":
        return {"summary_at": _clock_text(rt.SUMMARY_AT), **_scan_values()}
    if key == "backup":
        interval = getattr(rt.BACKUP, "interval", 0)
        return {"backup_at": _clock_text(rt.BACKUP_AT), "backup_interval": interval}
    if key == "eval_recall":
        return {
            "eval_recall_interval": rt.EVAL_RECALL_INTERVAL,
            "eval_recall_questions": rt.EVAL_RECALL_QUESTIONS,
        }
    if key == "eval_feedback":
        return {"eval_feedback_interval": rt.EVAL_FEEDBACK_INTERVAL}
    if key == "eval_answer":
        return {
            "eval_answer_interval": rt.EVAL_ANSWER_INTERVAL,
            "eval_answer_limit": rt.EVAL_ANSWER_LIMIT,
            "eval_answer_top_k": rt.EVAL_ANSWER_TOP_K,
        }
    if key == "rewrite_eval":
        return {
            "rewrite_eval_interval": rt.REWRITE_EVAL_INTERVAL,
            "rewrite_eval_limit": rt.REWRITE_EVAL_LIMIT,
            "rewrite_eval_modes": ",".join(rt.REWRITE_EVAL_MODES),
        }
    if key == "injection_eval":
        return {"injection_eval_interval": rt.INJECTION_EVAL_INTERVAL}
    if key == "gap_cluster":
        return {
            "gap_cluster_interval": rt.GAP_CLUSTER_INTERVAL,
            "gap_cluster_limit": rt.GAP_CLUSTER_LIMIT,
            "gap_cluster_days": rt.GAP_CLUSTER_DAYS,
        }
    if key == "conflict_review":
        return {
            "conflict_review_interval": rt.CONFLICT_REVIEW_INTERVAL,
            "conflict_review_limit": rt.CONFLICT_REVIEW_LIMIT,
            "conflict_archive_low": rt.CONFLICT_ARCHIVE_LOW,
            "conflict_archive_low_score": rt.CONFLICT_ARCHIVE_LOW_SCORE,
            "conflict_archive_low_layer_score": rt.CONFLICT_ARCHIVE_LOW_LAYER_SCORE,
        }
    if key == "ai_decision":
        return {
            "ai_decision_interval": rt.AI_DECISION_INTERVAL,
            "ai_decision_limit": rt.AI_DECISION_LIMIT,
            "ai_decision_confidence": rt.AI_DECISION_CONFIDENCE,
        }
    if key == "skill_draft":
        return {"skill_draft_interval": rt.SKILL_DRAFT_INTERVAL}
    return {}


def _schedule_enabled(key: str) -> bool:
    from app import ai_memory_runtime as rt

    if key == "backfill":
        return True
    if key == "evolve":
        return bool(rt.EVOLVE)
    if key == "cold":
        return bool(rt.COLD)
    if key == "purge":
        return bool(rt.PURGE)
    if key == "workflow_review":
        return bool(rt.WORKFLOW_REVIEW_SWEEP)
    if key == "tally":
        return bool(rt.TALLY)
    if key == "health_report":
        return True
    if key == "health_check":
        return True
    if key == "review":
        return rt.REVIEW_TTL_HOURS > 0
    if key == "triage":
        return bool(rt.TRIAGE)
    if key == "dedupe_scan":
        return bool(rt.DEDUPE_SCAN)
    if key == "dedupe_review":
        return bool(rt.DEDUPE_REVIEW)
    if key == "tag_suggest":
        return bool(rt.TAG_SUGGEST)
    if key == "entity_align":
        return bool(rt.ENTITY_ALIGN)
    if key == "pii_suggest":
        return bool(rt.PII_SUGGEST)
    if key == "fact_audit":
        return bool(rt.FACT_AUDIT)
    if key == "tuning_suggest":
        return bool(rt.TUNING_SUGGEST)
    if key == "gap_questions":
        return bool(rt.GAP_QUESTIONS)
    if key == "cross_scope":
        return bool(rt.CROSS_SCOPE)
    if key == "summary":
        return bool(rt.DAILY_SUMMARY)
    if key == "backup":
        return rt.BACKUP_AT is not None or getattr(rt.BACKUP, "interval", 0) > 0
    if key == "eval_recall":
        return bool(rt.EVAL_RECALL)
    if key == "eval_feedback":
        return True
    if key == "eval_answer":
        return bool(rt.EVAL_ANSWER)
    if key == "rewrite_eval":
        return bool(rt.REWRITE_EVAL)
    if key == "injection_eval":
        return bool(rt.INJECTION_EVAL)
    if key == "gap_cluster":
        return bool(rt.GAP_CLUSTER)
    if key == "conflict_review":
        return bool(rt.CONFLICT_REVIEW)
    if key == "ai_decision":
        return bool(rt.AI_DECISION)
    if key == "skill_draft":
        return bool(rt.SKILL_DRAFT)
    return False


def _schedule_cadence(key: str) -> str:
    from app import ai_memory_runtime as rt

    if key == "backfill":
        return f"每 {_duration(rt.BACKFILL_INTERVAL)}"
    if key == "evolve":
        return f"每 {_duration(rt.EVOLVE_INTERVAL)} · 每批 {rt.EVOLVE_BATCH} 条"
    if key == "cold":
        return f"每 {_duration(rt.COLD_INTERVAL)}"
    budget = f"每轮 {rt.SCAN_PAGES}×{rt.SCAN_PAGE}"
    if key == "purge":
        return f"每 {_duration(rt.PURGE_INTERVAL)} · 删 {rt.PURGE_AFTER_DAYS} 天前 · {budget}"
    if key == "workflow_review":
        return (
            f"每 {_duration(rt.WORKFLOW_REVIEW_SWEEP_INTERVAL)}"
            f" · 超过 {rt.WORKFLOW_REVIEW_TTL_DAYS} 天 · {budget}"
        )
    if key == "tally":
        return f"每 {_duration(rt.TALLY_INTERVAL)} · {budget}"
    if key == "health_report":
        return f"每 {_duration(rt.HEALTH_REPORT_INTERVAL)}"
    if key == "health_check":
        return f"每 {_duration(rt.HEALTH_CHECK_INTERVAL)} · 调 memory_health"
    if key == "review":
        if rt.REVIEW_TTL_HOURS <= 0:
            return "已关闭"
        return f"超 {_duration(rt.REVIEW_TTL_HOURS * 3600)} · 每 5 分钟扫"
    if key == "triage":
        llm = " · LLM 复核" if rt.TRIAGE_LLM_REVIEW else ""
        return f"每 {_duration(rt.TRIAGE_INTERVAL)} · {','.join(rt.TRIAGE_BUCKETS)}{llm}"
    if key == "dedupe_scan":
        merge = "自动合并包含对" if rt.DEDUPE_AUTO_MERGE else "不自动合并"
        return f"每 {_duration(rt.DEDUPE_SCAN_INTERVAL)} · 写入候选 · {merge}"
    if key == "dedupe_review":
        return f"每 {_duration(rt.DEDUPE_REVIEW_INTERVAL)} · 调用对话模型 · 只出建议不合并"
    if key == "tag_suggest":
        return (
            f"每 {_duration(rt.TAG_SUGGEST_INTERVAL)} · 每轮最多 {rt.TAG_SUGGEST_LIMIT} 条"
            " · 调用对话模型 · 只出建议"
        )
    if key == "entity_align":
        return (
            f"每 {_duration(rt.ENTITY_ALIGN_INTERVAL)} · 每轮最多 {rt.ENTITY_ALIGN_LIMIT} 对"
            " · 调用对话模型 · 只出建议"
        )
    if key == "pii_suggest":
        return (
            f"每 {_duration(rt.PII_SUGGEST_INTERVAL)} · 每轮最多 {rt.PII_SUGGEST_LIMIT} 条"
            " · 正则扫描 · 只进审核队列"
        )
    if key == "fact_audit":
        return (
            f"每 {_duration(rt.FACT_AUDIT_INTERVAL)} · 每轮最多 {rt.FACT_AUDIT_LIMIT} 条"
            " · 原文核对与对话模型 · 只标记疑点并进审核队列"
        )
    if key == "tuning_suggest":
        return (
            f"每 {_duration(rt.TUNING_SUGGEST_INTERVAL)} · 每轮最多 {rt.TUNING_SUGGEST_LIMIT} 组"
            " · 冻结题面离线扫描 · 只出建议，确认后应用"
        )
    if key == "gap_questions":
        return (
            f"每 {_duration(rt.GAP_QUESTIONS_INTERVAL)} · 每轮最多 {rt.GAP_QUESTIONS_LIMIT} 个簇"
            " · 读取缺口聚类 · 只出提问清单"
        )
    if key == "cross_scope":
        return (
            f"每 {_duration(rt.CROSS_SCOPE_INTERVAL)} · 每轮最多 {rt.CROSS_SCOPE_LIMIT} 条建议"
            " · 标签相似度与对话模型 · 确认后写入目标 staging"
        )
    if key == "summary":
        return f"每天 {_clock_text(rt.SUMMARY_AT)} · 每轮 {rt.SCAN_PAGES}×{rt.SCAN_PAGE}"
    if key == "backup":
        if rt.BACKUP_AT is not None:
            return f"每天 {_clock_text(rt.BACKUP_AT)} · 24h 追赶"
        interval = getattr(rt.BACKUP, "interval", 0)
        return f"每 {_duration(interval)}" if interval > 0 else "已关闭"
    if key == "eval_recall":
        return f"每 {_duration(rt.EVAL_RECALL_INTERVAL)} · 重跑已有题面"
    if key == "eval_feedback":
        return f"每 {_duration(rt.EVAL_FEEDBACK_INTERVAL)} · 给回归题打分"
    if key == "eval_answer":
        return (
            f"每 {_duration(rt.EVAL_ANSWER_INTERVAL)} · 前 {rt.EVAL_ANSWER_TOP_K} 条作答"
            f" · 每轮 {rt.EVAL_ANSWER_LIMIT} 题"
        )
    if key == "rewrite_eval":
        return (
            f"每 {_duration(rt.REWRITE_EVAL_INTERVAL)} · 每轮 {rt.REWRITE_EVAL_LIMIT} 题"
            f" · {','.join(rt.REWRITE_EVAL_MODES)}"
        )
    if key == "injection_eval":
        return f"每 {_duration(rt.INJECTION_EVAL_INTERVAL)} · 样例集只读评测"
    if key == "gap_cluster":
        return (
            f"每 {_duration(rt.GAP_CLUSTER_INTERVAL)} · 回看 {rt.GAP_CLUSTER_DAYS} 天"
            f" · 最多 {rt.GAP_CLUSTER_LIMIT} 条"
        )
    if key == "conflict_review":
        return (
            f"每 {_duration(rt.CONFLICT_REVIEW_INTERVAL)} · 最多 {rt.CONFLICT_REVIEW_LIMIT} 对"
            + (
                f" · 低分 < {rt.CONFLICT_ARCHIVE_LOW_SCORE:g} 归档"
                f" · 跨层 < {rt.CONFLICT_ARCHIVE_LOW_LAYER_SCORE:g}"
                if rt.CONFLICT_ARCHIVE_LOW
                else " · 只出建议"
            )
        )
    if key == "ai_decision":
        return (
            f"每 {_duration(rt.AI_DECISION_INTERVAL)} · 每轮最多 {rt.AI_DECISION_LIMIT} 条"
            f" · 置信度 ≥ {rt.AI_DECISION_CONFIDENCE:g} · 高影响项只进待复核清单"
        )
    if key == "skill_draft":
        enhance = " · LLM 增强" if rt.SKILL_DRAFT_LLM else ""
        return f"每 {_duration(rt.SKILL_DRAFT_INTERVAL)} · 写出未确认草稿{enhance}"
    return ""


def _schedule_next(key: str, last_at: str | None, now: datetime) -> str:
    """Next expected run. Interval jobs count from the last recorded pass."""
    from app import ai_memory_runtime as rt

    if not _schedule_enabled(key):
        return ""
    if key == "summary":
        return _next_clock(now, rt.SUMMARY_AT[0], rt.SUMMARY_AT[1]).isoformat(timespec="minutes")
    if key == "backup" and rt.BACKUP_AT is not None:
        return _next_clock(now, rt.BACKUP_AT[0], rt.BACKUP_AT[1]).isoformat(timespec="minutes")
    if key == "review" and rt.REVIEW_TTL_HOURS <= 0:
        return ""
    if (
        key
        in {
            "eval_recall",
            "dedupe_review",
            "tag_suggest",
            "entity_align",
            "pii_suggest",
            "fact_audit",
            "tuning_suggest",
            "gap_questions",
            "cross_scope",
            "eval_answer",
            "rewrite_eval",
            "injection_eval",
            "gap_cluster",
            "conflict_review",
            "ai_decision",
            "skill_draft",
        }
        and not last_at
    ):
        staggered = now + timedelta(seconds=schedule_plan.stagger_seconds(key))
        return staggered.isoformat(timespec="minutes")
    interval = {
        "backfill": rt.BACKFILL_INTERVAL,
        "evolve": rt.EVOLVE_INTERVAL,
        "cold": rt.COLD_INTERVAL,
        "purge": rt.PURGE_INTERVAL,
        "workflow_review": rt.WORKFLOW_REVIEW_SWEEP_INTERVAL,
        "tally": rt.TALLY_INTERVAL,
        "health_report": rt.HEALTH_REPORT_INTERVAL,
        "health_check": rt.HEALTH_CHECK_INTERVAL,
        "review": rt.REVIEW_SWEEP_SECONDS,
        "triage": rt.TRIAGE_INTERVAL,
        "dedupe_scan": rt.DEDUPE_SCAN_INTERVAL,
        "dedupe_review": rt.DEDUPE_REVIEW_INTERVAL,
        "tag_suggest": rt.TAG_SUGGEST_INTERVAL,
        "entity_align": rt.ENTITY_ALIGN_INTERVAL,
        "pii_suggest": rt.PII_SUGGEST_INTERVAL,
        "fact_audit": rt.FACT_AUDIT_INTERVAL,
        "tuning_suggest": rt.TUNING_SUGGEST_INTERVAL,
        "gap_questions": rt.GAP_QUESTIONS_INTERVAL,
        "cross_scope": rt.CROSS_SCOPE_INTERVAL,
        "backup": getattr(rt.BACKUP, "interval", 0),
        "eval_recall": rt.EVAL_RECALL_INTERVAL,
        "eval_feedback": rt.EVAL_FEEDBACK_INTERVAL,
        "eval_answer": rt.EVAL_ANSWER_INTERVAL,
        "rewrite_eval": rt.REWRITE_EVAL_INTERVAL,
        "injection_eval": rt.INJECTION_EVAL_INTERVAL,
        "gap_cluster": rt.GAP_CLUSTER_INTERVAL,
        "conflict_review": rt.CONFLICT_REVIEW_INTERVAL,
        "ai_decision": rt.AI_DECISION_INTERVAL,
        "skill_draft": rt.SKILL_DRAFT_INTERVAL,
    }.get(key, 0)
    if interval <= 0:
        return ""
    base = now
    if last_at:
        try:
            base = datetime.fromisoformat(last_at).astimezone()
        except ValueError:
            base = now
    wait = interval + schedule_plan.stagger_seconds(key)
    candidate = base + timedelta(seconds=wait)
    if candidate <= now:
        candidate = now + timedelta(seconds=wait)
    return candidate.isoformat(timespec="minutes")


def _dedupe_next_times(jobs: list[dict[str, Any]]) -> None:
    """Keep one enabled job per displayed minute, higher priority first.

    Offsets already spread most jobs by the configured stagger spacing, but two
    clocks with different last-run bases can still land on the same minute
    after rounding. Fixed-clock jobs (summary / backup) keep their wall-clock
    slot; interval jobs are shifted by the minimum number of stagger slots
    needed, in priority order.
    """
    ordered = sorted(
        (job for job in jobs if job.get("next_at")),
        key=lambda job: (
            0 if job.get("key") in {"summary", "backup"} else 1,
            schedule_plan.priority_index(str(job.get("key") or "")),
        ),
    )
    used: set[str] = set()
    for job in ordered:
        raw = str(job.get("next_at") or "")
        try:
            moment = datetime.fromisoformat(raw)
        except ValueError:
            continue
        slot = moment.isoformat(timespec="minutes")
        while slot in used:
            moment += timedelta(minutes=schedule_plan.slot_step_minutes())
            slot = moment.isoformat(timespec="minutes")
        job["next_at"] = slot
        used.add(slot)


def _schedules_payload() -> dict[str, Any]:
    """One row per periodic job: switch, knobs, cadence, next run, last runs."""
    from app import (
        ai_decision,
        conflict_review,
        cross_scope,
        dedupe_backfill,
        dedupe_review,
        entity_align,
        eval_answer,
        fact_audit,
        gap_clusters,
        gap_questions,
        injection_eval,
        pii_suggest,
        schedule_state,
        skill_drafts,
        tag_suggest,
        tuning_suggest,
    )

    now = datetime.now().astimezone()
    history = schedule_state.snapshot()
    jobs: list[dict[str, Any]] = []
    scanning = dedupe_backfill.scanning()
    reviewing = dedupe_review.running()
    suggesting = tag_suggest.running()
    aligning = entity_align.running()
    scanning_pii = pii_suggest.running()
    auditing = fact_audit.running()
    tuning = tuning_suggest.running()
    asking = gap_questions.running()
    crossing = cross_scope.running()
    for job in _SCHEDULE_JOBS:
        key = str(job["key"])
        runs = history.get(key, [])
        last = schedule_state.latest(history, key)
        cadence = _schedule_cadence(key)
        stagger = schedule_plan.stagger_seconds(key)
        if stagger > 0 and _schedule_enabled(key):
            cadence = f"{cadence} · 错峰 +{_duration(stagger)}"
        jobs.append(
            {
                "key": key,
                "label": job["label"],
                "group": job["group"],
                "switch": job["switch"],
                "enabled": _schedule_enabled(key),
                "cadence": cadence,
                "next_at": _schedule_next(key, last["at"] if last else None, now),
                "values": _schedule_values(key),
                "fields": secret_store.field_views("runtime", job["fields"]),
                "last": last,
                "history": runs,
                "running": (key == "dedupe_scan" and scanning)
                or (key == "dedupe_review" and reviewing)
                or (key == "tag_suggest" and suggesting)
                or (key == "entity_align" and aligning)
                or (key == "pii_suggest" and scanning_pii)
                or (key == "fact_audit" and auditing)
                or (key == "tuning_suggest" and tuning)
                or (key == "gap_questions" and asking)
                or (key == "cross_scope" and crossing)
                or (key == "eval_answer" and eval_answer.running())
                or (key == "injection_eval" and injection_eval.running())
                or (key == "gap_cluster" and gap_clusters.running())
                or (key == "conflict_review" and conflict_review.running())
                or (key == "ai_decision" and ai_decision.running())
                or (key == "skill_draft" and skill_drafts.running()),
            }
        )
    _dedupe_next_times(jobs)
    stagger_fields = secret_store.field_views("runtime", ("stagger_minutes",))
    return {
        "ok": True,
        "now": now.isoformat(timespec="seconds"),
        "stagger": {
            "value": schedule_plan.slot_minutes(),
            "field": stagger_fields[0] if stagger_fields else None,
        },
        "jobs": jobs,
    }


def _schedules_read() -> tuple[int, dict[str, Any]]:
    return 200, _schedules_payload()


def _schedules_logs(query: Mapping[str, Any]) -> tuple[int, dict[str, Any]]:
    """一次运行一个文件：data/<任务英文名>/<自增编号>.json，最新在前。"""
    from app import schedule_state

    key = query.get("key")
    if not isinstance(key, str) or key not in _SCHEDULE_BY_KEY:
        return 400, {"ok": False, "error": "未知任务"}
    try:
        limit = int(query.get("limit") or 50)
    except (TypeError, ValueError):
        limit = 50
    limit = max(1, min(200, limit))
    job = _SCHEDULE_BY_KEY[key]
    return 200, {
        "ok": True,
        "key": key,
        "label": job["label"],
        "records": schedule_state.logs(key, limit=limit),
    }


def _schedules_log(query: Mapping[str, Any]) -> tuple[int, dict[str, Any]]:
    from app import schedule_state

    key = query.get("key")
    if not isinstance(key, str) or key not in _SCHEDULE_BY_KEY:
        return 400, {"ok": False, "error": "未知任务"}
    raw = query.get("id")
    try:
        log_id = int(raw)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 400, {"ok": False, "error": "id 必须是编号"}
    record = schedule_state.log(key, log_id)
    if record is None:
        return 404, {"ok": False, "error": "没有这条记录"}
    return 200, {"ok": True, "record": record}


_GLOBAL_SCHEDULE_KEY = "stagger"


def _schedules_config(body: Mapping[str, Any]) -> tuple[int, dict[str, Any]]:
    """Save one job's knobs through the runtime profile, then apply live."""
    key = body.get("key")
    values = body.get("values")
    if not isinstance(key, str) or (key not in _SCHEDULE_BY_KEY and key != _GLOBAL_SCHEDULE_KEY):
        return 400, {"ok": False, "error": "未知任务"}
    if not isinstance(values, Mapping) or not values:
        return 400, {"ok": False, "error": "没有要保存的值"}
    if key == _GLOBAL_SCHEDULE_KEY:
        allowed = {"stagger_minutes"}
        switch: Any = None
    else:
        allowed = set(_SCHEDULE_BY_KEY[key]["fields"])
        switch = _SCHEDULE_BY_KEY[key]["switch"]
    if isinstance(switch, str):
        allowed.add(switch)
    unknown = [name for name in values if str(name) not in allowed]
    if unknown:
        return 400, {"ok": False, "error": f"这个任务没有 {unknown[0]}"}
    try:
        store = open_default()
        try:
            current = store.get_selected("runtime")
            if current is None:
                return 404, {"ok": False, "error": "运行时开关还没有保存过"}
            public = {**current[0], **{str(k): v for k, v in values.items()}}
            store.update_public("runtime", "default", public)
        finally:
            store.close()
    except SecretError as exc:
        return _config_status(exc)
    _config_invalidate()
    applied, error = _apply_live("runtime")
    payload = _schedules_payload()
    payload["restart_required"] = not applied
    if error:
        payload["apply_error"] = error
    return 200, payload


def _schedules_run(body: Mapping[str, Any]) -> tuple[int, dict[str, Any]]:
    """Run one job now, then return the refreshed table."""
    key = body.get("key")
    if not isinstance(key, str) or key not in _SCHEDULE_BY_KEY:
        return 400, {"ok": False, "error": "未知任务"}
    result = run_schedule_now(key)
    payload = _schedules_payload()
    payload["ran"] = {"key": key, **result}
    payload["ok"] = bool(result.get("ok"))
    if not result.get("ok"):
        payload["error"] = str(result.get("text") or "运行失败")
    return 200, payload


def _health_check_payload() -> dict[str, Any]:
    from app import health_check

    return health_check.result()


def _health_check_read() -> tuple[int, dict[str, Any]]:
    return 200, _health_check_payload()


def _health_check_run(body: Mapping[str, Any]) -> tuple[int, dict[str, Any]]:
    action = body.get("action")
    if action not in {None, "", "run"}:
        return 400, {"ok": False, "error": "action must be run"}
    result = run_schedule_now("health_check")
    payload = _health_check_payload()
    payload["ran"] = {"key": "health_check", **result}
    payload["ok"] = bool(result.get("ok"))
    if not result.get("ok"):
        payload["error"] = str(result.get("text") or "运行失败")
    return 200, payload


def _eval_feedback_payload() -> dict[str, Any]:
    from app import ai_memory_runtime as rt
    from app import eval_feedback, schedule_state

    view = eval_feedback.snapshot()
    runs = schedule_state.snapshot().get("eval_feedback", [])
    return {
        "ok": True,
        "interval": rt.EVAL_FEEDBACK_INTERVAL,
        "count": view["count"],
        "report": view["report"],
        "latest": runs[0] if runs else None,
        "history": runs,
    }


def _eval_feedback_read() -> tuple[int, dict[str, Any]]:
    return 200, _eval_feedback_payload()


def _eval_feedback_run(body: Mapping[str, Any]) -> tuple[int, dict[str, Any]]:
    action = body.get("action")
    if action not in {None, "", "run"}:
        return 400, {"ok": False, "error": "action must be run"}
    result = run_schedule_now("eval_feedback")
    payload = _eval_feedback_payload()
    payload["ran"] = {"key": "eval_feedback", **result}
    payload["ok"] = bool(result.get("ok"))
    if not result.get("ok"):
        payload["error"] = str(result.get("text") or "运行失败")
    return 200, payload


def _eval_recall_payload() -> dict[str, Any]:
    """Latest scores and the question-file summary. Hit text stays on disk."""
    from app import ai_memory_runtime as rt
    from app import eval_recall, schedule_state

    view = eval_recall.snapshot()
    history = schedule_state.snapshot().get("eval_recall", [])
    return {
        "ok": True,
        "enabled": bool(rt.EVAL_RECALL),
        "interval": rt.EVAL_RECALL_INTERVAL,
        "questions_limit": rt.EVAL_RECALL_QUESTIONS,
        "running": view["running"],
        "phase": view["phase"],
        "questions": view["questions"],
        "report": view["report"],
        "feedback": view["feedback"],
        "history": history,
        "last": history[0] if history else None,
    }


def _eval_recall_read() -> tuple[int, dict[str, Any]]:
    return 200, _eval_recall_payload()


def _eval_question_sets() -> tuple[int, dict[str, Any]]:
    from app import eval_archive

    return 200, {"ok": True, "records": eval_archive.question_sets()}


def _eval_runs() -> tuple[int, dict[str, Any]]:
    from app import eval_archive

    return 200, {"ok": True, "records": eval_archive.runs()}


def _eval_recall_post(body: Mapping[str, Any]) -> tuple[int, dict[str, Any]]:
    """Save the clock, or start a generate / run without waiting for it."""
    from app import eval_recall

    action = body.get("action")
    if action == "save":
        status, saved = _schedules_config({"key": "eval_recall", "values": body.get("values")})
        if status != 200:
            return status, saved
        payload = _eval_recall_payload()
        payload["restart_required"] = saved.get("restart_required")
        if saved.get("apply_error"):
            payload["apply_error"] = saved["apply_error"]
        return 200, payload
    if action not in {"run", "generate"}:
        return 400, {"ok": False, "error": "未知动作"}
    result = eval_recall.start(action)
    payload = _eval_recall_payload()
    if not result.get("ok"):
        payload["ok"] = False
        payload["error"] = result.get("error") or "测评失败"
        return 409, payload
    payload["text"] = result.get("text") or ""
    return 200, payload


def _eval_answer_payload() -> dict[str, Any]:
    from app import eval_answer

    view = eval_answer.snapshot()
    history = view.get("history") or []
    payload = {"ok": True, **view}
    payload["last"] = history[0] if history else None
    return payload


def _eval_answer_read() -> tuple[int, dict[str, Any]]:
    return 200, _eval_answer_payload()


def _eval_answer_post(body: Mapping[str, Any]) -> tuple[int, dict[str, Any]]:
    from app import eval_answer

    action = body.get("action")
    if action == "save":
        status, saved = _schedules_config({"key": "eval_answer", "values": body.get("values")})
        if status != 200:
            return status, saved
        payload = _eval_answer_payload()
        payload["restart_required"] = saved.get("restart_required")
        if saved.get("apply_error"):
            payload["apply_error"] = saved["apply_error"]
        return 200, payload
    if action not in {None, "", "run"}:
        return 400, {"ok": False, "error": "未知动作"}
    result = eval_answer.start()
    payload = _eval_answer_payload()
    if not result.get("ok"):
        payload["ok"] = False
        payload["error"] = result.get("error") or "答案评测失败"
        return 409, payload
    payload["text"] = result.get("text") or ""
    return 200, payload


def _rewrite_eval_payload() -> dict[str, Any]:
    from app import rewrite_eval

    view = rewrite_eval.snapshot()
    history = view.get("history") or []
    payload = {"ok": True, **view}
    payload["last"] = history[0] if history else None
    return payload


def _rewrite_eval_read() -> tuple[int, dict[str, Any]]:
    return 200, _rewrite_eval_payload()


def _rewrite_eval_post(body: Mapping[str, Any]) -> tuple[int, dict[str, Any]]:
    from app import rewrite_eval

    action = body.get("action")
    if action == "save":
        status, saved = _schedules_config({"key": "rewrite_eval", "values": body.get("values")})
        if status != 200:
            return status, saved
        payload = _rewrite_eval_payload()
        payload["restart_required"] = saved.get("restart_required")
        if saved.get("apply_error"):
            payload["apply_error"] = saved["apply_error"]
        return 200, payload
    if action not in {None, "", "run"}:
        return 400, {"ok": False, "error": "未知动作"}
    result = rewrite_eval.start()
    payload = _rewrite_eval_payload()
    if not result.get("ok"):
        payload["ok"] = False
        payload["error"] = result.get("error") or "查询改写评测失败"
        return 409, payload
    payload["text"] = result.get("text") or ""
    return 200, payload


def _injection_eval_payload() -> dict[str, Any]:
    from app import injection_eval

    view = injection_eval.snapshot()
    history = view.get("schedule_history") or []
    return {"ok": True, **view, "last": history[0] if history else None}


def _injection_eval_read() -> tuple[int, dict[str, Any]]:
    return 200, _injection_eval_payload()


def _injection_eval_post(body: Mapping[str, Any]) -> tuple[int, dict[str, Any]]:
    from app import injection_eval

    action = body.get("action")
    if action == "save":
        status, saved = _schedules_config({"key": "injection_eval", "values": body.get("values")})
        if status != 200:
            return status, saved
        payload = _injection_eval_payload()
        payload["restart_required"] = saved.get("restart_required")
        if saved.get("apply_error"):
            payload["apply_error"] = saved["apply_error"]
        return 200, payload
    if action not in {None, "", "run"}:
        return 400, {"ok": False, "error": "未知动作"}
    result = injection_eval.start()
    payload = _injection_eval_payload()
    if not result.get("ok"):
        payload["ok"] = False
        payload["error"] = result.get("error") or "注入评测失败"
        return 409, payload
    payload["text"] = result.get("text") or ""
    return 200, payload


def _gap_cluster_payload() -> dict[str, Any]:
    from app import gap_clusters

    view = gap_clusters.snapshot()
    history = view.get("history") or []
    payload = {"ok": True, **view}
    payload["last"] = history[0] if history else None
    return payload


def _gap_cluster_read() -> tuple[int, dict[str, Any]]:
    return 200, _gap_cluster_payload()


def _gap_cluster_draft_action(body: Mapping[str, Any], action: str) -> tuple[int, dict[str, Any]]:
    from app import gap_clusters

    if action == "draft":
        result = gap_clusters.draft(body.get("cluster_index"))
    else:
        result = gap_clusters.revoke(str(body.get("memory_id") or ""))
    payload = _gap_cluster_payload()
    if result.get("ok") is not True:
        payload["ok"] = False
        payload["error"] = result.get("error") or "草稿操作失败"
        return 400, payload
    payload.update(result)
    return 200, payload


def _gap_cluster_post(body: Mapping[str, Any]) -> tuple[int, dict[str, Any]]:
    from app import gap_clusters

    action = body.get("action")
    if action == "draft":
        return _gap_cluster_draft_action(body, "draft")
    if action == "revoke":
        return _gap_cluster_draft_action(body, "revoke")
    if action == "save":
        status, saved = _schedules_config({"key": "gap_cluster", "values": body.get("values")})
        if status != 200:
            return status, saved
        payload = _gap_cluster_payload()
        payload["restart_required"] = saved.get("restart_required")
        if saved.get("apply_error"):
            payload["apply_error"] = saved["apply_error"]
        return 200, payload
    if action not in {None, "", "run"}:
        return 400, {"ok": False, "error": "未知动作"}
    result = gap_clusters.start()
    payload = _gap_cluster_payload()
    if not result.get("ok"):
        payload["ok"] = False
        payload["error"] = result.get("error") or "缺口聚类失败"
        return 409, payload
    payload["text"] = result.get("text") or ""
    return 200, payload


def _conflict_review_payload(report: str | None = None) -> dict[str, Any]:
    from app import conflict_review

    view = conflict_review.snapshot(report)
    history = view.get("history") or []
    payload = {"ok": True, **view}
    payload["last"] = history[0] if history else None
    return payload


def _conflict_review_read(query: Mapping[str, Any] | None = None) -> tuple[int, dict[str, Any]]:
    report = query.get("report") if isinstance(query, Mapping) else None
    return 200, _conflict_review_payload(report if isinstance(report, str) else None)


def _conflict_review_post(body: Mapping[str, Any]) -> tuple[int, dict[str, Any]]:
    from app import conflict_review

    action = body.get("action")
    if action == "save":
        status, saved = _schedules_config({"key": "conflict_review", "values": body.get("values")})
        if status != 200:
            return status, saved
        payload = _conflict_review_payload()
        payload["restart_required"] = saved.get("restart_required")
        if saved.get("apply_error"):
            payload["apply_error"] = saved["apply_error"]
        return 200, payload
    if action not in {None, "", "run"}:
        return 400, {"ok": False, "error": "未知动作"}
    result = conflict_review.start()
    payload = _conflict_review_payload()
    if not result.get("ok"):
        payload["ok"] = False
        payload["error"] = result.get("error") or "冲突巡检失败"
        return 409, payload
    payload["text"] = result.get("text") or ""
    return 200, payload


def _injections(query: Mapping[str, str]) -> tuple[int, dict[str, Any]]:
    from app import ai_memory_runtime as rt
    from app import injection_guard

    limit, error = api_params.integer(query.get("limit"), 200, 1, 500, "limit")
    if error:
        return 400, {"ok": False, "error": error}
    stage = str(query.get("stage") or "").strip().lower() or None
    if stage and stage not in {"write", "search"}:
        return 400, {"ok": False, "error": "stage must be write or search"}
    risk = str(query.get("risk") or "").strip().lower() or None
    if risk and risk not in {"medium", "high"}:
        return 400, {"ok": False, "error": "risk must be medium or high"}
    found = injection_guard.listing(
        rt.BACKUP_HISTORY_DB,
        memory_id=query.get("memory_id"),
        stage=stage,
        risk=risk,
        limit=limit,
    )
    return 200, {
        "ok": True,
        "enabled": {
            "write": bool(rt.INJECTION_WRITE),
            "search": bool(rt.INJECTION_SEARCH),
        },
        "threshold": rt.INJECTION_THRESHOLD,
        "high": rt.INJECTION_HIGH,
        **found,
    }


def _injection_review(body: Mapping[str, Any]) -> tuple[int, dict[str, Any]]:
    from app import injection_guard

    memory_id = str(body.get("memory_id") or "").strip()
    if not memory_id:
        return 400, {"ok": False, "error": "memory_id is required"}
    result = injection_guard.enqueue_review(memory_id)
    if not result.get("ok"):
        return 404, result
    return 200, result


def _conflict_review_decide(body: Mapping[str, Any]) -> tuple[int, dict[str, Any]]:
    from app import conflict_review

    suggestion_id = body.get("suggestion_id")
    decision = body.get("decision")
    if not isinstance(suggestion_id, str) or not isinstance(decision, str):
        return 400, {"ok": False, "error": "suggestion_id 和 decision 都要填写"}
    result = conflict_review.decide(suggestion_id, decision)
    report = body.get("report")
    payload = _conflict_review_payload(report if isinstance(report, str) else None)
    payload["decided"] = result
    if not result.get("ok"):
        payload["ok"] = False
        payload["error"] = result.get("error") or "处理失败"
        return 400, payload
    return 200, payload


def _conflict_review_decide_batch(body: Mapping[str, Any]) -> tuple[int, dict[str, Any]]:
    from app import conflict_review

    raw_ids = body.get("suggestion_ids")
    decision = body.get("decision")
    if not isinstance(raw_ids, list) or not isinstance(decision, str):
        return 400, {"ok": False, "error": "suggestion_ids 和 decision 都要填写"}
    confirm = body.get("confirm") is True
    result = conflict_review.decide_many([str(item) for item in raw_ids], decision, confirm=confirm)
    report = body.get("report")
    payload = _conflict_review_payload(report if isinstance(report, str) else None)
    payload["batch"] = result
    if result.get("error") and "items" not in result and "results" not in result:
        payload["ok"] = False
        payload["error"] = result.get("error") or "处理失败"
        return 400, payload
    return 200, payload


def _advisory_payload(module: Any, report: str | None = None) -> dict[str, Any]:
    """Shared dashboard view for scheduled advisory tasks (snapshot + last run)."""
    view = module.snapshot(report)
    history = view.get("history") or []
    payload = {"ok": True, **view}
    payload["last"] = history[0] if history else None
    return payload


def _advisory_read(
    module: Any, query: Mapping[str, Any] | None = None
) -> tuple[int, dict[str, Any]]:
    report = query.get("report") if isinstance(query, Mapping) else None
    return 200, _advisory_payload(module, report if isinstance(report, str) else None)


def _advisory_post(
    module: Any,
    key: str,
    body: Mapping[str, Any],
    *,
    failure_text: str,
) -> tuple[int, dict[str, Any]]:
    action = body.get("action")
    if action == "save":
        status, saved = _schedules_config({"key": key, "values": body.get("values")})
        if status != 200:
            return status, saved
        payload = _advisory_payload(module)
        payload["restart_required"] = saved.get("restart_required")
        if saved.get("apply_error"):
            payload["apply_error"] = saved["apply_error"]
        return 200, payload
    if action not in {None, "", "run"}:
        return 400, {"ok": False, "error": "未知动作"}
    result = module.start()
    payload = _advisory_payload(module)
    if not result.get("ok"):
        payload["ok"] = False
        payload["error"] = result.get("error") or failure_text
        return 409, payload
    payload["text"] = result.get("text") or ""
    return 200, payload


def _tag_suggest_payload(report: str | None = None) -> dict[str, Any]:
    from app import tag_suggest

    return _advisory_payload(tag_suggest, report)


def _tag_suggest_read(query: Mapping[str, Any] | None = None) -> tuple[int, dict[str, Any]]:
    from app import tag_suggest

    return _advisory_read(tag_suggest, query)


def _tag_suggest_post(body: Mapping[str, Any]) -> tuple[int, dict[str, Any]]:
    from app import tag_suggest

    return _advisory_post(tag_suggest, "tag_suggest", body, failure_text="标签建议失败")


def _tag_suggest_decide(body: Mapping[str, Any]) -> tuple[int, dict[str, Any]]:
    from app import tag_suggest

    suggestion_id = body.get("suggestion_id")
    decision = body.get("decision")
    if not isinstance(suggestion_id, str) or not isinstance(decision, str):
        return 400, {"ok": False, "error": "suggestion_id 和 decision 都要填写"}
    report = body.get("report")
    result = tag_suggest.decide(
        suggestion_id, decision, report=report if isinstance(report, str) else None
    )
    payload = _tag_suggest_payload(report if isinstance(report, str) else None)
    payload["decided"] = result
    if not result.get("ok"):
        payload["ok"] = False
        payload["error"] = result.get("error") or "处理失败"
        return 400, payload
    return 200, payload


def _entity_align_payload(report: str | None = None) -> dict[str, Any]:
    from app import entity_align

    return _advisory_payload(entity_align, report)


def _entity_align_read(query: Mapping[str, Any] | None = None) -> tuple[int, dict[str, Any]]:
    from app import entity_align

    return _advisory_read(entity_align, query)


def _entity_align_post(body: Mapping[str, Any]) -> tuple[int, dict[str, Any]]:
    from app import entity_align

    return _advisory_post(entity_align, "entity_align", body, failure_text="实体对齐建议失败")


def _pii_suggest_payload(report: str | None = None) -> dict[str, Any]:
    from app import pii_suggest

    return _advisory_payload(pii_suggest, report)


def _pii_suggest_read(query: Mapping[str, Any] | None = None) -> tuple[int, dict[str, Any]]:
    from app import pii_suggest

    return _advisory_read(pii_suggest, query)


def _pii_suggest_post(body: Mapping[str, Any]) -> tuple[int, dict[str, Any]]:
    from app import pii_suggest

    return _advisory_post(pii_suggest, "pii_suggest", body, failure_text="隐私扫描失败")


def _fact_audit_payload(report: str | None = None) -> dict[str, Any]:
    from app import fact_audit

    return _advisory_payload(fact_audit, report)


def _fact_audit_read(query: Mapping[str, Any] | None = None) -> tuple[int, dict[str, Any]]:
    from app import fact_audit

    return _advisory_read(fact_audit, query)


def _fact_audit_post(body: Mapping[str, Any]) -> tuple[int, dict[str, Any]]:
    from app import fact_audit

    return _advisory_post(fact_audit, "fact_audit", body, failure_text="事实校核失败")


def _tuning_suggest_payload(report: str | None = None) -> dict[str, Any]:
    from app import tuning_suggest

    return _advisory_payload(tuning_suggest, report)


def _tuning_suggest_read(query: Mapping[str, Any] | None = None) -> tuple[int, dict[str, Any]]:
    from app import tuning_suggest

    return _advisory_read(tuning_suggest, query)


def _tuning_suggest_post(body: Mapping[str, Any]) -> tuple[int, dict[str, Any]]:
    from app import tuning_suggest

    action = body.get("action")
    if action not in {"apply", "revert"}:
        return _advisory_post(tuning_suggest, "tuning_suggest", body, failure_text="参数调优失败")
    report = body.get("report")
    report_name = report if isinstance(report, str) else None
    if action == "apply":
        name = body.get("name")
        if not isinstance(name, str) or not name.strip():
            return 400, {"ok": False, "error": "name is required"}
        result = tuning_suggest.apply_variant(name, report_name)
    else:
        result = tuning_suggest.revert_applied()
    payload = _tuning_suggest_payload(report_name)
    payload["decided"] = {key: value for key, value in result.items() if key != "snapshot"}
    if not result.get("ok"):
        payload["ok"] = False
        payload["error"] = result.get("error") or "处理失败"
        return 400, payload
    return 200, payload


def _gap_questions_payload(report: str | None = None) -> dict[str, Any]:
    from app import gap_questions

    return _advisory_payload(gap_questions, report)


def _gap_questions_read(query: Mapping[str, Any] | None = None) -> tuple[int, dict[str, Any]]:
    from app import gap_questions

    return _advisory_read(gap_questions, query)


def _gap_questions_post(body: Mapping[str, Any]) -> tuple[int, dict[str, Any]]:
    from app import gap_questions

    return _advisory_post(gap_questions, "gap_questions", body, failure_text="缺口提问失败")


def _cross_scope_payload(report: str | None = None) -> dict[str, Any]:
    from app import cross_scope

    return _advisory_payload(cross_scope, report)


def _cross_scope_read(query: Mapping[str, Any] | None = None) -> tuple[int, dict[str, Any]]:
    from app import cross_scope

    return _advisory_read(cross_scope, query)


def _cross_scope_post(body: Mapping[str, Any]) -> tuple[int, dict[str, Any]]:
    from app import cross_scope

    return _advisory_post(cross_scope, "cross_scope", body, failure_text="跨项目迁移建议失败")


def _ai_decision_read(query: Mapping[str, Any] | None = None) -> tuple[int, dict[str, Any]]:
    from app import ai_decision

    return _advisory_read(ai_decision, query)


def _ai_decision_post(body: Mapping[str, Any]) -> tuple[int, dict[str, Any]]:
    from app import ai_decision

    return _advisory_post(ai_decision, "ai_decision", body, failure_text="AI 决策汇总失败")


def _cross_scope_decide(body: Mapping[str, Any]) -> tuple[int, dict[str, Any]]:
    from app import cross_scope

    suggestion_id = body.get("suggestion_id")
    decision = body.get("decision")
    if not isinstance(suggestion_id, str) or not isinstance(decision, str):
        return 400, {"ok": False, "error": "suggestion_id 和 decision 都要填写"}
    report = body.get("report")
    report_name = report if isinstance(report, str) else None
    result = cross_scope.decide(suggestion_id, decision, report=report_name)
    payload = _cross_scope_payload(report_name)
    payload["decided"] = result
    if not result.get("ok"):
        payload["ok"] = False
        payload["error"] = result.get("error") or "处理失败"
        return 400, payload
    return 200, payload


def _entity_align_decide(body: Mapping[str, Any]) -> tuple[int, dict[str, Any]]:
    from app import entity_align

    suggestion_id = body.get("suggestion_id")
    decision = body.get("decision")
    if not isinstance(suggestion_id, str) or not isinstance(decision, str):
        return 400, {"ok": False, "error": "suggestion_id 和 decision 都要填写"}
    report = body.get("report")
    result = entity_align.decide(
        suggestion_id, decision, report=report if isinstance(report, str) else None
    )
    payload = _entity_align_payload(report if isinstance(report, str) else None)
    payload["decided"] = result
    if not result.get("ok"):
        payload["ok"] = False
        payload["error"] = result.get("error") or "处理失败"
        return 400, payload
    return 200, payload


def _activity_trend(query: Mapping[str, str], journal: ActivityLog) -> tuple[int, dict[str, Any]]:
    """Cross-day activity counts. DuckDB when installed, JSONL otherwise."""
    days, error = _int(query.get("days"), 7, 1, 90, "days")
    if error:
        return 400, {"ok": False, "error": error}
    end_text = (query.get("end") or "").strip()
    if end_text:
        try:
            end = date.fromisoformat(end_text)
        except ValueError:
            return 400, {"ok": False, "error": "end must be YYYY-MM-DD"}
        if end.isoformat() != end_text:
            return 400, {"ok": False, "error": "end must be YYYY-MM-DD"}
    else:
        end = datetime.now().astimezone().date()
    tool = (query.get("tool") or "all").strip()
    if len(tool) > 64:
        return 400, {"ok": False, "error": "tool is too long"}

    from app.activity_analytics import (
        ActivityAnalytics,
        ActivityAnalyticsUnavailable,
        available,
    )

    if available():
        try:
            payload = ActivityAnalytics(journal.directory).trend(days, end=end, tool=tool)
            return 200, {"ok": True, **payload}
        except (ActivityAnalyticsUnavailable, ValueError):
            logger.debug("duckdb trend unavailable, falling back to jsonl", exc_info=True)
    payload = _activity_trend_jsonl(journal, days, end, tool)
    return 200, {"ok": True, **payload}


def _activity_trend_jsonl(journal: ActivityLog, days: int, end: date, tool: str) -> dict[str, Any]:
    data: list[dict[str, Any]] = []
    for offset in range(days - 1, -1, -1):
        day = end - timedelta(days=offset)
        events = journal.read_day(day)
        if tool != "all":
            events = [event for event in events if event.get("tool") == tool]
        data.append(
            {
                "day": day.isoformat(),
                "total": len(events),
                "ok": sum(event.get("ok") is True for event in events),
                "failed": sum(event.get("ok") is not True for event in events),
            }
        )
    return {
        "engine": "jsonl",
        "days": days,
        "from": data[0]["day"],
        "to": data[-1]["day"],
        "data": data,
    }


def _summary(query: Mapping[str, str], journal: ActivityLog) -> tuple[int, dict[str, Any]]:
    day_text = query.get("day")
    if day_text:
        try:
            day = date.fromisoformat(day_text)
        except ValueError:
            return 400, {"ok": False, "error": "day must be YYYY-MM-DD"}
        if day.isoformat() != day_text:
            return 400, {"ok": False, "error": "day must be YYYY-MM-DD"}
    else:
        day = datetime.now().astimezone().date()
    health = memory_health()
    report = journal.report(day)
    view = {key: health[key] for key in _HEALTH_KEYS if key in health}
    view.setdefault("backup_last_ok", None)
    return _status(health), {
        "ok": health.get("ok") is True,
        "health": view,
        "activity": {
            "day": report["day"],
            "summary": report["summary"],
            "truncated": report["truncated"],
        },
    }


def _count_field(value: Any) -> int:
    try:
        number = int(value or 0)
    except (TypeError, ValueError):
        return 0
    return number if number > 0 else 0


_GAP_TOKEN = re.compile(r"^[a-z][a-z0-9_]{0,40}$")


def _search_gaps(query: Mapping[str, str]) -> tuple[int, dict[str, Any]]:
    """List retrieval gaps. Query text is the point of this log; memory bodies are not."""
    from app import ai_memory_runtime as rt
    from app import gap_log

    page, error = _int(query.get("page"), 1, 1, 100_000, "page")
    if error:
        return 400, {"ok": False, "error": error}
    page_size, error = _int(query.get("page_size"), 10, 1, 200, "page_size")
    if error:
        return 400, {"ok": False, "error": error}
    filters: dict[str, str] = {}
    for name, limit in (
        ("tool", 41),
        ("kind", 32),
        ("mode", 16),
        ("project", 256),
        ("scope_id", 256),
        ("state", 16),
    ):
        value = _blank(query.get(name)) or ""
        if len(value) > limit:
            return 400, {"ok": False, "error": f"{name} must be at most {limit} characters"}
        if (
            value
            and name in {"tool", "kind", "mode", "state"}
            and _GAP_TOKEN.fullmatch(value) is None
        ):
            return 400, {"ok": False, "error": f"{name} must be a short token"}
        filters[name] = value
    if not filters.get("scope_id"):
        legacy = _blank(query.get("user_id")) or ""
        if len(legacy) > 256:
            return 400, {"ok": False, "error": "user_id must be at most 256 characters"}
        filters["scope_id"] = legacy
    view = gap_log.listing(
        rt.BACKUP_HISTORY_DB,
        page=page,
        page_size=page_size,
        tool=filters["tool"],
        kind=filters["kind"],
        mode=filters["mode"],
        project=filters["project"],
        user_id=filters["scope_id"],
        query_state=filters["state"],
    )
    return 200, {"ok": True, **view}


def _feedback() -> tuple[int, dict[str, Any]]:
    """Sum `useful` (`cite_count`) and `wrong` (`reject_count`) by scope.

    The payload is counts only. Memory text and ids stay out of the response.
    """
    from app import ai_memory_runtime as rt

    cached = _published("feedback")
    if cached is not None:
        return 200, cached
    if rt.QDRANT_CLIENT is None:
        return 200, {"ok": True, "useful": 0, "wrong": 0, "scopes": []}
    buckets: dict[str, list[int]] = {}
    try:
        offset = None
        while True:
            points, offset = rt.QDRANT_CLIENT.scroll(
                collection_name=rt.COLLECTION,
                limit=256,
                offset=offset,
                with_payload=["scope_id", "user_id", "cite_count", "reject_count"],
                with_vectors=False,
            )
            if not points:
                break
            for point in points:
                payload = point.payload or {}
                useful = _count_field(payload.get("cite_count"))
                wrong = _count_field(payload.get("reject_count"))
                if useful == 0 and wrong == 0:
                    continue
                scope = scope_field.payload_scope(payload)
                bucket = buckets.get(scope)
                if bucket is None:
                    bucket = [0, 0, 0]
                    buckets[scope] = bucket
                bucket[0] += useful
                bucket[1] += wrong
                bucket[2] += 1
            if offset is None:
                break
    except Exception:
        logger.exception("feedback scope scan failed")
        return 503, {"ok": False, "error": "feedback scan failed"}
    rows = [
        {"scope": scope, "useful": useful, "wrong": wrong, "memories": memories}
        for scope, (useful, wrong, memories) in buckets.items()
    ]
    rows.sort(key=lambda row: (-row["wrong"], -row["useful"], row["scope"]))
    return 200, {
        "ok": True,
        "useful": sum(row["useful"] for row in rows),
        "wrong": sum(row["wrong"] for row in rows),
        "scopes": rows,
    }


_WORKFLOW_FIELDS = [
    "scope_id",
    "user_id",
    "category",
    "used_count",
    "success_count",
    "fail_count",
    "workflow_review",
    "expiration_date",
    "valid_from",
    "valid_to",
    "invalid_at",
    "superseded_by",
    "created_at",
    "updated_at",
]
_WORKFLOW_REVIEWS = frozenset({"recheck", "promote_pending"})


def _published(section: str) -> dict[str, Any] | None:
    """Last finished library tally, when that section is already filled in."""
    from app import collection_scan

    snap = collection_scan.published()
    if snap is None:
        return None
    view = snap.get(section)
    return view if isinstance(view, dict) else None


_OPEN_RESULTS = frozenset(
    {
        "memory_health_report",
        "memory_backup_verify",
        "memory_backup_drill",
    }
)


def _health_report(query: Mapping[str, str]) -> tuple[int, dict[str, Any]]:
    refresh, error = _bool(query.get("refresh"), False, "refresh")
    if error:
        return 400, {"ok": False, "error": error}
    result = memory_health_report(refresh=refresh)
    return _status(result), result


def _audit_rows(query: Mapping[str, str]) -> tuple[int, dict[str, Any]]:
    from app.memory_audit import memory_audit_list

    limit, error = _int(query.get("limit"), 50, 1, 200, "limit")
    if error:
        return 400, {"ok": False, "error": error}
    result = memory_audit_list(query.get("memory_id") or "", limit)
    return _status(result), result


def _memory_board() -> tuple[int, dict[str, Any]]:
    """Counts only. A failed scan does not return memory text."""
    from app.memory_health import scan

    cached = _published("health")
    if cached is not None:
        return 200, cached
    try:
        return 200, scan()
    except Exception:
        logger.exception("memory health scan failed")
        return 503, {"ok": False, "error": "memory health scan failed"}


def _workflows() -> tuple[int, dict[str, Any]]:
    """List workflow counters. The response has no step text."""
    from app import ai_memory_runtime as rt

    cached = _published("workflows")
    if cached is not None:
        return 200, cached
    if rt.QDRANT_CLIENT is None:
        return 200, {"ok": True, "workflows": []}
    rows: list[dict[str, Any]] = []
    try:
        offset = None
        while True:
            points, offset = rt.QDRANT_CLIENT.scroll(
                collection_name=rt.COLLECTION,
                limit=256,
                offset=offset,
                with_payload=_WORKFLOW_FIELDS,
                with_vectors=False,
            )
            if not points:
                break
            for point in points:
                payload = point.payload or {}
                if not policy.is_workflow(payload) or policy.is_hidden(payload):
                    continue
                review = payload.get("workflow_review")
                if review not in _WORKFLOW_REVIEWS:
                    review = None
                scope = scope_field.payload_scope(payload)
                rows.append(
                    {
                        "id": str(point.id),
                        "scope": scope,
                        "used_count": _count_field(payload.get("used_count")),
                        "success_count": _count_field(payload.get("success_count")),
                        "fail_count": _count_field(payload.get("fail_count")),
                        "workflow_review": review,
                    }
                )
            if offset is None:
                break
    except Exception:
        logger.exception("workflow scan failed")
        return 503, {"ok": False, "error": "workflow scan failed"}
    rows.sort(key=lambda row: (-row["fail_count"], -row["used_count"], row["id"]))
    return 200, {"ok": True, "workflows": rows}


def _projects() -> tuple[int, dict[str, Any]]:
    from app import ai_memory_background as bg

    cached = _published("projects")
    if cached is not None:
        return 200, cached
    counts: Counter[str] = Counter()
    for point in bg._iter_collection_points():
        payload = point.payload or {}
        project = payload.get("project")
        if isinstance(project, str) and project.strip():
            counts[project.strip()] += 1
    found = [
        {"project": name, "count": count}
        for name, count in sorted(counts.items(), key=lambda item: (-item[1], item[0]))
    ]
    return 200, {"ok": True, "projects": found}


def _backups(query: Mapping[str, str]) -> tuple[int, dict[str, Any]]:
    from app import ai_memory_runtime as rt

    page, error = _int(query.get("page"), 1, 1, 100_000, "page")
    if error:
        return 400, {"ok": False, "error": error}
    page_size, error = _int(query.get("page_size"), 10, 1, 200, "page_size")
    if error:
        return 400, {"ok": False, "error": error}
    text = _blank(query.get("q")) or ""
    if len(text) > 100:
        return 400, {"ok": False, "error": "q must be at most 100 characters"}
    keyword = _blank(query.get("keyword")) or ""
    if len(keyword) > 100:
        return 400, {"ok": False, "error": "keyword must be at most 100 characters"}
    reason = _blank(query.get("reason")) or ""
    target = _blank(query.get("target")) or ""
    for name, value in (("reason", reason), ("target", target)):
        if len(value) > 100:
            return 400, {"ok": False, "error": f"{name} must be at most 100 characters"}
    ok_filter: bool | None = None
    ok_text = _blank(query.get("ok"))
    if ok_text is not None:
        ok_filter, error = _bool(ok_text, False, "ok")
        if error:
            return 400, {"ok": False, "error": error}
    started_after, error = _stamp_filter(query.get("started_after"), "started_after")
    if error:
        return 400, {"ok": False, "error": error}
    started_before, error = _stamp_filter(query.get("started_before"), "started_before")
    if error:
        return 400, {"ok": False, "error": error}
    if started_after and started_before and started_after >= started_before:
        return 400, {"ok": False, "error": "started_after must precede started_before"}
    matches: list[tuple[str, str]] = []
    if text:
        needle = text.casefold()
        labels = dictionaries.entries(rt.DICTIONARY_DB)
        for namespace, column in (("backup_reason", "reason"), ("backup_target", "target")):
            for value, item in labels.get(namespace, {}).items():
                if needle in str(item.get("label", "")).casefold():
                    matches.append((column, value))
    view = backup_history.listing(
        rt.BACKUP_HISTORY_DB,
        page=page,
        page_size=page_size,
        query=text,
        matches=matches,
        keyword=keyword,
        ok=ok_filter,
        reason=reason,
        target=target,
        started_after=started_after,
        started_before=started_before,
    )
    return 200, {"ok": True, **view}


def _doc_ingests(query: Mapping[str, str]) -> tuple[int, dict[str, Any]]:
    from app import ai_memory_runtime as rt
    from app import doc_ingest_history

    page, error = _int(query.get("page"), 1, 1, 100_000, "page")
    if error:
        return 400, {"ok": False, "error": error}
    page_size, error = _int(query.get("page_size"), 10, 1, 200, "page_size")
    if error:
        return 400, {"ok": False, "error": error}
    keyword = _blank(query.get("keyword")) or ""
    strategy = _blank(query.get("strategy")) or ""
    for name, value in (("keyword", keyword), ("strategy", strategy)):
        if len(value) > 100:
            return 400, {"ok": False, "error": f"{name} must be at most 100 characters"}
    ok_filter: bool | None = None
    ok_text = _blank(query.get("ok"))
    if ok_text is not None:
        ok_filter, error = _bool(ok_text, False, "ok")
        if error:
            return 400, {"ok": False, "error": error}
    status = _blank(query.get("status")) or ""
    if status and status not in doc_ingest_history._STATUSES:
        return 400, {"ok": False, "error": "status must be queued, running, done, failed, or open"}
    started_after, error = _stamp_filter(query.get("started_after"), "started_after")
    if error:
        return 400, {"ok": False, "error": error}
    started_before, error = _stamp_filter(query.get("started_before"), "started_before")
    if error:
        return 400, {"ok": False, "error": error}
    if started_after and started_before and started_after >= started_before:
        return 400, {"ok": False, "error": "started_after must precede started_before"}
    view = doc_ingest_history.listing(
        rt.BACKUP_HISTORY_DB,
        page=page,
        page_size=page_size,
        keyword=keyword,
        ok=ok_filter,
        status=status,
        strategy=strategy,
        started_after=started_after,
        started_before=started_before,
    )
    return 200, {"ok": True, **view}


def _doc_ingest(record_id: str) -> tuple[int, dict[str, Any]]:
    from app import ai_memory_runtime as rt
    from app import doc_ingest_history

    if not record_id.isdigit() or len(record_id) > 18:
        return 400, {"ok": False, "error": "id must be a positive integer"}
    found = doc_ingest_history.detail(rt.BACKUP_HISTORY_DB, int(record_id))
    if found is None:
        return 404, {"ok": False, "error": "not found"}
    return 200, {"ok": True, "record": found}


def _backup(record_id: str) -> tuple[int, dict[str, Any]]:
    from app import ai_memory_runtime as rt

    if not record_id.isdigit() or len(record_id) > 18:
        return 400, {"ok": False, "error": "id must be a positive integer"}
    found = backup_history.detail(rt.BACKUP_HISTORY_DB, int(record_id))
    if found is None:
        return 404, {"ok": False, "error": "not found"}
    return 200, {"ok": True, "record": found}


def _memories(query: Mapping[str, str]) -> tuple[int, dict[str, Any]]:
    include_global, error = _bool(query.get("include_global"), True, "include_global")
    if error:
        return 400, {"ok": False, "error": error}
    all_projects, error = _bool(query.get("all_projects"), False, "all_projects")
    if error:
        return 400, {"ok": False, "error": error}
    include_cold, error = _bool(query.get("include_cold"), False, "include_cold")
    if error:
        return 400, {"ok": False, "error": error}
    include_private, error = _bool(query.get("include_private"), False, "include_private")
    if error:
        return 400, {"ok": False, "error": error}
    limit, error = _int(query.get("limit"), 20, 1, 100, "limit")
    if error:
        return 400, {"ok": False, "error": error}
    offset, error = _int(query.get("offset"), 0, 0, 100_000, "offset")
    if error:
        return 400, {"ok": False, "error": error}
    tags = [part.strip() for part in (query.get("tags") or "").split(",") if part.strip()] or None
    result = memory_list(
        project=_blank(query.get("project")),
        limit=limit,
        offset=offset,
        category=_blank(query.get("category")),
        include_global=include_global,
        as_of=_blank(query.get("as_of")),
        include_cold=include_cold,
        include_private=include_private,
        group=_blank(query.get("group")),
        all_projects=all_projects,
        tags=tags,
        keyword=_blank(query.get("keyword")),
    )
    return _status(result), result


def _body_str(body: Mapping[str, Any], key: str) -> str | None:
    value = body.get(key)
    if not isinstance(value, str):
        return None
    return value


def _entities() -> tuple[int, dict[str, Any]]:
    result = list_admin()
    return _status(result), result


def _entity_alias(body: Mapping[str, Any]) -> tuple[int, dict[str, Any]]:
    result = save_alias(_body_str(body, "alias") or "", _body_str(body, "canonical") or "")
    return _status(result), result


def _entity_merge(body: Mapping[str, Any]) -> tuple[int, dict[str, Any]]:
    result = merge_entities(
        _body_str(body, "source_uuid") or "",
        _body_str(body, "target_uuid") or "",
    )
    return _status(result), result


def _entity_orphan(body: Mapping[str, Any]) -> tuple[int, dict[str, Any]]:
    result = delete_orphan(_body_str(body, "uuid") or "")
    return _status(result), result


def _timeline(query: Mapping[str, str]) -> tuple[int, dict[str, Any]]:
    include_global, error = _bool(query.get("include_global"), True, "include_global")
    if error:
        return 400, {"ok": False, "error": error}
    limit, error = _int(query.get("limit"), 40, 1, 80, "limit")
    if error:
        return 400, {"ok": False, "error": error}
    entity = _blank(query.get("entity"))
    if entity is not None and len(entity) > 80:
        return 400, {"ok": False, "error": "entity must be at most 80 characters"}
    result = memory_timeline(
        project=_blank(query.get("project")),
        limit=limit,
        include_global=include_global,
        as_of=_blank(query.get("as_of")),
        entity=entity,
        group=_blank(query.get("group")),
    )
    return _status(result), result


def _memory(memory_id: str) -> tuple[int, dict[str, Any]]:
    wanted = _clean_id(memory_id)
    if wanted is None:
        return 400, {"ok": False, "error": "memory_id is invalid"}
    from app import ai_memory_runtime as rt

    if not rt.usable_point_id(wanted):
        # Qdrant 只认无符号整数和 UUID。队列里残留的脏 id（例如测试留下的
        # `srv1`）会让 retrieve 整个 400，这里当它不存在，不抛栈。
        return 404, {"ok": False, "error": "memory not found"}
    current = memory_get(wanted)
    if current.get("ok") is not True:
        return _status(current), current
    history = memory_history(wanted)
    if history.get("ok") is not True:
        return _status(history), history
    payload: dict[str, Any] = {
        "ok": True,
        "elapsed_ms": _elapsed(current, history),
        "found": current.get("found", True),
        "active": current.get("active"),
        "memory": current.get("memory"),
        "versions": history.get("versions") or [],
        "active_id": history.get("active_id"),
    }
    for key in ("version_prev", "version_next"):
        if current.get(key):
            payload[key] = current[key]
    return 200, payload


def _search(body: Mapping[str, Any]) -> tuple[int, dict[str, Any]]:
    view = body.get("view", "search")
    if view not in {"search", "brief", "graph"}:
        return 400, {"ok": False, "error": "view must be search, brief, or graph"}
    budget: int | None = None
    if view in {"search", "brief"}:
        budget, error = _json_int(body, "max_tokens", 1000, 1, 1200)
        if error:
            return 400, {"ok": False, "error": error}
    include_global, error = _json_bool(body, "include_global", True)
    if error:
        return 400, {"ok": False, "error": error}
    project = body.get("project")
    if project is not None and not isinstance(project, str):
        return 400, {"ok": False, "error": "project has the wrong type"}
    group = body.get("group")
    if group is not None and not isinstance(group, str):
        return 400, {"ok": False, "error": "group has the wrong type"}
    category = body.get("category")
    if category is not None and not isinstance(category, str):
        return 400, {"ok": False, "error": "category has the wrong type"}
    as_of = body.get("as_of")
    if as_of is not None and not isinstance(as_of, str):
        return 400, {"ok": False, "error": "as_of has the wrong type"}
    if view == "brief":
        rejected = [
            key
            for key in (
                "include_private",
                "include_cold",
                "mode",
                "query",
                "explain",
                "rrf_k",
                "rrf_w_dense",
                "rrf_w_bm25",
                "rrf_w_entity",
                "mmr_lambda",
                "abstain_cosine_min",
            )
            if key in body
        ]
        if rejected:
            return 400, {"ok": False, "error": f"brief does not accept {rejected[0]}"}
        limit, error = _json_int(body, "limit", 12, 1, 30)
        if error:
            return 400, {"ok": False, "error": error}
        offset, error = _json_int(body, "offset", 0, 0, 100_000)
        if error:
            return 400, {"ok": False, "error": error}
        result = memory_brief(
            project=project,
            limit=limit,
            include_global=include_global,
            as_of=as_of,
            offset=offset,
            max_tokens=budget if budget is not None else 1000,
            group=group,
        )
        payload = dict(result)
        payload["view"] = "brief"
        return _status(result), payload
    if view == "graph":
        rejected = [
            key
            for key in (
                "query",
                "mode",
                "category",
                "include_private",
                "include_cold",
                "explain",
                "rrf_k",
                "rrf_w_dense",
                "rrf_w_bm25",
                "rrf_w_entity",
                "mmr_lambda",
                "abstain_cosine_min",
            )
            if key in body
        ]
        if rejected:
            return 400, {"ok": False, "error": f"graph does not accept {rejected[0]}"}
        limit, error = _json_int(body, "limit", 8, 1, 20)
        if error:
            return 400, {"ok": False, "error": error}
        result = memory_graph(
            project=project,
            limit=limit,
            include_global=include_global,
            as_of=as_of,
            group=group,
        )
        payload = dict(result)
        payload["view"] = "graph"
        return _status(result), payload
    limit, error = _json_int(body, "limit", 8, 1, 20)
    if error:
        return 400, {"ok": False, "error": error}
    include_cold, error = _json_bool(body, "include_cold", False)
    if error:
        return 400, {"ok": False, "error": error}
    include_private, error = _json_bool(body, "include_private", False)
    if error:
        return 400, {"ok": False, "error": error}
    mode = body.get("mode", "hybrid")
    if not isinstance(mode, str) or mode not in _SEARCH_MODES:
        return 400, {"ok": False, "error": "mode must be hybrid, semantic, or keyword"}
    query = body.get("query")
    if not isinstance(query, str):
        return 400, {"ok": False, "error": "query is required"}
    explain, error = _json_bool(body, "explain", False)
    if error:
        return 400, {"ok": False, "error": error}
    rrf_k: int | None = None
    if "rrf_k" in body and body.get("rrf_k") is not None:
        rrf_k, error = _json_int(body, "rrf_k", 10, 1, 1000)
        if error:
            return 400, {"ok": False, "error": error}
    rrf_w_dense, error = _json_float(body, "rrf_w_dense", 0, 10)
    if error:
        return 400, {"ok": False, "error": error}
    rrf_w_bm25, error = _json_float(body, "rrf_w_bm25", 0, 10)
    if error:
        return 400, {"ok": False, "error": error}
    rrf_w_entity, error = _json_float(body, "rrf_w_entity", 0, 10)
    if error:
        return 400, {"ok": False, "error": error}
    mmr_lambda, error = _json_float(body, "mmr_lambda", 0, 1)
    if error:
        return 400, {"ok": False, "error": error}
    abstain_cosine_min, error = _json_float(body, "abstain_cosine_min", 0, 1)
    if error:
        return 400, {"ok": False, "error": error}
    result = memory_search(
        query=query,
        project=project,
        limit=limit,
        include_global=include_global,
        mode=mode,
        category=category,
        as_of=as_of,
        include_cold=include_cold,
        include_private=include_private,
        max_tokens=budget if budget is not None else 1000,
        explain=explain,
        rrf_k=rrf_k,
        rrf_w_dense=rrf_w_dense,
        rrf_w_bm25=rrf_w_bm25,
        rrf_w_entity=rrf_w_entity,
        mmr_lambda=mmr_lambda,
        abstain_cosine_min=abstain_cosine_min,
        group=group,
    )
    payload = dict(result)
    payload["view"] = "search"
    return _status(result), payload


def _graph(query: Mapping[str, str]) -> tuple[int, dict[str, Any]]:
    include_global, error = _bool(query.get("include_global"), True, "include_global")
    if error:
        return 400, {"ok": False, "error": error}
    limit, error = _int(query.get("limit"), 8, 1, 50, "limit")
    if error:
        return 400, {"ok": False, "error": error}
    offset, error = _int(query.get("offset"), 0, 0, 100_000, "offset")
    if error:
        return 400, {"ok": False, "error": error}
    result = memory_graph_overview(
        project=_blank(query.get("project")),
        limit=limit,
        offset=offset,
        include_global=include_global,
        as_of=_blank(query.get("as_of")),
    )
    return _status(result), result


def _graph_view(query: Mapping[str, str]) -> tuple[int, dict[str, Any]]:
    """Entity pairs for the graph page. Fixed Cypher, credentials stay in the service."""
    limit, error = _int(query.get("limit"), 200, 10, 2000, "limit")
    if error:
        return 400, {"ok": False, "error": error}
    from app.graph_view import graph_view

    result = graph_view(limit)
    return (200 if result.get("ok") is True else 502), result


def _core(query: Mapping[str, str]) -> tuple[int, dict[str, Any]]:
    limit, error = _int(query.get("limit"), 20, 1, 50, "limit")
    if error:
        return 400, {"ok": False, "error": error}
    project = _blank(query.get("project"))
    current = memory_core_get(project)
    if current.get("ok") is not True:
        return _status(current), current
    history = memory_core_history(project, limit)
    if history.get("ok") is not True:
        return _status(history), history
    return 200, {
        "ok": True,
        "elapsed_ms": _elapsed(current, history),
        "scope": current.get("scope"),
        "project": current.get("project"),
        "core": current.get("core"),
        "slots": current.get("slots"),
        "limits": current.get("limits"),
        "history": history.get("results") or [],
    }


def _write(name: str, body: Mapping[str, Any]) -> tuple[int, dict[str, Any]]:
    tool, fields = _TOOLS[name]
    kwargs, error = _bind(fields, body)
    if error:
        return 400, {"ok": False, "error": error}
    from app import memory_audit

    token = memory_audit.use_client("dashboard")
    try:
        result = tool(**kwargs)
    finally:
        memory_audit.reset_client(token)
    memory_id = kwargs.get("memory_id")
    if name in _OPEN_RESULTS:
        return _status(result), dict(result)
    return _status(result), _public_write(
        result,
        memory_id=memory_id if isinstance(memory_id, str) else None,
        filename=name != "memory_migrate_project",
    )


def _bind(
    fields: Mapping[str, Field], body: Mapping[str, Any]
) -> tuple[dict[str, Any], str | None]:
    unknown = [key for key in body if key not in fields]
    if unknown:
        return {}, f"unknown parameter: {unknown[0]}"
    kwargs: dict[str, Any] = {}
    for key, (kind, required) in fields.items():
        if key not in body:
            if required:
                return {}, f"{key} is required"
            continue
        value = body[key]
        if value is None:
            if required:
                return {}, f"{key} is required"
            kwargs[key] = None
            continue
        if kind is float and isinstance(value, (int, float)) and not isinstance(value, bool):
            kwargs[key] = float(value)
            continue
        if kind is str and isinstance(value, str):
            kwargs[key] = value
            continue
        if kind is bool and isinstance(value, bool):
            kwargs[key] = value
            continue
        return {}, f"{key} has the wrong type"
    return kwargs, None


def _public_write(
    payload: Mapping[str, Any], *, memory_id: str | None, filename: bool = True
) -> dict[str, Any]:
    """Counts and ids only. Memory text and server paths stay on the server."""
    public: dict[str, Any] = {}
    for key in _WRITE_KEYS:
        if key not in payload:
            continue
        value = payload[key]
        if key in {"added", "deduped"}:
            if isinstance(value, list):
                public[key] = len(value)
            elif isinstance(value, int) and not isinstance(value, bool):
                public[key] = value
            continue
        if key == "ids" and isinstance(value, list):
            public[key] = [item for item in value if isinstance(item, str) and item]
            continue
        if key == "redactions" and isinstance(value, list):
            public[key] = [item for item in value if isinstance(item, str)]
            continue
        if isinstance(value, (str, int, float, bool)) or value is None:
            public[key] = value
    filename_value = payload.get("path") if "path" in payload else payload.get("source")
    if filename and isinstance(filename_value, str) and filename_value and "name" not in public:
        public["name"] = Path(filename_value).name
    error = public.get("error")
    if isinstance(error, str) and policy.contains_secret(error):
        public["error"] = "已拒绝（内容未记录）"
    if memory_id and payload.get("ok") is True and "id" not in public:
        public["id"] = memory_id
    return public


def _status(payload: Mapping[str, Any]) -> int:
    if payload.get("ok") is True:
        return 200
    error = str(payload.get("error") or "").lower()
    if "not found" in error:
        return 404
    if "busy" in error:
        return 503
    if error.startswith("internal error"):
        return 500
    return 400


def _elapsed(*payloads: Mapping[str, Any]) -> float:
    total = 0.0
    for payload in payloads:
        value = payload.get("elapsed_ms")
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            total += float(value)
    return round(total, 1)


# Shared with the review routes in `app.review_api`.
_blank = api_params.blank
_bool = api_params.boolean
_stamp_filter = api_params.stamp_filter
_int = api_params.integer
_json_int = api_params.json_int
_json_bool = api_params.json_bool
_json_float = api_params.json_optional_float


def _clean_id(value: str) -> str | None:
    if not value or len(value) > 200 or any(char in value for char in _ID_BREAKS):
        return None
    if not re.fullmatch(r"\S+", value):
        return None
    return value
