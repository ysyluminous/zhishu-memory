-- 2026-12-21 组织岗位收敛（方案 A：两层——mem.post 岗位定义 + ai_roster 通道）
--
-- 背景：mem.post（职能层）与 mem.org_post（组织层）字段重叠、双份职责、映射靠猜。
-- 目标：把 mem.org_post / mem.org_post_holder 的字段**增量并入** mem.post（及新建
--       mem.post_holder、ai_roster.post_ids），org_* 原表**原地保留只读**作为备份，
--       做到字段级可回滚、零丢失。本脚本可重复执行（幂等）。
--
-- 字段级去向（org_post → mem.post）：
--   title            → title           （mem.post 原无此列，新增）
--   description      → description     （新增列；mem.post.duties 已有值时**不覆盖**）
--   do_rules         → do_rules        （新增列）
--   dont_rules       → dont_rules      （新增列）
--   rule_refs        → rules_refs      （jsonb 并集去重，保真不丢）
--   plan_refs        → plan_refs       （新增列，jsonb 并集去重）
--   context_pack     → context_pack    （新增 jsonb 列；同名键 mem 优先，缺键补齐）
--   deliverable_spec → deliverable_spec（新增列）
--   status           → status          （新增列 + check）
--   post_key         → post_key        （新增列 + 部分唯一索引）
--   （来源可追溯）    → org_source_id = org_post.id
-- org_post_holder → mem.post_holder（post_id 改指 mem.post.id，全字段搬运 +
--                     source_org_post_id/source_org_holder_id 留痕）
-- ai_roster        → 新增 post_ids jsonb（由现任 post_holder 聚合，保留一人多职；
--                     meta.migrated_to 原样保留）
--
-- 映射口径（**只认 id/post_key，不猜名字**）：
--   1) org_post.id        = mem.post.id
--   2) org_post.post_key  = mem.post.post_key
--   3) 'post:'||post_key  = mem.post.id
--   命中 → UPDATE 补空；未命中 → INSERT 新行 id='post:'||post_key。
--
-- 回滚见 2026-12-21-post-merge-rollback.sql（用迁移前的备份快照精确还原）。

BEGIN;

-- ── 0. 迁移前快照（幂等：仅在快照表不存在时建；建后不再覆盖）─────────────
CREATE TABLE IF NOT EXISTS mem._bak_post_pre_merge_20261221 AS
  SELECT * FROM mem.post;
CREATE TABLE IF NOT EXISTS mem._bak_org_post_20261221 AS
  SELECT * FROM mem.org_post;
CREATE TABLE IF NOT EXISTS mem._bak_org_post_holder_20261221 AS
  SELECT * FROM mem.org_post_holder;

-- ── 1. mem.post 补列（全部 if not exists，默认空/默认 active）────────────────
ALTER TABLE mem.post ADD COLUMN IF NOT EXISTS post_key         text   NOT NULL DEFAULT '';
ALTER TABLE mem.post ADD COLUMN IF NOT EXISTS title            text   NOT NULL DEFAULT '';
ALTER TABLE mem.post ADD COLUMN IF NOT EXISTS description      text   NOT NULL DEFAULT '';
ALTER TABLE mem.post ADD COLUMN IF NOT EXISTS do_rules         text   NOT NULL DEFAULT '';
ALTER TABLE mem.post ADD COLUMN IF NOT EXISTS dont_rules       text   NOT NULL DEFAULT '';
ALTER TABLE mem.post ADD COLUMN IF NOT EXISTS plan_refs        jsonb  NOT NULL DEFAULT '[]'::jsonb;
ALTER TABLE mem.post ADD COLUMN IF NOT EXISTS context_pack     jsonb  NOT NULL DEFAULT '{}'::jsonb;
ALTER TABLE mem.post ADD COLUMN IF NOT EXISTS deliverable_spec text   NOT NULL DEFAULT '';
ALTER TABLE mem.post ADD COLUMN IF NOT EXISTS status           text   NOT NULL DEFAULT 'active';
ALTER TABLE mem.post ADD COLUMN IF NOT EXISTS org_source_id    text   NOT NULL DEFAULT '';
ALTER TABLE mem.post ADD COLUMN IF NOT EXISTS merged_at        timestamptz;

ALTER TABLE mem.post DROP CONSTRAINT IF EXISTS post_status_ck;
ALTER TABLE mem.post ADD CONSTRAINT post_status_ck
  CHECK (status IN ('active','idle','archived'));

-- post_key 唯一（仅非空参与）：同一 user 下 key 不重复
CREATE UNIQUE INDEX IF NOT EXISTS ux_post_user_post_key
  ON mem.post (user_id, post_key) WHERE post_key <> '';

COMMENT ON COLUMN mem.post.org_source_id IS '合并自 mem.org_post.id（来源留痕，便于回滚/审计）';

-- 回填既有行的 post_key（id 形如 post:xxx）
UPDATE mem.post SET post_key =
  CASE WHEN position(':' in id) > 0 THEN substring(id from position(':' in id) + 1) ELSE id END
WHERE post_key = '';

-- ── 2. 字段级增量合并 org_post → mem.post（INSERT 新行 or UPDATE 补空）────────
INSERT INTO mem.post
  (id, user_id, name, duties, rules_refs, context_pack_path, handover_doc_path,
   bound_tool, role, preferred_order, enabled, migrated_from, updated_at,
   post_key, title, description, do_rules, dont_rules, plan_refs, context_pack,
   deliverable_spec, status, org_source_id, merged_at)
SELECT
  COALESCE(matched.id, 'post:' || o.post_key),           -- 目标 id
  o.user_id,
  COALESCE(matched.id, o.title),                          -- insert 时 name=title
  COALESCE(matched.id, o.description),                    -- insert 时 duties=description
  o.rule_refs,
  '', '', '',
  COALESCE(matched.role, 'worker'),
  COALESCE(matched.preferred_order, 80),
  COALESCE(matched.enabled, true),
  '', now(),
  o.post_key, o.title, o.description, o.do_rules, o.dont_rules,
  o.plan_refs, o.context_pack, o.deliverable_spec, o.status,
  o.id, now()
FROM mem.org_post o
LEFT JOIN LATERAL (
  SELECT p.id, p.role, p.preferred_order, p.enabled
  FROM mem.post p
  WHERE p.user_id = o.user_id
    AND (p.id = o.id OR p.post_key = o.post_key OR p.id = 'post:' || o.post_key)
  ORDER BY CASE WHEN p.id = o.id THEN 0 WHEN p.post_key = o.post_key THEN 1 ELSE 2 END
  LIMIT 1
) matched ON TRUE
ON CONFLICT (id) DO UPDATE SET
  name            = CASE WHEN coalesce(mem.post.name,'')='' THEN excluded.name ELSE mem.post.name END,
  duties          = CASE WHEN coalesce(mem.post.duties,'')='' THEN excluded.duties ELSE mem.post.duties END,
  title           = coalesce(nullif(mem.post.title,''), excluded.title),
  description     = coalesce(nullif(mem.post.description,''), excluded.description),
  do_rules        = coalesce(nullif(mem.post.do_rules,''), excluded.do_rules),
  dont_rules      = coalesce(nullif(mem.post.dont_rules,''), excluded.dont_rules),
  deliverable_spec= coalesce(nullif(mem.post.deliverable_spec,''), excluded.deliverable_spec),
  status          = coalesce(nullif(mem.post.status,''), excluded.status),
  rules_refs      = (SELECT coalesce(jsonb_agg(DISTINCT x), '[]'::jsonb)
                       FROM jsonb_array_elements(coalesce(mem.post.rules_refs,'[]'::jsonb)
                                             || coalesce(excluded.rules_refs,'[]'::jsonb)) AS x),
  plan_refs       = (SELECT coalesce(jsonb_agg(DISTINCT x), '[]'::jsonb)
                       FROM jsonb_array_elements(coalesce(mem.post.plan_refs,'[]'::jsonb)
                                             || coalesce(excluded.plan_refs,'[]'::jsonb)) AS x),
  context_pack    = coalesce(excluded.context_pack,'{}'::jsonb) || coalesce(mem.post.context_pack,'{}'::jsonb),
  post_key        = CASE WHEN mem.post.post_key='' THEN excluded.post_key ELSE mem.post.post_key END,
  org_source_id   = CASE WHEN mem.post.org_source_id='' THEN excluded.org_source_id ELSE mem.post.org_source_id END,
  merged_at       = now(),
  updated_at      = now();

-- ── 3. 任职关系迁到 mem.post_holder（post_id 改指 mem.post.id，全字段留痕）────
CREATE TABLE IF NOT EXISTS mem.post_holder (
  id                 bigserial PRIMARY KEY,
  user_id            text NOT NULL DEFAULT 'owner',
  post_id            text NOT NULL,          -- 指向 mem.post.id（合并后目标）
  roster_id          text NOT NULL DEFAULT '',
  provider_desc      text NOT NULL DEFAULT '',
  started_at         timestamptz NOT NULL DEFAULT now(),
  ended_at           timestamptz,
  switch_reason      text NOT NULL DEFAULT '',
  source_org_post_id text NOT NULL DEFAULT '',
  source_org_holder_id bigint NOT NULL DEFAULT 0,
  created_at         timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_post_holder_now ON mem.post_holder (user_id, post_id, ended_at);

INSERT INTO mem.post_holder
  (user_id, post_id, roster_id, provider_desc, started_at, ended_at, switch_reason,
   source_org_post_id, source_org_holder_id, created_at)
SELECT h.user_id, p.id, h.roster_id, h.provider_desc, h.started_at, h.ended_at,
       h.switch_reason, o.id, h.id, h.started_at
  FROM mem.org_post_holder h
  JOIN mem.org_post o        ON o.id = h.post_id AND o.user_id = h.user_id
  JOIN mem.post     p        ON p.user_id = h.user_id AND p.org_source_id = o.id
 WHERE NOT EXISTS (SELECT 1 FROM mem.post_holder ph WHERE ph.source_org_holder_id = h.id);

-- ── 4. ai_roster 增加 post_ids（现任多职全量保留；meta.migrated_to 不动）──────
ALTER TABLE mem.ai_roster ADD COLUMN IF NOT EXISTS post_ids jsonb NOT NULL DEFAULT '[]'::jsonb;
COMMENT ON COLUMN mem.ai_roster.post_ids IS '2026-12-21 收敛：该通道现任岗位 id 数组（来自 mem.post_holder）';

UPDATE mem.ai_roster a SET post_ids = agg.ids, updated_at = now()
FROM (
  SELECT ph.roster_id, jsonb_agg(ph.post_id ORDER BY ph.post_id) AS ids
    FROM mem.post_holder ph
   WHERE ph.ended_at IS NULL
   GROUP BY ph.roster_id
) agg
WHERE a.user_id = 'owner' AND a.id = agg.roster_id;

-- ── 5. 自检（期望：org_rows=post_with_source；holder_lost=0）─────────────────
SELECT 'org_rows'          AS k, count(*) AS v FROM mem.org_post WHERE user_id='owner'
UNION ALL SELECT 'post_with_org_source', count(*) FROM mem.post WHERE user_id='owner' AND org_source_id <> ''
UNION ALL SELECT 'post_rows_total',       count(*) FROM mem.post WHERE user_id='owner'
UNION ALL SELECT 'post_holder_rows',     count(*) FROM mem.post_holder
UNION ALL SELECT 'holder_lost',
  (SELECT count(*) FROM mem.org_post_holder h
    WHERE NOT EXISTS (SELECT 1 FROM mem.post_holder ph WHERE ph.source_org_holder_id = h.id))
UNION ALL SELECT 'roster_with_post_ids', count(*) FROM mem.ai_roster
  WHERE user_id='owner' AND jsonb_array_length(post_ids) > 0;

COMMIT;

-- 事后（人工/执行人）核对：每个 org_post 的 title/description/do/dont/context_pack/
-- plan_refs/deliverable_spec/status 都能在 mem.post.org_source_id = org_post.id 的行找到。
