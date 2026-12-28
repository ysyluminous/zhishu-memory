-- 2026-12-26 账号主授权台账（owner_grant）：记录「这类授权我已允许」，避免同类操作重复请示；
-- 同时保留撤销/过期/次数/硬红线排除，不替代逐次执行审计。
--
-- 口径：
--   * scope：操作类别（如 release.prod / db.migrate.prod / model.vendor.add 等，小写 . _ : -）；
--   * resource：具体资源（如 repo 名/服务名；空 = 该 scope 通用）；
--   * constraints jsonb：执行前必须满足的前置（如 require_backup/require_tests/require_rollback_tag）；
--   * reason/evidence：账号主授权原话/锚点；granted_by=owner；
--   * expires_at / max_uses：可选到期与次数；revoked_*：撤销留痕；
--   * 硬红线（secrets.* / data.delete / db.drop / billing.* / spend.* / security.expose /
--     prod.bypass_backup / prod.bypass_approval）不可预授权，代码里 grant_create/grant_check 拒绝。
-- 幂等：create table/index if not exists；回滚见 2026-12-26-owner-grant-rollback.sql。

BEGIN;

create table if not exists mem.owner_grant (
    id            text primary key,                      -- grant-<yyyymmdd>-<hex>
    user_id       text        not null default 'owner',
    scope         text        not null,                  -- 操作类别：release.prod 等
    resource      text        not null default '',       -- repo/服务名；空=通用
    effect        text        not null default 'allow',  -- 预留；当前仅 allow
    constraints   jsonb       not null default '{}'::jsonb,
    reason        text        not null default '',
    evidence      text        not null default '',       -- 账号主原话/消息锚点
    status        text        not null default 'active', -- active|revoked|expired
    granted_by    text        not null default 'owner',
    valid_from    timestamptz not null default now(),
    expires_at    timestamptz,
    max_uses      integer,
    used_count    integer     not null default 0,
    last_used_at  timestamptz,
    revoked_at    timestamptz,
    revoked_by    text        not null default '',
    revoke_reason text        not null default '',
    created_at    timestamptz not null default now(),
    updated_at    timestamptz not null default now()
);
alter table mem.owner_grant drop constraint if exists owner_grant_status_ck;
alter table mem.owner_grant add constraint owner_grant_status_ck
    check (status in ('active','revoked','expired'));
alter table mem.owner_grant drop constraint if exists owner_grant_effect_ck;
alter table mem.owner_grant add constraint owner_grant_effect_ck
    check (effect in ('allow'));
alter table mem.owner_grant drop constraint if exists owner_grant_uses_ck;
alter table mem.owner_grant add constraint owner_grant_uses_ck
    check ((max_uses is null or max_uses >= 1) and used_count >= 0);
create index if not exists idx_owner_grant_user_scope
    on mem.owner_grant (user_id, scope, status, created_at desc);
create index if not exists idx_owner_grant_user_resource
    on mem.owner_grant (user_id, resource, status);

comment on table mem.owner_grant is
'2026-12-26 账号主授权台账：scope+resource+constraints+evidence+有效期/次数；硬红线不可预授权';

COMMIT;

-- 自检（期望 1/1）
select 'owner_grant_table' as t, count(*) from information_schema.tables
 where table_schema='mem' and table_name='owner_grant'
union all select 'owner_grant_idx', count(*) from pg_indexes
 where schemaname='mem' and indexname='idx_owner_grant_user_scope';
