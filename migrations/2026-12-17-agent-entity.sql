-- 智枢记忆：智能体实体（A1 / t-20261217-50e7d7，父卡 t-20261217-bd95e2）
--
-- 背景：现状「会话」被当成智能体用——新建会话即白板，规则散落在会话上下文里，
--       自动压缩后漂移/丢失。本迁移建立持久「智能体实体」层：身份、派生链、
--       记忆 scope 元数据。记忆分层本身零 DDL：由 mem.doc.path 前缀表达
--       （agents/<agent_id>/ 私有、shared/ 共享、其余=用户公共底层）。
--
-- 幂等：全部 if not exists，可重复执行。
-- 库：仅本地 docker（zhishu-mem-pg / db=mem）；执行时 --dsn 显式指向本地。
-- 回滚：2026-12-17-agent-entity-rollback.sql

create table if not exists mem.agent_entity (
    id              text primary key,                   -- a-<yyyymmdd>-<rand6>
    user_id         text not null default 'owner',
    name            text not null,
    parent_agent_id text not null default '',           -- 派生来源；空=顶层智能体
    model           text not null default '',           -- 默认模型（可空=继承全局）
    vendor          text not null default '',
    status          text not null default 'active',     -- active | idle | archived
    memory_scope    jsonb not null default '{}'::jsonb, -- {inherit_shared:true, extra_prefixes:[...]} 展示/扩展用
    ruleset_ref     text not null default '',           -- 规则集引用（A2 落地前可空）
    brief           text not null default '',
    created_by      text not null default 'owner',
    created_at      timestamptz not null default now(),
    updated_at      timestamptz not null default now(),
    last_active     timestamptz
);

create index if not exists agent_entity_user_idx  on mem.agent_entity (user_id, status);
create index if not exists agent_entity_parent_idx on mem.agent_entity (parent_agent_id);

comment on table mem.agent_entity is '智能体实体（A1）：持久身份与派生链；记忆 scope 由 mem.doc.path 前缀推导';
comment on column mem.agent_entity.memory_scope is '展示/扩展元数据；检索过滤的权威口径是 path 前缀（agents/<id>/、shared/）';
comment on column mem.agent_entity.ruleset_ref is 'A2 规则继承落地前的占位引用';
