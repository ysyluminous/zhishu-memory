-- 回滚 R4 事件类型扩展：去掉 ask_deferred / ask_restored。
--
-- 处置前提：确认没有这两类事件需要保留；否则先备份再执行。
alter table mem.collab_event drop constraint if exists collab_event_type_ck;
alter table mem.collab_event add constraint collab_event_type_ck
  check (type = ANY (ARRAY['dispatch','claim','heartbeat','handoff','timeout','reassign',
    'sos','ack','ruling','rescue_start','rescue_done','escalate','note','blocked',
    'claim_forced','dispatch_forced','timeout_skip','audit_pass','audit_conditional_pass',
    'audit_reject','review_missing','task_update','finish','progress',
    'reclaim','force_close']));
