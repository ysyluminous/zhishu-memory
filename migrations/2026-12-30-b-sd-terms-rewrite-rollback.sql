-- =====================================================================
-- 2026-12-30  sd_terms 重写回滚：恢复旧函数与旧触发器，并按旧口径重刷
-- =====================================================================
-- 回滚目标：把 mem.sd_terms() 与 mem.sync_search_doc() 恢复成
--   2026-12-30 之前的版本（array_agg 无 ORDER BY + [1:512] 截断）。
--
-- 注意：旧函数的 array_agg 顺序是随机的，所以回滚后重刷出的 terms
--   **顺序与回滚前不完全一致**（词集合相同、排列不同）。
--   GIN 索引对顺序不敏感，检索结果不受影响；这是回滚的固有代价，
--   也是当初必须重写该函数的原因。
--
-- 回滚后需要重新评估：
--   - 993 条触顶文档的标题词保留率会回落到 88.3%
--   - 英文词召回会回落到旧水平（多数技术词只能命中个位数文档）
--   - terms 长度回到 512，GIN 索引回落到约 77MB
-- =====================================================================

-- ---------------------------------------------------------------------
-- ① 恢复旧版 mem.sd_terms()
-- ---------------------------------------------------------------------
CREATE OR REPLACE FUNCTION mem.sd_terms(p_title text, p_body text)
 RETURNS text[]
 LANGUAGE sql
AS $function$
    WITH src AS (SELECT coalesce(p_title, '') || ' ' || coalesce(p_body, '') AS t),
    grams AS (
        -- 中文 2-gram（单字 run 保留整字），去停用词、去重
        SELECT run AS g
        FROM src, unnest(regexp_split_to_array(t, '[^一-鿿]+')) AS run
        WHERE run <> '' AND length(run) = 1
        UNION
        SELECT substr(run, s, 2) AS g
        FROM src, unnest(regexp_split_to_array(t, '[^一-鿿]+')) AS run,
             generate_series(1, length(run) - 1) AS s
        WHERE run <> ''
          AND substr(run, s, 2) <> ALL(ARRAY[
        '这个','那个','我们','你们','他们','什么','怎么','为什','是不','不是',
        '可以','需要','应该','一个','一下','现在','然后','因为','所以','但是',
        '如果','或者','以及','这样','那样','就是','还是','已经','没有','多少',
        '时候','如何','哪些','是否','有没','有什'])
    ),
    words AS (
        -- 英文/数字/混合词：小写、去重；纯 CJK 跳过（gram 已切）；
        -- 1-2 位 Unicode 数字噪声滤掉（查询侧同口径）
        SELECT DISTINCT lower(w) AS w
        FROM src, unnest(regexp_split_to_array(t, '[\s,，。、；;|]+')) AS w
        WHERE w <> ''
          AND w !~ '^[一-鿿]+$'
          AND NOT (length(w) <= 2
                   AND w ~ '^[0-9\u2460-\u2473\u2474-\u2487\u3251-\u325F\u32B1-\u32BF\uFF10-\uFF19\u00B2\u00B3\u00B9\u2070-\u2079\u2080-\u2089\u0660-\u0669\u06F0-\u06F9\u0966-\u096F]+$')
    )
    SELECT (coalesce((SELECT array_agg(g) FROM grams), '{}'::text[])
         || coalesce((SELECT array_agg(w) FROM words), '{}'::text[]))[1:512]
$function$;

-- ---------------------------------------------------------------------
-- ② 恢复旧版 mem.sync_search_doc()（外层 [1:512]）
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

    -- ② terms 长度硬封顶：任何写入路径都不会把 GIN 撑爆
    INSERT INTO mem.search_doc (path, user_id, terms, kind, updated_at, visibility, item_state)
    VALUES (NEW.path, NEW.user_id, (mem.sd_terms(NEW.title, NEW.body))[1:512],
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
-- ③ 用旧口径重刷 search_doc.terms（分 8 批提交）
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
        SET terms = (mem.sd_terms(d.title, d.body))[1:512]
        FROM mem.doc d
        WHERE d.path = s.path AND d.path IN (SELECT path FROM cand);
        GET DIAGNOSTICS v_touched = ROW_COUNT;
        v_total := v_total + v_touched;
        v_batch := v_batch + 1;
        RAISE NOTICE 'rollback batch %, rows=%, cumulative=%', v_batch, v_touched, v_total;
        EXIT WHEN v_touched = 0 OR v_batch >= 20;
    END LOOP;
    RAISE NOTICE 'rollback resync finished: % rows in % batches', v_total, v_batch;
END $$;

-- ---------------------------------------------------------------------
-- ④ 校验
-- ---------------------------------------------------------------------
\echo '=== 回滚校验 ==='
SELECT count(*) AS docs,
       sum(array_length(terms, 1)) AS total_terms,
       max(array_length(terms, 1)) AS max_len
FROM mem.search_doc;

SELECT count(*) AS mismatch
FROM mem.search_doc s JOIN mem.doc d ON d.path = s.path
WHERE s.terms IS DISTINCT FROM (mem.sd_terms(d.title, d.body))[1:512];
