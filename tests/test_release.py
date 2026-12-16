"""自动发布脚本：分支保护、变更分组、版本与发布流程。

在临时 git 仓库里跑 scripts/release.py，不碰真实 origin，也不发网络请求。
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("release_script", ROOT / "scripts" / "release.py")
assert _spec and _spec.loader
release = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(release)


def _git(cwd: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args], cwd=cwd, text=True, capture_output=True, check=False
    )
    assert result.returncode == 0, result.stderr or result.stdout
    return result.stdout.strip()


def _write_repo(tmp_path: Path, *, version: str = "0.0.1") -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "master")
    _git(repo, "config", "user.email", "test@example.test")
    _git(repo, "config", "user.name", "Test")
    (repo / "pyproject.toml").write_text(
        f'[project]\nname = "ai-memory"\nversion = "{version}"\n', encoding="utf-8"
    )
    (repo / "CHANGELOG.md").write_text(
        "# 变更\n\n## v0.0.1 — 2026-12-15\n\n### 功能\n\n- 初始版本\n",
        encoding="utf-8",
    )
    _git(repo, "add", "pyproject.toml", "CHANGELOG.md")
    _git(repo, "commit", "-m", "chore: 初始化")
    _git(repo, "tag", "-a", "v0.0.1", "-m", "release 0.0.1")
    _git(repo, "remote", "add", "origin", "https://gitee.com/owner/repo.git")
    return repo


@pytest.fixture()
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = _write_repo(tmp_path)
    monkeypatch.setattr(release, "ROOT", path)
    monkeypatch.setattr(release, "PYPROJECT", path / "pyproject.toml")
    monkeypatch.setattr(release, "CHANGELOG", path / "CHANGELOG.md")
    return path


def _commit(repo: Path, message: str, file_name: str = "notes.txt") -> None:
    path = repo / file_name
    existing = path.read_text(encoding="utf-8") if path.exists() else ""
    path.write_text(existing + message + "\n", encoding="utf-8")
    _git(repo, "add", file_name)
    _git(repo, "commit", "-m", message)


def _run_main(monkeypatch: pytest.MonkeyPatch, *argv: str) -> None:
    monkeypatch.setattr("sys.argv", ["release.py", *argv])
    release.main()


def _pushes(monkeypatch: pytest.MonkeyPatch, repo: Path, calls: list[tuple[str, ...]]) -> None:
    original = release._git

    def recording(*args: str, input_text: str | None = None) -> str:
        if args and args[0] == "push":
            calls.append(args)
            return ""
        return original(*args, input_text=input_text)

    monkeypatch.setattr(release, "_git", recording)


def test_changelog_and_prepare_dry_run_only_print_and_keep_files(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _git(repo, "checkout", "-b", "dev")
    _commit(repo, "feat: 新功能")
    before_version = (repo / "pyproject.toml").read_text(encoding="utf-8")
    before_changelog = (repo / "CHANGELOG.md").read_text(encoding="utf-8")
    head = _git(repo, "rev-parse", "HEAD")

    _run_main(monkeypatch, "changelog")
    out = capsys.readouterr().out
    assert "新功能" in out
    assert (repo / "pyproject.toml").read_text(encoding="utf-8") == before_version
    assert (repo / "CHANGELOG.md").read_text(encoding="utf-8") == before_changelog
    assert _git(repo, "rev-parse", "HEAD") == head

    _run_main(monkeypatch, "prepare", "patch", "--dry-run")
    out = capsys.readouterr().out
    assert "0.0.2" in out and "试运行" in out

    assert (repo / "pyproject.toml").read_text(encoding="utf-8") == before_version
    assert (repo / "CHANGELOG.md").read_text(encoding="utf-8") == before_changelog
    assert _git(repo, "rev-parse", "HEAD") == head


def test_changelog_groups_commits_and_skips_release_subjects(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _commit(repo, "feat: 新功能")
    _commit(repo, "fix: 修问题")
    _commit(repo, "docs: 写文档")
    _commit(repo, "perf: 提速")
    _commit(repo, "chore: 发布 v0.0.2")
    _commit(repo, "update misc")

    _run_main(monkeypatch, "changelog")
    out = capsys.readouterr().out
    assert "### 功能" in out
    assert "- 新功能" in out and "- 提速" in out
    assert "### 修复" in out and "- 修问题" in out
    assert "### 文档" in out and "- 写文档" in out
    assert "### 其他" in out and "- update misc" in out
    assert "chore: 发布 v0.0.2" not in out


@pytest.mark.parametrize(
    ("level", "expected"),
    [("patch", "0.0.2"), ("minor", "0.1.0"), ("major", "1.0.0")],
)
def test_prepare_bumps_version_and_prepends_changelog_section(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    level: str,
    expected: str,
) -> None:
    repo = _write_repo(tmp_path)
    monkeypatch.setattr(release, "ROOT", repo)
    monkeypatch.setattr(release, "PYPROJECT", repo / "pyproject.toml")
    monkeypatch.setattr(release, "CHANGELOG", repo / "CHANGELOG.md")
    _commit(repo, "feat: 值得发布")

    _run_main(monkeypatch, "prepare", level)

    assert f'version = "{expected}"' in (repo / "pyproject.toml").read_text(encoding="utf-8")
    changelog = (repo / "CHANGELOG.md").read_text(encoding="utf-8")
    assert changelog.startswith("# 变更\n\n## v" + expected + " — ")
    assert "## v0.0.1" in changelog
    assert _git(repo, "log", "-1", "--format=%s") == f"chore: 发布 v{expected}"


def test_prepare_refuses_without_new_commits_or_when_tag_exists(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with pytest.raises(SystemExit):
        _run_main(monkeypatch, "prepare", "patch")
    assert 'version = "0.0.1"' in (repo / "pyproject.toml").read_text(encoding="utf-8")

    _commit(repo, "feat: 值得发布")
    _git(repo, "tag", "-a", "v0.0.2", "-m", "already")
    with pytest.raises(SystemExit):
        _run_main(monkeypatch, "prepare", "patch")
    assert 'version = "0.0.1"' in (repo / "pyproject.toml").read_text(encoding="utf-8")


def test_prepare_and_publish_refuse_wrong_branch_or_dirty_tree(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _commit(repo, "feat: 值得发布")
    _git(repo, "checkout", "-b", "dev")
    with pytest.raises(SystemExit):
        _run_main(monkeypatch, "prepare", "patch")
    with pytest.raises(SystemExit):
        _run_main(monkeypatch, "publish")
    assert _git(repo, "tag", "--list", "v0.0.2") == ""

    _git(repo, "checkout", "master")
    (repo / "dirty.txt").write_text("dirty", encoding="utf-8")
    with pytest.raises(SystemExit):
        _run_main(monkeypatch, "prepare", "patch")
    with pytest.raises(SystemExit):
        _run_main(monkeypatch, "publish")
    assert _git(repo, "tag", "--list", "v0.0.2") == ""


def test_publish_requires_release_commit_and_changelog_section(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _commit(repo, "feat: 值得发布")
    with pytest.raises(SystemExit):
        _run_main(monkeypatch, "publish")

    (repo / "pyproject.toml").write_text(
        '[project]\nname = "ai-memory"\nversion = "0.0.2"\n', encoding="utf-8"
    )
    _git(repo, "add", "pyproject.toml")
    _git(repo, "commit", "-m", "chore: 发布 v0.0.2")
    with pytest.raises(SystemExit):
        _run_main(monkeypatch, "publish")
    assert _git(repo, "tag", "--list", "v0.0.2") == ""


def test_publish_tags_pushes_without_force_and_calls_gitee_release(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _commit(repo, "feat: 值得发布")
    _run_main(monkeypatch, "prepare", "patch")
    pushes: list[tuple[str, ...]] = []
    _pushes(monkeypatch, repo, pushes)
    releases: list[tuple[str, str, str, str]] = []
    monkeypatch.setattr(
        release, "_gitee_release", lambda owner, repo_name, tag, body: releases.append(
            (owner, repo_name, tag, body)
        )
    )
    monkeypatch.setenv("GITEE_TOKEN", "top-secret-token")

    _run_main(monkeypatch, "publish")

    assert _git(repo, "cat-file", "-t", "v0.0.2") == "tag"
    assert pushes == [("push", "origin", "master"), ("push", "origin", "v0.0.2")]
    assert all("--force" not in part for push in pushes for part in push)
    assert len(releases) == 1
    owner, repo_name, tag, body = releases[0]
    assert (owner, repo_name, tag) == ("owner", "repo", "v0.0.2")
    assert "## v0.0.2" in body and "值得发布" in body
    assert "top-secret-token" not in body


def test_publish_without_gitee_token_exits_before_tag_and_push(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _commit(repo, "feat: 值得发布")
    _run_main(monkeypatch, "prepare", "patch")
    pushes: list[tuple[str, ...]] = []
    _pushes(monkeypatch, repo, pushes)
    monkeypatch.delenv("GITEE_TOKEN", raising=False)

    with pytest.raises(SystemExit):
        _run_main(monkeypatch, "publish")

    assert _git(repo, "tag", "--list", "v0.0.2") == ""
    assert pushes == []


def test_gitee_release_payload_and_failure_then_release_only(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _commit(repo, "feat: 值得发布")
    _run_main(monkeypatch, "prepare", "patch")
    pushes: list[tuple[str, ...]] = []
    _pushes(monkeypatch, repo, pushes)
    monkeypatch.setenv("GITEE_TOKEN", "secret-token-value")

    captured: list[dict[str, Any]] = []

    class Response:
        def __enter__(self) -> Response:
            return self

        def __exit__(self, *args: object) -> None:
            del args

        def read(self, size: int = -1) -> bytes:
            del size
            return b'{"html_url":"https://gitee.com/owner/repo/releases/tag/v0.0.2"}'

    def fake_urlopen(request: Any, timeout: float = 0) -> Response:
        captured.append(
            {
                "url": request.full_url,
                "payload": json.loads(request.data.decode("utf-8")),
                "timeout": timeout,
            }
        )
        return Response()

    monkeypatch.setattr(release.urllib.request, "urlopen", fake_urlopen)
    _run_main(monkeypatch, "publish")

    assert _git(repo, "tag", "--list", "v0.0.2") == "v0.0.2"
    assert captured and captured[0]["url"].endswith("/repos/owner/repo/releases")
    payload = captured[0]["payload"]
    assert payload["tag_name"] == "v0.0.2"
    assert payload["name"] == "v0.0.2"
    assert payload["target_commitish"] == "master"
    assert "## v0.0.2" in payload["body"]
    assert payload["access_token"] == "secret-token-value"

    # 接口失败后 tag 留着；release-only 只补 Release，不再推一次。
    pushes.clear()
    calls: list[tuple[str, str, str, str]] = []
    monkeypatch.setattr(
        release, "_gitee_release", lambda owner, name, tag, body: calls.append(
            (owner, name, tag, body)
        )
    )
    _run_main(monkeypatch, "publish", "--release-only")
    assert calls and calls[0][2] == "v0.0.2"
    assert pushes == []


def test_gitee_failure_leaves_tag_and_release_only_retries_release(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _commit(repo, "feat: 值得发布")
    _run_main(monkeypatch, "prepare", "patch")
    pushes: list[tuple[str, ...]] = []
    _pushes(monkeypatch, repo, pushes)
    monkeypatch.setenv("GITEE_TOKEN", "token")
    monkeypatch.setattr(
        release,
        "_gitee_release",
        lambda owner, name, tag, body: (_ for _ in ()).throw(SystemExit("api failed")),
    )
    with pytest.raises(SystemExit):
        _run_main(monkeypatch, "publish")
    assert _git(repo, "tag", "--list", "v0.0.2") == "v0.0.2"
    assert len(pushes) == 2

    pushes.clear()
    called: list[tuple[str, str, str, str]] = []
    monkeypatch.setattr(
        release,
        "_gitee_release",
        lambda owner, name, tag, body: called.append((owner, name, tag, body)),
    )
    _run_main(monkeypatch, "publish", "--release-only")
    assert [item[2] for item in called] == ["v0.0.2"]
    assert pushes == []


def test_release_token_never_appears_in_error_output(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _commit(repo, "feat: 值得发布")
    _run_main(monkeypatch, "prepare", "patch")
    pushes: list[tuple[str, ...]] = []
    _pushes(monkeypatch, repo, pushes)
    monkeypatch.setenv("GITEE_TOKEN", "very-secret-token")

    import urllib.error

    def broken(request: Any, timeout: float = 0) -> None:
        del request, timeout
        raise urllib.error.URLError("dns failed")

    monkeypatch.setattr(release.urllib.request, "urlopen", broken)
    with pytest.raises(SystemExit) as exc:
        _run_main(monkeypatch, "publish")

    out = capsys.readouterr()
    assert "very-secret-token" not in str(exc.value)
    assert "very-secret-token" not in out.out + out.err


@pytest.mark.parametrize(
    "url",
    [
        "https://github.com/owner/repo.git",
        "git@gitlab.com:owner/repo.git",
        "https://gitee.com/onlyone",
        "https://gitee.com/owner/repo/extra",
    ],
)
def test_release_rejects_non_gitee_or_malformed_origin(
    repo: Path, monkeypatch: pytest.MonkeyPatch, url: str
) -> None:
    _git(repo, "remote", "set-url", "origin", url)
    _commit(repo, "feat: 值得发布")
    _run_main(monkeypatch, "prepare", "patch")
    pushes: list[tuple[str, ...]] = []
    _pushes(monkeypatch, repo, pushes)
    monkeypatch.setenv("GITEE_TOKEN", "secret")

    with pytest.raises(SystemExit):
        _run_main(monkeypatch, "publish")
    assert _git(repo, "tag", "--list", "v0.0.2") == ""
    assert pushes == []
