-- 智枢记忆：长任务模型（W1 / t-20261218-821d56，父卡 t-20261217-992c40）
--
-- 背景：现状「任务」= 单轮无状态 agent_job，每次执行都是全新 LLM 会话；外部脚本每 10~30 分钟
--       拉起一次，会话与调度分割。本表把「长任务」定义为【某 agent_session 内的一串可调度 step】：
--       · run 属于某个会话（session 必绑 agent），是「当前会话持续跑任务」的落点；
--       · step 是可断点续跑的最小推进单位：进程重启后从 last completed step 之后继续；
--       · status=blocked 与 mem.ask 联动：需要拍板时阻塞，问卡已答自动续跑；
--       · idem_key 唯一（部分索引）：同一幂等键重复投递只产生一个 run。
--
-- 边界：不存消息正文（正文仍在 conv/conv_message 或客户端）；不改 agent_job 状态机。
-- 幂等；回滚见 2026-12-18-agent-run-rollback.sql。库：仅本机 docker（zhishu-mem-pg / db=mem）。

create table if not exists mem.agent_run (
    id             text primary key,                     -- run-<yyyymmdd>-<rand6>
    user_id        text not null default 'owner',
    session_id     text not null,                        -- 必绑 agent_session（API 校验）
    agent_id       text not null default '',             -- 冗余自 session，便于列表/审计
    title          text not null default '',
    source         text not null default 'console',      -- console | wintool | api | test
    collab_task_ref text not null default '',            -- 可选：来源协作任务
    status         text not null default 'queued',       -- queued|running|paused|blocked|done|failed|cancelled
    priority       int  not null default 0,              -- 数值大先执行
    idem_key       text not null default '',             -- 幂等键；非空时在 (user_id,idem_key) 唯一
    step_cursor    int  not null default 0,              -- 最后连续完成的 step seq
    total_steps    int  not null default 0,
    ask_id         text not null default '',             -- blocked 时的问卡 id
    error          text not null default '',
    payload        jsonb not null default '{}'::jsonb,   -- 任务参数（结构化）
    result         jsonb not null default '{}'::jsonb,   -- 结果摘要（不含正文）
    heartbeat_at   timestamptz,                          -- 执行方心跳；recover 用
    created_at     timestamptz not null default now(),
    updated_at     timestamptz not null default now(),
    finished_at    timestamptz
);

create index if not exists agent_run_user_status_idx on mem.agent_run (user_id, status, priority desc, created_at);
create index if not exists agent_run_session_idx on mem.agent_run (user_id, session_id, created_at desc);
create unique index if not exists agent_run_idem_idx on mem.agent_run (user_id, idem_key) where idem_key <> '';

create table if not exists mem.agent_run_step (
    run_id    text not null references mem.agent_run(id) on delete cascade,
    seq       int  not null,                            -- 从 1 开始递增
    kind      text not null default 'plan',             -- plan|tool|ask|review|emit|custom
    status    text not null default 'pending',          -- pending|running|done|failed|skipped
    label     text not null default '',
    payload   jsonb not null default '{}'::jsonb,
    result    jsonb not null default '{}'::jsonb,
    idem_key  text not null default '',                 -- step 级幂等（执行器回写）
    error     text not null default '',
    started_at timestamptz,
    ended_at   timestamptz,
    primary key (run_id, seq)
);

create index if not exists agent_run_step_open_idx on mem.agent_run_step (run_id, status, seq);

comment on table mem.agent_run is '长任务（W1）：某 agent_session 内的一串可调度 step，可暂停/恢复/取消/断点续跑';
comment on column mem.agent_run.step_cursor is '最后连续完成的 step seq；重启后从 cursor 之后续跑';
comment on column mem.agent_run.idem_key is '幂等键：同 (user_id,idem_key) 重复投递只产生一个 run';
comment on column mem.agent_run.heartbeat_at is '执行方心跳；recover 依据它判定 running 是否失联';
comment on table mem.agent_run_step is '长任务的推进单位（W1）：断点续跑与进度可见的最小粒度';
