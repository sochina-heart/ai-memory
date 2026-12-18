"""模型页的「测评造题」开关与列表徽标契约（沿用页面源码断言的写法）。"""

from __future__ import annotations

from pathlib import Path


def test_models_page_contract_for_eval_generate() -> None:
    root = Path(__file__).resolve().parents[1]
    page = (root / "web" / "src" / "pages" / "ModelsPage.tsx").read_text(encoding="utf-8")

    # 开关只在语言模型上出现，嵌入和重排没有这一项。
    assert "{kind.kind === 'llm' ? (" in page
    assert 'label="测评造题"' in page
    assert "checked={forEval}" in page
    assert "onSubmit(kind, draft, asDefault, kind.kind === 'llm' && forEval)" in page

    # 只有勾选时才把字段写进公开配置，由后端做唯一性和进程环境隔离。
    assert "if (kind.kind === 'llm' && forEval) publicFields.eval_generate = true" in page

    # 列表里勾中的语言模型显示「造题」，嵌入和重排显示破折号。
    assert "{ key: 'eval', label: '测评造题' }," in page
    assert "row.kind.kind === 'llm' && row.profile.public.eval_generate === true" in page
    assert '<span className="eval-badge">造题</span>' in page
    assert '<span className="muted-cell">—</span>' in page
