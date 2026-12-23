-- 智枢记忆：R4 决策门审计（t-20261217-6e77aa，父卡 t-20261217-992c40）
--
-- 背景：底座所有需拍板/危险动作统一走 app/approval.py 判定；每次拦截（deny/require_approval）
--       落一行审计，供「危险动作 100% 被拦截且有审计」验收与后续复盘。
-- 边界：不记命令正文/密钥——只记 tool/动作摘要（各截断）、payload 的 sha256 前 16 位、策略版本。
-- 幂等；回滚见 2026-12-18-approval-audit-rollback.sql。库：仅本机 docker（zhishu-mem-pg / db=mem）。

create table if not exists mem.approval_audit (
    id             bigserial primary key,
    user_id        text not null default 'owner',
    ts             timestamptz not null default now(),
    actor          text not null default '',          -- wintool | nightly | pipeline | ...
    tool           text not null default '',          -- read_source / write_extract / <命令摘要>
    action         text not null default '',          -- 动作文本摘要（截断 200）
    verdict        text not null default '',          -- deny | require_approval
    reason         text not null default '',
    policy_version text not null default '',
    payload_hash   text not null default ''           -- sha256(payload)[:16]，不存正文
);

create index if not exists approval_audit_user_ts_idx on mem.approval_audit (user_id, ts desc);
create index if not exists approval_audit_verdict_idx on mem.approval_audit (user_id, verdict, ts desc);

comment on table mem.approval_audit is 'R4 决策门拦截审计：只记判定结果与摘要，不记命令正文/密钥';
