"""节点管理页契约：路由、只读列、筛选重置、默认每页 10 条与状态文案。"""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _source(name: str) -> str:
    return (ROOT / "web" / "src" / name).read_text(encoding="utf-8")


def test_route_and_app_render_named_node_page() -> None:
    route = _source("route.tsx")
    app = _source("App.tsx")

    assert "id: 'nodes'" in route
    assert "path: '/nodes'" in route
    assert "label: '节点管理'" in route
    assert "group: '运行监控'" in route
    assert "import { ClientNodesPage } from './pages/ClientNodesPage.tsx'" in app
    assert "{route === 'nodes' ? <ClientNodesPage /> : null}" in app


def test_api_and_types_expose_read_only_node_listing() -> None:
    api = _source("api.ts")
    types = _source("types.ts")

    assert "export function loadClientNodes(" in api
    assert "send(`/dashboard/client-nodes?${params}`" in api
    for field in (
        "node_id: string",
        "cli_version: string",
        "latest_version: string | null",
        "outdated: boolean | null",
        "last_seen_at: string",
        "expired: boolean",
    ):
        assert field in types


def test_page_has_filters_default_page_size_and_reset_to_first_page() -> None:
    page = _source("pages/ClientNodesPage.tsx")

    assert "const [pageSize, setPageSize] = useState(PAGE_SIZE_DEFAULT)" in page
    assert 'ariaLabel="机器 ID"' in page
    assert 'ariaLabel="版本状态"' in page
    assert 'ariaLabel="在线状态"' in page
    for label in ("仅落后", "仅最新", "仅在线", "仅已过期"):
        assert label in page
    assert "function changeFilter(" in page
    assert "function resetFilters()" in page
    assert "setPage(1)" in page
    assert "loadClientNodes(page, pageSize, filters, token, controller.signal)" in page
    assert "nodeDraft" in page and "filters.node" in page
    assert "node.outdated === null" in page
    assert "node.expired ? '已过期' : '在线'" in page


def test_page_distinguishes_loading_error_empty_and_filtered_empty() -> None:
    page = _source("pages/ClientNodesPage.tsx")

    assert '{error ? <Banner tone="bad" text={error} /> : null}' in page
    assert "'正在读取…'" in page
    assert "'读取失败。'" in page
    assert "没有符合筛选的节点。" in page
    assert "还没有节点上报" in page
    assert "CLI" in page and "升级" in page
    assert "setView(null)" in page


def test_page_shows_only_node_fields_not_credentials_or_config() -> None:
    page = _source("pages/ClientNodesPage.tsx")
    headers = ("机器 ID", "CLI 版本", "可下发版本", "版本状态", "最近上报时间", "在线状态")
    for header in headers:
        assert f"<th>{header}</th>" in page
    for forbidden in ("令牌", "证书", "config.json", "secret"):
        assert forbidden.lower() not in page.lower()
    for field in ("node.node_id", "node.cli_version", "node.latest_version", "node.last_seen_at"):
        assert field in page
