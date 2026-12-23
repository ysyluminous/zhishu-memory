-- 智枢记忆：审批审计按 run 串联（t-20261218-01d6b2，父卡 t-20261218-b10133）
--
-- 背景：runtime 统一要求「一次 run 全过程可在面板按时间线追到 audit/event」。
--       R4 的 mem.approval_audit 只有 tool/action/verdict，无法回答「这次拦截属于哪个 run 的第几步」。
-- 边界：只加可空列与索引，不改写历史行；不记正文/密钥（payload_hash 口径不变）。
-- 幂等；回滚见 2026-12-18-approval-audit-run-link-rollback.sql。库：本机 docker（db=mem）与 k3s prod。

alter table mem.approval_audit add column if not exists run_id text not null default '';
alter table mem.approval_audit add column if not exists seq     int  not null default 0;

create index if not exists approval_audit_run_idx on mem.approval_audit (run_id, id desc);

comment on column mem.approval_audit.run_id is '长任务 run（''=非 step 场景）；与 seq 一起把审计串到运行时间线';
comment on column mem.approval_audit.seq is 'step 序号（0=非 step 场景）';
