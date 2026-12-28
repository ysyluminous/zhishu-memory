-- 2026-12-27 工作日志子表：任务卡粒度的工作过程日志（mem.task_work_log）
--
-- 背景：账号主指出本地 runner.log 不是工作日志真源；工作日志应落任务卡对应的数据库子表，
--       可在 winTool / Flutter 看到，并可按员工(ai_id)、岗位(post_id)、模型(model)、任务卡(task_id)关联查询。
-- 口径：
--   - 与 mem.task_run_log（状态机事件：claim/heartbeat/finish…）互补；
--     task_run_log 继续做状态迁移/写回校验真源；task_work_log 存执行过程分阶段日志（prompt/model_output/artifact/compact/checkpoint…）。
--   - 纯 additive 新表 + 索引；不改存量表/数据；不硬删原始日志。
--   - 不存密钥；detail 只存计数/耗时/usage/路径/ID 等结构化元数据。
-- 幂等：全部 create table/index if not exists，可重复执行。
-- 回滚：migrations/2026-12-27-task-work-log-rollback.sql（先备份新表）。

BEGIN;

create table if not exists mem.task_work_log (
    id            bigserial primary key,
    user_id       text        not null default 'owner',
    task_id       text        not null,
    seq           integer     not null default 0,      -- 同任务内递增序号
    ai_id         text        not null default '',     -- 员工/通道（mem.ai_roster.id）
    post_id       text        not null default '',     -- 岗位（mem.post.id）
    model         text        not null default '',     -- 模型标识（如 qwen4-... / vendor/model）
    vendor        text        not null default '',
    phase         text        not null default 'step', -- claim/prompt/model_output/artifact/compact/checkpoint/state/finish/error/note…
    event         text        not null default 'log',  -- log/milestone/error 等
    level         text        not null default 'info', -- debug|info|warn|error
    title         text        not null default '',
    note          text        not null default '',
    detail        jsonb       not null default '{}'::jsonb, -- 结构化详情：chars/elapsed_s/usage/budget/snapshot_id/...
    anchor        text        not null default '',     -- 产物路径/文档锚点
    duration_ms   integer     not null default 0,
    started_at    timestamptz not null default now(),
    ended_at      timestamptz,
    created_at    timestamptz not null default now()
);

alter table mem.task_work_log drop constraint if exists task_work_log_level_ck;
alter table mem.task_work_log add constraint task_work_log_level_ck
    check (level in ('debug','info','warn','error'));

alter table mem.task_work_log drop constraint if exists task_work_log_metric_ck;
alter table mem.task_work_log add constraint task_work_log_metric_ck
    check (seq >= 0 and duration_ms >= 0);

create index if not exists idx_task_work_log_task
    on mem.task_work_log (user_id, task_id, id);
create index if not exists idx_task_work_log_ai
    on mem.task_work_log (user_id, ai_id, created_at desc) where ai_id <> '';
create index if not exists idx_task_work_log_post
    on mem.task_work_log (user_id, post_id, created_at desc) where post_id <> '';
create index if not exists idx_task_work_log_model
    on mem.task_work_log (user_id, model, created_at desc) where model <> '';
create index if not exists idx_task_work_log_created
    on mem.task_work_log (user_id, created_at desc);

comment on table mem.task_work_log is
    '2026-12-27 任务卡工作日志子表：分阶段工作日志（员工/岗位/模型/任务可关联查询）；与 task_run_log 状态机日志互补';
comment on column mem.task_work_log.phase is
    '工作阶段：claim/prompt/model_output/artifact/compact/checkpoint/state/finish/error/note…';
comment on column mem.task_work_log.detail is
    '结构化详情（chars/elapsed_s/usage/budget/snapshot_id 等）；禁止写入任何密钥/token 明文';

COMMIT;

-- 自检（期望 1/5）
select 'task_work_log_table' as t, count(*)::int as n from information_schema.tables
 where table_schema='mem' and table_name='task_work_log'
union all select 'task_work_log_idx', count(*)::int from pg_indexes
 where schemaname='mem' and tablename='task_work_log';
