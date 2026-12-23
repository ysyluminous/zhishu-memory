-- 回滚：R4 决策门审计表（t-20261217-6e77aa）
drop index if exists mem.approval_audit_verdict_idx;
drop index if exists mem.approval_audit_user_ts_idx;
drop table if exists mem.approval_audit;
