"""Container entrypoint: create the secret-store key once, then start the service.

The dashboard cannot save profiles until ``data/secrets.key`` exists. A first-run
container has only an empty data volume, so create the key here with the same
permissions and format as ``app.migrate_secrets._ensure_key``. The service itself
starts without LLM/embedding/Qdrant credentials; memory tools stay closed until
the dashboard has a profile selected.
"""

from __future__ import annotations

import os
import secrets

from app import secret_store


def ensure_key() -> None:
    if secret_store.resolve_key():
        return
    path = secret_store.key_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    token = secrets.token_urlsafe(32)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    try:
        descriptor = os.open(path, flags, 0o600)
    except FileExistsError:
        # Another process won the race; keep the existing key.
        return
    try:
        os.write(descriptor, token.encode() + b"\n")
    finally:
        os.close(descriptor)
    os.chmod(path, 0o600)
    print(f"container: generated {path}", flush=True)


def main() -> None:
    ensure_key()
    from app.ai_memory_mcp import main as serve

    serve()


if __name__ == "__main__":
    main()
