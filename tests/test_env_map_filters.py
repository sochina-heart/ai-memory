"""配置前缀页四项筛选：种类、页面字段、环境变量、当前来源的前端契约。"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture()
def page() -> str:
    return (ROOT / "web" / "src" / "pages" / "EnvMapPage.tsx").read_text(encoding="utf-8")


def _rows_block(page: str) -> str:
    start = page.index("const rows = useMemo(")
    end = page.index("const { start, pageSize, pager }", start)
    return page[start:end]


def test_four_filters_replace_single_filter_input(page: str) -> None:
    assert 'placeholder="筛选"' not in page
    assert page.count("<ClearableInput") == 3
    assert page.count("<Select") == 1
    assert set(re.findall(r'aria-label="([^"]+)"', page)) == {"种类", "页面字段", "环境变量"}
    assert 'ariaLabel="当前来源"' in page
    for name in ("kindQuery", "fieldQuery", "envQuery", "sourceQuery"):
        assert f"const [{name}, set" in page
    for label in ("种类", "页面字段", "环境变量", "当前来源"):
        assert label in page
    assert "loadEnvMap(token, controller.signal)" in page


def test_source_dropdown_options_and_labels(page: str) -> None:
    assert "profile: '配置档案'" in page
    assert "env: '环境变量'" in page
    assert "default: '代码默认'" in page
    options = page[page.index("options={[") : page.index("]}", page.index("options={["))]
    for value, label in (
        ("''", "全部"),
        ("'profile'", "配置档案"),
        ("'env'", "环境变量"),
        ("'default'", "代码默认"),
    ):
        assert f"{{ value: {value}, label: '{label}' }}" in options
    assert options.count("{ value:") == 4


def test_kind_filter_matches_kind_identifier_or_display_name(page: str) -> None:
    assert "if (!contains(`${kind.kind} ${kind.label}`, kindQuery)) continue" in _rows_block(page)


def test_field_filter_matches_name_label_and_group(page: str) -> None:
    assert (
        "if (!contains(`${field.name} ${field.label} ${field.group ?? ''}`, fieldQuery)) continue"
        in _rows_block(page)
    )


def test_env_filter_matches_only_env_name(page: str) -> None:
    guard = "if (!contains(field.env, envQuery)) continue"
    assert guard in _rows_block(page)
    assert "contains(field.env, envQuery)" not in page.replace(guard, "")


def test_all_filters_are_combined_with_and(page: str) -> None:
    block = _rows_block(page)
    guards = [
        "if (!contains(`${kind.kind} ${kind.label}`, kindQuery)) continue",
        "if (!contains(`${field.name} ${field.label} ${field.group ?? ''}`, fieldQuery)) continue",
        "if (!contains(field.env, envQuery)) continue",
        "if (sourceQuery && field.source !== sourceQuery) continue",
    ]
    assert all(guard in block for guard in guards)
    assert [block.index(guard) for guard in guards] == sorted(block.index(guard) for guard in guards)
    assert "found.push({ kindLabel: kind.label, field })" in block
    assert "||" not in block


def test_changing_any_filter_resets_pagination_to_first_page(page: str) -> None:
    assert (
        "resetKey: `${kindQuery}\\n${fieldQuery}\\n${envQuery}\\n${sourceQuery}`"
        in page
    )
    pager = (ROOT / "web" / "src" / "components" / "Pager.tsx").read_text(encoding="utf-8")
    assert "useEffect(() => {\n    setPage(1)\n  }, [resetKey])" in pager
