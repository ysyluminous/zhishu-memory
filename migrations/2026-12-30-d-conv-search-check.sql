-- 2026-12-30  conv_search 校验（独立执行，避免重跑迁移）
\echo '=== 规模与词条 ==='
SELECT count(*) AS convs,
       count(*) FILTER (WHERE message_count > 0) AS with_msg,
       count(*) FILTER (WHERE array_length(terms, 1) = 1024) AS at_1024,
       sum(array_length(terms, 1)) AS total_terms,
       avg(array_length(terms, 1))::numeric(10,1) AS avg_terms
FROM mem.conv_search;

\echo '=== 与 mem.conv 一一对应（两侧差集必须为 0）==='
SELECT (SELECT count(*) FROM mem.conv c
        WHERE NOT EXISTS (SELECT 1 FROM mem.conv_search s WHERE s.id = c.id)) AS missing_in_search,
       (SELECT count(*) FROM mem.conv_search s
        WHERE NOT EXISTS (SELECT 1 FROM mem.conv c WHERE c.id = s.id)) AS orphan_in_search;

\echo '=== 会话层可见率（旧=只查 300 字 snippet / 新=全文倒排）==='
SELECT
    (SELECT count(*) FROM mem.conv
      WHERE snippet ILIKE '%记忆%' OR snippet ILIKE '%检索%' OR snippet ILIKE '%部署%'
         OR snippet ILIKE '%数据库%' OR snippet ILIKE '%触发器%') AS old_snippet_hit,
    (SELECT count(*) FROM mem.conv_search
      WHERE terms && ARRAY['记忆','检索','部署','数据库','触发器']::text[]) AS new_fulltext_hit,
    (SELECT count(*) FROM mem.conv) AS total_convs;

\echo '=== 逐词命中对比 ==='
SELECT v.w,
       (SELECT count(*) FROM mem.conv WHERE snippet ILIKE '%' || v.w || '%') AS old_snippet,
       (SELECT count(*) FROM mem.conv_search WHERE terms && ARRAY[v.w]::text[]) AS new_fulltext
FROM (VALUES ('记忆'),('检索'),('部署'),('数据库'),('触发器'),('会话'),('检索器'),('索引')) v(w);

\echo '=== GIN 索引体积 ==='
SELECT indexrelname, pg_size_pretty(pg_relation_size(indexrelid)) AS size
FROM pg_stat_user_indexes
WHERE schemaname = 'mem' AND indexrelname LIKE 'conv_search%'
ORDER BY pg_relation_size(indexrelid) DESC;
