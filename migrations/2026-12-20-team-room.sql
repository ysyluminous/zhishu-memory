-- 2026-12-20 团队群聊引擎（Manager-Workers 语义理解版，对齐 AgentTeams 群聊形态）
--
-- 背景：手机端只能只读浏览面板（flutter C5 系列）。要像 AgentTeams 那样
-- 「在群聊里发一句话 → Manager 语义理解 → 自动建卡拆 DAG → 多 AI 带各自岗位记忆交付」，
-- 缺的是 IM 式的房间/成员/消息层。collab_task/collab_event/edge 已提供任务与编排原语，
-- 这里补群聊三表，引擎逻辑在 app/team_engine.py。
--
-- 口径：
--   mem.team_room     一个群（默认 team-default），人 + AI 同处一室
--   mem.team_member   成员快照（AI 绑定 post 岗位；人类为 owner）
--   mem.team_message  消息流（人/AI/系统三类发送者；task_id 非空=由该卡触发）
-- 幂等：全部 if not exists；user_id 隔离；不带外键（与既有 collab 表同风格，避免锁竞争）。

create table if not exists mem.team_room (
    id         text primary key,
    user_id    text        not null default 'owner',
    title      text        not null default '团队群聊',
    kind       text        not null default 'team',        -- team | rescue
    created_at timestamptz not null default now(),
    updated_at timestamptz not null default now()
);
alter table mem.team_room drop constraint if exists team_room_kind_ck;
alter table mem.team_room add constraint team_room_kind_ck check (kind in ('team','rescue'));
create index if not exists idx_team_room_user on mem.team_room (user_id, updated_at desc);

comment on table mem.team_room is '2026-12-20 团队群聊：一个房间住人类与各岗位 AI';

create table if not exists mem.team_member (
    id         bigserial primary key,
    room_id    text        not null,
    user_id    text        not null default 'owner',
    ai_id      text        not null default '',           -- mem.ai_roster.id（人类为空）
    post_id    text        not null default '',           -- mem.post.id（岗位=记忆绑定）
    name       text        not null default '',
    role       text        not null default 'worker',      -- manager | worker | human
    joined_at  timestamptz not null default now()
);
alter table mem.team_member drop constraint if exists team_member_role_ck;
alter table mem.team_member add constraint team_member_role_ck
    check (role in ('manager','worker','human'));
create unique index if not exists ux_team_member_room_ai
    on mem.team_member (room_id, ai_id) where ai_id <> '';
create index if not exists idx_team_member_room on mem.team_member (room_id, joined_at);

comment on table mem.team_member is '2026-12-20 团队成员：AI 经 post 携带岗位记忆（rules_refs/context_pack/handover）';

create table if not exists mem.team_message (
    id          bigserial primary key,
    room_id     text        not null,
    user_id     text        not null default 'owner',
    sender      text        not null,                      -- 显示名（人=owner，AI=花名）
    sender_kind text        not null default 'human',      -- human | ai | system
    body        text        not null default '',
    task_id     text        not null default '',           -- 由哪张卡触发（可空）
    ts          timestamptz not null default now()
);
alter table mem.team_message drop constraint if exists team_message_kind_ck;
alter table mem.team_message add constraint team_message_kind_ck
    check (sender_kind in ('human','ai','system'));
create index if not exists idx_team_message_room on mem.team_message (room_id, id desc);
create index if not exists idx_team_message_task on mem.team_message (task_id) where task_id <> '';

comment on table mem.team_message is '2026-12-20 团队群聊消息流（IM 语义；任务事件另见 mem.collab_event）';

commit;

select 'team_room' as t, count(*) from information_schema.tables
 where table_schema='mem' and table_name='team_room'
union all select 'team_member', count(*) from information_schema.tables
 where table_schema='mem' and table_name='team_member'
union all select 'team_message', count(*) from information_schema.tables
 where table_schema='mem' and table_name='team_message';
