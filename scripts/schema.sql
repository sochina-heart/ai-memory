-- ============================================================================
-- ai-memory 后端完整表结构
-- 运行时由代码自动 CREATE TABLE IF NOT EXISTS，此文件仅供参考和运维查阅。
-- 数据分在两个 SQLite 文件（默认同目录）：
--   ai-memory.sqlite    : embed_cache, distill_queue, backup_history, dict_type, dict_item
--   secrets.sqlite : meta, profile（配置档案，SM4 加密）
-- ============================================================================

-- ---------------------------------------------------------------------------
-- 一、ai-memory.sqlite（主库）
-- ---------------------------------------------------------------------------

-- 向量嵌入缓存。Bounded LRU，前缀+槽位为主键。淘汰策略：过期清理 → 超 LRU 上限按 used_at 升序删。
CREATE TABLE IF NOT EXISTS embed_cache (
    prefix    TEXT    NOT NULL,       -- 命名空间前缀，默认 "ai-memory:embed"
    slot      TEXT    NOT NULL,       -- sha256(key) 十六进制
    payload   TEXT    NOT NULL,       -- JSON 数组 "[f1,f2,...]"
    expires_at REAL   NOT NULL,       -- Unix 秒
    used_at   REAL    NOT NULL,       -- 最后访问 Unix 秒
    PRIMARY KEY (prefix, slot)
);

-- 蒸馏队列。取走即删除，INSERT ORDER 出队。
CREATE TABLE IF NOT EXISTS distill_queue (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id    TEXT    NOT NULL,
    memory_id  TEXT    NOT NULL
);

-- 备份历史。每次备份（成功或失败）都写一条。reason 来自字典 backup_reason。
CREATE TABLE IF NOT EXISTS backup_history (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at   TEXT   NOT NULL,     -- ISO 8601 UTC
    finished_at  TEXT   NOT NULL,
    reason    TEXT    NOT NULL,       -- manual | interval | first | overdue | daily | catch-up
    ok        INTEGER NOT NULL,       -- 1 成功 / 0 失败
    target    TEXT    NOT NULL,       -- local | remote | both（字典 backup_target）
    name      TEXT    NOT NULL,       -- 备份文件名
    bytes     INTEGER NOT NULL,       -- 备份文件大小
    count     INTEGER NOT NULL,       -- 备份包含的 SQLite 文件数
    local     TEXT    NOT NULL,       -- 本地路径
    remote    TEXT    NOT NULL,       -- 远端路径
    error     TEXT    NOT NULL        -- 空串表示无错
);

-- 字典类型。9 类由代码首次启动时 ensure_synced() upsert，运营可新增 sort_order。
CREATE TABLE IF NOT EXISTS dict_type (
    code         TEXT    PRIMARY KEY,  -- config_kind / storage_provider / ...
    name         TEXT    NOT NULL,     -- 中文显示名
    description  TEXT    NOT NULL,
    sort_order   INTEGER NOT NULL DEFAULT 0,
    created_at   TEXT    NOT NULL,
    updated_at   TEXT    NOT NULL
);

-- 字典条目。代码定义 + 运营可覆盖 label/sort_order/enabled。builtin=1 的为代码定义。
CREATE TABLE IF NOT EXISTS dict_item (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    type_code     TEXT    NOT NULL,
    value         TEXT    NOT NULL,
    label         TEXT    NOT NULL,        -- 当前生效标签（可运营覆盖）
    default_label TEXT    NOT NULL,        -- 代码定义的原始标签
    sort_order    INTEGER NOT NULL DEFAULT 0,
    enabled       INTEGER NOT NULL DEFAULT 1,  -- 运营开关（0=隐藏）
    active        INTEGER NOT NULL DEFAULT 1,  -- 代码是否仍认识这个值（0=代码已移除）
    builtin       INTEGER NOT NULL DEFAULT 1,  -- 代码定义条目
    created_at    TEXT    NOT NULL,
    updated_at    TEXT    NOT NULL,
    UNIQUE (type_code, value)
);

CREATE INDEX IF NOT EXISTS dict_item_type
    ON dict_item (type_code, sort_order, id);


-- ---------------------------------------------------------------------------
-- 二、secrets.sqlite（配置库，独立密钥加密）
-- ---------------------------------------------------------------------------

-- 元信息键值对。存储如密钥派生盐、schema 版本等。
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- 运行时配置档案。每个 kind 可有多个 profile，最多一个 selected。
-- 逻辑删除：deleted_at 空串=正常，非空=已删除（不显示不生效）。
-- 自动迁移：旧表会被 RENAME → 新建带 id/deleted_at/suite/salt 的表 → 数据搬入。
CREATE TABLE IF NOT EXISTS profile (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    kind        TEXT    NOT NULL,            -- storage / cache / queue / llm / embed / rerank / runtime
    name        TEXT    NOT NULL,            -- 档案名（同 kind 下唯一）
    selected    INTEGER NOT NULL DEFAULT 0,  -- 1=当前生效
    public_json TEXT    NOT NULL,            -- 非敏感字段 JSON
    suite       TEXT    NOT NULL DEFAULT 'sm4-hmac-sm3',  -- 加密套件
    salt        BLOB    NOT NULL DEFAULT X'',              -- KDF 盐
    iv          BLOB    NOT NULL,                          -- SM4 IV
    ciphertext  BLOB    NOT NULL,                          -- SM4 密文（含 access_key 等敏感字段）
    mac         BLOB    NOT NULL,                          -- HMAC 完整性
    created_at  TEXT    NOT NULL,
    updated_at  TEXT    NOT NULL,
    deleted_at  TEXT    NOT NULL DEFAULT '',  -- 逻辑删除标记，空串=正常
    UNIQUE (kind, name)
);


-- ============================================================================
-- 字典初始数据（代码内置 9 类字典，首次启动 ensure_synced() 自动写入）
-- ============================================================================
-- config_kind     : storage, cache, queue, llm, embed, rerank, runtime
-- storage_provider: filesystem, s3, minio, qiniu
-- cache_backend   : sqlite, redis, memory
-- queue_backend   : sqlite, nats, redis
-- secret_policy   : retain, purge, mask（运行时敏感字段脱敏策略）
-- backup_target   : local, remote, both
-- backup_reason   : manual, interval, first, overdue, daily, catch-up
-- activity_outcome: success, failure, skipped, error
-- memory_status   : active, archived, processing

-- ============================================================================
-- 环境变量（ai_memory_runtime.py 读取）
-- ============================================================================
-- AI_MEMORY_SQLITE_PATH        : /path/to/ai-memory.sqlite（主库 + 默认字典库）
-- AI_MEMORY_DICTIONARY_DB      : 字典库独立路径（默认同 AI_MEMORY_SQLITE_PATH）
-- AI_MEMORY_SECRETS_PATH       : /path/to/secrets.sqlite（配置库）
-- AI_MEMORY_SECRETS_KEY_PATH   : /path/to/secrets.key（配置库加密密钥文件）
-- AI_MEMORY_BACKUP_DIR         : 备份输出目录
