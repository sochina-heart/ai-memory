#!/usr/bin/env bash
# Online Graphiti Neo4j backup for the VPS Community instance.
# Community dump cannot run against a mounted database, so this copies the
# live store, checks the copy, and dumps the copy. The live service on 7688
# is never stopped. Restore drills load into a separate directory and ports.
#
#   ./scripts/backup-graphiti.sh backup
#   ./scripts/backup-graphiti.sh drill [/opt/graphiti-backups/<stamp>/neo4j.dump]
#   ./scripts/backup-graphiti.sh latest
#
# Does not install cron. Does not delete the 2026-12-06 / 2026-12-13 tarballs.
# Does not restore onto /opt/neo4j-graphiti.

set -euo pipefail

LIVE_HOME="${GRAPHITI_HOME:-/opt/neo4j-graphiti}"
LIVE_DATA="${GRAPHITI_DATA:-$LIVE_HOME/data}"
BACKUP_ROOT="${GRAPHITI_BACKUP_ROOT:-/opt/graphiti-backups}"
WORK_ROOT="${GRAPHITI_BACKUP_WORK:-/opt/graphiti-backup-work}"
DRILL_HOME="${GRAPHITI_DRILL_HOME:-/opt/neo4j-graphiti-drill}"
KEEP="${GRAPHITI_BACKUP_KEEP:-5}"
MAX_BYTES="${GRAPHITI_BACKUP_MAX_BYTES:-8589934592}"
LIVE_BOLT_PORT=7688
DRILL_BOLT_PORT="${GRAPHITI_DRILL_BOLT_PORT:-17688}"
DRILL_HTTP_PORT="${GRAPHITI_DRILL_HTTP_PORT:-17475}"
RECOVER_BOLT_PORT="${GRAPHITI_RECOVER_BOLT_PORT:-27688}"
RECOVER_HTTP_PORT="${GRAPHITI_RECOVER_HTTP_PORT:-27475}"
RESTORE_HOME="${GRAPHITI_RESTORE_HOME:-/opt/neo4j-graphiti-restore}"
RESTORE_BOLT_PORT="${GRAPHITI_RESTORE_BOLT_PORT:-37688}"
RESTORE_HTTP_PORT="${GRAPHITI_RESTORE_HTTP_PORT:-37475}"
OLD_ARCHIVES=(
  /opt/neo4j-data-backup-20261206-090250.tar.gz
  /opt/neo4j-data-backup-20261213.tar.gz
)

die() {
  echo "$*" >&2
  exit 1
}

need_root() {
  [[ "$(id -u)" -eq 0 ]] || die "需要 root，在 VPS 上运行"
}

live_up() {
  ss -lnt | grep -q ":${LIVE_BOLT_PORT} "
}

assert_live() {
  live_up || die "线上 Bolt ${LIVE_BOLT_PORT} 未在听"
}

assert_not_live_target() {
  local path="$1"
  case "$path" in
    "$LIVE_HOME"|"$LIVE_HOME"/*|"$LIVE_DATA"|"$LIVE_DATA"/*)
      die "拒绝写到线上目录 $path"
      ;;
  esac
}

admin() {
  NEO4J_HOME="$WORK_ROOT/home" NEO4J_CONF="$WORK_ROOT/home/conf" \
    "$LIVE_HOME/bin/neo4j-admin" "$@"
}

set_conf() {
  local file="$1"
  local key="$2"
  local value="$3"
  local escaped
  escaped="$(printf '%s' "$value" | sed 's/[&|]/\\&/g')"
  if grep -q "^${key}=" "$file"; then
    sed -i "s|^${key}=.*|${key}=${escaped}|" "$file"
  else
    printf '%s=%s\n' "$key" "$value" >>"$file"
  fi
}

link_home_item() {
  local name="$1"
  if [[ -e "$LIVE_HOME/$name" && ! -e "$WORK_ROOT/home/$name" ]]; then
    ln -s "$LIVE_HOME/$name" "$WORK_ROOT/home/$name"
  fi
}

prepare_work_home() {
  assert_not_live_target "$WORK_ROOT"
  stop_recover
  rm -rf "$WORK_ROOT"
  mkdir -p "$WORK_ROOT/home/conf" "$WORK_ROOT/data" "$WORK_ROOT/logs" "$WORK_ROOT/run"
  cp -a "$LIVE_HOME/conf/." "$WORK_ROOT/home/conf/"
  link_home_item bin
  link_home_item lib
  link_home_item plugins
  link_home_item products
  set_conf "$WORK_ROOT/home/conf/neo4j.conf" server.directories.data "$WORK_ROOT/data"
  set_conf "$WORK_ROOT/home/conf/neo4j.conf" server.directories.logs "$WORK_ROOT/logs"
  set_conf "$WORK_ROOT/home/conf/neo4j.conf" server.directories.run "$WORK_ROOT/run"
  set_conf "$WORK_ROOT/home/conf/neo4j.conf" server.bolt.enabled false
  set_conf "$WORK_ROOT/home/conf/neo4j.conf" server.http.enabled false
}

copy_tree() {
  local src="$1"
  local dest="$2"
  mkdir -p "$dest"
  cp -a "$src"/. "$dest"/
}

copy_live_store() {
  assert_live
  rm -rf "$WORK_ROOT/data"
  mkdir -p "$WORK_ROOT/data"
  # Lock files belong to the live process; the copy must not carry them.
  copy_tree "$LIVE_DATA" "$WORK_ROOT/data"
  rm -f "$WORK_ROOT/data/store_lock" \
    "$WORK_ROOT/data/databases/store_lock" \
    "$WORK_ROOT/data/databases/neo4j/database_lock"
  assert_live
}

work_neo4j() {
  if id neo4j >/dev/null 2>&1 && [[ "$(id -u)" -eq 0 ]]; then
    chown -R neo4j:neo4j "$WORK_ROOT"
    runuser -u neo4j -- env NEO4J_HOME="$WORK_ROOT/home" NEO4J_CONF="$WORK_ROOT/home/conf" \
      "$WORK_ROOT/home/bin/neo4j" "$@"
  else
    NEO4J_HOME="$WORK_ROOT/home" NEO4J_CONF="$WORK_ROOT/home/conf" \
      "$WORK_ROOT/home/bin/neo4j" "$@"
  fi
}

stop_recover() {
  if [[ -x "$WORK_ROOT/home/bin/neo4j" ]]; then
    work_neo4j stop || true
  fi
}

recover_copy() {
  # A hot copy keeps an active logical log. Neo4j will not check or dump it
  # until the copy has been started and shut down cleanly.
  local conf="$WORK_ROOT/home/conf/neo4j.conf"
  set_conf "$conf" server.memory.heap.initial_size 256m
  set_conf "$conf" server.memory.heap.max_size 512m
  set_conf "$conf" server.memory.pagecache.size 256m
  set_conf "$conf" server.bolt.enabled true
  set_conf "$conf" server.bolt.listen_address ":${RECOVER_BOLT_PORT}"
  set_conf "$conf" server.bolt.advertised_address "127.0.0.1:${RECOVER_BOLT_PORT}"
  set_conf "$conf" server.http.enabled true
  set_conf "$conf" server.http.listen_address ":${RECOVER_HTTP_PORT}"
  set_conf "$conf" server.http.advertised_address "127.0.0.1:${RECOVER_HTTP_PORT}"
  set_conf "$conf" server.https.enabled false
  stop_recover
  work_neo4j start
  local i
  for i in $(seq 1 90); do
    if ss -lnt | grep -q ":${RECOVER_BOLT_PORT} "; then
      break
    fi
    sleep 1
  done
  ss -lnt | grep -q ":${RECOVER_BOLT_PORT} " || die "副本恢复实例没有在 ${RECOVER_BOLT_PORT} 起来"
  work_neo4j stop
  ss -lnt | grep -q ":${RECOVER_BOLT_PORT} " && die "副本恢复实例没有停掉"
  assert_live
}

check_and_dump() {
  local dest="$1"
  admin database check neo4j
  admin database dump neo4j --to-path="$dest" --overwrite-destination=true
}

prune() {
  mkdir -p "$BACKUP_ROOT"
  mapfile -t stamps < <(find "$BACKUP_ROOT" -mindepth 1 -maxdepth 1 -type d -name '20*' | sort)
  local count="${#stamps[@]}"
  while (( count > KEEP )); do
    rm -rf "${stamps[0]}"
    stamps=("${stamps[@]:1}")
    count="${#stamps[@]}"
  done
  local total
  total="$(du -sb "$BACKUP_ROOT" | awk '{print $1}')"
  while (( total > MAX_BYTES )) && (( ${#stamps[@]} > 1 )); do
    rm -rf "${stamps[0]}"
    stamps=("${stamps[@]:1}")
    total="$(du -sb "$BACKUP_ROOT" | awk '{print $1}')"
  done
}

cmd_backup() {
  need_root
  assert_live
  [[ -d "$LIVE_DATA/databases/neo4j" ]] || die "找不到 $LIVE_DATA/databases/neo4j"
  local stamp dest
  stamp="$(date +%Y%m%d-%H%M%S)"
  dest="$BACKUP_ROOT/$stamp"
  mkdir -p "$dest"
  prepare_work_home
  copy_live_store
  recover_copy
  if ! check_and_dump "$dest"; then
    echo "第一次副本校验失败，再拷一次" >&2
    prepare_work_home
    copy_live_store
    recover_copy
    check_and_dump "$dest"
  fi
  [[ -f "$dest/neo4j.dump" ]] || die "没有写出 $dest/neo4j.dump"
  {
    echo "stamp=$stamp"
    echo "created_at=$(date --iso-8601=seconds)"
    echo "dump=$dest/neo4j.dump"
    echo "bytes=$(stat -c %s "$dest/neo4j.dump")"
    echo "live_home=$LIVE_HOME"
    echo "live_bolt=$LIVE_BOLT_PORT"
  } >"$dest/MANIFEST"
  prune
  assert_live
  echo "备份完成 $dest/neo4j.dump ($(stat -c %s "$dest/neo4j.dump") bytes)"
  echo "线上 ${LIVE_BOLT_PORT} 仍在听"
}

latest_dump() {
  local latest
  latest="$(find "$BACKUP_ROOT" -mindepth 2 -maxdepth 2 -type f -name neo4j.dump | sort | tail -n 1)"
  [[ -n "$latest" ]] || die "还没有 Graphiti 备份"
  echo "$latest"
}

cmd_latest() {
  local dump
  dump="$(latest_dump)"
  ls -lh "$dump"
  cat "$(dirname "$dump")/MANIFEST"
  assert_live
}

stop_drill() {
  if [[ -x "$DRILL_HOME/bin/neo4j" ]]; then
    NEO4J_HOME="$DRILL_HOME" NEO4J_CONF="$DRILL_HOME/conf" "$DRILL_HOME/bin/neo4j" stop || true
  fi
}

cmd_drill() {
  need_root
  assert_live
  local dump="${1:-}"
  [[ -n "$dump" ]] || dump="$(latest_dump)"
  [[ -f "$dump" ]] || die "找不到 dump $dump"
  assert_not_live_target "$DRILL_HOME"
  stop_drill
  rm -rf "$DRILL_HOME"
  mkdir -p "$DRILL_HOME"
  # Binaries and plugins stay shared by copy; data is loaded from the dump.
  local item base
  for item in "$LIVE_HOME"/* "$LIVE_HOME"/.[!.]*; do
    [[ -e "$item" ]] || continue
    base="$(basename "$item")"
    case "$base" in
      data|logs|run) continue ;;
    esac
    cp -a "$item" "$DRILL_HOME/"
  done
  mkdir -p "$DRILL_HOME/data" "$DRILL_HOME/logs" "$DRILL_HOME/run"
  set_conf "$DRILL_HOME/conf/neo4j.conf" server.directories.data "$DRILL_HOME/data"
  set_conf "$DRILL_HOME/conf/neo4j.conf" server.directories.logs "$DRILL_HOME/logs"
  set_conf "$DRILL_HOME/conf/neo4j.conf" server.directories.run "$DRILL_HOME/run"
  set_conf "$DRILL_HOME/conf/neo4j.conf" server.bolt.enabled true
  set_conf "$DRILL_HOME/conf/neo4j.conf" server.bolt.listen_address ":${DRILL_BOLT_PORT}"
  set_conf "$DRILL_HOME/conf/neo4j.conf" server.bolt.advertised_address "127.0.0.1:${DRILL_BOLT_PORT}"
  set_conf "$DRILL_HOME/conf/neo4j.conf" server.http.enabled true
  set_conf "$DRILL_HOME/conf/neo4j.conf" server.http.listen_address ":${DRILL_HTTP_PORT}"
  set_conf "$DRILL_HOME/conf/neo4j.conf" server.http.advertised_address "127.0.0.1:${DRILL_HTTP_PORT}"
  set_conf "$DRILL_HOME/conf/neo4j.conf" server.https.enabled false
  NEO4J_HOME="$DRILL_HOME" NEO4J_CONF="$DRILL_HOME/conf" \
    "$DRILL_HOME/bin/neo4j-admin" database load neo4j --from-path="$(dirname "$dump")" \
    --overwrite-destination=true
  # Dump restores neo4j only. Copy the live system store so drill auth matches.
  if [[ -d "$LIVE_DATA/databases/system" ]]; then
    mkdir -p "$DRILL_HOME/data/databases" "$DRILL_HOME/data/transactions"
    rm -rf "$DRILL_HOME/data/databases/system" "$DRILL_HOME/data/transactions/system"
    cp -a "$LIVE_DATA/databases/system" "$DRILL_HOME/data/databases/system"
    if [[ -d "$LIVE_DATA/transactions/system" ]]; then
      cp -a "$LIVE_DATA/transactions/system" "$DRILL_HOME/data/transactions/system"
    fi
    rm -f "$DRILL_HOME/data/databases/system/database_lock" \
      "$DRILL_HOME/data/databases/store_lock" \
      "$DRILL_HOME/data/store_lock"
  fi
  if id neo4j >/dev/null 2>&1; then
    chown -R neo4j:neo4j "$DRILL_HOME/data" "$DRILL_HOME/logs" "$DRILL_HOME/run"
  fi
  NEO4J_HOME="$DRILL_HOME" NEO4J_CONF="$DRILL_HOME/conf" "$DRILL_HOME/bin/neo4j" start
  local i
  for i in $(seq 1 60); do
    if ss -lnt | grep -q ":${DRILL_BOLT_PORT} " && ss -lnt | grep -q ":${DRILL_HTTP_PORT} "; then
      break
    fi
    sleep 1
  done
  ss -lnt | grep -q ":${DRILL_BOLT_PORT} " || die "演练实例没有在 ${DRILL_BOLT_PORT} 起来"
  ss -lnt | grep -q ":${DRILL_HTTP_PORT} " || die "演练实例没有在 ${DRILL_HTTP_PORT} 起来"
  assert_live
  local counts=""
  if [[ -n "${NEO4J_PASSWORD:-}" ]] && command -v curl >/dev/null 2>&1; then
    counts="$(
      curl -sS -u "${NEO4J_USER:-neo4j}:${NEO4J_PASSWORD}" \
        -H 'Content-Type: application/json' \
        -d '{"statements":[{"statement":"MATCH (n) RETURN count(n) AS nodes"},{"statement":"MATCH ()-[r]->() RETURN count(r) AS rels"}]}' \
        "http://127.0.0.1:${DRILL_HTTP_PORT}/db/neo4j/tx/commit"
    )"
  fi
  {
    echo "drilled_at=$(date --iso-8601=seconds)"
    echo "dump=$dump"
    echo "drill_home=$DRILL_HOME"
    echo "drill_bolt=$DRILL_BOLT_PORT"
    echo "live_bolt_up=$(live_up && echo yes || echo no)"
    if [[ -n "$counts" ]]; then
      echo "$counts"
    else
      echo "counts=skipped (set NEO4J_PASSWORD to count nodes/rels)"
    fi
  } | tee "$DRILL_HOME/DRILL"
  stop_drill
  assert_live
  echo "演练结束，线上 ${LIVE_BOLT_PORT} 仍在听"
}

cmd_restore() {
  need_root
  assert_live
  local dump="${1:-}"
  [[ -n "$dump" ]] || die "restore 需要一个已暂存的 neo4j.dump 路径"
  [[ -f "$dump" ]] || die "找不到 dump $dump"
  assert_not_live_target "$RESTORE_HOME"
  # Reuse the drill loader with an isolated home and ports. The live service
  # keeps running; switching it to the prepared home stays an explicit operator step.
  DRILL_HOME="$RESTORE_HOME"
  DRILL_BOLT_PORT="$RESTORE_BOLT_PORT"
  DRILL_HTTP_PORT="$RESTORE_HTTP_PORT"
  cmd_drill "$dump"
  echo "恢复副本已准备：$RESTORE_HOME（线上服务未切换）"
}

usage() {
  echo "用法: $0 backup|drill|restore|latest" >&2
  exit 1
}

case "${1:-}" in
  backup) cmd_backup ;;
  drill) cmd_drill "${2:-}" ;;
  restore) cmd_restore "${2:-}" ;;
  latest) cmd_latest ;;
  *) usage ;;
esac
