-- 智枢记忆：智能体会话（A3 / t-20261217-512c49，父卡 t-20261217-bd95e2）
--
-- 背景：会话不再是一等公民——它是「智能体的一次执行实例」，transcript 可弃，
--       身份/记忆/规则全部挂在 agent_entity 上。本表只做执行记录：
--       · 必须绑 agent_id（未绑不允许建 session，API 层强制）；
--       · sys_prompt_digest = 建会话时「该 agent 规则链 + 记忆 scope」的快照指纹，
--         用于复现与审计（同一 agent 不同会话 digest 必须一致）；
--       · 不存消息正文（正文仍在 conv/conv_message 或客户端），只存 transcript_ref 指路。
--
-- 幂等；回滚见 2026-12-17-agent-session-rollback.sql。库：仅本地 docker（zhishu-mem-pg / db=mem）。

create table if not exists mem.agent_session (
    id            text primary key,                     -- s-<yyyymmdd>-<rand6>
    user_id       text not null default 'owner',
    agent_id      text not null,                        -- 必绑实体；空字符串视为非法（API 校验）
    kind          text not null default 'chat',         -- chat | task | autonomous
    status        text not null default 'open',         -- open | closed | aborted
    model         text not null default '',
    transcript_ref text not null default '',            -- 指向 conv/客户端会话或任务 id
    sys_prompt_digest text not null default '',         -- 建会话时规则链+scope 快照指纹
    messages_count int not null default 0,
    created_at    timestamptz not null default now(),
    updated_at    timestamptz not null default now(),
    finished_at  timestamptz
);

create index if not exists agent_session_agent_idx on mem.agent_session (user_id, agent_id, status);
create index if not exists agent_session_status_idx on mem.agent_session (user_id, status);

comment on table mem.agent_session is '智能体的执行实例（A3）：会话是 agent 的下属记录，可弃';
comment on column mem.agent_session.sys_prompt_digest is '建会话时快照：agent 规则链+记忆 scope 的 sha256(前16)，用于复现';
