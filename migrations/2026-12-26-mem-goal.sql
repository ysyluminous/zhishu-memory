-- 2026-12-26 长期目标（Goal）实体：对齐妙手 GoalMode，落到 mem 任务卡体系
--
-- 背景：妙手本地 agent 有「跨多轮持续推进的长期目标」（create_goal/update_goal/get_goal，
--       状态 active|paused|complete|blocked|usage_limited|turn_limited，目标带 turnsUsed /
--       maxGoalTurns / tokensUsed / timeUsedMs）。zhishu-mem 只有一次性任务卡，缺一个
--       能跨轮次持续推进、并由任务卡执行落地的目标层。
-- 口径：
--   mem.goal             目标真源（状态机 + 轮次/token/耗时预算 + 来源群聊/主卡）
--   mem.collab_task.goal_id  目标 ↔ 任务卡（整棵主/子卡子树共享同一个 goal_id）
--   mem.team_flow.goal_id    群聊接待流程 → 目标（复盘/审计能追到哪条消息立的目标）
-- 幂等：全部 create table/index if not exists、add column if not exists；
--       回滚见 migrations/2026-12-26-mem-goal-rollback.sql（会丢 goal 数据，先备份）。

BEGIN;

-- ── 1) 目标实体 ─────────────────────────────────────────────────────────────
create table if not exists mem.goal (
    id              text primary key,                     -- goal-<yyyymmdd>-<hex>
    user_id         text        not null default 'owner',
    title           text        not null default '',
    objective       text        not null default '',      -- 一句话长期目标（对齐妙手 objective）
    description     text        not null default '',
    status          text        not null default 'active', -- active|paused|complete|blocked|usage_limited|turn_limited
    priority        integer     not null default 50,       -- 0..100，越大越先推进
    owner_post      text        not null default '',      -- 主责岗位（mem.post.id，可空）
    room_id         text        not null default '',      -- 来源群聊房间
    main_card       text        not null default '',      -- 主任务卡 id（mem.collab_task.id）
    turns_used      integer     not null default 0,       -- 已推进轮次
    max_goal_turns  integer     not null default 20,      -- 轮次上限；达到转 turn_limited
    tokens_used     bigint      not null default 0,
    time_used_ms    bigint      not null default 0,
    due_at          timestamptz,
    meta            jsonb       not null default '{}'::jsonb,
    created_at      timestamptz not null default now(),
    updated_at      timestamptz not null default now(),
    completed_at    timestamptz
);
alter table mem.goal drop constraint if exists goal_status_ck;
alter table mem.goal add constraint goal_status_ck
    check (status in ('active','paused','complete','blocked','usage_limited','turn_limited'));
alter table mem.goal drop constraint if exists goal_priority_ck;
alter table mem.goal add constraint goal_priority_ck
    check (priority between 0 and 100);
alter table mem.goal drop constraint if exists goal_turns_ck;
alter table mem.goal add constraint goal_turns_ck
    check (max_goal_turns between 1 and 200 and turns_used >= 0);
create index if not exists idx_goal_user_status
    on mem.goal (user_id, status, updated_at desc);
create index if not exists idx_goal_user_created
    on mem.goal (user_id, created_at desc);

comment on table mem.goal is
'2026-12-26 长期目标：跨多轮持续推进，进度由关联任务卡实时聚合；对齐妙手 GoalMode 状态机';

-- ── 2) 目标 ↔ 任务卡 ────────────────────────────────────────────────────────
alter table mem.collab_task add column if not exists goal_id text not null default '';
create index if not exists idx_collab_task_goal
    on mem.collab_task (user_id, goal_id) where goal_id <> '';
comment on column mem.collab_task.goal_id is
'2026-12-26 该任务卡属于哪个长期目标（mem.goal.id；主卡与拆出的子卡共享）';

-- ── 3) 群聊流程 → 目标 + 允许 intent=goal ───────────────────────────────────
alter table mem.team_flow add column if not exists goal_id text not null default '';
alter table mem.team_flow drop constraint if exists team_flow_intent_ck;
alter table mem.team_flow add constraint team_flow_intent_ck
    check (intent in ('','pending','chat','task','goal'));
comment on column mem.team_flow.goal_id is
'2026-12-26 该群聊流程识别为长期目标时记录 mem.goal.id';

COMMIT;

-- 自检（期望 1/1/1/1）
select 'goal_table' as t, count(*) from information_schema.tables
 where table_schema='mem' and table_name='goal'
union all select 'task_goal_col', count(*) from information_schema.columns
 where table_schema='mem' and table_name='collab_task' and column_name='goal_id'
union all select 'flow_goal_col', count(*) from information_schema.columns
 where table_schema='mem' and table_name='team_flow' and column_name='goal_id'
union all select 'goal_idx', count(*) from pg_indexes
 where schemaname='mem' and indexname='idx_goal_user_status';
