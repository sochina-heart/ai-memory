"""When a schedules-page job is due, call it and record the pass.

`run_due` is the maintenance tick. `run_now` is the page button. Both go through
`call`, so each job has one body. The job functions live next to the work they
already do; this module only decides the deadline, calls, and writes one
`data/<job>/<id>.json` run log.

Summary, backup, review expiry, and the health report keep their own clocks.
The button still enters through `run_now`. Retention and the health report are
nudged at the end of every maintenance tick because they already know whether
they are due. Triage's poll stays in the distill loop; the pass itself is
`invoke("triage")`, and a manual run does not write triage-state.json.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from app import ai_memory_runtime as rt
from app import schedule_plan, schedule_state

DUE_KEYS: tuple[str, ...] = (
    "backfill",
    "evolve",
    "cold",
    "purge",
    "workflow_review",
    "tally",
)


@dataclass(frozen=True)
class Outcome:
    """What one pass did. `wait` is seconds from the tick's clock, not a timestamp."""

    ok: bool = True
    text: str = ""
    stats: Mapping[str, Any] | None = None
    ran: bool = False
    wait: float | None = None
    record: bool = True


JobFn = Callable[[bool], Outcome]


@dataclass(frozen=True)
class Job:
    """One schedules-page job.

    `stamp` is a key in the deadlines dict the maintenance tick carries.
    `namespace_attr` is a module global on the background module, used by the
    jobs whose deadline outlives one tick. `arm_before` starts the interval
    when the pass starts, and replaces that deadline only when the pass fails.
    """

    key: str
    run: JobFn
    enabled: Callable[[], bool] = lambda: True
    stamp: str | None = None
    namespace_attr: str | None = None
    arm_before: bool = False
    interval: Callable[[], float] | None = None
    pull: Callable[[float], None] | None = None


def _bg() -> Any:
    from app import ai_memory_background as background

    return background


def _flag(name: str) -> Callable[[], bool]:
    def enabled() -> bool:
        return bool(getattr(rt, name))

    return enabled


def _wait(wrapped: bool, failed: bool, interval: float) -> float:
    """Seconds until the next slice, using the background helper so the gaps stay one formula."""
    return float(_bg()._slice_deadline(0.0, wrapped=wrapped, failed=failed, interval=interval))


def _backfill(manual: bool) -> Outcome:
    background = _bg()
    try:
        pending = background._backfill_ids(4)
        if pending:
            background._distill_ids(pending)
    except Exception:
        if manual:
            raise
        rt.logger.exception("backfill failed")
        return Outcome(
            ok=False,
            text="补蒸馏失败",
            wait=min(300.0, float(rt.BACKFILL_INTERVAL)),
        )
    return Outcome(
        text=f"补 {len(pending)} 条",
        stats={"picked": len(pending)},
        ran=bool(pending),
        wait=float(rt.BACKFILL_INTERVAL),
    )


def _evolve(manual: bool) -> Outcome:
    background = _bg()
    pending = background._evolution_batch(rt.EVOLVE_BATCH)
    if not pending:
        return Outcome(text="无待复查", stats={"picked": 0}, wait=float(rt.EVOLVE_INTERVAL))
    try:
        totals = background._evolve_group(
            pending[0][0],
            [memory_id for _user, memory_id in pending],
        )
    except Exception:
        if manual:
            raise
        rt.logger.exception("evolve failed")
        return Outcome(ok=False, text="复查失败", ran=True, wait=300.0)
    rt.logger.info(
        "evolve facts=%s links=%s promoted=%s",
        totals["facts"],
        totals["links"],
        totals["promoted"],
    )
    return Outcome(
        text=f"复查 {len(pending)} · 提升 {totals['promoted']}",
        stats={
            "picked": len(pending),
            "facts": totals["facts"],
            "links": totals["links"],
            "promoted": totals["promoted"],
        },
        ran=True,
        wait=float(rt.EVOLVE_INTERVAL),
    )


def _cold(manual: bool) -> Outcome:
    try:
        chilled = _bg()._mark_cold_batch()
    except Exception:
        if manual:
            raise
        rt.logger.exception("cold mark failed")
        return Outcome(ok=False, text="标记失败", wait=300.0)
    if chilled:
        rt.logger.info("cold marked=%s", chilled)
    return Outcome(
        text=f"标记 {chilled} 条",
        stats={"marked": chilled},
        ran=bool(chilled),
        wait=float(rt.COLD_INTERVAL),
    )


def _purge(manual: bool) -> Outcome:
    try:
        purged = _bg()._purge_pass()
    except Exception:
        if manual:
            raise
        rt.logger.exception("purge failed")
        return Outcome(ok=False, text="清理失败", wait=3600.0)
    if purged.failed:
        return Outcome(
            ok=False,
            text="清理失败",
            wait=_wait(purged.wrapped, True, float(rt.PURGE_INTERVAL)),
        )
    text = f"清理 {purged.taken} 条" if purged.wrapped else f"清理 {purged.taken} 条 · 续扫"
    if purged.taken:
        rt.logger.info("purged=%s", purged.taken)
    return Outcome(
        text=text,
        stats={"purged": purged.taken},
        ran=bool(purged.taken or not purged.wrapped),
        wait=_wait(purged.wrapped, False, float(rt.PURGE_INTERVAL)),
    )


def _pull_workflow(now: float) -> None:
    _bg()._pull_workflow_review_deadline(now)


def _workflow(manual: bool) -> Outcome:
    background = _bg()
    try:
        reviewed, sweep = background._workflow_pass()
    except Exception:
        if manual:
            raise
        rt.logger.exception("workflow review sweep failed")
        return Outcome(ok=False, text="清理失败", wait=300.0)
    if sweep.failed:
        return Outcome(
            ok=False,
            text="清理失败",
            wait=_wait(sweep.wrapped, True, float(rt.WORKFLOW_REVIEW_SWEEP_INTERVAL)),
        )
    text = background._workflow_review_text(reviewed)
    if not sweep.wrapped:
        text = f"{text} · 续扫"
    ran = bool(
        reviewed["cleared_recheck"]
        or reviewed["promoted"]
        or reviewed["cleared_pending"]
        or not sweep.wrapped
    )
    if ran:
        rt.logger.info("workflow review %s", text)
    return Outcome(
        text=text,
        stats=dict(reviewed),
        ran=ran,
        wait=_wait(sweep.wrapped, False, float(rt.WORKFLOW_REVIEW_SWEEP_INTERVAL)),
    )


def _tally(manual: bool) -> Outcome:
    from app import collection_scan

    try:
        finished, failed, pages = collection_scan.tally_slice()
    except Exception:
        if manual:
            raise
        rt.logger.exception("tally failed")
        return Outcome(ok=False, text="盘点失败", wait=300.0)
    if failed:
        return Outcome(
            ok=False,
            text="盘点失败",
            wait=_wait(finished, True, float(rt.TALLY_INTERVAL)),
        )
    if finished:
        return Outcome(text="盘点完成", stats={"pages": pages}, wait=float(rt.TALLY_INTERVAL))
    return Outcome(
        text=f"续扫 {pages} 页",
        stats={"pages": pages},
        ran=True,
        wait=_wait(False, False, float(rt.TALLY_INTERVAL)),
    )


def _health(_manual: bool) -> Outcome:
    from app import health_report

    report = health_report.refresh_now()
    counts = report.get("counts") or {}
    total = sum(value for value in counts.values() if isinstance(value, int))
    stats = counts if isinstance(counts, Mapping) else {}
    return Outcome(text=f"巡检 {total} 条", stats=stats)


def _health_check(_manual: bool) -> Outcome:
    from app import health_check

    ok, text, result = health_check.run()
    return Outcome(
        ok=ok,
        text=text,
        stats=result,
        wait=float(rt.HEALTH_CHECK_INTERVAL),
    )


def _review(_manual: bool) -> Outcome:
    # `_archive_expired` writes the row itself; the sweep and the button share that sentence.
    moved = _bg()._archive_expired()
    return Outcome(text=f"归档 {moved} 条", record=False)


def _triage(manual: bool) -> Outcome:
    from app import review_triage_job

    now = datetime.now().astimezone()
    result = review_triage_job.run(
        buckets=rt.TRIAGE_BUCKETS,
        limit=rt.TRIAGE_LIMIT,
        dry_run=False,
    )
    applied = result.get("applied") or {}
    if not manual:
        _write_triage_state(now, result, applied)
        rt.logger.info(
            "review triage pending=%s accepted=%s rejected=%s failed=%s buckets=%s report=%s",
            result.get("pending"),
            applied.get("accepted"),
            applied.get("rejected"),
            applied.get("failed"),
            ",".join(rt.TRIAGE_BUCKETS),
            result.get("report"),
        )
    decided = (applied.get("accepted") or 0) + (applied.get("rejected") or 0)
    return Outcome(
        text=f"{result.get('pending') or 0} 待审 · 处置 {decided}",
        stats={
            "pending": result.get("pending"),
            "counts": result.get("counts"),
            "applied": applied,
        },
        ran=bool(applied.get("accepted") or applied.get("rejected")),
    )


def _write_triage_state(
    now: datetime,
    result: Mapping[str, Any],
    applied: Mapping[str, Any],
) -> None:
    try:
        _bg()._triage_state_path().write_text(
            json.dumps(
                {
                    "last_run": now.isoformat(timespec="seconds"),
                    "pending": result.get("pending"),
                    "counts": result.get("counts"),
                    "applied": applied,
                    "report": result.get("report"),
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
    except Exception:
        rt.logger.warning("triage state write failed", exc_info=True)


def _summary(_manual: bool) -> Outcome:
    from app import summary as summary_lib

    day = summary_lib.previous_local_day(datetime.now().astimezone())
    result = _bg()._run_summary(day, None)
    return Outcome(
        text=f"{day.isoformat()} 存 {result.get('count') or 0} 条",
        stats={"day": day.isoformat(), "stored": result.get("count")},
    )


def _eval_recall(manual: bool) -> Outcome:
    from app import eval_recall

    if not manual:
        eval_recall.maybe_due()
        return Outcome(record=False)
    result = eval_recall.start("run")
    if not result.get("ok"):
        return Outcome(ok=False, text=str(result.get("error") or "测评失败"), record=False)
    return Outcome(text=str(result.get("text") or "测评已开始"), record=False)


def _dedupe_scan(manual: bool) -> Outcome:
    from app import dedupe_backfill

    wait = float(rt.DEDUPE_SCAN_INTERVAL)
    if manual:
        started = dedupe_backfill.start_scheduled()
        if not started.get("ok"):
            return Outcome(
                ok=False,
                text=str(started.get("error") or "存量近重扫描失败"),
                wait=wait,
            )
        return Outcome(text=str(started.get("text") or "扫描已开始"), record=False, wait=wait)
    result = dedupe_backfill.scheduled_pass()
    ok, text, stats = dedupe_backfill.pass_outcome(result)
    return Outcome(ok=ok, text=text, stats=stats, wait=wait)


def _dedupe_review(manual: bool) -> Outcome:
    from app import dedupe_review

    if not manual:
        dedupe_review.maybe_due()
        return Outcome(record=False)
    result = dedupe_review.start()
    if not result.get("ok"):
        return Outcome(ok=False, text=str(result.get("error") or "预审失败"), record=False)
    return Outcome(text=str(result.get("text") or "预审已开始"), record=False)


def _tag_suggest(manual: bool) -> Outcome:
    from app import tag_suggest

    if not manual:
        tag_suggest.maybe_due()
        return Outcome(record=False)
    result = tag_suggest.start()
    if not result.get("ok"):
        return Outcome(ok=False, text=str(result.get("error") or "标签建议失败"), record=False)
    return Outcome(text=str(result.get("text") or "标签建议已开始"), record=False)


def _entity_align(manual: bool) -> Outcome:
    from app import entity_align

    if not manual:
        entity_align.maybe_due()
        return Outcome(record=False)
    result = entity_align.start()
    if not result.get("ok"):
        return Outcome(ok=False, text=str(result.get("error") or "实体对齐建议失败"), record=False)
    return Outcome(text=str(result.get("text") or "实体对齐建议已开始"), record=False)


def _pii_suggest(manual: bool) -> Outcome:
    from app import pii_suggest

    if not manual:
        pii_suggest.maybe_due()
        return Outcome(record=False)
    result = pii_suggest.start()
    if not result.get("ok"):
        return Outcome(ok=False, text=str(result.get("error") or "隐私扫描失败"), record=False)
    return Outcome(text=str(result.get("text") or "隐私扫描已开始"), record=False)


def _fact_audit(manual: bool) -> Outcome:
    from app import fact_audit

    if not manual:
        fact_audit.maybe_due()
        return Outcome(record=False)
    result = fact_audit.start()
    if not result.get("ok"):
        return Outcome(ok=False, text=str(result.get("error") or "事实校核失败"), record=False)
    return Outcome(text=str(result.get("text") or "事实校核已开始"), record=False)


def _tuning_suggest(manual: bool) -> Outcome:
    from app import tuning_suggest

    if not manual:
        tuning_suggest.maybe_due()
        return Outcome(record=False)
    result = tuning_suggest.start()
    if not result.get("ok"):
        return Outcome(ok=False, text=str(result.get("error") or "参数调优失败"), record=False)
    return Outcome(text=str(result.get("text") or "参数调优已开始"), record=False)


def _gap_questions(manual: bool) -> Outcome:
    from app import gap_questions

    if not manual:
        gap_questions.maybe_due()
        return Outcome(record=False)
    result = gap_questions.start()
    if not result.get("ok"):
        return Outcome(ok=False, text=str(result.get("error") or "缺口提问失败"), record=False)
    return Outcome(text=str(result.get("text") or "缺口提问已开始"), record=False)


def _cross_scope(manual: bool) -> Outcome:
    from app import cross_scope

    if not manual:
        cross_scope.maybe_due()
        return Outcome(record=False)
    result = cross_scope.start()
    if not result.get("ok"):
        return Outcome(
            ok=False, text=str(result.get("error") or "跨项目迁移建议失败"), record=False
        )
    return Outcome(text=str(result.get("text") or "跨项目迁移建议已开始"), record=False)


def _eval_feedback(_manual: bool) -> Outcome:
    from app import eval_feedback

    summary = eval_feedback.score()
    wait = float(rt.EVAL_FEEDBACK_INTERVAL)
    if summary is None:
        if eval_feedback.count() == 0:
            return Outcome(text="回归题 0 条", stats={"queries": 0}, wait=wait)
        return Outcome(ok=False, text="回归题打分失败", wait=wait)
    text = f"回归题 {summary.get('queries') or 0} 条"
    recall = summary.get("recall_at_5")
    top1 = summary.get("top1")
    misses = summary.get("misses")
    if isinstance(recall, (int, float)):
        text += f" · recall@5 {float(recall):.3f}"
    if isinstance(top1, (int, float)):
        text += f" · top1 {float(top1):.3f}"
    if isinstance(misses, int):
        text += f" · 未命中 {misses}"
    return Outcome(text=text, stats=summary, wait=wait)


def _eval_answer(manual: bool) -> Outcome:
    from app import eval_answer

    if not manual:
        eval_answer.maybe_due()
        return Outcome(record=False)
    result = eval_answer.start()
    if not result.get("ok"):
        return Outcome(ok=False, text=str(result.get("error") or "答案评测失败"), record=False)
    return Outcome(text=str(result.get("text") or "答案评测已开始"), record=False)


def _rewrite_eval(manual: bool) -> Outcome:
    from app import rewrite_eval

    if not manual:
        rewrite_eval.maybe_due()
        return Outcome(record=False)
    result = rewrite_eval.start()
    if not result.get("ok"):
        return Outcome(ok=False, text=str(result.get("error") or "查询改写评测失败"), record=False)
    return Outcome(text=str(result.get("text") or "查询改写评测已开始"), record=False)


def _injection_eval(manual: bool) -> Outcome:
    from app import injection_eval

    if not manual:
        injection_eval.maybe_due()
        return Outcome(record=False)
    result = injection_eval.start()
    if not result.get("ok"):
        return Outcome(ok=False, text=str(result.get("error") or "注入评测失败"), record=False)
    return Outcome(text=str(result.get("text") or "注入评测已开始"), record=False)


def _gap_cluster(manual: bool) -> Outcome:
    from app import gap_clusters

    if not manual:
        gap_clusters.maybe_due()
        return Outcome(record=False)
    result = gap_clusters.start()
    if not result.get("ok"):
        return Outcome(ok=False, text=str(result.get("error") or "缺口聚类失败"), record=False)
    return Outcome(text=str(result.get("text") or "缺口聚类已开始"), record=False)


def _conflict_review(manual: bool) -> Outcome:
    from app import conflict_review

    if not manual:
        conflict_review.maybe_due()
        return Outcome(record=False)
    result = conflict_review.start()
    if not result.get("ok"):
        return Outcome(ok=False, text=str(result.get("error") or "冲突巡检失败"), record=False)
    return Outcome(text=str(result.get("text") or "冲突巡检已开始"), record=False)


def _ai_decision(manual: bool) -> Outcome:
    from app import ai_decision

    if not manual:
        ai_decision.maybe_due()
        return Outcome(record=False)
    result = ai_decision.start()
    if not result.get("ok"):
        return Outcome(ok=False, text=str(result.get("error") or "AI 决策汇总失败"), record=False)
    return Outcome(text=str(result.get("text") or "AI 决策汇总已开始"), record=False)


def _skill_draft(manual: bool) -> Outcome:
    from app import skill_drafts

    if not manual:
        skill_drafts.maybe_due()
        return Outcome(record=False)
    result = skill_drafts.start()
    if not result.get("ok"):
        return Outcome(ok=False, text=str(result.get("error") or "技能草稿失败"), record=False)
    return Outcome(text=str(result.get("text") or "技能草稿已开始"), record=False)


def _backup(_manual: bool) -> Outcome:
    # The backup loop records its own sentence. The button only needs a short result.
    ok = bool(_bg()._scheduled_backup("manual"))
    return Outcome(ok=ok, text="备份完成" if ok else "备份失败，详见日志", record=False)


def _always() -> bool:
    return True


JOBS: dict[str, Job] = {
    job.key: job
    for job in (
        Job(
            "backfill",
            _backfill,
            enabled=_always,
            stamp="backfill",
            arm_before=True,
            interval=lambda: float(rt.BACKFILL_INTERVAL),
        ),
        Job("evolve", _evolve, enabled=_flag("EVOLVE"), stamp="evolve"),
        Job("cold", _cold, enabled=_flag("COLD"), stamp="cold"),
        Job("purge", _purge, enabled=_flag("PURGE"), stamp="purge"),
        Job(
            "workflow_review",
            _workflow,
            enabled=_flag("WORKFLOW_REVIEW_SWEEP"),
            namespace_attr="_workflow_review_next",
            pull=_pull_workflow,
        ),
        Job("tally", _tally, enabled=_flag("TALLY"), namespace_attr="_tally_next"),
        Job("health_report", _health),
        Job("health_check", _health_check),
        Job("review", _review),
        Job("triage", _triage),
        Job("dedupe_scan", _dedupe_scan, enabled=_flag("DEDUPE_SCAN")),
        Job("dedupe_review", _dedupe_review, enabled=_flag("DEDUPE_REVIEW")),
        Job("tag_suggest", _tag_suggest, enabled=_flag("TAG_SUGGEST")),
        Job("entity_align", _entity_align, enabled=_flag("ENTITY_ALIGN")),
        Job("pii_suggest", _pii_suggest, enabled=_flag("PII_SUGGEST")),
        Job("fact_audit", _fact_audit, enabled=_flag("FACT_AUDIT")),
        Job("tuning_suggest", _tuning_suggest, enabled=_flag("TUNING_SUGGEST")),
        Job("gap_questions", _gap_questions, enabled=_flag("GAP_QUESTIONS")),
        Job("cross_scope", _cross_scope, enabled=_flag("CROSS_SCOPE")),
        Job("summary", _summary),
        Job("backup", _backup),
        Job("eval_recall", _eval_recall, enabled=_flag("EVAL_RECALL")),
        Job("eval_feedback", _eval_feedback),
        Job("eval_answer", _eval_answer),
        Job("rewrite_eval", _rewrite_eval),
        Job("injection_eval", _injection_eval),
        Job("gap_cluster", _gap_cluster),
        Job("conflict_review", _conflict_review),
        Job("ai_decision", _ai_decision, enabled=_flag("AI_DECISION")),
        Job("skill_draft", _skill_draft, enabled=_flag("SKILL_DRAFT")),
    )
}


def call(job: Job, *, manual: bool) -> Outcome:
    """Run one job and, unless it already wrote the row, record the pass."""
    outcome = job.run(manual)
    if outcome.record:
        schedule_state.record(job.key, outcome.text, ok=outcome.ok, stats=outcome.stats)
    return outcome


def invoke(key: str, *, manual: bool) -> Outcome:
    """Run a registered job by key. A missing key is a programming error."""
    return call(JOBS[key], manual=manual)


def run_now(key: str) -> dict[str, Any]:
    """Run one job from the button. An unknown key is refused and not recorded."""
    job = JOBS.get(key)
    if job is None:
        return {"ok": False, "text": "未知任务"}
    try:
        outcome = call(job, manual=True)
    except Exception:
        rt.logger.warning("manual schedule run failed: %s", key, exc_info=True)
        schedule_state.record(key, "手动运行失败", ok=False)
        return {"ok": False, "text": "运行失败，详见日志"}
    return {"ok": outcome.ok, "text": outcome.text}


def _next_at(job: Job, deadlines: Mapping[str, float], namespace: Any) -> float:
    if job.stamp is not None:
        return float(deadlines[job.stamp])
    if job.namespace_attr is not None:
        return float(getattr(namespace, job.namespace_attr))
    return 0.0


def _set_next(job: Job, deadlines: dict[str, float], namespace: Any, value: float) -> None:
    if job.stamp is not None:
        deadlines[job.stamp] = value
        return
    if job.namespace_attr is not None:
        setattr(namespace, job.namespace_attr, value)


def tick(
    jobs: Sequence[Job],
    deadlines: dict[str, float],
    *,
    now: float,
    namespace: Any,
) -> tuple[dict[str, float], bool]:
    """Call each due job and move its deadline. `deadlines` is updated in place."""
    ran = False
    for job in jobs:
        if not job.enabled():
            continue
        if job.pull is not None:
            job.pull(now)
        if _next_at(job, deadlines, namespace) > now:
            continue
        if job.arm_before:
            if job.interval is None:
                raise RuntimeError(
                    f"{job.key} arms its deadline before the run but has no interval"
                )
            wait = float(job.interval()) + schedule_plan.stagger_seconds(job.key)
            _set_next(job, deadlines, namespace, now + wait)
        outcome = call(job, manual=False)
        if job.arm_before:
            if not outcome.ok and outcome.wait is not None:
                _set_next(job, deadlines, namespace, now + outcome.wait)
        elif outcome.wait is not None:
            wait = float(outcome.wait)
            # Scan continuations wait SCAN_GAP (a few seconds), not a full cycle.
            if outcome.ok and wait >= 60.0:
                wait += schedule_plan.stagger_seconds(job.key)
            _set_next(job, deadlines, namespace, now + wait)
        ran = ran or outcome.ran
    return deadlines, ran


def run_due(
    *,
    next_backfill: float,
    next_evolve: float,
    next_cold: float,
    next_purge: float,
) -> tuple[float, float, float, float, bool]:
    """One maintenance turn. Returns the four carried deadlines and whether work ran."""
    deadlines = {
        "backfill": next_backfill,
        "evolve": next_evolve,
        "cold": next_cold,
        "purge": next_purge,
    }
    deadlines, ran = tick(
        tuple(JOBS[key] for key in DUE_KEYS),
        deadlines,
        now=time.monotonic(),
        namespace=_bg(),
    )
    try:
        from app import retention

        if retention.maybe_apply():
            ran = True
    except Exception:
        rt.logger.exception("retention pass failed")
    try:
        from app import health_report

        health_report.maybe_refresh()
    except Exception:
        rt.logger.exception("health report pass failed")
    try:
        from app import eval_recall

        eval_recall.maybe_due()
    except Exception:
        rt.logger.exception("eval recall pass failed")
    try:
        from app import health_check

        health_check.maybe_due()
    except Exception:
        rt.logger.exception("health check pass failed")
    try:
        from app import eval_feedback

        eval_feedback.maybe_due()
    except Exception:
        rt.logger.exception("eval feedback pass failed")
    try:
        from app import eval_answer

        eval_answer.maybe_due()
    except Exception:
        rt.logger.exception("eval answer pass failed")
    try:
        from app import rewrite_eval

        rewrite_eval.maybe_due()
    except Exception:
        rt.logger.exception("rewrite eval pass failed")
    try:
        from app import injection_eval

        injection_eval.maybe_due()
    except Exception:
        rt.logger.exception("injection eval pass failed")
    try:
        from app import gap_clusters

        gap_clusters.maybe_due()
    except Exception:
        rt.logger.exception("gap cluster pass failed")
    try:
        from app import conflict_review

        conflict_review.maybe_due()
    except Exception:
        rt.logger.exception("conflict review pass failed")
    try:
        from app import dedupe_backfill

        dedupe_backfill.maybe_due()
    except Exception:
        rt.logger.exception("dedupe scan pass failed")
    try:
        from app import dedupe_review

        dedupe_review.maybe_due()
    except Exception:
        rt.logger.exception("dedupe pre-review pass failed")
    try:
        from app import tag_suggest

        tag_suggest.maybe_due()
    except Exception:
        rt.logger.exception("tag suggest pass failed")
    try:
        from app import entity_align

        entity_align.maybe_due()
    except Exception:
        rt.logger.exception("entity align pass failed")
    try:
        from app import pii_suggest

        pii_suggest.maybe_due()
    except Exception:
        rt.logger.exception("pii suggest pass failed")
    try:
        from app import fact_audit

        fact_audit.maybe_due()
    except Exception:
        rt.logger.exception("fact audit pass failed")
    try:
        from app import tuning_suggest

        tuning_suggest.maybe_due()
    except Exception:
        rt.logger.exception("tuning suggest pass failed")
    try:
        from app import gap_questions

        gap_questions.maybe_due()
    except Exception:
        rt.logger.exception("gap questions pass failed")
    try:
        from app import cross_scope

        cross_scope.maybe_due()
    except Exception:
        rt.logger.exception("cross scope pass failed")
    try:
        from app import ai_decision

        ai_decision.maybe_due()
    except Exception:
        rt.logger.exception("ai decision pass failed")
    try:
        from app import skill_drafts

        skill_drafts.maybe_due()
    except Exception:
        rt.logger.exception("skill draft pass failed")
    return (
        deadlines["backfill"],
        deadlines["evolve"],
        deadlines["cold"],
        deadlines["purge"],
        ran,
    )
