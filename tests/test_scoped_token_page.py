"""应用配置页分权限令牌：窗口契约、接口封装和管理接口的权限边界。"""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path

import pytest

from app import access_tokens, dashboard
from app import ai_memory_runtime as rt
from app.activity import ActivityLog

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def isolated(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    monkeypatch.setattr(rt, "BACKUP_HISTORY_DB", tmp_path / "history.sqlite")
    monkeypatch.setenv("AI_MEMORY_SECRETS_PATH", str(tmp_path / "secrets.sqlite"))
    monkeypatch.setenv("AI_MEMORY_SECRETS_KEY_FILE", str(tmp_path / "secrets.key"))
    monkeypatch.setenv("AI_MEMORY_SECRETS_OVERLAY", "1")
    monkeypatch.delenv("AI_MEMORY_SECRETS_KEY", raising=False)
    access_tokens.clear_grant()
    yield
    access_tokens.clear_grant()


def _source(name: str) -> str:
    return (ROOT / "web" / "src" / name).read_text(encoding="utf-8")


def _block(text: str, start: str, end: str) -> str:
    begin = text.index(start)
    return text[begin : text.index(end, begin)]


def test_config_page_lists_scoped_tokens_as_one_row_and_opens_panel() -> None:
    page = _source("pages/ConfigPage.tsx")

    assert "访问令牌" in _source("../../app/secret_store.py")
    assert page.count("<td>分权限令牌</td>") == 2
    for row in page.split("<td>分权限令牌</td>")[1:]:
        assert "setOpenTokens(true)" in row[:400]
        assert "查看" in row[:400]
    panel_render = _block(page, "{openTokens ? (", "</div>\n  )")
    assert "<ScopedTokensPanel" in panel_render
    assert "loadScopedTokens" in panel_render
    assert "scopedTokens.map" not in page
    assert "loadScopedTokens(token, controller.signal)" in page


def test_panel_modal_contains_issue_refresh_empty_list_and_chinese_labels() -> None:
    panel = _source("components/ScopedTokensPanel.tsx")
    page = _source("pages/ConfigPage.tsx")

    assert '<Modal\n        title="分权限令牌"' in panel
    assert "还没有分权限令牌。" in panel
    assert "签发" in panel and "刷新" in panel
    for text in ("/dashboard/tokens", "/dashboard/config", "/api/"):
        assert text not in panel
        assert text not in page
    assert "read: '只读'" in panel and "write: '可写'" in panel
    assert "all: '全部'" in panel
    assert "project: '某个项目'" in panel
    assert "global: '仅全局'" in panel
    assert "ROLE_LABEL[row.role]" in panel and "scopeText(row)" in panel


def test_create_dialog_fields_and_conditional_project_input() -> None:
    panel = _source("components/ScopedTokensPanel.tsx")
    dialog = _block(panel, '<Modal\n          title="签发分权限令牌"', "{rotating ? (")

    for text in (
        "到期（可留空）",
        "备注（可留空）",
        'ariaLabel="权限"',
        'ariaLabel="范围"',
        "{ value: 'read', label: '只读' }",
        "{ value: 'write', label: '可写' }",
        "{ value: 'all', label: '全部' }",
        "{ value: 'project', label: '某个项目' }",
        "{ value: 'global', label: '仅全局' }",
        'type="datetime-local"',
    ):
        assert text in dialog
    assert "{draft.scope === 'project' ? (" in dialog
    assert "<ProjectField" in dialog
    assert dialog.index("{draft.scope === 'project' ? (") < dialog.index("<ProjectField")
    assert dialog.index('ariaLabel="权限"') < dialog.index('ariaLabel="范围"')
    assert dialog.index("<ProjectField") < dialog.index("到期（可留空）")
    assert dialog.index("到期（可留空）") < dialog.index("备注（可留空）")


def test_issued_plaintext_shown_once_with_copy_and_absent_from_rows() -> None:
    panel = _source("components/ScopedTokensPanel.tsx")
    issued = _block(panel, "{issued ? (", "{revoking ? (")
    rows = _block(panel, "rows.map((row) => {", "</table>")

    assert '<Modal\n          title="请立即复制令牌"' in issued
    assert '<p className="pre mono">{issued.token}</p>' in issued
    assert '<CopyButton text={issued.token} label="复制令牌" />' in issued
    assert "onClose={() => setIssued(null)}" in issued
    assert "已保存" in issued
    assert "setIssued(next)" in panel
    assert "已签发。明文只显示这一次。" in panel
    assert "已轮换。新令牌明文只显示这一次。" in panel
    assert "issued.token" not in rows
    assert "issued" not in rows


def test_row_actions_follow_active_grace_and_revoked_states() -> None:
    panel = _source("components/ScopedTokensPanel.tsx")

    assert "function canRotate(row: ScopedToken): boolean {\n  return !row.revoked_at\n}" in panel
    assert (
        "function canRevoke(row: ScopedToken): boolean {\n"
        "  return !row.revoked_at || stillOpen(row.grace_until)\n"
        "}" in panel
    )
    assert "if (stillOpen(row.grace_until)) return { text: '宽限中', tone: 'warning' }" in panel
    assert "return { text: '已撤销', tone: 'danger' }" in panel
    assert "{canRevoke(row) ? (" in panel
    assert "{canRotate(row) ? (" in panel
    assert "马上失效" in panel
    assert "<ConfirmDialog" in panel


def test_api_exposes_list_create_rotate_and_revoke() -> None:
    api = _source("api.ts")

    assert "export function loadScopedTokens(" in api
    assert "send('/dashboard/tokens', { token, signal, timeoutMs: 20_000 })" in api
    assert "export function createScopedToken(" in api
    assert "send('/dashboard/tokens', { method: 'POST', body, token, timeoutMs: 20_000 })" in api
    assert "export function rotateScopedToken(" in api
    assert "send('/dashboard/tokens/rotate', {" in api
    assert "export function revokeScopedToken(" in api
    assert "send('/dashboard/tokens/revoke', {" in api


def test_settings_search_includes_token_keywords() -> None:
    route = _source("route.tsx")
    assert "令牌" in route and "分权限" in route


def test_scoped_token_forbidden_on_management_routes_and_admin_can_list(
    tmp_path: Path,
) -> None:
    created = access_tokens.memory_token_create(role="read", scope="all")
    assert created["ok"] is True
    token_id = created["id"]
    assert access_tokens.accept_credential(created["token"].encode("utf-8")) is True

    journal = ActivityLog(tmp_path, enabled=False)
    status, payload = dashboard.handle("GET", "/dashboard/tokens", {}, None, journal=journal)
    assert status == 403 and payload == {"ok": False, "error": "forbidden"}
    for method, path, body in (
        ("POST", "/dashboard/tokens", {"role": "read", "scope": "all"}),
        ("POST", "/dashboard/tokens/rotate", {"token_id": token_id}),
        ("POST", "/dashboard/tokens/revoke", {"token_id": token_id}),
    ):
        status, denied = dashboard.handle(method, path, {}, body, journal=journal)
        assert status == 403 and denied["error"] == "forbidden"

    access_tokens.adopt_admin()
    status, listed = dashboard.handle("GET", "/dashboard/tokens", {}, None, journal=journal)
    assert status == 200 and listed["ok"] is True and listed["count"] == 1
    assert [item["id"] for item in listed["tokens"]] == [token_id]
    assert created["token"] not in json.dumps(listed, ensure_ascii=False)
