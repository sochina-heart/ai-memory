#!/usr/bin/env python3
"""补齐 secrets.sqlite 里缓存 / 队列的备选 profile。

初始化配置，仅用于页面查看和以后切换；garnet（缓存）和 nats（队列）
保持为默认，本脚本插入的 memory / redis / sqlite 全部为非默认。

用法：
    .venv/bin/python scripts/seed_cache_queue_profiles.py

说明：
- redis 行使用下面的 REDIS_URL 占位，需要时直接改这里再重跑。
- 运行前要求 garnet / nats 已处于选中状态，否则中止，避免新行被自动设为默认。
- secret 字段只能通过 SecretStore.save 写入（AEAD 密文），不要手写 SQL。
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.secret_store import SecretStore, resolve_key, secrets_path  # noqa: E402

REDIS_URL = "redis://127.0.0.1:6379"

# (kind, name, public, secret)
ROWS = (
    ("cache", "memory", {"backend": "memory"}, {}),
    ("cache", "redis", {"backend": "redis"}, {"url": REDIS_URL}),
    ("cache", "sqlite", {"backend": "sqlite"}, {}),
    ("queue", "memory", {"backend": "memory"}, {}),
    ("queue", "redis", {"backend": "redis"}, {"url": REDIS_URL}),
    ("queue", "sqlite", {"backend": "sqlite"}, {}),
)


def main() -> int:
    store = SecretStore.open(secrets_path(), resolve_key())
    try:
        for kind in ("cache", "queue"):
            if not any(row["selected"] for row in store.list_public(kind)):
                raise SystemExit(
                    f"{kind} 当前没有选中项；请先确保 garnet/nats 已选中，"
                    "否则新插入的行会被自动设为默认"
                )

        for kind, name, public, secret in ROWS:
            store.save(kind, name, public, secret, select=False)
            print(f"inserted {kind}/{name} (unselected)")

        print("\n== 当前 profile ==")
        for kind in ("cache", "queue"):
            for row in store.list_public(kind):
                mark = "*" if row["selected"] else " "
                print(f"  [{kind}] {mark} {row['name']:<8} {row['public']}")
        return 0
    finally:
        store.close()


if __name__ == "__main__":
    raise SystemExit(main())
