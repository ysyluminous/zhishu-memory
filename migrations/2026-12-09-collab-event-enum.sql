-- 2026-12-09 collab_event 枚举补 finish / progress（【合规·C2】，t-20261209-ee374c）
--
-- 背景（复盘结论）：规范要求执行方写 collab_event(type=finish/progress)，
-- 但表枚举曾没有这两个值 → AI 只能写 note 顶替或跳过，全量 done 合规率 60.4%。
-- 出处：review/tasklog-compliance-audit-20261207.md §5.1。
--
-- 现状核对（2026-12-09，docker exec zhishu-mem-pg psql -d mem "\d mem.collab_event"）：
--   线上 CHECK 已含 finish/progress（2026-12-07 迁移 2026-12-07-collab-event-finish-progress.sql
--   落地并随 20261211dispatch 镜像部署）；仓库历史迁移 2026-12-01-collab-task.sql 仍只到 13 项。
--   本迁移把「枚举含 finish/progress」固化为可重跑的幂等口径，与线上对齐——
--   无论目标库是旧口径（13 项）、中间口径（22/24 项）还是已含 finish/progress，
--   跑完都收敛到同一约束。
--
-- 幂等做法（关键）：不写死清单、「读现约束 → 补 finish/progress → drop/add」。
--   CHECK 约束不允许子查询，故用 DO 块 + EXECUTE format 动态拼字面量清单。
--   兼容两种约束写法：`type in ('x'::text,...)` 与 `type = ANY (ARRAY['x'::text,...])`
--   （线上是后者）——统一用「抓所有带引号的单词」提取，不关心写法。
--   collab_event 与 task_run_log 两表都处理（后者 event='dispatch' 同理，
--   双表对账要求 dispatch 事件两边都能落）。
--   只加值、不删值、不动历史行；不改现有事件语义。
-- 执行：docker exec zhishu-mem-pg psql -U postgres -d mem -f 本文件（批红后执行，可重跑）
-- 回滚见 2026-12-09-collab-event-enum-rollback.sql（删枚举值有限制，见文件头）。

-- ── 1) mem.collab_event：type 枚举补 finish / progress ───────────────────────
do $$
declare
    old_def  text;
    new_list text;
begin
    select pg_get_constraintdef(oid) into old_def
    from pg_constraint
    where conrelid = 'mem.collab_event'::regclass and conname = 'collab_event_type_ck';

    -- 从现约束定义里抓所有带引号的单词（兼容 in(...) 与 ANY(ARRAY[...]) 两种写法）
    with tokens as (
        select distinct m[1] as v
        from regexp_matches(coalesce(old_def, ''), '''([a-z_0-9]+)''', 'g') as m
    ),
    merged as (
        select v from tokens where v <> ''
        union
        select 'finish'   where 'finish'   not in (select v from tokens where v <> '')
        union
        select 'progress' where 'progress' not in (select v from tokens where v <> '')
    )
    select string_agg(quote_literal(v), ',' order by v) into new_list
    from merged;

    -- 兜底：库上无约束时，回落到 2026-12-09 已知规范清单（源自 2026-12-09-dispatch-fix.sql）
    if new_list is null or new_list = '' then
        new_list := '''dispatch'',''claim'',''heartbeat'',''handoff'',''timeout'',''reassign''
                     ,''sos'',''ack'',''ruling'',''rescue_start'',''rescue_done'',''escalate''
                     ,''note'',''blocked'',''claim_forced'',''dispatch_forced'',''timeout_skip''
                     ,''audit_pass'',''audit_conditional_pass'',''audit_reject'',''review_missing''
                     ,''task_update'',''finish'',''progress'',''reclaim'',''force_close''';
    end if;

    execute 'alter table mem.collab_event drop constraint if exists collab_event_type_ck';
    execute format('alter table mem.collab_event add constraint collab_event_type_ck '
                   'check (type in (%s))', new_list);
end $$;

comment on column mem.collab_event.type is
  '事件类型白名单（2026-12-09 C2 固化，含 finish/progress；t-20261209-ee374c）——'
  '执行方写回四件套第 1 项要求事件流可查；只加值不改语义';

-- ── 2) mem.task_run_log：event 枚举补 dispatch（双表对账，同源问题）───────────
do $$
declare
    old_def  text;
    new_list text;
begin
    select pg_get_constraintdef(oid) into old_def
    from pg_constraint
    where conrelid = 'mem.task_run_log'::regclass and conname = 'task_run_log_event_ck';

    with tokens as (
        select distinct m[1] as v
        from regexp_matches(coalesce(old_def, ''), '''([a-z_0-9]+)''', 'g') as m
    ),
    merged as (
        select v from tokens where v <> ''
        union
        select 'dispatch' where 'dispatch' not in (select v from tokens where v <> '')
    )
    select string_agg(quote_literal(v), ',' order by v) into new_list
    from merged;

    if new_list is null or new_list = '' then
        new_list := '''claim'',''heartbeat'',''progress'',''finish'',''fail'',''timeout''
                     ,''handoff'',''reassign'',''escalate'',''import'',''blocked'',''claim_forced''
                     ,''dispatch_forced'',''timeout_skip'',''audit_pass'',''audit_conditional_pass''
                     ,''audit_reject'',''review_missing'',''task_update'',''dispatch'',''reclaim'',''force_close''';
    end if;

    execute 'alter table mem.task_run_log drop constraint if exists task_run_log_event_ck';
    execute format('alter table mem.task_run_log add constraint task_run_log_event_ck '
                   'check (event in (%s))', new_list);
end $$;

-- ── 3) 复核（跑完自查：两表约束都应含 finish/progress 与 dispatch）────────────
select 'collab_event_type_ck' as constraint_name,
       (pg_get_constraintdef(oid) like '%finish%' and pg_get_constraintdef(oid) like '%progress%') as has_finish_progress
from pg_constraint
where conrelid = 'mem.collab_event'::regclass and conname = 'collab_event_type_ck'
union all
select 'task_run_log_event_ck',
       (pg_get_constraintdef(oid) like '%dispatch%')
from pg_constraint
where conrelid = 'mem.task_run_log'::regclass and conname = 'task_run_log_event_ck';
