-- 2026-12-30 搜索倒排层（mem.search_doc）建表 + 分词 + 同步触发器
--
-- 背景（2026-12-30 治理 P1 缺口）：
--   mem.search_doc 表、mem.sd_terms()、mem.sync_search_doc()、search_doc_doc_ai 触发器
--   此前全部只存在于线上库，未纳入版本控制。环境重建 / 迁移 / 新集群部署会静默丢失，
--   导致「有 doc 无 search_doc」或「倒排不刷新」。
--
-- 本文件把这层完整固化（幂等：可在事务内重复执行）。
--
-- 一致性设计：
--   ① search_doc.path 外键 → doc.path，ON DELETE CASCADE ON UPDATE CASCADE
--      → 删除 doc 自动清 search_doc，不留孤儿；改 path 自动跟随。
--   ② doc 表上的 AFTER INSERT/DELETE/UPDATE 触发器负责写 search_doc
--      → 倒排永远由 doc 派生，不会出现「索引有、文档无」。
--   ③ terms 长度硬封顶 512，避免超长文档把 GIN 撑爆。
--
-- 已知局限（2026-12-30 实测，修复方案见决策卡）：
--   sd_terms() 的 array_agg 无 ORDER BY，末尾 [1:512] 截断在 token 总数 >512 的长文档上
--   会丢弃正文实词（985 条触顶文档平均丢弃 81.6% 正文实词、49/60 条丢标题实词）。
--   本文件保持线上现行行为不变，避免未拍板就改动线上召回。
--
-- 本文件的函数定义由线上 pg_get_functiondef 原样导出（2026-12-30），非手抄。

-- ============================================================
-- 1. 表结构
-- ============================================================
create table if not exists mem.search_doc (
    path        text primary key,
    user_id     text not null,
    terms       text[] not null default '{}',
    kind        text,
    updated_at  timestamptz,
    visibility  text,
    item_state  text not null default 'active'
);

create index if not exists search_doc_terms_gin on mem.search_doc using gin (terms);

-- 外键：doc 删除 → search_doc 自动清理；doc.path 改名 → 自动跟随
do $$
begin
  if not exists (
    select 1 from pg_constraint
    where conname = 'search_doc_doc_fk' and conrelid = 'mem.search_doc'::regclass
  ) then
    alter table mem.search_doc
      add constraint search_doc_doc_fk
      foreign key (path) references mem.doc(path)
      on update cascade on delete cascade;
  end if;
end $$;

-- ============================================================
-- 2. 分词函数 mem.sd_terms(title, body) -> text[]
--    口径与查询侧 app/service.py::_gram_terms 对应（中文 2-gram + 小写英文词）
-- ============================================================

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

-- ============================================================
-- 3. 同步触发器函数 mem.sync_search_doc()
-- ============================================================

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

-- ============================================================
-- 4. 触发器（幂等：先 DROP 再 CREATE）
-- ============================================================
drop trigger if exists search_doc_doc_ai on mem.doc;

create trigger search_doc_doc_ai
after insert or delete or update of path, kind, title, body, user_id, visibility, updated_at
on mem.doc
for each row execute function mem.sync_search_doc();

-- ============================================================
-- 5. 回填（幂等）：把已有 doc 的倒排补齐
-- ============================================================
insert into mem.search_doc (path, user_id, terms, kind, updated_at, visibility, item_state)
select d.path, d.user_id, (mem.sd_terms(d.title, d.body))[1:512],
       d.kind, d.updated_at, d.visibility,
       case when d.path like '%/pending/%' then 'pending'
            when d.path like '%/rejected/%' then 'rejected'
            else 'active' end
from mem.doc d
on conflict (path) do update set
    user_id    = excluded.user_id,
    terms      = excluded.terms,
    kind       = excluded.kind,
    updated_at = excluded.updated_at,
    visibility = excluded.visibility,
    item_state = excluded.item_state;
