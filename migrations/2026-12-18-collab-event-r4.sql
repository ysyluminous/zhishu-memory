-- R4 决策门事件留痕（t-20261217-6e77aa）
--
-- approval.defer_scan / restore_deferred 写 collab_event(type='ask_deferred'/'ask_restored')，
-- 原 collab_event_type_ck 不含这两个类型会直接违反约束（本机验收实测），故扩展白名单。
-- 幂等：drop if exists + add；重复执行安全。回滚见 2026-12-18-collab-event-r4-rollback.sql。

alter table mem.collab_event drop constraint if exists collab_event_type_ck;
alter table mem.collab_event add constraint collab_event_type_ck
  check (type = ANY (ARRAY['dispatch','claim','heartbeat','handoff','timeout','reassign',
    'sos','ack','ruling','rescue_start','rescue_done','escalate','note','blocked',
    'claim_forced','dispatch_forced','timeout_skip','audit_pass','audit_conditional_pass',
    'audit_reject','review_missing','task_update','finish','progress',
    'reclaim','force_close','ask_deferred','ask_restored']));
