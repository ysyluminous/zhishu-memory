-- =====================================================================
-- 2026-12-30  会话级倒排表 mem.conv_search：解决「会话可见率 0.9%~2.9%」
-- =====================================================================
-- 问题（线上 mem-ha 主库实测）：
--   · mem.conv 有 5579 个会话，但 snippet 一律截到 300 字（3950 个已满上限）；
--     平均 35.8 条消息、最长 5619 条的会话，只留 300 字摘要。
--   · 应用侧会话粗筛是 `title ilike %kw% or snippet ilike %kw%`
--     （app/service.py _coarse_candidates 的 conv_hit）。
--   · 结果：搜「记忆」只有 162/5579 个会话的 snippet 命中（2.9%），
--     搜「检索」只有 49 个（0.9%）。内容在库里，但搜不到。
--
-- 方案：建会话级倒排表，把会话**全文**灌进 terms，用 GIN 走 term 命中。
--   · 行数 = 会话数（5579），不是消息数（105941）—— 一个会话一行。
--   · 写入侧：conv_message 触发器做**增量追加**（只对新消息分词），
--     不重算整个会话全文 —— 最大会话 389 万字符，全量重算不可接受。
--   · terms 封顶 1024 后，新词的增量追加会被丢弃（长会话的固有限制）。
--     补偿方案有三条：① 满 1024 时丢最旧、保最新 ② 封顶提到 4096（GIN 体积
--     同步涨到 ~200MB）③ 每日 CronJob 全量重刷 —— 尚未拍板。
--     当前状态：没有全量重刷 CronJob（集群里只有 mem-pg-backup），
--     已有 387 个会话触顶 1024，这部分会话的新内容目前搜不到。
--
-- 与 mem.search_doc 的关系：两者同 tokenizer（mem.sd_terms），口径一致。
--   mem.search_doc = 文档级；mem.conv_search = 会话级（全文）。
--
-- 代价：GIN 增约 100~250MB（取决于会话长度分布）。
-- =====================================================================

-- ---------------------------------------------------------------------
-- ① 表 + 索引
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS mem.conv_search (
    id            text PRIMARY KEY,           -- = mem.conv.id
    user_id       text,
    title         text,
    terms         text[],                    -- 会话全文 terms（上限 1024，同 sd_terms）
    message_count integer,
    created_at    timestamptz,
    updated_at    timestamptz,
    -- 删会话自动清倒排，不留孤儿（与 mem.search_doc → mem.doc 的级联同口径）。
    -- 写入侧 mem.sync_conv_search() 本就在 conv 行不存在时跳过，所以本外键不会
    -- 阻塞消息入库（消息先于会话到达的场景已由触发器自己挡掉）。
    CONSTRAINT conv_search_conv_fk FOREIGN KEY (id)
        REFERENCES mem.conv(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS conv_search_terms_gin ON mem.conv_search USING gin (terms);
CREATE INDEX IF NOT EXISTS conv_search_user_idx  ON mem.conv_search (user_id);

COMMENT ON TABLE mem.conv_search IS
  '会话级全文倒排：id = mem.conv.id，terms = 会话全文分词（上限 1024）。2026-12-30';

-- ---------------------------------------------------------------------
-- ② 触发器：conv_message 写入时增量追加该消息的词
--    · 只对新消息分词（sd_terms('', NEW.text)），不重算会话全文
--    · 保序去重（新增词排到末尾，标题词仍在最前）
--    · 封顶 1024，超出丢末尾（与 sd_terms 同一上限）
--    · conv 行不存在时跳过（消息先于会话写入的情况）
-- ---------------------------------------------------------------------
CREATE OR REPLACE FUNCTION mem.sync_conv_search()
 RETURNS trigger
 LANGUAGE plpgsql
AS $function$
DECLARE
    v_terms text[];
    v_conv  mem.conv%ROWTYPE;
BEGIN
    v_terms := mem.sd_terms('', NEW.text);
    IF v_terms IS NULL OR array_length(v_terms, 1) IS NULL THEN
        RETURN NEW;
    END IF;

    -- 会话行可能还没写入（消息先到）：等 conv 的触发器补行，这里跳过
    SELECT * INTO v_conv FROM mem.conv WHERE id = NEW.conversation_id;
    IF NOT FOUND THEN
        RETURN NEW;
    END IF;

    -- 用 INSERT ... ON CONFLICT：新会话直接建行。
    -- 不能只 UPDATE —— 否则新会话在 conv_search 里没有行，追加的词无处可落。
    INSERT INTO mem.conv_search
        (id, user_id, title, terms, message_count, created_at, updated_at)
    VALUES
        (v_conv.id, v_conv.user_id, v_conv.title, v_terms,
         v_conv.message_count, v_conv.created_at, now())
    ON CONFLICT (id) DO UPDATE SET
        terms = (
            SELECT array_agg(y.u ORDER BY y.ord)
            FROM (
                SELECT DISTINCT ON (u) u, ord
                FROM unnest(mem.conv_search.terms || EXCLUDED.terms)
                     WITH ORDINALITY AS t(u, ord)
            ) y
        )[1:1024],
        message_count = EXCLUDED.message_count,
        updated_at = now();
    RETURN NEW;
END;
$function$;

DROP TRIGGER IF EXISTS conv_message_conv_search_ai ON mem.conv_message;
CREATE TRIGGER conv_message_conv_search_ai
AFTER INSERT OR UPDATE OF text ON mem.conv_message
FOR EACH ROW EXECUTE FUNCTION mem.sync_conv_search();

-- 会话行创建/标题变更时也建行（否则没有消息的会话进不了倒排）
CREATE OR REPLACE FUNCTION mem.sync_conv_search_from_conv()
 RETURNS trigger
 LANGUAGE plpgsql
AS $function$
BEGIN
    INSERT INTO mem.conv_search
        (id, user_id, title, terms, message_count, created_at, updated_at)
    VALUES
        (NEW.id, NEW.user_id, NEW.title,
         (mem.sd_terms(NEW.title, coalesce(NEW.snippet, '')))[1:1024],
         NEW.message_count, NEW.created_at, NEW.updated_at)
    ON CONFLICT (id) DO UPDATE SET
        user_id    = EXCLUDED.user_id,
        title      = EXCLUDED.title,
        updated_at = EXCLUDED.updated_at;
    RETURN NEW;
END;
$function$;

DROP TRIGGER IF EXISTS conv_conv_search_ai ON mem.conv;
CREATE TRIGGER conv_conv_search_ai
AFTER INSERT OR UPDATE OF title, snippet ON mem.conv
FOR EACH ROW EXECUTE FUNCTION mem.sync_conv_search_from_conv();

-- ---------------------------------------------------------------------
-- ③ 回填：会话全文分词入表
--    有消息的会话用消息全文；无消息的会话（3340 个）用 snippet。
--    分批提交，避免长事务。
-- ---------------------------------------------------------------------
DO $$
DECLARE
    v_batch int := 0;
    v_rows  int := 0;
BEGIN
    LOOP
        WITH cand AS (
            SELECT c.id FROM mem.conv c
            ORDER BY md5(c.id)
            LIMIT 400 OFFSET (v_batch * 400)
        ),
        agg AS (
            SELECT c.id,
                   c.user_id, c.title, c.message_count, c.created_at, c.updated_at,
                   coalesce(m.msg_text, c.snippet, '') AS body
            FROM mem.conv c
            JOIN cand ON cand.id = c.id
            LEFT JOIN LATERAL (
                SELECT string_agg(mm.text, ' ' ORDER BY mm.seq) AS msg_text
                FROM mem.conv_message mm
                WHERE mm.conversation_id = c.id
            ) m ON TRUE
        )
        INSERT INTO mem.conv_search (id, user_id, title, terms, message_count, created_at, updated_at)
        SELECT a.id, a.user_id, a.title,
               (mem.sd_terms(a.title, a.body))[1:1024],
               a.message_count, a.created_at, a.updated_at
        FROM agg a
        ON CONFLICT (id) DO UPDATE SET
            user_id       = EXCLUDED.user_id,
            title         = EXCLUDED.title,
            terms         = EXCLUDED.terms,
            message_count = EXCLUDED.message_count,
            updated_at    = EXCLUDED.updated_at;
        GET DIAGNOSTICS v_rows = ROW_COUNT;
        v_batch := v_batch + 1;
        RAISE NOTICE 'conv_search batch % rows=%', v_batch, v_rows;
        EXIT WHEN v_rows = 0 OR v_batch >= 40;
    END LOOP;
    RAISE NOTICE 'conv_search backfill done, % batches', v_batch;
END $$;

-- ---------------------------------------------------------------------
-- ④ 校验
-- ---------------------------------------------------------------------
\echo '=== 校验：规模与词条 ==='
SELECT count(*) AS convs,
       count(*) FILTER (WHERE message_count > 0) AS with_msg,
       count(*) FILTER (WHERE array_length(terms, 1) = 1024) AS at_1024,
       sum(array_length(terms, 1)) AS total_terms,
       avg(array_length(terms, 1))::numeric(10,1) AS avg_terms
FROM mem.conv_search;

\echo '=== 校验：与 mem.conv 一一对应（两侧差集必须为 0）==='
SELECT (SELECT count(*) FROM mem.conv c
        WHERE NOT EXISTS (SELECT 1 FROM mem.conv_search s WHERE s.id = c.id)) AS missing_in_search,
       (SELECT count(*) FROM mem.conv_search s
        WHERE NOT EXISTS (SELECT 1 FROM mem.conv c WHERE c.id = s.id)) AS orphan_in_search;

\echo '=== 校验：会话层可见率（旧=只查 300 字 snippet / 新=全文倒排）==='
SELECT
    (SELECT count(*) FROM mem.conv
      WHERE snippet ILIKE '%记忆%' OR snippet ILIKE '%检索%' OR snippet ILIKE '%部署%'
         OR snippet ILIKE '%数据库%' OR snippet ILIKE '%触发器%') AS old_snippet_hit,
    (SELECT count(*) FROM mem.conv_search
      WHERE terms && ARRAY['记忆','检索','部署','数据库','触发器']::text[]) AS new_fulltext_hit,
    (SELECT count(*) FROM mem.conv) AS total_convs;

\echo '=== 校验：GIN 索引体积 ==='
SELECT indexrelname, pg_size_pretty(pg_relation_size(indexrelid)) AS size
FROM pg_stat_user_indexes
WHERE schemaname = 'mem' AND indexrelname LIKE 'conv_search%'
ORDER BY pg_relation_size(indexrelid) DESC;
