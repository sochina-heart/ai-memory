#!/usr/bin/env bash
# 清空本地开发环境测试数据（Qdrant dev-ai-memory-v4 + Neo4j graph）
# 安全：不删 collection 本身、不动 secrets.sqlite、不动 conf
# 使用：bash scripts/cleanup_test_data.sh [--garnet]
# 只想删「测试跑出来的行」而不是清空整个集合，用 scripts/purge_test_data.py

set -euo pipefail
cd "$(dirname "$0")/.."

CLEAN_GARNET=false
for a in "$@"; do [ "$a" = "--garnet" ] && CLEAN_GARNET=true; done

echo "==> 环境"
.venv/bin/python -c "
from app.secret_store import SecretStore, secrets_path, resolve_key
store = SecretStore.open(secrets_path(), resolve_key())
try:
    env = store.export_environ()
finally:
    store.close()
print(f\"  Qdrant collection: {env.get('AI_MEMORY_COLLECTION')}\")
print(f\"  Neo4j URI:         {env.get('AI_MEMORY_NEO4J_URI')}\")
print(f\"  Garnet URL:        {env.get('AI_MEMORY_GARNET_URL','(none)')[:40]}...\")
"

# ---------- Qdrant ----------
echo
echo "==> Qdrant: scroll + delete all points in dev collection"
.venv/bin/python <<'PY'
import os
import ssl

from app.secret_store import SecretStore, secrets_path, resolve_key
from qdrant_client import QdrantClient, models

store = SecretStore.open(secrets_path(), resolve_key())
try:
    env = store.export_environ()
finally:
    store.close()

coll = env["AI_MEMORY_COLLECTION"]
https = env.get("AI_MEMORY_QDRANT_HTTPS", "true").strip().lower() in {
    "1", "true", "yes", "on"
}
verify = True
if https:
    verify = ssl.create_default_context()
    ca = env.get("AI_MEMORY_QDRANT_CA", "").strip()
    if ca and os.path.isfile(ca):
        verify.load_verify_locations(cafile=ca)
client = QdrantClient(
    host=env["AI_MEMORY_QDRANT_HOST"],
    port=int(env["AI_MEMORY_QDRANT_PORT"]),
    prefer_grpc=False,
    api_key=env["AI_MEMORY_QDRANT_API_KEY"],
    https=https,
    verify=verify,
    check_compatibility=False,
)

info = client.get_collection(coll)
total = info.points_count
print(f"  目标集合: {coll}  points_count={total}")

if total == 0:
    print("  已空，跳过")
else:
    deleted = 0
    offset = None
    while True:
        points, next_offset = client.scroll(
            collection_name=coll, limit=1000, offset=offset,
            with_payload=False, with_vectors=False,
        )
        ids = [p.id for p in points]
        if ids:
            client.delete(
                collection_name=coll,
                points_selector=models.PointIdsList(points=ids),
            )
            deleted += len(ids)
            print(f"  删除 {len(ids)} 点 (累计 {deleted}/{total})")
        if next_offset is None or not ids:
            break
        offset = next_offset

info2 = client.get_collection(coll)
print(f"  清完后 points_count={info2.points_count}")
PY

# ---------- Neo4j ----------
echo
echo "==> Neo4j: DETACH DELETE all nodes"
.venv/bin/python <<'PY'
from app.secret_store import SecretStore, secrets_path, resolve_key
from neo4j import GraphDatabase, basic_auth

store = SecretStore.open(secrets_path(), resolve_key())
try:
    env = store.export_environ()
finally:
    store.close()

uri = env.get("AI_MEMORY_NEO4J_URI", "bolt+s://127.0.0.1:7687")
user = env.get("AI_MEMORY_NEO4J_USER", "neo4j")
pw   = env.get("AI_MEMORY_NEO4J_PASSWORD", "")

d = GraphDatabase.driver(uri, auth=basic_auth(user, pw))
d.verify_connectivity()
with d.session() as s:
    nodes = s.run("MATCH (n) RETURN count(n) AS c").single()["c"]
    rels  = s.run("MATCH ()-[r]->() RETURN count(r) AS c").single()["c"]
    print(f"  清前  nodes={nodes}  rels={rels}")
    if nodes == 0 and rels == 0:
        print("  已空，跳过")
    else:
        s.run("MATCH (n) DETACH DELETE n")
        nodes2 = s.run("MATCH (n) RETURN count(n) AS c").single()["c"]
        print(f"  DETACH DELETE 后  nodes={nodes2}")
d.close()
PY

# ---------- Garnet (可选) ----------
echo
if $CLEAN_GARNET; then
    echo "==> Garnet: FLUSHALL"
    if [ -z "${AI_MEMORY_GARNET_URL:-}" ]; then
        AI_MEMORY_GARNET_URL=$(cd "$(dirname "$0")/.." && .venv/bin/python -c "
from app.secret_store import SecretStore, secrets_path, resolve_key
s = SecretStore.open(secrets_path(), resolve_key())
print(s.export_environ().get('AI_MEMORY_GARNET_URL',''))
s.close()")
    fi
    if [ -z "$AI_MEMORY_GARNET_URL" ]; then
        echo "  无 Garnet URL，跳过"
    else
        export AI_MEMORY_GARNET_URL
        read -rp "  确认执行 FLUSHALL？(yes/no): " confirm
        if [ "$confirm" = "yes" ]; then
            .venv/bin/python <<'PY'
import os

import redis

r = redis.Redis.from_url(os.environ["AI_MEMORY_GARNET_URL"])
info = r.info("keyspace")
print("  清前 keys=" + str(info.get("db0", "?")))
r.flushall()
info2 = r.info("keyspace")
print("  清后 keys=" + str(info2.get("db0", "?")))
PY
        else
            echo "  取消"
        fi
    fi
else
    echo "==> Garnet: 跳过 (加 --garnet 可清理)"
fi

echo
echo "==> 完成"
