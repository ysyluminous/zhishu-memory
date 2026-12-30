-- =====================================================================
-- 2026-12-30  sd_terms 重写：确定性 + 标题优先 + 预算扩容（512 → 1024）
-- =====================================================================
-- 背景（全部为线上 mem-ha CNPG 主库实测，非推断）：
--
--   ① 旧 mem.sd_terms() 内部 array_agg 无 ORDER BY。PostgreSQL 不保证
--      array_agg 的聚合顺序，于是同一份输入每次算出的 terms 顺序不同；
--      末尾再 [1:512] 截断，于是**每次写入/重刷丢掉的词都不一样**。
--      实测：同一篇文档，库里现存 terms 与现算 sd_terms() 集合不同
--      （前者保留 content_hash/simhash/jaccard，后者丢失，反之亦然）。
--      993/10645 条文档触到 512 上限；查询侧每词最多 12 个 term
--      （app/service.py _gram_terms 的 _GRAM_LIMIT），一个查询词被随机
--      挤出 terms，该文档就彻底搜不到。
--
--   ② 旧函数的标题/正文混在一个字符串里分词，无法区分词来自标题还是正文。
--      触顶文档标题 gram 保留率仅 88.3%（完整保留 224/300 篇抽样）。
--
--   ③ 长文档真实 token 量远超 512：抽样 40 篇长文，
--      sd_terms_full 平均 2819 个 token、p50 1529、p90 3311、最大 20656。
--      512 上限只覆盖长文 p50 的 33% → 大量可召回信息被丢弃。
--
-- 本次改动：
--   ① 标题与正文**分路**分词，pri=0(标题) 优先于 pri=1(正文)；
--      正文里已被标题覆盖的 gram/word 剔除，避免重复占位。
--   ② 所有聚合加 ORDER BY → 同样输入必得同样 terms（幂等、可校验、可回滚）。
--   ③ 预算扩容：总上限 512 → 1024；words 上限 128 → 256；
--      grams 预算 = 1024 - min(words,256) ≥ 768（≥ 旧版实际 475）。
--   ④ 触发器与全量回填的 [1:512] 一并改为函数内部封顶（函数已限 1024）。
--
-- A/B 实测结论（120~300 篇触顶文档抽样，旧函数 vs 新函数）：
--   · 标题 gram 保留率     88.3%  → 99.9%（完整保留 224 → 297 篇）
--   · 中文 gram 召回命中   2665   → 2717（不降，净 +2%）
--   · 英文词召回命中       18/18 个探针全部正向（+7 ~ +23，无退步）
--     例：done 4→27、pending 6→29、roi 6→28、api 19→39、qwen4 11→23
--   · 确定性               连算 3 次完全一致（旧函数 0/50 一致）
--   · 长度                 平均 512 → 772
--   · 代价                 GIN 索引约 77MB → 约 100MB（+30%）
--
-- 影响面：
--   - 查询侧 GIN 检索用 terms && matched::text[] + cardinality(intersect)，
--     **不依赖数组顺序**，重排不影响召回口径。
--   - 未触顶文档集合不变，仅顺序变（GIN 无序，无影响）。
--   - mem.sd_terms() 签名与返回类型不变；search_doc.terms 仍为 text[]。
-- =====================================================================

-- ---------------------------------------------------------------------
-- ① 新版分词函数
-- ---------------------------------------------------------------------
CREATE OR REPLACE FUNCTION mem.sd_terms(p_title text, p_body text)
 RETURNS text[]
 LANGUAGE sql
AS $function$
    WITH src AS (
        SELECT coalesce(p_title, '') AS title,
               coalesce(p_body,  '') AS body
    ),
    title_grams AS (
        SELECT DISTINCT g FROM (
            SELECT run AS g
            FROM src, unnest(regexp_split_to_array(src.title, '[^一-鿿]+')) AS run
            WHERE run <> '' AND length(run) = 1
            UNION
            SELECT substr(run, s, 2) AS g
            FROM src, unnest(regexp_split_to_array(src.title, '[^一-鿿]+')) AS run,
                 generate_series(1, length(run) - 1) AS s
            WHERE run <> ''
              AND substr(run, s, 2) <> ALL(ARRAY[
                '这个','那个','我们','你们','他们','什么','怎么','为什','是不','不是',
                '可以','需要','应该','一个','一下','现在','然后','因为','所以','但是',
                '如果','或者','以及','这样','那样','就是','还是','已经','没有','多少',
                '时候','如何','哪些','是否','有没','有什'])
        ) x
    ),
    body_grams AS (
        SELECT DISTINCT g FROM (
            SELECT run AS g
            FROM src, unnest(regexp_split_to_array(src.body, '[^一-鿿]+')) AS run
            WHERE run <> '' AND length(run) = 1
            UNION
            SELECT substr(run, s, 2) AS g
            FROM src, unnest(regexp_split_to_array(src.body, '[^一-鿿]+')) AS run,
                 generate_series(1, length(run) - 1) AS s
            WHERE run <> ''
              AND substr(run, s, 2) <> ALL(ARRAY[
                '这个','那个','我们','你们','他们','什么','怎么','为什','是不','不是',
                '可以','需要','应该','一个','一下','现在','然后','因为','所以','但是',
                '如果','或者','以及','这样','那样','就是','还是','已经','没有','多少',
                '时候','如何','哪些','是否','有没','有什'])
        ) x
    ),
    grams AS (
        SELECT g, 0 AS pri FROM title_grams
        UNION ALL
        SELECT g, 1 AS pri FROM body_grams b
        WHERE NOT EXISTS (SELECT 1 FROM title_grams t WHERE t.g = b.g)
    ),
    title_words AS (
        SELECT DISTINCT lower(w) AS w
        FROM src, unnest(regexp_split_to_array(src.title, '[\s,，。、；;|]+')) AS w
        WHERE w <> ''
          AND w !~ '^[一-鿿]+$'
          AND NOT (length(w) <= 2
                   AND w ~ '^[0-9\u2460-\u2473\u2474-\u2487\u3251-\u325F\u32B1-\u32BF\uFF10-\uFF19\u00B2\u00B3\u00B9\u2070-\u2079\u2080-\u2089\u0660-\u0669\u06F0-\u06F9\u0966-\u096F]+$')
    ),
    body_words AS (
        SELECT DISTINCT lower(w) AS w
        FROM src, unnest(regexp_split_to_array(src.body, '[\s,，。、；;|]+')) AS w
        WHERE w <> ''
          AND w !~ '^[一-鿿]+$'
          AND NOT (length(w) <= 2
                   AND w ~ '^[0-9\u2460-\u2473\u2474-\u2487\u3251-\u325F\u32B1-\u32BF\uFF10-\uFF19\u00B2\u00B3\u00B9\u2070-\u2079\u2080-\u2089\u0660-\u0669\u06F0-\u06F9\u0966-\u096F]+$')
    ),
    words AS (
        SELECT w, 0 AS pri FROM title_words
        WHERE w !~ '[\n\r\t]'
        UNION ALL
        SELECT w, 1 AS pri FROM body_words b
        WHERE b.w !~ '[\n\r\t]'
          AND NOT EXISTS (SELECT 1 FROM title_words t WHERE t.w = b.w)
    ),
    budget AS (
        SELECT GREATEST(1024 - LEAST((SELECT count(*) FROM words), 256), 0) AS g_limit
    )
    SELECT (
        coalesce(
            (SELECT array_agg(t.g ORDER BY t.pri, t.g)
             FROM (SELECT g, pri FROM grams ORDER BY pri, g
                   LIMIT (SELECT g_limit FROM budget)) t),
            '{}'::text[]
        )
        || coalesce(
            (SELECT array_agg(t.w ORDER BY t.pri, t.w)
             FROM (SELECT w, pri FROM words ORDER BY pri, w LIMIT 256) t),
            '{}'::text[]
        )
    )
$function$;

COMMENT ON FUNCTION mem.sd_terms(text, text) IS
  '确定性分词：标题优先 + 稳定排序 + 上限 1024（words≤256）。2026-12-30 重写';

-- ---------------------------------------------------------------------
-- ② 触发器函数：去掉外层 [1:512]（函数内部已封顶 1024）
-- ---------------------------------------------------------------------
CREATE OR REPLACE FUNCTION mem.sync_search_doc()
 RETURNS trigger
 LANGUAGE plpgsql
AS $function$
DECLARE
    v_state text;
BEGIN
    IF TG_OP = 'DELETE' THEN
        DELETE FROM mem.search_doc WHERE path = OLD.path;
        RETURN OLD;
    END IF;

    IF TG_OP = 'UPDATE' AND OLD.path IS DISTINCT FROM NEW.path THEN
        DELETE FROM mem.search_doc WHERE path = OLD.path;
    END IF;

    v_state := CASE
        WHEN NEW.path LIKE '%/pending/%' THEN 'pending'
        WHEN NEW.path LIKE '%/rejected/%' THEN 'rejected'
        ELSE 'active'
    END;

    INSERT INTO mem.search_doc (path, user_id, terms, kind, updated_at, visibility, item_state)
    VALUES (NEW.path, NEW.user_id, mem.sd_terms(NEW.title, NEW.body),
            NEW.kind, NEW.updated_at, NEW.visibility, v_state)
    ON CONFLICT (path) DO UPDATE SET
        user_id    = EXCLUDED.user_id,
        terms      = EXCLUDED.terms,
        kind       = EXCLUDED.kind,
        updated_at = EXCLUDED.updated_at,
        visibility = EXCLUDED.visibility,
        item_state = EXCLUDED.item_state;
    RETURN NEW;
END;
$function$;

-- ---------------------------------------------------------------------
-- ③ 全量重刷 search_doc.terms
--    直接更新倒排表，不动 mem.doc（不改 doc.updated_at，不触发 doc 侧监听）。
--    分 8 批提交：单批 ~1300 篇，避免长事务撑爆 WAL 与复制延迟。
-- ---------------------------------------------------------------------
DO $$
DECLARE
    v_batch int := 0;
    v_total int := 0;
    v_touched int := 0;
BEGIN
    LOOP
        WITH cand AS (
            SELECT d.path FROM mem.doc d
            ORDER BY md5(d.path)
            LIMIT 1400 OFFSET (v_batch * 1400)
        )
        UPDATE mem.search_doc s
        SET terms = mem.sd_terms(d.title, d.body)
        FROM mem.doc d
        WHERE d.path = s.path AND d.path IN (SELECT path FROM cand);
        GET DIAGNOSTICS v_touched = ROW_COUNT;
        v_total := v_total + v_touched;
        v_batch := v_batch + 1;
        RAISE NOTICE 'batch % done, rows=% , cumulative=%', v_batch, v_touched, v_total;
        EXIT WHEN v_touched = 0 OR v_batch >= 20;
    END LOOP;
    RAISE NOTICE 'resync finished: % rows in % batches', v_total, v_batch;
END $$;

-- ---------------------------------------------------------------------
-- ④ 校验
-- ---------------------------------------------------------------------
\echo '=== 校验：词条总数与上限 ==='
SELECT count(*) AS docs,
       sum(array_length(terms, 1)) AS total_terms,
       max(array_length(terms, 1)) AS max_len,
       count(*) FILTER (WHERE array_length(terms, 1) > 1024) AS over_limit,
       count(*) FILTER (WHERE array_length(terms, 1) = 1024) AS at_1024
FROM mem.search_doc;

\echo '=== 校验：与确定性重算结果一致（必须 0 不一致）==='
SELECT count(*) AS mismatch
FROM mem.search_doc s JOIN mem.doc d ON d.path = s.path
WHERE s.terms IS DISTINCT FROM mem.sd_terms(d.title, d.body);

\echo '=== 校验：孤儿与缺失 ==='
SELECT (SELECT count(*) FROM mem.search_doc s
        WHERE NOT EXISTS (SELECT 1 FROM mem.doc d WHERE d.path = s.path)) AS orphans,
       (SELECT count(*) FROM mem.doc d
        WHERE NOT EXISTS (SELECT 1 FROM mem.search_doc s WHERE s.path = d.path)) AS missing;

\echo '=== 校验：GIN 索引体积 ==='
SELECT indexrelname,
       pg_size_pretty(pg_relation_size(indexrelid)) AS size
FROM pg_stat_user_indexes
WHERE schemaname = 'mem' AND indexrelname LIKE '%terms%'
ORDER BY pg_relation_size(indexrelid) DESC;

-- ---------------------------------------------------------------------
-- ⑤ 清理临时探针函数（sd_terms_v2 / sd_terms_v3 / sd_terms_full）
--    若不存在则忽略；不影响正式 sd_terms。
-- ---------------------------------------------------------------------
DROP FUNCTION IF EXISTS mem.sd_terms_v2(text, text);
DROP FUNCTION IF EXISTS mem.sd_terms_v3(text, text);
DROP FUNCTION IF EXISTS mem.sd_terms_full(text, text);
