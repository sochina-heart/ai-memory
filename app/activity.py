"""Journal of MCP tool calls for the sibling activity frontend.

Each row is an outcome: tool, scope, counts, and a short status. Memory text,
queries, trajectories, and lesson bodies are never written. The page in
`ai-memory-front` reads `GET /activity/api`.
"""

from __future__ import annotations

import json
import logging
import math
import re
import threading
import urllib.parse
from collections.abc import Callable, Mapping, Sequence
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from app import policy
from app.http_limits import BearerTokens, log_reject

_TOOL_RE = re.compile(r"^[a-z][a-z0-9_]{0,40}$")
_MODES = frozenset({"hybrid", "semantic", "keyword", "cached"})
_SCOPES = frozenset({"global", "project", "group"})
_KINDS = frozenset({"remote", "name", "path"})
_VERDICTS = frozenset({"pass", "fail", "partial"})
_NOTES = {
    "nothing_to_summarize": "当天没有变化",
    "category_no_match": "该类别没有命中",
    "dense_unavailable": "向量检索不可用",
    "dense_postfilter_expanded": "向量结果经过类别过滤后补齐",
    "bm25_no_match": "关键词没有命中",
    "graph_unavailable": "图谱不可用",
}
_SKIP_REASONS = frozenset({"secret", "empty", "llm_failed", "embed_failed", "store_failed"})
_SKIP_TEXT = {
    "secret": "含凭证",
    "empty": "空摘要",
    "llm_failed": "模型失败",
    "embed_failed": "嵌入失败",
    "store_failed": "写入失败",
}
_COUNT_TOOLS = frozenset(
    {
        "memory_search",
        "memory_brief",
        "memory_graph",
        "memory_graph_overview",
        "memory_list",
        "memory_get",
        "memory_history",
        "memory_export",
        "memory_summarize",
    }
)
_OK_FALLBACK = {
    "memory_add": "已写入",
    "memory_update": "已更新",
    "memory_delete": "已删除",
    "memory_search": "已检索",
    "memory_brief": "已读取简报",
    "memory_graph": "已读取图谱",
    "memory_graph_overview": "已读取实体",
    "memory_list": "已列出",
    "memory_get": "已读取",
    "memory_history": "已读取版本",
    "memory_reflect": "已反思",
    "memory_feedback": "已记下反馈",
    "memory_summarize": "已总结",
    "memory_backup": "已备份",
    "memory_restore": "已恢复",
    "memory_export": "已导出",
    "memory_import": "已导入",
    "memory_migrate_project": "已迁移",
    "memory_health": "服务正常",
    "memory_core_get": "已读取核心记忆",
    "memory_core_set": "已更新核心记忆",
    "memory_core_history": "已列出版本",
    "memory_core_restore": "已恢复核心记忆",
}
_PATH_TOOLS = frozenset({"memory_migrate_project", "memory_import"})
_MAX_EVENTS = 2000
_KIND_RE = re.compile(r"^[a-z][a-z0-9_]{0,32}$")
_MAX_REDACTION_KINDS = 12
_MAX_REDACTION_COUNT = 100

Scope = dict[str, Any]
Receive = Any
Send = Any


def _whole(value: Any, *, cap: int = 1_000_000) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    if value < 0 or value > cap:
        return None
    return value


def _length(value: Any) -> int | None:
    if isinstance(value, list):
        return len(value)
    return _whole(value)


def _safe_text(value: Any, limit: int) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text or len(text) > limit or any(char in text for char in "\r\n"):
        return None
    if policy.contains_secret(text):
        return None
    return text


def _split_label(label: str, payload: Mapping[str, Any]) -> tuple[str, str | None]:
    name, _, suffix = (label or "").strip().partition(" ")
    tool = name if _TOOL_RE.fullmatch(name) else "unknown"
    mode = payload.get("mode")
    if isinstance(mode, str) and mode in _MODES:
        return tool, mode
    if suffix in _MODES:
        return tool, suffix
    return tool, None


def _reason_counts(value: Any) -> dict[str, int] | None:
    if not isinstance(value, list):
        return None
    counts: dict[str, int] = {}
    for item in value:
        if not isinstance(item, dict):
            continue
        reason = item.get("reason")
        if isinstance(reason, str) and reason in _SKIP_REASONS:
            counts[reason] = counts.get(reason, 0) + 1
    if not counts:
        return None
    return dict(sorted(counts.items()))


def _keep_kind_count(counts: dict[str, int], kind: str, count: int) -> None:
    if _KIND_RE.fullmatch(kind) is None or count <= 0:
        return
    if kind not in counts and len(counts) >= _MAX_REDACTION_KINDS:
        return
    counts[kind] = min(_MAX_REDACTION_COUNT, counts.get(kind, 0) + count)


def _redaction_counts(value: Any) -> dict[str, int] | None:
    """Kind names and how many times each was replaced. Never the original text.

    A dict is the span counts from screening. A list is one hit per entry, which
    is what older callers send when they only kept the kind names.
    """
    counts: dict[str, int] = {}
    if isinstance(value, dict):
        for kind, count in value.items():
            if isinstance(kind, str) and isinstance(count, int) and not isinstance(count, bool):
                _keep_kind_count(counts, kind, count)
    elif isinstance(value, list):
        for item in value:
            if isinstance(item, str):
                _keep_kind_count(counts, item, 1)
    else:
        return None
    if not counts:
        return None
    return dict(sorted(counts.items()))


def _redaction_text(counts: Mapping[str, int]) -> str:
    bits = [f"{kind} {count}" for kind, count in counts.items()]
    return "脱敏 " + "、".join(bits)


def _detail(event: Mapping[str, Any]) -> str:
    parts: list[str] = []
    category = event.get("category")
    if isinstance(category, str):
        parts.append(category)
    mode = event.get("mode")
    if isinstance(mode, str):
        parts.append(mode)
    if "added" in event or "deduped" in event:
        parts.append(f"新增 {event.get('added', 0)}，重复 {event.get('deduped', 0)}")
    elif event.get("tool") in _COUNT_TOOLS and "count" in event:
        parts.append(f"返回 {event['count']}")
    verdict = event.get("verdict")
    if isinstance(verdict, str):
        score = event.get("score")
        if isinstance(score, float):
            parts.append(f"{verdict} {score:.2f}")
        else:
            parts.append(verdict)
    if "lessons" in event:
        parts.append(f"教训 {event['lessons']}")
    if event.get("rejected_cites"):
        parts.append(f"引用被拒 {event['rejected_cites']}")
    if event.get("superseded") is True:
        parts.append("已取代旧记忆")
    elif event.get("supersede_error"):
        parts.append(str(event["supersede_error"]))
    note = event.get("note")
    if isinstance(note, str) and note in _NOTES:
        parts.append(_NOTES[note])
    if "stored" in event:
        parts.append(f"写入摘要 {event['stored']}")
    reasons = event.get("skipped_reasons")
    if isinstance(reasons, dict) and reasons:
        bits = [f"{_SKIP_TEXT.get(str(key), str(key))} {count}" for key, count in reasons.items()]
        parts.append("跳过 " + "、".join(bits))
    if "imported" in event:
        imported = event["imported"]
        skipped = event.get("skipped", 0)
        failed = event.get("failed", 0)
        parts.append(f"导入 {imported}，跳过 {skipped}，失败 {failed}")
    if "moved" in event:
        parts.append(
            f"迁出 {event['moved']}，折叠 {event.get('folded', 0)}，失败 {event.get('failed', 0)}"
        )
    redactions = event.get("redactions")
    if event.get("redacted") is True and isinstance(redactions, dict) and redactions:
        parts.append(_redaction_text(redactions))
    elif event.get("redacted") is True:
        parts.append("脱敏")
    if event.get("ok") is not True:
        reason = str(event.get("error") or "失败")
        if parts:
            return f"{reason} · {' · '.join(parts)}"
        return reason
    if not parts:
        return _OK_FALLBACK.get(str(event.get("tool")), "完成")
    return " · ".join(parts)


def snapshot(label: str, payload: Mapping[str, Any], *, now: datetime) -> dict[str, Any]:
    """Copy outcome fields only. Unknown keys, including memory text, are dropped."""
    tool, mode = _split_label(label, payload)
    event: dict[str, Any] = {
        "at": now.isoformat(timespec="seconds"),
        "tool": tool,
        "ok": payload.get("ok") is True,
    }
    if mode:
        event["mode"] = mode
    scope = payload.get("scope")
    if isinstance(scope, str) and scope in _SCOPES:
        event["scope"] = scope
    project = _safe_text(payload.get("project"), 200)
    if project:
        event["project"] = project
    kind = payload.get("project_kind")
    if isinstance(kind, str) and kind in _KINDS:
        event["project_kind"] = kind
    category = payload.get("category")
    if isinstance(category, str) and category in policy.CATEGORIES:
        event["category"] = category
    for key in ("count", "added", "deduped", "lessons", "cited"):
        number = _length(payload.get(key))
        if number is not None:
            event[key] = number
    rejected = _length(payload.get("rejected_cited_ids"))
    if rejected:
        event["rejected_cites"] = rejected
    elapsed = payload.get("elapsed_ms")
    if isinstance(elapsed, (int, float)) and not isinstance(elapsed, bool):
        number = float(elapsed)
        if 0 <= number <= 3_600_000:
            event["elapsed_ms"] = round(number, 1)
    if event["ok"] is not True:
        event["error"] = _safe_text(payload.get("error"), 180) or "已拒绝（内容未记录）"
    if payload.get("superseded") is True:
        event["superseded"] = True
    supersede_error = _safe_text(payload.get("supersede_error"), 180)
    if supersede_error:
        event["supersede_error"] = supersede_error
    note = payload.get("note")
    if isinstance(note, str) and note in _NOTES:
        event["note"] = note
    evaluation = payload.get("evaluation")
    if isinstance(evaluation, dict):
        verdict = evaluation.get("verdict")
        if isinstance(verdict, str) and verdict in _VERDICTS:
            event["verdict"] = verdict
        score = evaluation.get("score")
        if isinstance(score, (int, float)) and not isinstance(score, bool):
            event["score"] = round(max(0.0, min(1.0, float(score))), 3)
    stored = payload.get("stored")
    if isinstance(stored, list):
        event["stored"] = len(stored)
    reasons = _reason_counts(payload.get("skipped"))
    if reasons:
        event["skipped_reasons"] = reasons
    elif (skipped := _whole(payload.get("skipped"))) is not None:
        event["skipped"] = skipped
    for key in ("imported", "failed", "moved", "folded"):
        number = _whole(payload.get(key))
        if number is not None:
            event[key] = number
    if tool in _PATH_TOOLS:
        source = _safe_text(payload.get("source"), 200)
        target = _safe_text(payload.get("target"), 200)
        if source:
            event["source"] = source
        if target:
            event["target"] = target
    if payload.get("redacted") is True:
        event["redacted"] = True
        counts = _redaction_counts(payload.get("redaction_counts")) or _redaction_counts(
            payload.get("redactions")
        )
        if counts:
            event["redactions"] = counts
    day = payload.get("day")
    if isinstance(day, str) and _day_ok(day):
        event["day"] = day
    event["detail"] = _detail(event)
    return event


def summarize(events: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    by_tool: dict[str, dict[str, int]] = {}
    failures: dict[str, int] = {}
    kind_counts: dict[str, int] = {}
    ok = failed = redacted = 0
    for event in events:
        tool = str(event.get("tool") or "unknown")
        bucket = by_tool.setdefault(tool, {"total": 0, "ok": 0, "failed": 0})
        bucket["total"] += 1
        if event.get("redacted") is True:
            redacted += 1
            kinds = event.get("redactions")
            if isinstance(kinds, dict):
                for kind, count in kinds.items():
                    if (
                        isinstance(kind, str)
                        and _KIND_RE.fullmatch(kind)
                        and isinstance(count, int)
                        and not isinstance(count, bool)
                        and count > 0
                    ):
                        kind_counts[kind] = kind_counts.get(kind, 0) + min(
                            count, _MAX_REDACTION_COUNT
                        )
        if event.get("ok") is True:
            ok += 1
            bucket["ok"] += 1
            continue
        failed += 1
        bucket["failed"] += 1
        reason = event.get("error")
        if isinstance(reason, str) and reason:
            failures[reason] = failures.get(reason, 0) + 1
    if len(failures) > 20:
        ranked = sorted(failures.items(), key=lambda item: item[1], reverse=True)[:20]
        failures = dict(ranked)
    return {
        "total": len(events),
        "ok": ok,
        "failed": failed,
        "by_tool": by_tool,
        "failures": failures,
        "redacted": redacted,
        "redaction_kinds": dict(sorted(kind_counts.items())),
    }


def _day_ok(value: str) -> bool:
    if len(value) != 10:
        return False
    try:
        return date.fromisoformat(value).isoformat() == value
    except ValueError:
        return False


class ActivityLog:
    """One JSONL file per local calendar day."""

    def __init__(
        self,
        directory: Path,
        *,
        keep_days: int = 30,
        enabled: bool = True,
        reader: Callable[[date], list[dict[str, Any]]] | None = None,
        sink: Callable[[Mapping[str, Any]], Any] | None = None,
    ) -> None:
        self.directory = directory
        self.keep_days = max(1, int(keep_days))
        self.enabled = enabled
        self._reader = reader
        self.sink = sink
        self._lock = threading.Lock()
        self._pruned_on: date | None = None

    def record(
        self,
        label: str,
        payload: Mapping[str, Any],
        *,
        now: datetime | None = None,
    ) -> dict[str, Any] | None:
        if not self.enabled and self.sink is None:
            return None
        try:
            moment = now or datetime.now().astimezone()
            if moment.tzinfo is None:
                moment = moment.replace(tzinfo=datetime.now().astimezone().tzinfo)
            event = snapshot(label, payload, now=moment)
            if self.enabled:
                self._append(moment.date(), event)
        except Exception:
            logging.getLogger("ai-memory-mcp").debug("activity record failed", exc_info=True)
            return None
        if self.sink is not None:
            try:
                self.sink(event)
            except Exception:
                logging.getLogger("ai-memory-mcp").debug("activity sink failed", exc_info=True)
        return event if self.enabled else None

    def _append(self, day: date, event: Mapping[str, Any]) -> None:
        line = json.dumps(event, ensure_ascii=False, separators=(",", ":"))
        with self._lock:
            self.directory.mkdir(parents=True, exist_ok=True)
            if self._pruned_on != day:
                self._prune(day)
                self._pruned_on = day
            path = self.directory / f"{day.isoformat()}.jsonl"
            with path.open("a", encoding="utf-8") as handle:
                handle.write(line + "\n")

    def _prune(self, today: date) -> None:
        cutoff = today - timedelta(days=self.keep_days - 1)
        for path in self.directory.glob("*.jsonl"):
            try:
                stamped = date.fromisoformat(path.stem)
            except ValueError:
                continue
            if stamped < cutoff:
                path.unlink(missing_ok=True)

    def read_day(self, day: date) -> list[dict[str, Any]]:
        if self._reader is not None:
            return self._reader(day)
        path = self.directory / f"{day.isoformat()}.jsonl"
        if not path.is_file():
            return []
        events: list[dict[str, Any]] = []
        with path.open(encoding="utf-8") as handle:
            for line in handle:
                text = line.strip()
                if not text:
                    continue
                try:
                    item = json.loads(text)
                except json.JSONDecodeError:
                    continue
                if isinstance(item, dict) and isinstance(item.get("tool"), str):
                    events.append(item)
        return events

    def list_days(self) -> list[str]:
        if not self.directory.is_dir():
            return []
        days: list[str] = []
        for path in self.directory.glob("*.jsonl"):
            if _day_ok(path.stem):
                days.append(path.stem)
        days.sort(reverse=True)
        return days

    def report(
        self,
        day: date,
        *,
        limit: int = _MAX_EVENTS,
        page: int = 1,
        page_size: int = 20,
        tool: str = "all",
        outcome: str = "all",
    ) -> dict[str, Any]:
        """Full-day summary, with the table paged inside the latest `limit` rows.

        `summary` and `tools` count every row of the day. `hours` and the page
        use only the newest `limit` rows once the day is longer than that, which
        is the window the activity page already describes as truncated.
        """
        events = self.read_day(day)
        cap = max(1, limit)
        truncated = len(events) > cap
        window = events[-cap:] if truncated else events
        size = max(1, min(200, int(page_size)))
        filtered = [
            event
            for event in window
            if (tool == "all" or event.get("tool") == tool)
            and (outcome == "all" or (outcome == "ok") is (event.get("ok") is True))
        ]
        total = len(filtered)
        total_pages = max(1, math.ceil(total / size))
        current = min(max(1, int(page)), total_pages)
        start = (current - 1) * size
        return {
            "day": day.isoformat(),
            "days": self.list_days(),
            "tools": sorted({str(event["tool"]) for event in events if event.get("tool")}),
            "hours": _hour_counts(window),
            "summary": summarize(events),
            "events": filtered[start : start + size],
            "pagination": {
                "page": current,
                "page_size": size,
                "total": total,
                "total_pages": total_pages,
                "has_prev": current > 1,
                "has_next": current < total_pages,
            },
            "truncated": truncated,
        }


def _hour_counts(events: Sequence[Mapping[str, Any]]) -> list[int]:
    """24 buckets from the hour written on each row, not the UTC hour."""
    counts = [0] * 24
    for event in events:
        stamp = event.get("at")
        if not isinstance(stamp, str) or len(stamp) < 13 or stamp[10] != "T":
            continue
        try:
            hour = int(stamp[11:13])
        except ValueError:
            continue
        if 0 <= hour <= 23:
            counts[hour] += 1
    return counts


def _activity_query(scope: Scope) -> tuple[dict[str, Any], str | None]:
    """Parse the table controls the activity page already sends."""
    tool = _query(scope, "tool") or "all"
    outcome = _query(scope, "outcome") or "all"
    if outcome not in {"all", "ok", "failed"}:
        return {}, "outcome must be all, ok, or failed"
    if len(tool) > 64:
        return {}, "tool is too long"
    page_text = _query(scope, "page")
    size_text = _query(scope, "page_size")
    if page_text:
        if not page_text.isdigit() or not 1 <= int(page_text) <= 100_000:
            return {}, "page must be an integer between 1 and 100000"
        page = int(page_text)
    else:
        page = 1
    if size_text:
        if not size_text.isdigit() or not 1 <= int(size_text) <= 200:
            return {}, "page_size must be an integer between 1 and 200"
        page_size = int(size_text)
    else:
        page_size = 20
    return {"page": page, "page_size": page_size, "tool": tool, "outcome": outcome}, None


def _headers(scope: Scope) -> dict[bytes, bytes]:
    return {key.lower(): value for key, value in scope.get("headers", [])}


def _origin(scope: Scope) -> str:
    raw = _headers(scope).get(b"origin", b"")
    try:
        text = raw.decode("ascii").strip().rstrip("/")
    except UnicodeError:
        return ""
    if not text or any(char in text for char in "\r\n "):
        return ""
    return text


def _query_text(scope: Scope) -> str:
    raw = scope.get("query_string") or b""
    if isinstance(raw, str):
        raw = raw.encode()
    try:
        return raw.decode("utf-8")
    except UnicodeError:
        return ""


def _query(scope: Scope, name: str) -> str:
    values = urllib.parse.parse_qs(_query_text(scope)).get(name)
    if not values:
        return ""
    return values[0].strip()


def _query_map(scope: Scope) -> dict[str, str]:
    parsed = urllib.parse.parse_qs(_query_text(scope), keep_blank_values=False)
    return {key: value[0].strip() for key, value in parsed.items() if value and value[0].strip()}


async def _read_body(receive: Receive, limit: int) -> tuple[bytes, bool]:
    chunks: list[bytes] = []
    size = 0
    while True:
        message = await receive()
        kind = message.get("type")
        if kind == "http.disconnect":
            break
        if kind != "http.request":
            continue
        chunk = message.get("body") or b""
        size += len(chunk)
        if size > limit:
            return b"", True
        chunks.append(chunk)
        if not message.get("more_body"):
            break
    return b"".join(chunks), False


def _bearer_ok(scope: Scope, tokens: BearerTokens) -> bool:
    outcome = tokens.check(scope)
    if outcome in {"ok", "ok_previous", "ok_scoped"}:
        return True
    client = scope.get("client")
    ip = str(client[0]) if isinstance(client, (list, tuple)) and client else "unknown"
    log_reject(401, ip, str(scope.get("path") or "/")[:200], outcome)
    return False


async def _send(
    send: Send,
    status: int,
    body: bytes,
    content_type: str,
    origin: str,
    *,
    preflight: bool = False,
    authenticate: bool = False,
    methods: bytes = b"GET, OPTIONS",
    retry_after: bool = False,
) -> None:
    headers = [
        (b"content-type", content_type.encode("ascii")),
        (b"content-length", str(len(body)).encode("ascii")),
        (b"cache-control", b"no-store"),
    ]
    if origin:
        headers.extend(
            (
                (b"access-control-allow-origin", origin.encode("ascii")),
                (b"vary", b"Origin"),
                (b"access-control-allow-headers", b"authorization, content-type"),
                (b"access-control-allow-methods", methods),
            )
        )
    if preflight:
        headers.append((b"access-control-max-age", b"600"))
    if authenticate:
        headers.append((b"www-authenticate", b'Bearer realm="ai-memory"'))
    if retry_after:
        headers.append((b"retry-after", b"1"))
    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": body})


async def _send_json(
    send: Send,
    status: int,
    payload: Mapping[str, Any],
    origin: str,
    *,
    authenticate: bool = False,
    methods: bytes = b"GET, OPTIONS",
    retry_after: bool = False,
) -> None:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    await _send(
        send,
        status,
        body,
        "application/json; charset=utf-8",
        origin,
        authenticate=authenticate,
        methods=methods,
        retry_after=retry_after,
    )


class ActivitySite:
    """Serve the activity log and the dashboard JSON API.

    `/activity/api` and `/dashboard/*` use the same bearer and origin list.
    Every other path is the MCP app. `OPTIONS` stays open so a browser can
    preflight from an allowed origin.
    """

    def __init__(
        self,
        app: Any,
        journal: ActivityLog,
        *,
        token: str = "",
        previous_token: str = "",
        previous_until: float | None = None,
        origins: Sequence[str] = (),
        limiter: Any = None,
        resolver: Any = None,
        on_admin: Any = None,
        on_clear: Any = None,
    ) -> None:
        self.app = app
        self.journal = journal
        self._tokens = BearerTokens(
            token,
            previous_token,
            previous_until,
            resolver=resolver,
            on_admin=on_admin,
            on_clear=on_clear,
        )
        self._origins = {item.strip().rstrip("/") for item in origins if item and item.strip()}
        self._limiter = limiter

    def _allow(self, scope: Scope) -> str:
        origin = _origin(scope)
        return origin if origin in self._origins else ""

    async def _permit(
        self,
        scope: Scope,
        send: Send,
        allow: str,
        *,
        methods: bytes = b"GET, OPTIONS",
    ) -> bool:
        limiter = self._limiter
        if limiter is None or limiter.permit(scope):
            return True
        client = scope.get("client")
        ip = str(client[0]) if isinstance(client, (list, tuple)) and client else "unknown"
        log_reject(429, ip, str(scope.get("path") or "/")[:200], "rate_limited")
        await _send_json(
            send,
            429,
            {"ok": False, "error": "rate limit exceeded"},
            allow,
            methods=methods,
            retry_after=True,
        )
        return False

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        path = scope.get("path") or ""
        if path == "/activity/api":
            await self._activity(scope, send)
            return
        if path == "/dashboard" or path.startswith("/dashboard/"):
            await self._dashboard(scope, receive, send)
            return
        if path == "/metrics":
            await self._metrics(scope, send)
            return
        await self.app(scope, receive, send)

    async def _activity(self, scope: Scope, send: Send) -> None:
        allow = self._allow(scope)
        method = scope.get("method") or "GET"
        if method == "OPTIONS":
            await _send(send, 204, b"", "text/plain", allow, preflight=True)
            return
        if method != "GET":
            await _send_json(send, 405, {"error": "method not allowed"}, allow)
            return
        if not await self._permit(scope, send, allow):
            return
        if self._tokens.enabled and not _bearer_ok(scope, self._tokens):
            await _send_json(send, 401, {"error": "unauthorized"}, allow, authenticate=True)
            return
        from app import access_tokens

        if access_tokens.site_denied("/activity/api"):
            await _send_json(send, 403, {"error": "forbidden"}, allow)
            return
        raw_day = _query(scope, "day")
        if raw_day:
            if not _day_ok(raw_day):
                await _send_json(send, 400, {"error": "day must be YYYY-MM-DD"}, allow)
                return
            day = date.fromisoformat(raw_day)
        else:
            day = datetime.now().astimezone().date()
        parsed, query_error = _activity_query(scope)
        if query_error:
            await _send_json(send, 400, {"error": query_error}, allow)
            return
        try:
            report = self.journal.report(day, **parsed)
        except Exception:
            logging.getLogger("ai-memory-mcp").exception("activity report failed")
            await _send_json(send, 500, {"error": "activity log unavailable"}, allow)
            return
        await _send_json(send, 200, report, allow)

    async def _metrics(self, scope: Scope, send: Send) -> None:
        from app import metrics

        allow = self._allow(scope)
        method = scope.get("method") or "GET"
        if method == "OPTIONS":
            await _send(send, 204, b"", "text/plain", allow, preflight=True)
            return
        if method != "GET":
            await _send_json(send, 405, {"error": "method not allowed"}, allow)
            return
        if not await self._permit(scope, send, allow):
            return
        if self._tokens.enabled and not _bearer_ok(scope, self._tokens):
            await _send_json(send, 401, {"error": "unauthorized"}, allow, authenticate=True)
            return
        from app import access_tokens

        if access_tokens.site_denied("/metrics"):
            await _send_json(send, 403, {"error": "forbidden"}, allow)
            return
        body = metrics.render().encode("utf-8")
        await _send(
            send,
            200,
            body,
            "text/plain; version=0.0.4; charset=utf-8",
            allow,
        )

    async def _dashboard(self, scope: Scope, receive: Receive, send: Send) -> None:
        from app.dashboard import MAX_BODY, handle, methods_for

        allow = self._allow(scope)
        path = scope.get("path") or ""
        methods = methods_for(path)
        if methods is None:
            await _send_json(send, 404, {"ok": False, "error": "not found"}, allow)
            return
        method = scope.get("method") or "GET"
        if method == "OPTIONS":
            await _send(
                send, 204, b"", "text/plain", allow, preflight=True, methods=methods.encode("ascii")
            )
            return
        if method not in methods.split(", "):
            await _send_json(
                send,
                405,
                {"ok": False, "error": "method not allowed"},
                allow,
                methods=methods.encode("ascii"),
            )
            return
        if not await self._permit(scope, send, allow, methods=methods.encode("ascii")):
            return
        if self._tokens.enabled and not _bearer_ok(scope, self._tokens):
            await _send_json(
                send,
                401,
                {"ok": False, "error": "unauthorized"},
                allow,
                authenticate=True,
                methods=methods.encode("ascii"),
            )
            return
        body: dict[str, Any] | None = None
        if method == "POST":
            raw, too_large = await _read_body(receive, MAX_BODY)
            if too_large:
                await _send_json(
                    send,
                    413,
                    {"ok": False, "error": "request body too large"},
                    allow,
                    methods=methods.encode("ascii"),
                )
                return
            if raw:
                try:
                    parsed = json.loads(raw)
                except json.JSONDecodeError:
                    await _send_json(
                        send,
                        400,
                        {"ok": False, "error": "invalid json"},
                        allow,
                        methods=methods.encode("ascii"),
                    )
                    return
                if not isinstance(parsed, dict):
                    await _send_json(
                        send,
                        400,
                        {"ok": False, "error": "json object is required"},
                        allow,
                        methods=methods.encode("ascii"),
                    )
                    return
                body = parsed
            else:
                body = {}
        try:
            status, payload = handle(method, path, _query_map(scope), body, journal=self.journal)
        except Exception:
            logging.getLogger("ai-memory-mcp").exception("dashboard request failed")
            await _send_json(
                send,
                500,
                {"ok": False, "error": "internal error; see service logs"},
                allow,
                methods=methods.encode("ascii"),
            )
            return
        await _send_json(send, status, payload, allow, methods=methods.encode("ascii"))
