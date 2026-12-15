#!/usr/bin/env python3
"""写入一条选中的文档解析 profile。

策略固定为 heading。文档目录由参数传入，必须是已存在的绝对路径。
仓库里不写死某台机器的目录。

用法：
    .venv/bin/python scripts/seed_doc_parser_profile.py /absolute/doc/dir
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.document_parser import validate_doc_dir  # noqa: E402
from app.secret_store import SecretStore, resolve_key, secrets_path  # noqa: E402


def main() -> int:
    if len(sys.argv) != 2:
        raise SystemExit("用法: scripts/seed_doc_parser_profile.py /absolute/doc/dir")
    directory = str(validate_doc_dir(sys.argv[1]))
    store = SecretStore.open(secrets_path(), resolve_key())
    try:
        store.save(
            "parser",
            "default",
            {"strategy": "heading", "doc_dir": directory},
            {},
            select=True,
        )
        print(f"selected parser/default strategy=heading doc_dir={directory}")
        return 0
    finally:
        store.close()


if __name__ == "__main__":
    raise SystemExit(main())
