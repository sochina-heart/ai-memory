from __future__ import annotations

import re
import time
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any, NamedTuple

from app import ai_memory_runtime as rt
from app import ai_memory_write as write
from app import policy, scope_field
from app import reflexion as reflexion_lib
from app import rerank as rerank_lib


def _remember_redaction(fields: dict[str, Any], screened: policy.ScreenResult) -> None:
    """Fold one screen into the response counts. Kinds only, never the text."""
    if screened.action != "redact":
        return
    fields["redacted"] = True
    kinds = fields.setdefault("redactions", [])
    for kind in screened.redactions:
        if kind not in kinds:
            kinds.append(kind)
    counts = fields.setdefault("redaction_counts", {})
    source = screened.redaction_counts or {kind: 1 for kind in screened.redactions}
    for kind, count in source.items():
        if isinstance(count, bool) or not isinstance(count, int) or count <= 0:
            continue
        counts[kind] = counts.get(kind, 0) + count


def _parse_id_list(raw: Any) -> list[str]:
    if raw is None or raw == "":
        return []
    if isinstance(raw, str):
        parts = re.split(r"[\s,]+", raw.strip())
        return [part for part in parts if part]
    if isinstance(raw, Sequence) and not isinstance(raw, (bytes, bytearray)):
        return [str(item).strip() for item in raw if str(item).strip()]
    return []


def _filter_cited_ids(
    allowed_users: set[str], cited_ids: Sequence[str]
) -> tuple[list[str], list[str]]:
    """Keep cites that exist and are readable in this reflect's scopes.

    Matches search defaults: project + global (+ legacy path ids). Cross-scope
    ids outside that set are rejected.
    """
    kept: list[str] = []
    rejected: list[str] = []
    for memory_id in cited_ids:
        point = rt._load_point(memory_id)
        if point is None:
            rejected.append(memory_id)
            continue
        owner = scope_field.payload_scope(point.payload or {})
        if owner not in allowed_users:
            rejected.append(memory_id)
            continue
        kept.append(memory_id)
    return kept, rejected


class _WorkflowPromote(NamedTuple):
    memory_id: str
    user_id: str
    scope: str
    project: str | None
    text: str


def _count_field(payload: dict[str, Any], key: str) -> int:
    try:
        number = int(payload.get(key) or 0)
    except (TypeError, ValueError):
        return 0
    return number if number > 0 else 0


def _task_slot_state(user_id: str, text: str) -> str:
    """`empty` when task has no body, `same` when it already holds this text, else `other`.

    A failed read is `other`, so the caller marks promote_pending instead of
    replacing a slot it could not see.
    """
    try:
        points = write._scroll_cores(user_id)
    except Exception:
        rt.logger.warning("workflow task slot lookup failed")
        return "unknown"
    chosen = None
    stamp = ""
    for point in points:
        payload = point.payload or {}
        if rt._is_hidden(payload) or not policy.is_core(payload):
            continue
        if policy.core_slot_of(payload) != "task":
            continue
        current = write._core_stamp(payload)
        if chosen is None or current >= stamp:
            chosen = point
            stamp = current
    if chosen is None:
        return "empty"
    body = rt._payload_text(chosen.payload or {}).strip()
    if not body:
        return "empty"
    if rt._text_digest(body) == rt._text_digest(text):
        return "same"
    return "other"


def _workflow_stats(
    payload: dict[str, Any],
    *,
    used_delta: int = 0,
    success_delta: int = 0,
    fail_delta: int = 0,
) -> tuple[dict[str, Any], _WorkflowPromote | None, bool]:
    """Counters for one workflow point.

    Returns the payload fields to set, a task-slot promotion when the slot is
    empty, and whether a previous `workflow_review` should be cleared. Other
    categories return an empty patch so the three counters stay unset.
    """
    if not policy.is_workflow(payload):
        return {}, None, False
    used = _count_field(payload, "used_count") + used_delta
    success = _count_field(payload, "success_count") + success_delta
    fail = _count_field(payload, "fail_count") + fail_delta
    fields: dict[str, Any] = {
        "used_count": used,
        "success_count": success,
        "fail_count": fail,
    }
    promote: _WorkflowPromote | None = None
    text = rt._payload_text(payload).strip()
    marked_at = datetime.now(UTC).isoformat()
    if fail >= 2 and success == 0:
        fields["workflow_review"] = "recheck"
        fields["workflow_review_at"] = marked_at
    elif used >= 3 and success > fail and fail == 0 and text:
        user_id = scope_field.payload_scope(payload)
        state = _task_slot_state(user_id, text)
        if state in {"other", "unknown"}:
            fields["workflow_review"] = "promote_pending"
            fields["workflow_review_at"] = marked_at
        elif state == "empty":
            project = payload.get("project")
            promote = _WorkflowPromote(
                memory_id="",
                user_id=user_id,
                scope=rt._scope_of(payload),
                project=project if isinstance(project, str) and project.strip() else None,
                text=text,
            )
    clear_review = "workflow_review" not in fields and bool(payload.get("workflow_review"))
    return fields, promote, clear_review


def _promote_workflow(job: _WorkflowPromote) -> str:
    """Copy a workflow into an empty task slot. The source point stays stored.

    `promoted` and `same` mean the task slot now holds this text. `pending`
    means the slot holds something else. `skipped` means this text can never
    fit. `busy` and `deferred` mean try again later.
    """
    if rt.QDRANT_CLIENT is None or not job.memory_id or not job.text:
        return "deferred"
    limit = policy.core_slot_limit("task", rt.CORE_MAX_CHARS)
    if len(job.text) > limit:
        rt.logger.warning("workflow promote skipped id=%s reason=task_slot_limit", job.memory_id)
        return "skipped"
    try:
        vector = rt.memory.embedding_model.embed(job.text, "add")
    except Exception:
        rt.logger.warning("workflow promote skipped id=%s reason=embed", job.memory_id)
        return "deferred"
    acquired = rt._acquire_write_lock("_promote_workflow")
    if not acquired:
        rt.logger.warning("workflow promote skipped id=%s reason=lock", job.memory_id)
        return "busy"
    action = ""
    memory_id = ""
    retired_id: str | None = None
    invalid_at: str | None = None
    try:
        state = _task_slot_state(job.user_id, job.text)
        if state == "unknown":
            return "deferred"
        if state == "other":
            rt.QDRANT_CLIENT.set_payload(
                collection_name=rt.COLLECTION,
                payload={
                    "workflow_review": "promote_pending",
                    "workflow_review_at": datetime.now(UTC).isoformat(),
                },
                points=[job.memory_id],
                wait=True,
            )
            return "pending"
        if state == "same":
            return "same"
        metadata = {
            "scope": job.scope,
            "project": job.project,
            "category": "workflow",
            "source": "core",
            "core": True,
            "core_slot": "task",
            "norm_hash": rt._text_digest(job.text),
            "canonical_key": policy.canonical_key(job.user_id, job.text),
        }
        metadata = {key: value for key, value in metadata.items() if value is not None}
        action, memory_id, retired_id, invalid_at = write._replace_core(
            job.user_id, job.text, metadata, vector=vector
        )
    except Exception:
        rt.logger.warning("workflow promote failed id=%s", job.memory_id)
        return "deferred"
    finally:
        rt.WRITE_LOCK.release()
    if action in {"created", "replaced", "inplace"} and memory_id:
        try:
            write._sync_core_graph(
                job.user_id,
                job.scope,
                job.project,
                job.text,
                action,
                memory_id,
                retired_id,
                invalid_at,
                "workflow",
            )
        except Exception:
            rt.logger.warning("workflow promote graph skipped id=%s", job.memory_id)
        return "promoted"
    return "deferred"


def _bump_cites(
    memory_ids: Sequence[str],
    *,
    lesson_id: str | None = None,
    link_graph: bool = True,
    promotions: list[_WorkflowPromote] | None = None,
) -> list[str]:
    """Increment cite_count and optionally learn rerank weights from cited payloads.

    A workflow point also gains one used_count. That increment happens once per
    call, which is once per reflect.
    """
    if rt.QDRANT_CLIENT is None:
        return []
    touched: list[str] = []
    seen: set[str] = set()
    now = datetime.now(UTC).isoformat()
    for memory_id in memory_ids:
        if memory_id in seen:
            continue
        seen.add(memory_id)
        point = rt._load_point(memory_id)
        if point is None:
            continue
        payload = point.payload or {}
        try:
            count = int(payload.get("cite_count") or 0) + 1
        except (TypeError, ValueError):
            count = 1
        stamp = {
            "cite_count": count,
            "last_cited_at": now,
            "storage_tier": policy.STORAGE_HOT,
        }
        fields, promote, clear_review = _workflow_stats(payload, used_delta=1)
        stamp.update(fields)
        try:
            rt.QDRANT_CLIENT.set_payload(
                collection_name=rt.COLLECTION,
                payload=stamp,
                points=[memory_id],
                wait=True,
            )
            if clear_review:
                rt.QDRANT_CLIENT.delete_payload(
                    collection_name=rt.COLLECTION,
                    keys=["workflow_review", "workflow_review_at"],
                    points=[memory_id],
                    wait=True,
                )
        except Exception:
            rt.logger.debug("cite stamp failed for %s", memory_id, exc_info=True)
            continue
        touched.append(memory_id)
        if promote is not None and promotions is not None:
            promotions.append(promote._replace(memory_id=memory_id))
        if lesson_id and link_graph:
            rt.GRAPH.cite(from_id=lesson_id, to_id=memory_id, at=now)
        if rt.RERANK_LEARN:
            rt.RERANK.observe(
                rerank_lib.features_of(payload, half_life_days=rt.ACCESS_HALF_LIFE),
                useful=True,
                lr=rt.RERANK_LR,
                scope=scope_field.payload_scope(payload),
                category=payload.get("category"),
            )
    return touched


def _store_lesson(
    user_id: str,
    scope: str,
    project: str | None,
    lesson: reflexion_lib.Lesson,
    *,
    evaluation: reflexion_lib.Evaluation,
    cited_ids: Sequence[str],
    vector: list[float] | None = None,
) -> str:
    metadata: dict[str, Any] = {
        "scope": scope,
        "project": project,
        "category": lesson.category,
        "source": reflexion_lib.SELF_EVO_SOURCE if rt.SELF_EVO else "reflexion",
        "kind": reflexion_lib.KIND_LESSON,
        "storage_tier": policy.STORAGE_HOT,
        "norm_hash": rt._text_digest(lesson.text),
        "eval_verdict": evaluation.verdict,
        "eval_score": evaluation.score,
        **policy.provenance_fields(
            writer="reflexion",
            method="self_reflection",
            confidence=evaluation.score,
            scope_key=project or "global",
        ),
    }
    if cited_ids:
        metadata["cited_ids"] = ",".join(cited_ids[:24])
    metadata = {key: value for key, value in metadata.items() if value is not None and value != ""}
    result = rt.memory.add(
        [{"role": "user", "content": lesson.text}],
        user_id=user_id,
        metadata=metadata,
        vector=vector,
    )
    memory_id = next((str(row["id"]) for row in write._add_results(result) if row.get("id")), "")
    if memory_id:
        rt.HYBRID_CACHE.upsert(user_id, memory_id, lesson.text)
    return memory_id


def memory_reflect(
    trajectory: str,
    outcome: str,
    project: str | None = None,
    success: bool | None = None,
    cited_ids: str | None = None,
) -> dict[str, Any]:
    """Run Reflexion Evaluator + Self-Reflection and store `__self_evo__` lessons.

    Call only after a failed or surprising task, once at wrap-up. Successful paths
    should use memory_add instead; do not reflect mid-task or mirror the same text
    with both add and reflect. The client is the Actor. Pass the task trajectory
    and final outcome. Optional cited_ids (comma or space separated) are memories
    that informed the attempt; their cite_count rises and CITES edges are recorded
    when Neo4j is enabled. A cited workflow also gains one used_count for this
    reflect. Three uses, at least one useful feedback, and no failures copy the
    text into an empty task slot. The workflow point itself stays stored.
    """
    started = time.perf_counter()
    try:
        if not rt.REFLEXION:
            return rt._finish(
                {"ok": False, "error": "reflexion is disabled (AI_MEMORY_REFLEXION=false)"},
                started,
                "memory_reflect",
            )
        path = (trajectory or "").strip()
        result_text = (outcome or "").strip()
        if not path and not result_text:
            return rt._finish(
                {"ok": False, "error": "trajectory or outcome is required"},
                started,
                "memory_reflect",
            )
        secret_fields: dict[str, Any] = {
            "secret_policy": rt.SECRET_POLICY,
            "redacted": False,
            "redactions": [],
        }
        for label, value in (("trajectory", path), ("outcome", result_text)):
            if not value:
                continue
            screened = rt.screen_secret(value, "memory_reflect")
            if screened.action == "reject":
                return rt._finish(
                    {
                        "ok": False,
                        "error": "refusing to reflect on secret-like content",
                        "secret_policy": screened.policy,
                        "redacted": False,
                        "redactions": [],
                    },
                    started,
                    "memory_reflect",
                )
            if label == "trajectory":
                path = screened.text
            else:
                result_text = screened.text
            _remember_redaction(secret_fields, screened)
        user_id, project_clean, scope, _ref, scope_error = rt._write_scope(project)
        if scope_error:
            return rt._finish({"ok": False, "error": scope_error}, started, "memory_reflect")
        read_scopes, _read_ref, read_error = rt._read_scopes(project, include_global=True)
        if read_error:
            return rt._finish({"ok": False, "error": read_error}, started, "memory_reflect")
        allowed_users = {scope_user for scope_user, _label in read_scopes}
        allowed, rejected_cites = _filter_cited_ids(allowed_users, _parse_id_list(cited_ids))
        eval_raw = rt._llm_summary(
            reflexion_lib.build_eval_prompt(trajectory=path, outcome=result_text, success=success),
            reflexion_lib.EVALUATOR_PROMPT,
            task="reflect",
        )
        eval_screen = rt.screen_secret(eval_raw, "memory_reflect")
        if eval_screen.action == "reject":
            return rt._finish(
                {
                    "ok": False,
                    "error": "refusing to reflect on secret-like content",
                    **secret_fields,
                    "redacted": False,
                    "redactions": [],
                },
                started,
                "memory_reflect",
            )
        eval_raw = eval_screen.text
        evaluation = reflexion_lib.parse_evaluation(
            eval_raw, keep_secrets=rt.SECRET_POLICY == "allow"
        )
        if evaluation is None:
            failure: dict[str, Any] = {
                "ok": False,
                "error": "evaluator returned no usable EVAL line",
            }
            if not policy.contains_secret(eval_raw):
                failure["raw_eval"] = (eval_raw or "")[:500]
            return rt._finish(failure, started, "memory_reflect")
        reflect_raw = rt._llm_summary(
            reflexion_lib.build_reflect_prompt(
                evaluation=evaluation,
                trajectory=path,
                outcome=result_text,
                cited=allowed,
            ),
            reflexion_lib.REFLECT_PROMPT,
            task="reflect",
        )
        reflect_screen = rt.screen_secret(reflect_raw, "memory_reflect")
        if reflect_screen.action == "reject":
            return rt._finish(
                {
                    "ok": False,
                    "error": "refusing to reflect on secret-like content",
                    **secret_fields,
                    "redacted": False,
                    "redactions": [],
                },
                started,
                "memory_reflect",
            )
        reflect_raw = reflect_screen.text
        _remember_redaction(secret_fields, eval_screen)
        _remember_redaction(secret_fields, reflect_screen)
        planned = reflexion_lib.plan_reflection(
            eval_raw,
            reflect_raw,
            allowed_cites=allowed,
            keep_secrets=rt.SECRET_POLICY == "allow",
        )
        if planned is None:
            return rt._finish(
                {"ok": False, "error": "reflection planning failed"},
                started,
                "memory_reflect",
            )
        lesson_ids: list[str] = []
        prepared: list[tuple[reflexion_lib.Lesson, list[float]]] = []
        for lesson in planned.lessons:
            try:
                vector = rt.memory.embedding_model.embed(lesson.text, "add")
            except Exception:
                rt.logger.exception("reflect embed failed")
                return rt._internal_error(started, "memory_reflect")
            prepared.append((lesson, vector))
        graph_lessons: list[tuple[str, reflexion_lib.Lesson]] = []
        cited: list[str] = []
        promotions: list[_WorkflowPromote] = []
        acquired = rt._acquire_write_lock("memory_reflect")
        if not acquired:
            return rt._finish(
                {"ok": False, "error": "memory store is busy, retry shortly"},
                started,
                "memory_reflect",
            )
        try:
            for lesson, vector in prepared:
                memory_id = _store_lesson(
                    user_id,
                    scope,
                    project_clean,
                    lesson,
                    evaluation=planned.evaluation,
                    cited_ids=planned.cite_ids,
                    vector=vector,
                )
                if memory_id:
                    lesson_ids.append(memory_id)
                    graph_lessons.append((memory_id, lesson))
            # One bump per reflect: do not multiply cite_count or used_count by
            # lesson count. Graph edges are written after the lock so Neo4j
            # cannot stall writers.
            if planned.cite_ids:
                cited = _bump_cites(
                    planned.cite_ids,
                    lesson_id=lesson_ids[0] if lesson_ids else None,
                    link_graph=False,
                    promotions=promotions,
                )
        finally:
            rt.WRITE_LOCK.release()
        for job in promotions:
            _promote_workflow(job)
        rt._invalidate_brief_cache()
        for memory_id, lesson in graph_lessons:
            rt.GRAPH.upsert(
                memory_id=memory_id,
                user_id=user_id,
                scope=scope,
                text=lesson.text,
                category=lesson.category,
                project=project_clean,
            )
        if lesson_ids:
            cited_at = datetime.now(UTC).isoformat()
            for memory_id in cited:
                rt.GRAPH.cite(from_id=lesson_ids[0], to_id=memory_id, at=cited_at)
        payload: dict[str, Any] = {
            "ok": True,
            "scope": scope,
            "project": project_clean,
            **secret_fields,
            "evaluation": {
                "verdict": planned.evaluation.verdict,
                "score": planned.evaluation.score,
                "reason": planned.evaluation.reason,
            },
            "lessons": lesson_ids,
            "cited": planned.cite_ids,
            "count": len(lesson_ids),
            "self_evo": rt.SELF_EVO,
        }
        if rejected_cites:
            payload["rejected_cited_ids"] = rejected_cites
        return rt._finish(payload, started, "memory_reflect")
    except Exception:
        return rt._internal_error(started, "memory_reflect")


def memory_feedback(
    memory_id: str,
    verdict: str = "wrong",
    project: str | None = None,
    query: str | None = None,
) -> dict[str, Any]:
    """Record that one stored memory was useful or wrong.

    `wrong` increments reject_count. A second wrong moves an ordinary fact to
    staging so brief and default search skip it; the point stays stored, with no
    invalid_at. Core, documents, daily summaries, command or path lines, and
    workflows are not staged. A workflow instead counts fail_count, and two
    failures with no successes set workflow_review to recheck so brief omits it
    while search and memory_get still return it. `useful` increments cite_count,
    clears staging, and raises provenance_confidence to at least 0.6. On a
    workflow it also increments success_count. Three cites, more successes than
    failures, and zero failures copy the text into an empty task slot, or mark
    promote_pending when that slot already holds other text. The workflow point
    stays stored either way.
    Pass the same project used to read it. A memory outside that scope is rejected.
    Pass the search query that retrieved it when the verdict is wrong. That pair
    is kept as a regression case. A missing query still records the feedback.
    """
    started = time.perf_counter()
    try:
        chosen = (verdict or "").strip().lower()
        if chosen not in {"wrong", "useful"}:
            return rt._finish(
                {"ok": False, "error": "verdict must be wrong or useful"},
                started,
                "memory_feedback",
            )
        wanted = (memory_id or "").strip()
        if not wanted:
            return rt._finish(
                {"ok": False, "error": "memory_id is required"},
                started,
                "memory_feedback",
            )
        if rt.QDRANT_CLIENT is None:
            return rt._finish(
                {"ok": False, "error": "feedback requires Qdrant"},
                started,
                "memory_feedback",
            )
        users, _ref, scope_error = rt._read_scopes(project, include_global=True)
        if scope_error:
            return rt._finish({"ok": False, "error": scope_error}, started, "memory_feedback")
        point = rt._load_point(wanted)
        if point is None:
            return rt._finish(
                {"ok": False, "error": "memory not found"},
                started,
                "memory_feedback",
            )
        payload = point.payload or {}
        owner = scope_field.payload_scope(payload)
        if owner not in {user_id for user_id, _scope in users}:
            return rt._finish(
                {"ok": False, "error": "memory is outside this scope"},
                started,
                "memory_feedback",
            )
        try:
            cites = int(payload.get("cite_count") or 0)
        except (TypeError, ValueError):
            cites = 0
        try:
            rejects = int(payload.get("reject_count") or 0)
        except (TypeError, ValueError):
            rejects = 0
        now = datetime.now(UTC).isoformat()
        update: dict[str, Any]
        clear_staging = False
        stage_out = False
        if chosen == "wrong":
            rejects += 1
            update = {"reject_count": rejects, "last_rejected_at": now}
            workflow_fields, promote, clear_review = _workflow_stats(payload, fail_delta=1)
            if (
                rejects >= 2
                and not policy.staging_excluded(payload)
                and not policy.is_workflow(payload)
            ):
                update["staging"] = True
                stage_out = True
        else:
            cites += 1
            update = {
                "cite_count": cites,
                "last_cited_at": now,
                "storage_tier": policy.STORAGE_HOT,
            }
            workflow_fields, promote, clear_review = _workflow_stats(payload, success_delta=1)
            clear_staging = True
            try:
                current = float(payload.get("provenance_confidence"))
            except (TypeError, ValueError):
                current = 0.0
            if payload.get("provenance_confidence") in (None, "") or current < 0.6:
                update["provenance_confidence"] = 0.6
        update.update(workflow_fields)
        try:
            rt.QDRANT_CLIENT.set_payload(
                collection_name=rt.COLLECTION,
                payload=update,
                points=[wanted],
                wait=True,
            )
            drop_keys: list[str] = []
            if clear_staging:
                drop_keys.append("staging")
                drop_keys.append("staging_reason")
            if clear_review:
                drop_keys.append("workflow_review")
                drop_keys.append("workflow_review_at")
            if drop_keys:
                rt.QDRANT_CLIENT.delete_payload(
                    collection_name=rt.COLLECTION,
                    keys=drop_keys,
                    points=[wanted],
                    wait=True,
                )
        except Exception:
            rt.logger.exception("feedback stamp failed for %s", wanted)
            return rt._internal_error(started, "memory_feedback")
        text = rt._payload_text(payload)
        if stage_out:
            rt.HYBRID_CACHE.remove(wanted)
        elif clear_staging and text:
            rt.HYBRID_CACHE.upsert(owner, wanted, text)
        if rt.RERANK_LEARN:
            rt.RERANK.observe(
                rerank_lib.features_of(payload, half_life_days=rt.ACCESS_HALF_LIFE),
                useful=chosen == "useful",
                lr=rt.RERANK_LR,
                scope=scope_field.payload_scope(payload),
                category=payload.get("category"),
            )
        if promote is not None:
            _promote_workflow(promote._replace(memory_id=wanted))
        rt._invalidate_brief_cache()
        if chosen == "wrong" and query:
            try:
                from app import eval_feedback

                eval_feedback.remember(wanted, query, project)
            except Exception:
                rt.logger.exception("eval feedback case was not stored")
        body: dict[str, Any] = {
            "ok": True,
            "id": wanted,
            "verdict": chosen,
            "cite_count": cites,
            "reject_count": rejects,
        }
        if workflow_fields:
            body["used_count"] = workflow_fields["used_count"]
            body["success_count"] = workflow_fields["success_count"]
            body["fail_count"] = workflow_fields["fail_count"]
            if workflow_fields.get("workflow_review"):
                body["workflow_review"] = workflow_fields["workflow_review"]
        return rt._finish(body, started, "memory_feedback")
    except Exception:
        return rt._internal_error(started, "memory_feedback")
