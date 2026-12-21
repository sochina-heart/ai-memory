#!/usr/bin/env python3
"""Cut a release from master: version, changelog, tag, push, Gitee Release.

dev is where features land. This script refuses to tag it. It does not deploy.

    python scripts/release.py changelog
    python scripts/release.py prepare patch
    python scripts/release.py publish

prepare commits ``chore: 发布 vX.Y.Z`` locally. publish pushes ``master`` and the
annotated tag, then creates the Gitee release. ``GITEE_TOKEN`` is read from the
environment and never written to disk. A failed API call leaves the tag in place;
rerun ``publish --release-only``.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PYPROJECT = ROOT / "pyproject.toml"
CHANGELOG = ROOT / "CHANGELOG.md"
_VERSION = re.compile(r'^version = "(\d+)\.(\d+)\.(\d+)"\s*$', re.M)
_SUBJECT = re.compile(r"^(feat|fix|docs|refactor|test|chore|perf)(?:\([^)]+\))?(?:!)?:\s+(.+)$")
_SECTIONS = (
    ("feat", "功能"),
    ("fix", "修复"),
    ("docs", "文档"),
    ("other", "其他"),
)
_RELEASE_SUBJECT = re.compile(r"^chore: 发布 v\d+\.\d+\.\d+$")


def _git(*args: str, input_text: str | None = None) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=ROOT,
        input=input_text,
        text=True,
        capture_output=True,
        check=False,
    )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()
        raise SystemExit(f"git {' '.join(args)} 失败：{detail}")
    return result.stdout.strip()


def _branch() -> str:
    return _git("branch", "--show-current")


def _clean() -> bool:
    return _git("status", "--porcelain") == ""


def _version() -> tuple[int, int, int]:
    text = PYPROJECT.read_text(encoding="utf-8")
    match = _VERSION.search(text)
    if match is None:
        raise SystemExit('pyproject.toml 里没有 version = "x.y.z"')
    return int(match.group(1)), int(match.group(2)), int(match.group(3))


def _write_version(parts: tuple[int, int, int]) -> None:
    text = PYPROJECT.read_text(encoding="utf-8")
    new = _VERSION.sub(f'version = "{parts[0]}.{parts[1]}.{parts[2]}"', text, count=1)
    if new == text:
        raise SystemExit("版本号没有写进去")
    PYPROJECT.write_text(new, encoding="utf-8")


def _bump(kind: str, current: tuple[int, int, int]) -> tuple[int, int, int]:
    major, minor, patch = current
    if kind == "patch":
        return major, minor, patch + 1
    if kind == "minor":
        return major, minor + 1, 0
    if kind == "major":
        return major + 1, 0, 0
    raise SystemExit("版本级别只能是 patch、minor 或 major")


def _fmt(parts: tuple[int, int, int]) -> str:
    return f"{parts[0]}.{parts[1]}.{parts[2]}"


def _last_tag() -> str | None:
    try:
        return _git("describe", "--tags", "--abbrev=0", "--match", "v[0-9]*")
    except SystemExit as exc:
        if "fatal" in str(exc) or "没有" in str(exc) or "No names" in str(exc):
            return None
        if "cannot describe" in str(exc) or "No annotated" in str(exc):
            return None
        raise


def _commits_since(tag: str | None) -> list[tuple[str, str]]:
    revision = f"{tag}..HEAD" if tag else "HEAD"
    raw = _git("log", revision, "--reverse", "--format=%s")
    rows: list[tuple[str, str]] = []
    for line in raw.splitlines():
        subject = line.strip()
        if not subject or _RELEASE_SUBJECT.match(subject):
            continue
        match = _SUBJECT.match(subject)
        if match is None:
            rows.append(("other", subject))
            continue
        kind = match.group(1)
        title = match.group(2).strip()
        if kind == "perf":
            kind = "feat"
        elif kind not in {"feat", "fix", "docs"}:
            kind = "other"
        rows.append((kind, title))
    return rows


def _section(rows: list[tuple[str, str]], heading: str, day: str) -> str:
    lines = [f"## {heading} — {day}", ""]
    for key, label in _SECTIONS:
        items = [title for kind, title in rows if kind == key]
        if not items:
            continue
        lines.append(f"### {label}")
        lines.append("")
        lines.extend(f"- {title}" for title in items)
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def _render(heading: str) -> str:
    tag = _last_tag()
    rows = _commits_since(tag)
    day = datetime.now().astimezone().date().isoformat()
    if not rows:
        raise SystemExit(f"自 {tag or '仓库起点'} 以来没有可写入变更记录的提交")
    return _section(rows, heading, day)


def _origin() -> tuple[str, str]:
    url = _git("remote", "get-url", "origin")
    match = re.search(r"gitee\.com[:/]([^/]+)/([^/.]+?)(?:\.git)?$", url)
    if match is None:
        raise SystemExit(f"origin 不是 Gitee 地址：{url}")
    return match.group(1), match.group(2)


def _require_master() -> None:
    if _branch() != "master":
        raise SystemExit("只能在 master 上发布。先把 dev 快进合并进来，不要在 dev 上打 tag。")
    if not _clean():
        raise SystemExit("工作区不干净。提交或拿走改动后再发布。")


def _prepend_changelog(section: str) -> None:
    block = section.rstrip() + "\n"
    if not CHANGELOG.is_file():
        CHANGELOG.write_text("# 变更\n\n" + block, encoding="utf-8")
        return
    current = CHANGELOG.read_text(encoding="utf-8")
    header = "# 变更\n\n"
    if current.startswith(header):
        CHANGELOG.write_text(header + block + "\n" + current[len(header) :], encoding="utf-8")
        return
    CHANGELOG.write_text("# 变更\n\n" + block + "\n" + current, encoding="utf-8")


def _prepare(kind: str, *, dry_run: bool) -> None:
    if dry_run:
        nxt = _bump(kind, _version())
        print(_render(f"v{_fmt(nxt)}"))
        print(f"（试运行，不改版本，当前分支 {_branch() or 'detached'}）")
        return
    _require_master()
    nxt = _bump(kind, _version())
    label = _fmt(nxt)
    tag = f"v{label}"
    if _git("tag", "--list", tag):
        raise SystemExit(f"{tag} 已经存在")
    section = _render(tag)
    _write_version(nxt)
    _prepend_changelog(section)
    _git("add", "--", "pyproject.toml", "CHANGELOG.md")
    _git("commit", "-m", f"chore: 发布 {tag}")
    print(f"已在本地提交 {tag}。确认后执行：python scripts/release.py publish")


def _changelog_body(tag: str) -> str:
    text = CHANGELOG.read_text(encoding="utf-8") if CHANGELOG.is_file() else ""
    marker = f"## {tag} — "
    start = text.find(marker)
    if start < 0:
        raise SystemExit(f"CHANGELOG.md 里没有 {tag}")
    rest = text[start + len(marker) :]
    nxt = rest.find("\n## ")
    body = rest[:nxt] if nxt >= 0 else rest
    return f"## {tag} — {body}".strip() + "\n"


def _token() -> str:
    token = os.environ.get("GITEE_TOKEN", "").strip()
    if not token:
        raise SystemExit("没有 GITEE_TOKEN。已推上去的 tag 用 publish --release-only 补 Release。")
    return token


def _gitee_release(owner: str, repo: str, tag: str, body: str) -> None:
    token = _token()
    payload = json.dumps(
        {
            "access_token": token,
            "tag_name": tag,
            "name": tag,
            "body": body,
            "target_commitish": "master",
        }
    ).encode("utf-8")
    request = urllib.request.Request(
        f"https://gitee.com/api/v5/repos/{owner}/{repo}/releases",
        data=payload,
        headers={"Content-Type": "application/json", "User-Agent": "ai-memory-release"},
        method="POST",
    )
    try:
        # nosemgrep
        with urllib.request.urlopen(request, timeout=30) as response:
            raw = response.read(4096)
    except urllib.error.HTTPError as error:
        detail = error.read(500).decode("utf-8", "replace")
        raise SystemExit(f"Gitee Release 创建失败：HTTP {error.code} {detail}") from error
    except urllib.error.URLError as error:
        raise SystemExit(f"Gitee Release 连不上：{error.reason}") from error
    try:
        data = json.loads(raw.decode("utf-8"))
    except json.JSONDecodeError:
        data = {}
    url = data.get("html_url") or f"https://gitee.com/{owner}/{repo}/releases/tag/{tag}"
    print(url)


def _publish(*, release_only: bool, dry_run: bool) -> None:
    if dry_run:
        version = _fmt(_version())
        print(f"分支 {_branch() or 'detached'}，版本 v{version}，不推送")
        return
    _require_master()
    version = _fmt(_version())
    tag = f"v{version}"
    head = _git("log", "-1", "--format=%s")
    if head != f"chore: 发布 {tag}":
        raise SystemExit(f"HEAD 不是发布提交（现在是 {head}）。先 prepare。")
    body = _changelog_body(tag)
    owner, repo = _origin()
    _token()
    if release_only:
        _gitee_release(owner, repo, tag, body)
        return
    if _git("tag", "--list", tag):
        raise SystemExit(f"{tag} 已经存在。若只要补 Release，用 publish --release-only。")
    _git("tag", "-a", tag, "-F", "-", input_text=body)
    _git("push", "origin", "master")
    _git("push", "origin", tag)
    _gitee_release(owner, repo, tag, body)


def main() -> None:
    parser = argparse.ArgumentParser(description="从 master 发布一个版本")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("changelog", help="打印自上次 tag 以来的变更，不写文件")
    prepare = sub.add_parser("prepare", help="改版本号、写 CHANGELOG 并在本地提交")
    prepare.add_argument("level", choices=("patch", "minor", "major"))
    prepare.add_argument("--dry-run", action="store_true")
    publish = sub.add_parser("publish", help="打 tag、推送 master 和 tag，并创建 Gitee Release")
    publish.add_argument("--release-only", action="store_true")
    publish.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    if args.command == "changelog":
        print(_render("未发布"))
        return
    if args.command == "prepare":
        _prepare(args.level, dry_run=args.dry_run)
        return
    _publish(release_only=args.release_only, dry_run=args.dry_run)


if __name__ == "__main__":
    try:
        main()
    except BrokenPipeError:
        sys.exit(0)
