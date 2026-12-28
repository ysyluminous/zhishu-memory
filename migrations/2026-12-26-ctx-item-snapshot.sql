-- 2026-12-26 上下文归一 P0：上下文分块库 + 统一检查点/分类计量
--
-- 背景：账号主拍板「上下文引擎归一收口」——所有 winTool / Flutter / mem 入口
--       （AI 对话、团队群聊/任务/目标、本地 Qwen4 runner、DSH 插件）共用同一套
--       上下文分块与压缩检查点，不再各自维护摘要。
-- 口径：
--   mem.ctx_item      上下文分块（岗位/员工/目标/任务/会话各 scope 的可注入块）
--   mem.ctx_snapshot  给模型看的检查点/组装快照 + 分类 token/缓存命中计量
-- 约束：
--   - 纯 additive 新表；不改任何存量表、不迁移存量数据、不硬删原始轨迹。
--   - 知识真源仍是 mem.doc / mem.rule / mem.idea / mem.edge / mem.skill；
--     ctx_item 只存上下文摘要/短块，长文用 ref_path 指向 mem.doc。
--   - mem.post.context_pack / mem.team_crew.meta 等原字段保留兼容，不删列。
-- 幂等：全部 create table/index if not exists，可重复执行。
-- 回滚：migrations/2026-12-26-ctx-item-snapshot-rollback.sql（先备份两张表）。

BEGIN;

-- ── 1) 上下文分块库 ────────────────────────────────────────────────────────
create table if not exists mem.ctx_item (
    id              text primary key,                       -- ci-<yyyymmdd>-<hex8>
    user_id         text        not null default 'owner',
    scope_kind      text        not null default 'global',  -- global|post|crew|agent|goal|task|session
    scope_id        text        not null default '',        -- post:xxx / crew-xxx / t-... / goal-... / session id; global 为空
    ctx_type        text        not null default 'uncategorized', -- rule|profile|skill|procedure|fact|decision|summary|handover|tool_output|message|artifact|preference|affinity|uncategorized
    title           text        not null default '',
    body            text        not null default '',        -- 短内容正文；长文只存摘要，ref_path 指向 mem.doc
    ref_path        text        not null default '',        -- mem.doc.path 或来源指针
    tokens_est      integer     not null default 0,         -- 估算 token 成本（预算选择用）
    stability       text        not null default 'dynamic', -- static(缓存前缀稳定层)|semi|dynamic
    ctx_source      text        not null default 'manual',  -- manual|llm|deterministic|import
    source_refs     jsonb       not null default '[]'::jsonb, -- [{"kind":"trace|session|task|event|doc","id":"...","seq":1}]
    tags            jsonb       not null default '[]'::jsonb, -- 任务标签/实体/工具，用于亲和路由与检索
    content_hash    text        not null default '',        -- 归一化正文 sha256（去重/缓存）
    version         integer     not null default 1,
    supersedes_id   text        not null default '',        -- 被本块替代的旧块 id
    quality         numeric(4,2) not null default 0.50,      -- 0..1 质量/证据分（自审+审计复核）
    importance      integer     not null default 3,         -- 1..5 重要度
    use_count       integer     not null default 0,         -- 被注入次数
    hit_count       integer     not null default 0,         -- 被命中/引用次数
    last_used_at    timestamptz,
    status          text        not null default 'candidate', -- candidate|active|pinned|stale|archived|rejected
    reviewed_by     text        not null default '',        -- 自审/审计专员 id（如 post:mem-auditor）
    reviewed_at     timestamptz,
    review_note     text        not null default '',
    expires_at      timestamptz,
    meta            jsonb       not null default '{}'::jsonb,
    created_at      timestamptz not null default now(),
    updated_at      timestamptz not null default now()
);

alter table mem.ctx_item drop constraint if exists ctx_item_scope_ck;
alter table mem.ctx_item add constraint ctx_item_scope_ck
    check (scope_kind in ('global','post','crew','agent','goal','task','session'));

alter table mem.ctx_item drop constraint if exists ctx_item_stability_ck;
alter table mem.ctx_item add constraint ctx_item_stability_ck
    check (stability in ('static','semi','dynamic'));

alter table mem.ctx_item drop constraint if exists ctx_item_status_ck;
alter table mem.ctx_item add constraint ctx_item_status_ck
    check (status in ('candidate','active','pinned','stale','archived','rejected'));

alter table mem.ctx_item drop constraint if exists ctx_item_quality_ck;
alter table mem.ctx_item add constraint ctx_item_quality_ck
    check (quality >= 0 and quality <= 1);

alter table mem.ctx_item drop constraint if exists ctx_item_importance_ck;
alter table mem.ctx_item add constraint ctx_item_importance_ck
    check (importance between 1 and 5);

alter table mem.ctx_item drop constraint if exists ctx_item_usage_ck;
alter table mem.ctx_item add constraint ctx_item_usage_ck
    check (tokens_est >= 0 and version >= 1 and use_count >= 0 and hit_count >= 0);

-- 同 scope 同内容只允许一个 active/pinned 块（候选块可并存，复核后合并）
create unique index if not exists ux_ctx_item_active_dedupe
    on mem.ctx_item (user_id, scope_kind, scope_id, content_hash)
    where content_hash <> '' and status in ('active','pinned');

create index if not exists idx_ctx_item_scope
    on mem.ctx_item (user_id, scope_kind, scope_id, status, importance desc, updated_at desc);
create index if not exists idx_ctx_item_type
    on mem.ctx_item (user_id, ctx_type, status);
create index if not exists idx_ctx_item_tags
    on mem.ctx_item using gin (tags);
create index if not exists idx_ctx_item_source_refs
    on mem.ctx_item using gin (source_refs);

comment on table mem.ctx_item is
    '2026-12-26 上下文归一：可注入上下文分块库（岗位/员工/目标/任务/会话）；知识真源仍为 doc/rule/idea/edge/skill';
comment on column mem.ctx_item.stability is
    '缓存前缀顺序：static 放最前（规则/岗位静态包/技能），dynamic 放尾部（检查点/最近原文/工具结果）';
comment on column mem.ctx_item.status is
    'candidate=待审候选；active=可用；pinned=常驻必带；stale=过期降权；archived/rejected=软归档（不硬删原始轨迹）';

-- ── 2) 统一检查点 / 上下文组装快照 + 分类计量 ─────────────────────────────
create table if not exists mem.ctx_snapshot (
    id                  text primary key,                    -- cs-<yyyymmdd>-<hex8>
    user_id             text        not null default 'owner',
    surface             text        not null default 'ai_chat', -- ai_chat|team_chat|team_flow|goal|task|agent_run|qwen4_runner|opencode|other
    session_id          text        not null default '',
    goal_id             text        not null default '',
    task_id             text        not null default '',
    post_id             text        not null default '',
    crew_id             text        not null default '',
    room_id             text        not null default '',
    ai_id               text        not null default '',
    model_id            text        not null default '',       -- 展示 model_id（如 deepseek/deepseek-v4.1-flash）
    model_pk            text        not null default '',       -- mem.llm_model.id
    vendor              text        not null default '',
    checkpoint_seq      integer     not null default 0,        -- 该 surface/session 第几次检查点（0=仅组装未压缩）
    covers_from_seq     bigint,                                -- 摘要覆盖旧消息 seq 起点（可空）
    covers_to_seq       bigint,                                -- 摘要覆盖旧消息 seq 终点（可空）
    summary             jsonb       not null default '{}'::jsonb, -- 结构化交接摘要 {objective,requirements,decisions,completed,active,blocked,next_move,relevant_files,important_context}
    summary_text        text        not null default '',       -- 兼容纯文本摘要（LLM 原文或确定性摘要）
    summary_source      text        not null default 'none',   -- none|llm|deterministic|manual
    prompt_prefix_hash  text        not null default '',       -- 静态前缀 sha256（缓存命中观测）
    categories          jsonb       not null default '[]'::jsonb, -- [{"key","label","tokens","chars","pct","items"}]
    tokens              jsonb       not null default '{}'::jsonb, -- {used,window,prompt_tokens,cache_read,...}
    budget_tokens       bigint      not null default 0,
    window_tokens       bigint      not null default 0,
    usage_pct           numeric(6,2) not null default 0,       -- 0..100
    cache_hit_pct       numeric(6,2) not null default 0,       -- 0..100
    trigger             text        not null default 'manual', -- assemble|auto40|auto50|auto60|overflow|manual|handover
    created_at          timestamptz not null default now()
);

alter table mem.ctx_snapshot drop constraint if exists ctx_snapshot_surface_ck;
alter table mem.ctx_snapshot add constraint ctx_snapshot_surface_ck
    check (surface in ('ai_chat','team_chat','team_flow','goal','task','agent_run','qwen4_runner','opencode','other'));

alter table mem.ctx_snapshot drop constraint if exists ctx_snapshot_source_ck;
alter table mem.ctx_snapshot add constraint ctx_snapshot_source_ck
    check (summary_source in ('none','llm','deterministic','manual'));

alter table mem.ctx_snapshot drop constraint if exists ctx_snapshot_trigger_ck;
alter table mem.ctx_snapshot add constraint ctx_snapshot_trigger_ck
    check (trigger in ('assemble','auto40','auto50','auto60','overflow','manual','handover'));

alter table mem.ctx_snapshot drop constraint if exists ctx_snapshot_pct_ck;
alter table mem.ctx_snapshot add constraint ctx_snapshot_pct_ck
    check (usage_pct >= 0 and usage_pct <= 100 and cache_hit_pct >= 0 and cache_hit_pct <= 100
           and budget_tokens >= 0 and window_tokens >= 0);

create index if not exists idx_ctx_snapshot_session
    on mem.ctx_snapshot (user_id, surface, session_id, created_at desc);
create index if not exists idx_ctx_snapshot_goal
    on mem.ctx_snapshot (user_id, goal_id, created_at desc) where goal_id <> '';
create index if not exists idx_ctx_snapshot_task
    on mem.ctx_snapshot (user_id, task_id, created_at desc) where task_id <> '';
create index if not exists idx_ctx_snapshot_post
    on mem.ctx_snapshot (user_id, post_id, created_at desc) where post_id <> '';
create index if not exists idx_ctx_snapshot_crew
    on mem.ctx_snapshot (user_id, crew_id, created_at desc) where crew_id <> '';

comment on table mem.ctx_snapshot is
    '2026-12-26 上下文归一：统一检查点/组装快照 + 分类 token 与缓存命中计量（OpenCode 式可视化数据源）';
comment on column mem.ctx_snapshot.categories is
    '分类用量：[{key:rules|post_pack|skill|checkpoint|messages|tool_output|thinking|files|mcp|uncategorized, label, tokens, chars, pct, items}]';
comment on column mem.ctx_snapshot.summary is
    '结构化交接摘要：目标/需求/决定/已完成/进行中/阻塞/下一步/相关文件/重要上下文；可跨员工交接';

COMMIT;

-- 自检（期望 2/2/8/8 或以上；table/idx 计数按库内实际）
select 'ctx_item_table' as t, count(*)::int as n from information_schema.tables
 where table_schema = 'mem' and table_name = 'ctx_item'
union all select 'ctx_snapshot_table', count(*)::int from information_schema.tables
 where table_schema = 'mem' and table_name = 'ctx_snapshot'
union all select 'ctx_item_idx', count(*)::int from pg_indexes
 where schemaname = 'mem' and tablename = 'ctx_item'
union all select 'ctx_snapshot_idx', count(*)::int from pg_indexes
 where schemaname = 'mem' and tablename = 'ctx_snapshot';
