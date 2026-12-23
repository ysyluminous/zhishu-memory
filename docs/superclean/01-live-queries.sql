-- 01-live-queries.sql · 实体目录收敛 · 线上只读盘点（DB 直连就绪后执行）
-- 用途：确认「12-04 快照 + 12-23 MCP 数字」之外的实时事实：mem schema 全部表、行数、registry 全量、doc.kind 分布。
-- 约束：全部只读（SELECT / 系统视图），不写库、不改表结构。
-- 连接：pg.k3s.lan:31025/mem，用户 mem（CNPG superuserSecret，见 k3s secret mem-ha；本机旧密码已失效）。
-- 用法示例：
--   psql "postgresql://mem:<password>@pg.k3s.lan:31025/mem" -f docs/superclean/01-live-queries.sql
-- 结果回填：docs/superclean/01-inventory.md 第 2 节「待 DB 可连后确认」。

\echo '== Q1. mem schema 全部 BASE TABLE + 估算行数（reltuples / n_live_tup）=='
SELECT c.relname AS table_name,
       c.reltuples::bigint AS est_reltuples,
       s.n_live_tup,
       s.n_dead_tup,
       pg_size_pretty(pg_total_relation_size(c.oid)) AS total_size
FROM pg_class c
JOIN pg_namespace n ON n.oid = c.relnamespace
LEFT JOIN pg_stat_user_tables s ON s.relid = c.oid
WHERE n.nspname = 'mem' AND c.relkind IN ('r', 'p')
ORDER BY c.relname;

\echo '== Q2. 表集合差集：information_schema vs entity_registry.primary_table =='
WITH live AS (
  SELECT table_name
  FROM information_schema.tables
  WHERE table_schema = 'mem' AND table_type = 'BASE TABLE'
),
reg AS (
  SELECT DISTINCT split_part(primary_table, '.', 2) AS table_name
  FROM mem.entity_registry
  WHERE primary_table IS NOT NULL AND primary_table <> ''
)
SELECT '未登记表(线上有,registry无)' AS diff_kind, l.table_name
FROM live l LEFT JOIN reg r USING (table_name)
WHERE r.table_name IS NULL
UNION ALL
SELECT '登记但线上不存在', r.table_name
FROM reg r LEFT JOIN live l USING (table_name)
WHERE l.table_name IS NULL
ORDER BY diff_kind, table_name;

\echo '== Q3. entity_registry 全量（91 行快照逐行核对）=='
SELECT entity_key, name_cn, l1_category, l2_category, primary_table, primary_key_col,
       is_source_of_truth, status, updated_at
FROM mem.entity_registry
ORDER BY l1_category, sort_order, entity_key;

\echo '== Q4. doc.kind 线上分布（对照 12-23 MCP：26 种 / 6675 条）=='
SELECT kind, count(*) AS n
FROM mem.doc
GROUP BY kind
ORDER BY n DESC;

\echo '== Q5. doc.* 登记 vs doc.kind 线上差集 =='
WITH live_kinds AS (
  SELECT DISTINCT kind FROM mem.doc WHERE kind IS NOT NULL
),
reg_kinds AS (
  SELECT substring(entity_key FROM 5) AS kind
  FROM mem.entity_registry
  WHERE entity_key LIKE 'doc.%'
)
SELECT '未登记 doc.kind(线上有,registry无)' AS diff_kind, k.kind
FROM live_kinds k LEFT JOIN reg_kinds r USING (kind)
WHERE r.kind IS NULL
UNION ALL
SELECT '已登记 doc.* 但线上 0 条', r.kind
FROM reg_kinds r LEFT JOIN live_kinds k USING (kind)
WHERE k.kind IS NULL
ORDER BY diff_kind, kind;

\echo '== Q6. _bak_* 备份表行数（仅核对，不删除）=='
SELECT 'mem._bak_post_pre_merge_20261221' AS t, count(*) FROM mem._bak_post_pre_merge_20261221
UNION ALL SELECT 'mem._bak_org_post_20261221', count(*) FROM mem._bak_org_post_20261221
UNION ALL SELECT 'mem._bak_org_post_holder_20261221', count(*) FROM mem._bak_org_post_holder_20261221;

\echo '== Q7. 精确行数：生成 count 语句（复制输出再执行）=='
SELECT format('SELECT %L AS table_name, count(*) FROM mem.%I;', table_name, table_name) AS count_sql
FROM information_schema.tables
WHERE table_schema = 'mem' AND table_type = 'BASE TABLE'
ORDER BY table_name;
