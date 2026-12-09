-- 回滚 2026-12-09 collab_event 枚举固化（【合规·C2】，t-20261209-ee374c）
--
-- ⚠️ 删枚举值的限制（先读再跑）：
--   1. 回滚只能把约束**收窄**到不含 finish/progress（collab_event）与
--      dispatch（task_run_log）的清单；PostgreSQL 的 CHECK 约束无法只删值，
--      只能 drop 后按新清单重建——重建时若库里**已有**这些类型的行，
--      add constraint 会直接失败（约束与存量数据冲突），整段回滚中断。
--   2. 回滚前必须先处置存量行（二选一，需人工确认）：
--        select type, count(*) from mem.collab_event
--         where type in ('finish','progress') group by type;
--        select event, count(*) from mem.task_run_log
--         where event='dispatch' group by event;
--      处置：删这些行，或先把它们改成既有类型（如 'note'）再回滚。
--   3. 回滚后，finish()/progress()/dispatch() 的写路径会立刻违反约束报错
--      ——这本身就是回滚的代价：写回四件套第 1 项重新回到「物理上做不到」。
--      仅在确认枚举扩展是事故源头、需要退回旧口径时使用。
--
-- 幂等：drop if exists + add，重复执行安全；注释回落到旧描述。
-- 执行：docker exec zhishu-mem-pg psql -U postgres -d mem -f 本文件

-- ── 1) collab_event：回到不含 finish/progress 的清单 ─────────────────────────
-- 保留库里现约束除 finish/progress 外的全部值（只摘这两个值，其余不动）
do $$
declare
    old_def  text;
    new_list text;
begin
    select pg_get_constraintdef(oid) into old_def
    from pg_constraint
    where conrelid = 'mem.collab_event'::regclass and conname = 'collab_event_type_ck';

    with tokens as (
        select distinct m[1] as v
        from regexp_matches(coalesce(old_def, ''), '''([a-z_0-9]+)''', 'g') as m
    )
    select string_agg(quote_literal(v), ',' order by v) into new_list
    from tokens
    where v not in ('finish', 'progress') and v <> '';

    if new_list is null or new_list = '' then
        -- 兜底：2026-12-01 原始 13 项口径（2026-12-07 迁移之前的线上基准）
        new_list := '''dispatch'',''claim'',''heartbeat'',''handoff'',''timeout'',''reassign''
                     ,''sos'',''ack'',''ruling'',''rescue_start'',''rescue_done'',''escalate'',''note''';
    end if;

    execute 'alter table mem.collab_event drop constraint if exists collab_event_type_ck';
    execute format('alter table mem.collab_event add constraint collab_event_type_ck '
                   'check (type in (%s))', new_list);
end $$;

comment on column mem.collab_event.type is
  '事件类型白名单（2026-12-09 C2 回滚口径：不含 finish/progress）——'
  '回滚前提：库里已无 type in (finish,progress) 的行';

-- ── 2) task_run_log：回到不含 dispatch 的清单 ────────────────────────────────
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
    )
    select string_agg(quote_literal(v), ',' order by v) into new_list
    from tokens
    where v <> 'dispatch' and v <> '';

    if new_list is null or new_list = '' then
        new_list := '''claim'',''heartbeat'',''progress'',''finish'',''fail'',''timeout''
                     ,''handoff'',''reassign'',''escalate'',''import'',''blocked'',''claim_forced''
                     ,''dispatch_forced'',''timeout_skip'',''audit_pass'',''audit_conditional_pass''
                     ,''audit_reject'',''review_missing'',''task_update''';
    end if;

    execute 'alter table mem.task_run_log drop constraint if exists task_run_log_event_ck';
    execute format('alter table mem.task_run_log add constraint task_run_log_event_ck '
                   'check (event in (%s))', new_list);
end $$;

-- ── 3) 复核（跑完自查：两表约束都不应再含被摘的值）──────────────────────────
select 'collab_event_type_ck' as constraint_name,
       (pg_get_constraintdef(oid) not like '%finish%') as no_finish
from pg_constraint
where conrelid = 'mem.collab_event'::regclass and conname = 'collab_event_type_ck'
union all
select 'task_run_log_event_ck',
       (pg_get_constraintdef(oid) not like '%''dispatch''%')
from pg_constraint
where conrelid = 'mem.task_run_log'::regclass and conname = 'task_run_log_event_ck';
