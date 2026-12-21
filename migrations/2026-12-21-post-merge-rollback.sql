-- 2026-12-21 组织岗位收敛（方案 A）回滚
--
-- 用途：把 mem.post / mem.ai_roster 精确还原到 2026-12-21-post-merge.sql 执行前。
-- 前提：迁移脚本第 0 步的快照表 mem._bak_post_pre_merge_20261221 存在且未被手工清。
-- 说明：org_post / org_post_holder 全程**未被修改**，无需恢复；本脚本也不 drop 备份表
--       （保留供审计，确认无需要清理时另行授权）。

BEGIN;

-- ── 1. mem.post 还原：删掉「被合并过的旧行」+「合并新增行」，再按快照回填 ────
DELETE FROM mem.post
 WHERE user_id = 'owner'
   AND (id IN (SELECT id FROM mem._bak_post_pre_merge_20261221)
        OR org_source_id <> '');

INSERT INTO mem.post
  (id, user_id, name, duties, rules_refs, context_pack_path, handover_doc_path,
   bound_tool, role, preferred_order, enabled, migrated_from, updated_at)
SELECT id, user_id, name, duties, rules_refs, context_pack_path, handover_doc_path,
       bound_tool, role, preferred_order, enabled, migrated_from, updated_at
  FROM mem._bak_post_pre_merge_20261221;

-- ── 2. 去掉新增列与约束 ─────────────────────────────────────────────────────
ALTER TABLE mem.post DROP CONSTRAINT IF EXISTS post_status_ck;
DROP INDEX IF EXISTS mem.ux_post_user_post_key;
ALTER TABLE mem.post DROP COLUMN IF EXISTS post_key;
ALTER TABLE mem.post DROP COLUMN IF EXISTS title;
ALTER TABLE mem.post DROP COLUMN IF EXISTS description;
ALTER TABLE mem.post DROP COLUMN IF EXISTS do_rules;
ALTER TABLE mem.post DROP COLUMN IF EXISTS dont_rules;
ALTER TABLE mem.post DROP COLUMN IF EXISTS plan_refs;
ALTER TABLE mem.post DROP COLUMN IF EXISTS context_pack;
ALTER TABLE mem.post DROP COLUMN IF EXISTS deliverable_spec;
ALTER TABLE mem.post DROP COLUMN IF EXISTS status;
ALTER TABLE mem.post DROP COLUMN IF EXISTS org_source_id;
ALTER TABLE mem.post DROP COLUMN IF EXISTS merged_at;

-- ── 3. 任职表移除（数据仍在 org_post_holder，原样未动）────────────────────────
DROP TABLE IF EXISTS mem.post_holder;

-- ── 4. ai_roster 新增列移除 ──────────────────────────────────────────────────
ALTER TABLE mem.ai_roster DROP COLUMN IF EXISTS post_ids;

COMMIT;

-- 自检：mem.post 行数应等于快照行数；org_post/org_post_holder 未受影响。
SELECT 'post_rows_after_rollback' AS k, count(*) AS v FROM mem.post WHERE user_id='owner'
UNION ALL SELECT 'snapshot_rows',          count(*) FROM mem._bak_post_pre_merge_20261221
UNION ALL SELECT 'org_rows',               count(*) FROM mem.org_post WHERE user_id='owner';
