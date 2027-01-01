#!/usr/bin/env python3
"""现网召回标尺：从 ai-memory-v4 取样造题，跑 hybrid 检索，算 recall@5 / top1。

不是 CI 用例，所以放在 scripts/ 而不是 tests/：它会连真 Qdrant、调嵌入网关和
对话模型。题面固定落盘，换题就是新实验，不能和旧结果比。

系统页「召回测评」调用同一份造题和跑分。定时只重跑 data/eval-questions.json，不重新造题。

两步（题面 JSON 由生产记忆反向生成，含内部数据，只留本地、不进仓库；路径自行指定）：

    .runtime/venv/bin/python scripts/eval-recall.py generate --limit 200 \\
        --out <本地目录>/questions.json
    .runtime/venv/bin/python scripts/eval-recall.py run \\
        --questions <本地目录>/questions.json \\
        --report data/eval-recall-report.json
    .runtime/venv/bin/python scripts/eval-recall.py ablate \\
        --questions <本地目录>/questions.json \\
        --variant baseline: --variant no_mmr:mmr_lambda=1.0
    .runtime/venv/bin/python scripts/eval-recall.py inspect \\
        --questions <本地目录>/questions.json \\
        --out data/eval-gold-inspect.json
    .runtime/venv/bin/python scripts/eval-recall.py repair \\
        --questions <本地目录>/questions.json \\
        --out data/eval-gold-repair.json
    .runtime/venv/bin/python scripts/eval-recall.py remap \\
        --questions <本地目录>/questions.json \\
        --map-file data/eval-gold-map.json
    .runtime/venv/bin/python scripts/eval-recall.py rollback \\
        --questions <本地目录>/questions.json \\
        --backup <本地目录>/questions.json.bak-YYYYMMDD-HHMMSS

`ablate` 在同一个进程里扫多组 RRF/MMR 参数，只比 top1/recall@5，不写回默认值。
`inspect` 只读核对每条 gold 是否仍可见。`repair` 默认只出对照；
加上 `--apply` 才改题面里的 gold id 和 project，问句不动。
`affected` 列出受影响 gold。`remap` 按映射改 gold，默认 dry-run；`--apply` 先备份再原子写入。
`validate` 校验题面。`rollback` 只从备份恢复题面文件。

题面由记忆正文反向生成，所以召回天然偏高：这是回归标尺，不是绝对质量分。
报告里同时记集合条数、模型名和 git 版本，跨版本比较前先看这三项是否一致。
"""

from __future__ import annotations

import argparse
import json
import random
import subprocess
import sys
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import Any

# Run from anywhere: the script lives in scripts/, the package one level up.
_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from app import ai_memory_runtime as rt  # noqa: E402
from app import (  # noqa: E402
    eval_gold,
    policy,
    scope_field,
)

_MIN_CHARS = 30
_MAX_CHARS = 600
_OVERLAP_LIMIT = 10
# 造题会连发 limit 次对话请求，并发太高会被模型网关 429 限流；压低并发，
# 单条失败由 _question_for 跳过，成功率够就算造题成功。
_LLM_WORKERS = 2
_ASK_ATTEMPTS = 4
_ASK_BACKOFF = 1.5
_MIN_ITEMS_RATIO = 4  # 题数至少达到 limit/4 才落盘；全失败才算失败

_PROMPT = """你在帮一个人写检索测试题。下面是他之前存下的一条记忆。

记忆：
{text}

要求：
1. 写一句他会自然问出口的问题，只靠这条记忆就能回答。
2. 换一种说法，不要照抄原文的连续片段，尤其是路径、编号、命令。
3. 不要提“记忆”“条目”“记录”这类词，也不要复述答案本身。
4. 只输出问题，不要解释，不要引号。

问题："""

_PROMPT_STRICT = """下面是一条记忆和一个不合格的问题，问题把原文抄得太像了。改写它。

记忆：
{text}

要改的问题：{question}

要求：换用完全不同的措辞，避免出现原文里连续 8 个字以上的片段。只输出改写后的问题。"""


# 库里不存在的主题。用固定后缀，保证任何一次运行都不会撞上真实记忆。
def _abstain_questions() -> list[str]:
    found: list[str] = []
    for index in range(30):
        letter = chr(97 + index % 26)
        upper = chr(65 + index % 26)
        if index % 4 == 0:
            found.append(f"kx{index:02d}zk 模块的构建失败是怎么修好的？")
        elif index % 4 == 1:
            found.append(f"我记得记过 {letter}{index:02d}zq 这个参数，它默认值是多少？")
        elif index % 4 == 2:
            found.append(f"上次那个 {upper}{index:02d}vv 服务的端口冲突怎么解决的？")
        else:
            found.append(f"文档里写的 {letter}{index:02d}yy 校验和是多少？")
    return found


_ABSTAIN = _abstain_questions()


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _git_rev() -> str:
    try:
        out = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=Path(__file__).resolve().parent.parent,
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        return out.stdout.strip() or "unknown"
    except OSError:
        return "unknown"


def _text_of(payload: dict[str, Any]) -> str:
    for key in ("data", "memory", "text"):
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _scroll_all() -> list[dict[str, Any]]:
    """Every point with its text. Read-only; vectors are not fetched."""
    rows: list[dict[str, Any]] = []
    offset: Any = None
    while True:
        points, offset = rt.QDRANT_CLIENT.scroll(
            collection_name=rt.COLLECTION,
            limit=256,
            offset=offset,
            with_payload=True,
            with_vectors=False,
        )
        for point in points:
            payload = dict(point.payload or {})
            text = _text_of(payload)
            if not text:
                continue
            rows.append(
                {
                    "id": str(point.id),
                    "text": text,
                    "kind": payload.get("kind"),
                    "category": payload.get("category"),
                    "project": payload.get("project"),
                    "scope": (
                        "global" if scope_field.payload_scope(payload) == "global" else "project"
                    ),
                    "payload": payload,
                }
            )
        if offset is None:
            break
    return rows


def _searchable(row: dict[str, Any]) -> bool:
    """Same gate as memory_search. Staged, hidden, cold, and private facts stay out."""
    payload = row.get("payload")
    if not isinstance(payload, dict):
        payload = row
    return not rt._skip_for_retrieval(payload, memory_id=str(row.get("id") or ""))


def _can_retrieve() -> bool:
    client = getattr(rt, "QDRANT_CLIENT", None)
    return client is not None and callable(getattr(client, "retrieve", None))


def _retrieve_gold(memory_id: str) -> tuple[str, dict[str, Any] | None]:
    """Load one gold payload. unavailable means the store cannot be asked."""
    wanted = str(memory_id or "").strip()
    if not wanted or not _can_retrieve():
        return "unavailable", None
    try:
        points = rt.QDRANT_CLIENT.retrieve(
            collection_name=rt.COLLECTION,
            ids=[wanted],
            with_payload=True,
            with_vectors=False,
        )
    except Exception:
        rt.logger.warning("eval gold retrieve failed for %s", wanted, exc_info=True)
        return "unavailable", None
    if not points:
        return "missing", None
    point = points[0]
    payload = dict(getattr(point, "payload", None) or {})
    return "ok", {"id": str(point.id), "payload": payload, "project": payload.get("project")}


def _follow_keep(start_id: str, payload: dict[str, Any]) -> tuple[str, dict[str, Any] | None]:
    """Walk superseded_by to a still-searchable keep id.

    Returns ("followed", row), ("invalid", None), or ("unavailable", None).
    """
    seen = {start_id}
    current = payload
    for _ in range(32):
        nxt = policy.link_id(current.get("superseded_by"))
        if nxt is None or nxt in seen:
            return "invalid", None
        seen.add(nxt)
        state, row = _retrieve_gold(nxt)
        if state == "unavailable":
            return "unavailable", None
        if state != "ok" or row is None:
            return "invalid", None
        if _searchable(row):
            return "followed", row
        current = row["payload"]
    return "invalid", None


def _live_project(row: dict[str, Any], fallback: Any) -> Any:
    project = row.get("project")
    if isinstance(project, str) and project.strip():
        return project.strip()
    if project is None:
        return fallback
    return fallback


def resolve_gold(item: dict[str, Any]) -> dict[str, Any]:
    """Resolve a frozen gold id and project against the live store.

    Hidden gold with a searchable keep side is followed. Hidden gold with no
    keep side is invalid and must leave the recall denominator. When the store
    cannot be read, scoring stays on the frozen id and project.
    """
    original_id = str(item.get("id") or "")
    frozen_project = item.get("project")
    unresolved = {
        "original_id": original_id,
        "gold": original_id,
        "project": frozen_project,
        "status": "unchecked",
        "reason": "",
        "user_id": "",
        "keep_id": "",
    }
    state, row = _retrieve_gold(original_id)
    if state == "unavailable":
        return unresolved
    if state != "ok" or row is None:
        unresolved["status"] = "invalid"
        unresolved["reason"] = "missing"
        return unresolved
    payload = row["payload"]
    user_id = scope_field.payload_scope(payload, default="")
    if _searchable(row):
        live_project = _live_project(row, frozen_project)
        status = "ok"
        reason = ""
        if live_project != frozen_project:
            status = "project_stale"
            reason = "project"
        return {
            "original_id": original_id,
            "gold": original_id,
            "project": live_project,
            "status": status,
            "reason": reason,
            "user_id": user_id,
            "keep_id": "",
        }
    follow_state, keep = _follow_keep(original_id, payload)
    if follow_state == "unavailable":
        return unresolved
    if follow_state != "followed" or keep is None:
        return {
            "original_id": original_id,
            "gold": original_id,
            "project": frozen_project,
            "status": "invalid",
            "reason": "hidden",
            "user_id": user_id,
            "keep_id": policy.link_id(payload.get("superseded_by")) or "",
        }
    keep_payload = keep["payload"]
    return {
        "original_id": original_id,
        "gold": keep["id"],
        "project": _live_project(keep, frozen_project),
        "status": "followed",
        "reason": "superseded",
        "user_id": scope_field.payload_scope(keep_payload, default=""),
        "keep_id": keep["id"],
    }


def _candidates(rows: list[dict[str, Any]]) -> dict[str | None, list[dict[str, Any]]]:
    """Usable rows grouped by project label; `None` is the global scope.

    Length and exact-text dedupe stay here. Visibility matches memory_search,
    so a staged, hidden, cold, or private fact is not sampled.
    """
    groups: dict[str | None, list[dict[str, Any]]] = defaultdict(list)
    seen: set[str] = set()
    for row in rows:
        if row["kind"] != "fact":
            continue
        if not _searchable(row):
            continue
        if not _MIN_CHARS <= len(row["text"]) <= _MAX_CHARS:
            continue
        if row["text"] in seen:
            continue
        seen.add(row["text"])
        groups[row["project"]].append(row)
    return dict(groups)


def _stratified(groups: dict[str | None, list[dict[str, Any]]], limit: int, seed: int) -> list:
    """Proportional draw with a global floor, so one big project cannot fill it."""
    rng = random.Random(seed)
    for bucket in groups.values():
        rng.shuffle(bucket)
    total = sum(len(bucket) for bucket in groups.values())
    picked: list[dict[str, Any]] = []
    quota = {
        label: min(len(bucket), max(1, round(limit * len(bucket) / total)))
        for label, bucket in groups.items()
    }
    for label, bucket in groups.items():
        picked.extend(bucket[: quota[label]])
    leftover = [row for label, bucket in groups.items() for row in bucket[quota[label] :]]
    rng.shuffle(leftover)
    for row in leftover:
        if len(picked) >= limit:
            break
        picked.append(row)
    rng.shuffle(picked)
    return picked[:limit]


def _overlap(question: str, text: str) -> int:
    """Length of the longest common substring, capped at _OVERLAP_LIMIT + 1."""
    for size in range(_OVERLAP_LIMIT, 2, -1):
        for start in range(len(question) - size + 1):
            if question[start : start + size] in text:
                return size
    return 0


def _retryable_status(exc: BaseException) -> int | None:
    """429/5xx worth another try. httpx stores the code on the response."""
    for source in (exc, getattr(exc, "response", None)):
        status = getattr(source, "status_code", None)
        if isinstance(status, int) and (status == 429 or status >= 500):
            return status
    return None


def _ask(llm: Any, prompt: str) -> str:
    """单条造题：429/5xx 重试，其它错误（配置错、解析错）直接抛出。"""
    for attempt in range(_ASK_ATTEMPTS):
        try:
            from app import llm_observe

            answer = llm_observe.invoke(
                llm,
                [{"role": "user", "content": prompt}],
                task="eval_generate",
            )
            lines = (answer or "").strip().strip('"“”').splitlines()
            return lines[0].strip() if lines else ""
        except Exception as exc:  # noqa: BLE001 - 限流要重试，配置错误要立刻暴露
            status = _retryable_status(exc)
            if status is None:
                raise
            if attempt + 1 >= _ASK_ATTEMPTS:
                raise
            delay = _ASK_BACKOFF * (attempt + 1) + random.uniform(0, 0.5)
            print(
                f"模型限流（{status}），{delay:.1f}s 后重试 ({attempt + 1}/{_ASK_ATTEMPTS})",
                file=sys.stderr,
            )
            time.sleep(delay)
    return ""


def _question_for(llm: Any, row: dict[str, Any]) -> tuple[str, int]:
    """一条失败只跳过这条，不让整批 200 题一起失败。"""
    try:
        question = _ask(llm, _PROMPT.format(text=row["text"]))
        overlap = _overlap(question, row["text"])
        if overlap >= _OVERLAP_LIMIT:
            question = _ask(llm, _PROMPT_STRICT.format(text=row["text"], question=question))
            overlap = _overlap(question, row["text"])
        return question, overlap
    except Exception as exc:  # noqa: BLE001 - 单条跳过，失败的条数会统计
        print(f"跳过一条造题（{row.get('id')}）：{exc}", file=sys.stderr)
        return "", 0


def _write(path: Path, body: dict[str, Any]) -> None:
    eval_gold.atomic_write(path, body)


def _question_model(fallback: Any) -> tuple[Any, str, str] | None:
    """LLM for question writing. A marked profile wins; otherwise the default llm."""
    from app import secret_store
    from app.store import OpenAICompatLLM

    try:
        marked = secret_store.eval_generate_profile()
    except secret_store.SecretError as exc:
        print(f"测评造题配置读不到，改用默认语言模型：{exc}", file=sys.stderr)
        return fallback, rt.LLM_MODEL, "默认"
    if marked is None:
        return fallback, rt.LLM_MODEL, "默认"
    name, public, secret = marked
    model = str(public.get("model") or "").strip()
    base = str(public.get("base_url") or "").strip()
    key = str(secret.get("api_key") or "").strip()
    if not model or not base or not key:
        print(f"测评造题模型「{name}」缺少模型、接口或密钥", file=sys.stderr)
        return None
    return OpenAICompatLLM(base_url=base, api_key=key, model=model), model, name


def generate(limit: int, seed: int, out: Path) -> int:
    rt._connect_memory()
    store = rt.memory._ensure()
    resolved = _question_model(store.llm)
    if resolved is None:
        return 1
    question_llm, llm_model, llm_label = resolved
    rows = _scroll_all()
    groups = _candidates(rows)
    picked = _stratified(groups, limit, seed)
    if not picked:
        print("没有可用样本：check kind=fact 与长度区间", file=sys.stderr)
        return 1
    usable = sum(len(bucket) for bucket in groups.values())
    print(f"集合 {len(rows)} 条，可用样本 {usable} 条，取样 {len(picked)} 条")

    print(f"造题用 {llm_label}（{llm_model}）")
    started = time.perf_counter()
    with ThreadPoolExecutor(max_workers=_LLM_WORKERS) as pool:
        results = list(pool.map(lambda row: _question_for(question_llm, row), picked))
    elapsed = time.perf_counter() - started

    items: list[dict[str, Any]] = []
    for row, (question, overlap) in zip(picked, results, strict=True):
        if not question:
            continue
        items.append(
            {
                "id": row["id"],
                "question": question,
                "project": row["project"],
                "scope": row["scope"],
                "category": row["category"],
                "chars": len(row["text"]),
                "overlap": overlap,
            }
        )
    failed = len(picked) - len(items)
    minimum = max(1, (limit + _MIN_ITEMS_RATIO - 1) // _MIN_ITEMS_RATIO)
    if len(items) < minimum:
        print(
            f"造题失败：取样 {len(picked)} 条，只成功 {len(items)} 条（至少 {minimum} 条）",
            file=sys.stderr,
        )
        return 1
    printed = Counter(item["overlap"] >= _OVERLAP_LIMIT for item in items)
    body = {
        "generated_at": _now(),
        "git": _git_rev(),
        "collection": rt.COLLECTION,
        "points": len(rows),
        "seed": seed,
        "limit": limit,
        "embed_model": rt.EMBED_MODEL,
        "llm_model": llm_model,
        "llm_profile": llm_label,
        "overlap_violations": printed.get(True, 0),
        "items": items,
        "abstain": _ABSTAIN,
    }
    _write(out, body)
    print(
        f"生成 {len(items)} 题，用时 {elapsed:.0f}s，失败 {failed} 条，"
        f"抄原文超限 {printed.get(True, 0)} 条（阈值 {_OVERLAP_LIMIT} 字）"
    )
    print(f"题面已写入 {out}")
    return 0


def _search(
    question: str,
    project: str | None,
    limit: int,
    mode: str,
    params: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], float]:
    from app.ai_memory_search import memory_search

    started = time.perf_counter()
    try:
        payload = memory_search(question, project=project, limit=limit, mode=mode, **(params or {}))
    except Exception as exc:  # noqa: BLE001 - a broken query must not stop the run
        rt.logger.warning("eval recall search failed: %s", exc)
        payload = {"ok": False, "results": []}
    elapsed = (time.perf_counter() - started) * 1000
    return payload if isinstance(payload, dict) else {"ok": False}, elapsed


def _ids(payload: dict[str, Any]) -> list[str]:
    results = payload.get("results")
    if not isinstance(results, list):
        return []
    return [str(item.get("id")) for item in results if isinstance(item, dict)]


def _percentile(values: list[float], share: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    rank = max(0, min(len(ordered) - 1, int(round(share * len(ordered))) - 1))
    return round(ordered[rank], 1)


def _evaluate(
    items: list[dict[str, Any]],
    abstain: list[str],
    limit: int,
    mode: str,
    params: dict[str, Any] | None = None,
) -> tuple[list[dict[str, Any]], list[float], int, int]:
    """跑一遍题面；run 和 ablate 共用同一套打分循环。"""
    latencies: list[float] = []
    hits: list[dict[str, Any]] = []
    empty = 0
    no_hit = 0
    token = rt.QUIET_READ.set(True)
    try:
        for item in items:
            resolved = resolve_gold(item)
            gold = str(resolved["gold"])
            if resolved["status"] == "invalid":
                hits.append(
                    {
                        "id": gold,
                        "original_id": resolved["original_id"],
                        "question": item["question"],
                        "project": item.get("project"),
                        "ok": True,
                        "rank": 0,
                        "found": 0,
                        "gold_status": "invalid",
                        "gold_reason": resolved["reason"],
                    }
                )
                continue
            payload, elapsed = _search(item["question"], resolved["project"], limit, mode, params)
            latencies.append(elapsed)
            found = _ids(payload)
            hits.append(
                {
                    "id": gold,
                    "original_id": resolved["original_id"],
                    "question": item["question"],
                    "project": resolved["project"],
                    "ok": payload.get("ok") is True,
                    "rank": found.index(gold) + 1 if gold in found else 0,
                    "found": len(found),
                    "gold_status": resolved["status"],
                    "gold_reason": resolved["reason"],
                }
            )
        for question in abstain:
            payload, elapsed = _search(question, None, limit, mode, params)
            latencies.append(elapsed)
            found = _ids(payload)
            if not found:
                empty += 1
            elif payload.get("ok") is not True:
                no_hit += 1
    finally:
        rt.QUIET_READ.reset(token)
    return hits, latencies, empty, no_hit


def _metrics(
    hits: list[dict[str, Any]], latencies: list[float]
) -> tuple[list[dict[str, Any]], float, float]:
    answered = [hit for hit in hits if hit["ok"] and hit.get("gold_status") != "invalid"]
    recall = sum(1 for hit in answered if hit["rank"]) / len(answered) if answered else 0.0
    top1 = sum(1 for hit in answered if hit["rank"] == 1) / len(answered) if answered else 0.0
    return answered, recall, top1


def _gold_counts(hits: list[dict[str, Any]]) -> dict[str, int]:
    counts = {"gold_invalid": 0, "gold_followed": 0, "gold_project_stale": 0}
    for hit in hits:
        status = hit.get("gold_status")
        if status == "invalid":
            counts["gold_invalid"] += 1
        elif status == "followed":
            counts["gold_followed"] += 1
        elif status == "project_stale":
            counts["gold_project_stale"] += 1
    return counts


def run(questions: Path, report: Path, limit: int, mode: str) -> int:
    body = json.loads(questions.read_text(encoding="utf-8"))
    items = [item for item in body.get("items") or [] if item.get("question")]
    abstain = [str(text) for text in body.get("abstain") or [] if str(text).strip()]
    if not items:
        print("题面文件里没有可用问题", file=sys.stderr)
        return 1

    rt._connect_memory()
    live = rt.QDRANT_CLIENT.count(collection_name=rt.COLLECTION).count

    # Two warm-up calls: the first hybrid search pays embedder and store setup.
    for warmup in ("warmup one", "warmup two"):
        _search(warmup, None, limit, mode)

    hits, latencies, empty, no_hit = _evaluate(items, abstain, limit, mode)
    answered, recall, top1 = _metrics(hits, latencies)
    gold_counts = _gold_counts(hits)
    summary = {
        "ran_at": _now(),
        "git": _git_rev(),
        "questions_file": str(questions),
        "collection": rt.COLLECTION,
        "points_recorded": body.get("points"),
        "points_live": live,
        "embed_model": body.get("embed_model"),
        "llm_model": body.get("llm_model"),
        **rt.retrieval_switches(),
        "mode": mode,
        "limit": limit,
        "queries": len(items),
        "answered": len(answered),
        "gold_checked": _can_retrieve(),
        **gold_counts,
        "recall_at_5": round(recall, 4),
        "top1": round(top1, 4),
        "misses": len(answered) - sum(1 for hit in answered if hit["rank"]),
        "median_ms": _percentile(latencies, 0.5),
        "p99_ms": _percentile(latencies, 0.99),
        "abstain_queries": len(abstain),
        "abstain_empty": empty,
        "abstain_failed": no_hit,
        "overlap_violations": body.get("overlap_violations"),
        "results": hits,
    }
    _write(report, summary)

    print(f"题数 {len(items)}，模式 {mode}，成功 {len(answered)}，集合 {live} 条")
    print(f"recall@5 = {recall:.3f}   top1 = {top1:.3f}   未命中 {summary['misses']}")
    print(
        f"gold 失效 {gold_counts['gold_invalid']}，"
        f"跟随保留侧 {gold_counts['gold_followed']}，"
        f"project 已改 {gold_counts['gold_project_stale']}"
    )
    print(
        f"弃答集 {len(abstain)} 题：返回空 {empty}，检索失败 {no_hit}（近似指标，不是模型弃答率）"
    )
    print(f"延迟 p50 {summary['median_ms']}ms / p99 {summary['p99_ms']}ms")
    print(f"报告已写入 {report}")
    return 0


# 只开放 memory_search 已有的调参口，避免 ablate 变成任意 kwargs 后门。
_ABLATE_KEYS = {
    "rrf_k",
    "rrf_w_dense",
    "rrf_w_bm25",
    "rrf_w_entity",
    "mmr_lambda",
    "abstain_cosine_min",
}


def _parse_variant(spec: str) -> tuple[str, dict[str, Any]]:
    """`name:key=value,key=value`；没有冒号时整个字符串当参数列表。"""
    name, sep, body = spec.partition(":")
    if not sep:
        name, body = "baseline", spec
    params: dict[str, Any] = {}
    for part in (piece.strip() for piece in body.split(",") if piece.strip()):
        key, eq, value = part.partition("=")
        key = key.strip()
        if not eq or key not in _ABLATE_KEYS:
            raise ValueError(
                f"variant 参数 {part!r} 不合法；可用键：{', '.join(sorted(_ABLATE_KEYS))}"
            )
        params[key] = float(value) if "." in value else int(value)
    return (name.strip() or "baseline"), params


def ablate(questions: Path, report: Path, limit: int, mode: str, specs: list[str]) -> int:
    """同一套题面、同一个进程里扫多组 RRF/MMR 参数，结果都指向同一份题面。"""
    body = json.loads(questions.read_text(encoding="utf-8"))
    items = [item for item in body.get("items") or [] if item.get("question")]
    abstain = [str(text) for text in body.get("abstain") or [] if str(text).strip()]
    if not items:
        print("题面文件里没有可用问题", file=sys.stderr)
        return 1

    rt._connect_memory()
    live = rt.QDRANT_CLIENT.count(collection_name=rt.COLLECTION).count
    for warmup in ("warmup one", "warmup two"):
        _search(warmup, None, limit, mode)

    rows: list[dict[str, Any]] = []
    print(f"题数 {len(items)} + 弃答 {len(abstain)}，模式 {mode}，集合 {live} 条")
    for spec in specs or ["baseline:"]:
        name, params = _parse_variant(spec)
        hits, latencies, empty, no_hit = _evaluate(items, abstain, limit, mode, params)
        answered, recall, top1 = _metrics(hits, latencies)
        row = {
            "name": name,
            "params": params,
            "recall_at_5": round(recall, 4),
            "top1": round(top1, 4),
            "misses": len(answered) - sum(1 for hit in answered if hit["rank"]),
            "median_ms": _percentile(latencies, 0.5),
            "p99_ms": _percentile(latencies, 0.99),
            "abstain_empty": empty,
            "abstain_failed": no_hit,
            "results": hits,
        }
        rows.append(row)
        print(
            f"{name:<18} recall@5={recall:.3f} top1={top1:.3f} miss={row['misses']:<3} "
            f"p50={row['median_ms']}ms p99={row['p99_ms']}ms",
            flush=True,
        )

    _write(
        report,
        {
            "ran_at": _now(),
            "git": _git_rev(),
            "questions_file": str(questions),
            "collection": rt.COLLECTION,
            "points_live": live,
            "mode": mode,
            "limit": limit,
            "queries": len(items),
            "gold_checked": _can_retrieve(),
            "abstain_queries": len(abstain),
            "configs": rows,
        },
    )
    print(f"报告已写入 {report}")
    return 0


def _inspect_rows(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for item in items:
        resolved = resolve_gold(item)
        rows.append(
            {
                "original_id": resolved["original_id"],
                "gold": resolved["gold"],
                "frozen_project": item.get("project"),
                "project": resolved["project"],
                "user_id": resolved["user_id"],
                "status": resolved["status"],
                "reason": resolved["reason"],
                "keep_id": resolved["keep_id"],
                "changed": resolved["gold"] != resolved["original_id"]
                or resolved["project"] != item.get("project"),
            }
        )
    return rows


def inspect(questions: Path, out: Path) -> int:
    """Read-only gold对照. Does not rewrite the question file."""
    body = json.loads(questions.read_text(encoding="utf-8"))
    items = [item for item in body.get("items") or [] if item.get("question")]
    if not items:
        print("题面文件里没有可用问题", file=sys.stderr)
        return 1
    rt._connect_memory()
    rows = _inspect_rows(items)
    counts = Counter(str(row["status"]) for row in rows)
    report = {
        "inspected_at": _now(),
        "questions_file": str(questions),
        "collection": rt.COLLECTION,
        "gold_checked": _can_retrieve(),
        "queries": len(items),
        "counts": dict(counts),
        "changed": sum(1 for row in rows if row["changed"] and row["status"] != "invalid"),
        "invalid": sum(1 for row in rows if row["status"] == "invalid"),
        "results": rows,
    }
    _write(out, report)
    print(
        f"题数 {len(items)}，可见 {counts.get('ok', 0)}，"
        f"project 过期 {counts.get('project_stale', 0)}，"
        f"跟随保留侧 {counts.get('followed', 0)}，"
        f"失效 {counts.get('invalid', 0)}，"
        f"未核对 {counts.get('unchecked', 0)}"
    )
    print(f"对照已写入 {out}")
    return 0 if _can_retrieve() else 1


def repair(questions: Path, out: Path, *, apply: bool) -> int:
    """Rewrite only gold id and project. Questions stay frozen.

    Default is a dry run. `--apply` writes the question file.
    """
    body = json.loads(questions.read_text(encoding="utf-8"))
    items = [item for item in body.get("items") or [] if isinstance(item, dict)]
    usable = [item for item in items if item.get("question")]
    if not usable:
        print("题面文件里没有可用问题", file=sys.stderr)
        return 1
    rt._connect_memory()
    if not _can_retrieve():
        print("读不到向量库，不能修订题面", file=sys.stderr)
        return 1
    rows = _inspect_rows(usable)
    by_original = {row["original_id"]: row for row in rows}
    changed = 0
    skipped_invalid = 0
    repaired_items: list[dict[str, Any]] = []
    for item in items:
        clone = dict(item)
        row = by_original.get(str(item.get("id") or ""))
        if row is None:
            repaired_items.append(clone)
            continue
        if row["status"] == "invalid":
            skipped_invalid += 1
            repaired_items.append(clone)
            continue
        if row["changed"]:
            clone["id"] = row["gold"]
            clone["project"] = row["project"]
            changed += 1
        repaired_items.append(clone)
    report = {
        "repaired_at": _now(),
        "questions_file": str(questions),
        "applied": apply,
        "changed": changed,
        "invalid_left": skipped_invalid,
        "results": rows,
    }
    _write(out, report)
    if apply and changed:
        body["items"] = repaired_items
        body["repaired_at"] = report["repaired_at"]
        body["repair"] = {
            "changed": changed,
            "invalid_left": skipped_invalid,
            "reason": "gold id / project only; questions unchanged",
        }
        backup = eval_gold.backup_questions(questions)
        report["backup"] = str(backup)
        _write(out, report)
        _write(questions, body)
        print(f"题面已修订 {changed} 条，失效未改 {skipped_invalid} 条，写入 {questions}")
        print(f"备份 {backup}")
    else:
        print(
            f"对照：将改 {changed} 条 gold id/project，失效 {skipped_invalid} 条保持原样"
            + ("；未加 --apply，题面未写" if not apply else "")
        )
    print(f"修订对照已写入 {out}")
    return 0


def _visible_ids(ids: set[str]) -> tuple[set[str], list[str]]:
    visible: set[str] = set()
    missing: list[str] = []
    for memory_id in sorted(ids):
        state, row = _retrieve_gold(memory_id)
        if state == "ok" and row is not None and _searchable(row):
            visible.add(memory_id)
        else:
            missing.append(memory_id)
    return visible, missing


def affected(questions: Path, ids: list[str], out: Path) -> int:
    """List question rows whose gold id is in `ids`. Read-only."""
    try:
        body = eval_gold.load_questions(questions)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    rows = eval_gold.affected(body, set(ids))
    report = {
        "checked_at": _now(),
        "questions_file": str(questions),
        "ids": ids,
        "affected": rows,
        "count": len(rows),
    }
    _write(out, report)
    print(f"受影响题面 {len(rows)} 条")
    print(f"对照已写入 {out}")
    return 0


def remap(
    questions: Path,
    map_file: Path,
    out: Path,
    *,
    apply: bool,
) -> int:
    """Rewrite gold ids from a mapping. Default is a dry run."""
    try:
        original = eval_gold.load_questions(questions)
        mapping = eval_gold.parse_mapping(json.loads(map_file.read_text(encoding="utf-8")))
    except (ValueError, json.JSONDecodeError, OSError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    plan = eval_gold.plan_remap(original, mapping)
    targets = {row["new_id"] for row in plan["changes"]}
    rt._connect_memory()
    if not _can_retrieve():
        print("读不到向量库，不能修订题面", file=sys.stderr)
        return 1
    _visible, missing = _visible_ids(targets)
    report = {
        "checked_at": _now(),
        "questions_file": str(questions),
        "applied": False,
        **plan,
        "missing_targets": missing,
    }
    if missing:
        _write(out, report)
        print("目标 id 不存在或当前不可见，已阻断写入", file=sys.stderr)
        return 1
    if apply and plan["changed"]:
        updated = eval_gold.apply_mapping(original, mapping)
        updated["repaired_at"] = report["checked_at"]
        updated["repair"] = {
            "changed": plan["changed"],
            "reason": "gold remap; questions unchanged",
        }
        problems = eval_gold.validate(updated, original=original)
        leftover = [
            row["old_id"] for row in plan["changes"] if row["old_id"] in eval_gold.gold_ids(updated)
        ]
        if leftover:
            problems.append("旧 gold id 仍有残留")
        if problems:
            report["errors"] = problems
            _write(out, report)
            print("校验失败，题面未写", file=sys.stderr)
            for item in problems:
                print(item, file=sys.stderr)
            return 1
        backup = eval_gold.backup_questions(questions)
        _write(questions, updated)
        written = eval_gold.load_questions(questions)
        after = eval_gold.validate(written, original=original)
        if after:
            eval_gold.rollback_questions(questions, backup)
            report["errors"] = after
            report["backup"] = str(backup)
            _write(out, report)
            print("写入后校验失败，已从备份恢复", file=sys.stderr)
            return 1
        report["applied"] = True
        report["backup"] = str(backup)
        print(f"题面已重指向 {plan['changed']} 条，备份 {backup}")
    else:
        print(
            f"对照：将改 {plan['changed']} 条 gold"
            + ("；未加 --apply，题面未写" if not apply else "")
        )
    _write(out, report)
    print(f"修订对照已写入 {out}")
    return 0


def validate_questions(questions: Path, out: Path) -> int:
    try:
        body = eval_gold.load_questions(questions)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    visible = None
    rt._connect_memory()
    if _can_retrieve():
        visible, _missing = _visible_ids(eval_gold.gold_ids(body))
        # Keep invalid golds visible to the checker only when they are searchable.
        visible = visible
    problems = eval_gold.validate(body, visible=visible)
    report = {
        "checked_at": _now(),
        "questions_file": str(questions),
        "ok": not problems,
        "errors": problems,
    }
    _write(out, report)
    if problems:
        print("题面校验失败", file=sys.stderr)
        for item in problems:
            print(item, file=sys.stderr)
        return 1
    print("题面校验通过")
    print(f"对照已写入 {out}")
    return 0


def rollback(questions: Path, backup: Path) -> int:
    try:
        eval_gold.rollback_questions(questions, backup)
        eval_gold.load_questions(questions)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print(f"已从 {backup} 恢复 {questions}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="现网召回标尺")
    sub = parser.add_subparsers(dest="command", required=True)

    gen = sub.add_parser("generate", help="取样并生成题面")
    gen.add_argument("--limit", type=int, default=200)
    gen.add_argument("--seed", type=int, default=20261212)
    gen.add_argument("--out", type=Path, default=Path("docs/testing/eval-recall.json"))

    go = sub.add_parser("run", help="跑题面并出报告")
    go.add_argument("--questions", type=Path, required=True)
    go.add_argument("--report", type=Path, default=Path("data/eval-recall-report.json"))
    go.add_argument("--limit", type=int, default=5)
    go.add_argument("--mode", default="hybrid", choices=("hybrid", "semantic", "keyword"))

    ab = sub.add_parser("ablate", help="同一套题面扫 RRF/MMR 参数，比较 top1")
    ab.add_argument("--questions", type=Path, required=True)
    ab.add_argument("--report", type=Path, default=Path("data/eval-recall-ablation.json"))
    ab.add_argument("--limit", type=int, default=5)
    ab.add_argument("--mode", default="hybrid", choices=("hybrid", "semantic", "keyword"))
    ab.add_argument(
        "--variant",
        action="append",
        default=[],
        help="name:key=value,key=value，可重复；不给则只跑 baseline。可用键见 --help 说明",
    )

    look = sub.add_parser("inspect", help="只读核对冻结题面的 gold 是否仍可见")
    look.add_argument("--questions", type=Path, required=True)
    look.add_argument("--out", type=Path, default=Path("data/eval-gold-inspect.json"))

    fix = sub.add_parser("repair", help="只改题面 gold id 和 project，默认不写回")
    fix.add_argument("--questions", type=Path, required=True)
    fix.add_argument("--out", type=Path, default=Path("data/eval-gold-repair.json"))
    fix.add_argument("--apply", action="store_true", help="写回题面；不加则只出对照")

    hit = sub.add_parser("affected", help="列出 gold 落在给定 id 上的题面，只读")
    hit.add_argument("--questions", type=Path, required=True)
    hit.add_argument("--ids", required=True, help="逗号分隔的 memory id")
    hit.add_argument("--out", type=Path, default=Path("data/eval-gold-affected.json"))

    move = sub.add_parser("remap", help="按映射改 gold id，默认不写回")
    move.add_argument("--questions", type=Path, required=True)
    move.add_argument("--map-file", type=Path, required=True)
    move.add_argument("--out", type=Path, default=Path("data/eval-gold-remap.json"))
    move.add_argument("--apply", action="store_true", help="写回题面；不加则只出对照")

    check = sub.add_parser("validate", help="校验题面 JSON、键集合和 gold id")
    check.add_argument("--questions", type=Path, required=True)
    check.add_argument("--out", type=Path, default=Path("data/eval-gold-validate.json"))

    undo = sub.add_parser("rollback", help="从备份恢复题面文件，不删其他目录")
    undo.add_argument("--questions", type=Path, required=True)
    undo.add_argument("--backup", type=Path, required=True)

    args = parser.parse_args(argv)
    if args.command == "generate":
        return generate(args.limit, args.seed, args.out)
    if args.command == "ablate":
        return ablate(args.questions, args.report, args.limit, args.mode, args.variant)
    if args.command == "inspect":
        return inspect(args.questions, args.out)
    if args.command == "repair":
        return repair(args.questions, args.out, apply=args.apply)
    if args.command == "affected":
        ids = [item.strip() for item in str(args.ids).split(",") if item.strip()]
        return affected(args.questions, ids, args.out)
    if args.command == "remap":
        return remap(args.questions, args.map_file, args.out, apply=args.apply)
    if args.command == "validate":
        return validate_questions(args.questions, args.out)
    if args.command == "rollback":
        return rollback(args.questions, args.backup)
    return run(args.questions, args.report, args.limit, args.mode)


if __name__ == "__main__":
    sys.exit(main())
