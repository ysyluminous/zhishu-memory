-- 回滚 2026-12-23-sync-log.sql
-- 注意：只在明确要撤销 L1 日志表时执行；drop 会清掉历史同步日志。
drop table if exists mem.sync_log;
