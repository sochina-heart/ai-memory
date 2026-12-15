"""Markdown fixtures shared by the parser and ingest tests.

The sample deliberately contains two headings with the same label: chunk keys
must number them consecutively instead of collapsing them into one section.
"""

from __future__ import annotations

SAMPLE = """# 安装指南

第一段介绍这个指南的用途。

## 安装

- 第一步：下载
- 第二步：运行

| 步骤 | 命令 |
| --- | --- |
| 1 | setup |
| 2 | run |

```bash
export AI_MEMORY_KEY=demo
```

## 安装

第二段同名标题下的内容，用于验证序号连续。

## 配置

配置段落。
"""

LONG_PROSE = "这是一段用于测试超长正文切分的普通段落。" * 250
LONG_CODE = "```text\n" + "x" * 4500 + "\n```\n"


def long_prose_document() -> str:
    return f"# 长文\n\n{LONG_PROSE}\n"


def long_code_document() -> str:
    return f"# 长代码\n\n{LONG_CODE}\n后文。\n"
