-- 2026-12-21 团队群聊「岗位 → 员工实例」并发层（P1：多老大并行接待）
--
-- 背景：原实现一条消息内联同步跑 judge/brief/plan，单 worker 串行执行，
--       一条没跑完后面全堵（「打断不了、只能暂停第一个」）。
-- 目标：
--   1) 岗位（mem.post）是模板；员工（mem.team_crew）是岗位下的可复用实例
--      （总裁1号/总裁2号…；一个岗位可有多个员工）。
--   2) 消息进来先入队（mem.team_flow），立刻回执，后台线程池并发行接待。
--   3) 每条流程绑定一个 boss 员工；子卡绑定执行员工（collab_task.crew_id）。
--   4) 流程可取消（queued/running → cancelled），不再有全局 busy。
--
-- 口径：全部 if not exists / if exists，可重复执行；不带外键（与既有 collab 同风格）；
--       回滚见 2026-12-21-team-crew-rollback.sql。

BEGIN;

-- ── 1) 员工实例（岗位的可复用副本）─────────────────────────────────────────
create table if not exists mem.team_crew (
    id          text primary key,                        -- crew-<hex>
    user_id     text        not null default 'owner',
    post_id     text        not null default '',         -- mem.post.id（岗位=记忆模板）
    role        text        not null default 'worker',   -- boss | worker
    label       text        not null default '',         -- 显示名：总裁1号 / 运维2号
    ai_id       text        not null default '',         -- 通道（mem.ai_roster.id），可空
    state       text        not null default 'idle',     -- idle | busy | retired
    flow_id     text        not null default '',         -- 当前绑定的接待流程
    main_card   text        not null default '',         -- 最近一张主任务卡
    last_used_at timestamptz,
    meta        jsonb       not null default '{}'::jsonb,  -- 自有上下文（历史摘要）
    created_at  timestamptz not null default now(),
    updated_at  timestamptz not null default now()
);
alter table mem.team_crew drop constraint if exists team_crew_role_ck;
alter table mem.team_crew add constraint team_crew_role_ck
    check (role in ('boss','worker'));
alter table mem.team_crew drop constraint if exists team_crew_state_ck;
alter table mem.team_crew add constraint team_crew_state_ck
    check (state in ('idle','busy','retired'));
create index if not exists idx_team_crew_pool
    on mem.team_crew (user_id, post_id, role, state, last_used_at);
-- 编号唯一：跨进程也不会撞出两个「总裁1号」
create unique index if not exists idx_team_crew_label
    on mem.team_crew (user_id, post_id, label);

comment on table mem.team_crew is
'2026-12-21 岗位的员工实例池：一个岗位可有多名员工（总裁1号/2号…），队列复用或按需新建';

-- ── 2) 接待流程（消息级队列 + 取消）───────────────────────────────────────
create table if not exists mem.team_flow (
    id          text primary key,                        -- flow-<yyyymmdd>-<hex>
    user_id     text        not null default 'owner',
    room_id     text        not null default 'team-default',
    msg_id      bigint      not null default 0,         -- mem.team_message.id（人发的原话）
    crew_id     text        not null default '',         -- 接待的 boss 员工
    state       text        not null default 'queued',   -- queued|running|done|failed|cancelled
    intent      text        not null default '',         -- pending|chat|task
    title       text        not null default '',
    main_card   text        not null default '',
    error       text        not null default '',
    created_at  timestamptz not null default now(),
    started_at  timestamptz,
    finished_at timestamptz
);
alter table mem.team_flow drop constraint if exists team_flow_state_ck;
alter table mem.team_flow add constraint team_flow_state_ck
    check (state in ('queued','running','done','failed','cancelled'));
alter table mem.team_flow drop constraint if exists team_flow_intent_ck;
alter table mem.team_flow add constraint team_flow_intent_ck
    check (intent in ('','pending','chat','task'));
create index if not exists idx_team_flow_queue
    on mem.team_flow (user_id, state, created_at);
create index if not exists idx_team_flow_msg on mem.team_flow (msg_id);

comment on table mem.team_flow is
'2026-12-21 群聊接待流程：一条消息一条流程，秒回执后异步并发行接待，可取消';

-- ── 3) 子卡绑定执行员工（观测 + 并行归属）─────────────────────────────────
alter table mem.collab_task add column if not exists crew_id text not null default '';
create index if not exists idx_collab_task_crew on mem.collab_task (user_id, crew_id);

comment on column mem.collab_task.crew_id is
'2026-12-21 该卡由哪名员工实例承接（mem.team_crew.id）';

COMMIT;

-- 自检（期望 3 张对象存在、collab_task.crew_id 存在）
select 'team_crew' as t, count(*) from information_schema.tables
 where table_schema='mem' and table_name='team_crew'
union all select 'team_flow', count(*) from information_schema.tables
 where table_schema='mem' and table_name='team_flow'
union all select 'collab_task_crew_id', count(*) from information_schema.columns
 where table_schema='mem' and table_name='collab_task' and column_name='crew_id';
