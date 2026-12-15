-- 增量：文档执行策略 doc_run。已有行不更新。
-- 库是 AI_MEMORY_DICTIONARY_DB，未设置时与 AI_MEMORY_SQLITE_PATH 相同，默认 data/ai-memory.sqlite。
-- sqlite3 data/ai-memory.sqlite < scripts/incremental-doc-run-dict.sql

INSERT OR IGNORE INTO dict_type (code, name, description, sort_order, created_at, updated_at)
VALUES (
    'doc_run',
    '文档执行策略',
    '文档解析什么时候扫描',
    10,
    '2026-12-08T06:32:00+00:00',
    '2026-12-08T06:32:00+00:00'
);

INSERT OR IGNORE INTO dict_item (
    type_code, value, label, default_label, sort_order,
    enabled, active, builtin, created_at, updated_at
) VALUES
    ('doc_run', 'now', '立即执行', '立即执行', 0, 1, 1, 1, '2026-12-08T06:32:00+00:00', '2026-12-08T06:32:00+00:00'),
    ('doc_run', 'daily', '定时执行', '定时执行', 1, 1, 1, 1, '2026-12-08T06:32:00+00:00', '2026-12-08T06:32:00+00:00'),
    ('doc_run', 'once', '执行一次', '执行一次', 2, 1, 1, 1, '2026-12-08T06:32:00+00:00', '2026-12-08T06:32:00+00:00');
