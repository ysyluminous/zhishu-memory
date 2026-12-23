-- 回滚：t-20261218-01d6b2 审批审计 run 串联字段。
drop index if exists mem.approval_audit_run_idx;
alter table mem.approval_audit drop column if exists seq;
alter table mem.approval_audit drop column if exists run_id;
