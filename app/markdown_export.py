"""Category-grouped Markdown for one read scope. Does not replace memory_export."""

from __future__ import annotations

import os
import time
from datetime import UTC, datetime
from typing import Any

from app import ai_memory_runtime as rt
from app import policy


def _text(payload: dict[str, Any]) -> str:
    raw = rt._payload_text(payload).replace("\r\n", "\n")
    if not raw:
        return ""
    if policy.contains_secret(raw) or payload.get("pointer_missing") is True:
        return "[REDACTED]"
    return raw.replace("```", "'''")


def _line(label: str, value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    if policy.contains_secret(text):
        text = "[REDACTED]"
    return f"- {label}: {text}"


def _entry(point_id: str, payload: dict[str, Any], *, valid: bool) -> str:
    lines = [f"### {point_id}", ""]
    lines.append(f"- 状态: {'有效' if valid else '已失效'}")
    for label, key in (
        ("类别", "category"),
        ("范围", "scope"),
        ("项目", "project"),
        ("组", "group"),
        ("来源", "source"),
        ("写入者", "provenance_writer"),
        ("写入方式", "provenance_method"),
        ("出处", "provenance_ref"),
        ("episode", "episode_id"),
        ("生效", "valid_from"),
        ("失效", "invalid_at"),
        ("取代", "supersedes"),
        ("被取代", "superseded_by"),
        ("过期日", "expiration_date"),
    ):
        line = _line(label, payload.get(key))
        if line:
            lines.append(line)
    lines.extend(["", "```", _text(payload), "```", ""])
    return "\n".join(lines)


def _render(
    points: list[tuple[str, dict[str, Any]]],
    *,
    project: str | None,
    group: str | None,
) -> tuple[str, int, int]:
    valid: dict[str, list[str]] = {}
    invalid: list[str] = []
    valid_count = 0
    for point_id, payload in points:
        hidden = policy.is_hidden(payload) or policy.is_expired(payload)
        category = str(payload.get("category") or "").strip().lower() or "未分类"
        block = _entry(point_id, payload, valid=not hidden)
        if hidden:
            invalid.append(block)
            continue
        valid_count += 1
        valid.setdefault(category, []).append(block)
    header = [
        "# 记忆导出",
        "",
        f"- 生成时间: {datetime.now(UTC).isoformat()}",
        f"- 项目: {project or '（未指定）'}",
        f"- 组: {group or '（未指定）'}",
        f"- 有效: {valid_count}",
        f"- 已失效: {len(invalid)}",
        "",
        "正文里检出凭证的条目写成 [REDACTED]。这份文件不替代 gzip JSON 导出。",
        "",
    ]
    body = ["\n".join(header)]
    for category in sorted(valid):
        body.append(f"## {category}\n\n" + "\n".join(valid[category]))
    if invalid:
        body.append("## 已失效\n\n" + "\n".join(invalid))
    return "\n".join(body), valid_count, len(invalid)


def memory_export_markdown(
    project: str | None = None,
    group: str | None = None,
    path: str | None = None,
    include_global: bool = True,
) -> dict[str, Any]:
    """Write one scope as Markdown grouped by category, with version fields.

    The read scope matches search: the project, its bound group, an explicit
    group, and global when include_global is true. Invalid and expired rows
    stay in the 已失效 section so the version chain can be reviewed.
    """
    started = time.perf_counter()
    try:
        if rt.QDRANT_CLIENT is None:
            return rt._finish(
                {"ok": False, "error": "export requires Qdrant"},
                started,
                "memory_export_markdown",
            )
        scopes, ref, scope_error = rt._read_scopes(
            project, include_global=include_global, group=group
        )
        if scope_error:
            return rt._finish(
                {"ok": False, "error": scope_error}, started, "memory_export_markdown"
            )
        from app.ai_memory_background import _confine_export_path

        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        target, path_error = _confine_export_path(
            path, suffix=".md", default_name=f"markdown-{stamp}.md"
        )
        if path_error or target is None:
            return rt._finish(
                {"ok": False, "error": path_error or "path must stay inside data/exports"},
                started,
                "memory_export_markdown",
            )
        seen: set[str] = set()
        points: list[tuple[str, dict[str, Any]]] = []
        for user_id, scope_name in scopes:
            for point in rt._scroll_user(user_id):
                point_id = str(point.id or "")
                if not point_id or point_id in seen:
                    continue
                seen.add(point_id)
                payload = dict(point.payload or {})
                payload["scope"] = scope_name
                points.append((point_id, payload))
        slug, _group_error = policy.resolve_group(group)
        document, valid_count, invalid_count = _render(
            points,
            project=None if ref is None else ref.label,
            group=slug,
        )
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(document, encoding="utf-8")
        os.chmod(target, 0o600)
        return rt._finish(
            {
                "ok": True,
                "path": str(target),
                "count": valid_count,
                "invalid": invalid_count,
                "project": None if ref is None else ref.label,
                "group": slug,
            },
            started,
            "memory_export_markdown",
        )
    except Exception:
        return rt._internal_error(started, "memory_export_markdown")
