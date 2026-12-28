-- 回滚 2026-12-27-task-work-log.sql
-- 注意：会删除 mem.task_work_log 全部数据；执行前先备份：
--   create table mem._bak_task_work_log_20261227 as table mem.task_work_log;
BEGIN;

drop table if exists mem.task_work_log;

COMMIT;
