-- 智枢记忆：require 问卡的一次性放行凭据（t-20261218-01d6b2，父卡 t-20261218-b10133）
--
-- 背景：决策门 require 建五段式问卡后，答 A（放行）应让「本次这一步」续跑；但若只是把
--       run 置回 queued，kernel 再跑同一 step 时 approve_step 会再次判定 require，形成
--       「放行→再转人工」的死循环。本表把放行变成一次性、可消费、留痕的凭据：
--         · require 时落一行 pending（run_id+seq+ask_id）；
--         · 答 A 时由 _auto_unblock 置 granted；答 B 保持 pending（run 也保持 blocked）；
--         · approve_step 见到 granted 即放行本步并消费（删除），绝不重放；
--         · 人工 force resolve 不会凭空产生 granted，未拍板就不会被自动执行。
-- 边界：只记 run/seq/ask/状态，不记动作正文；不与 approval_audit 重复（那张记拦截判定）。
-- 幂等；回滚见 2026-12-18-run-approve-grant-rollback.sql。库：本机 docker 与 k3s prod。

create table if not exists mem.run_approve_grant (
    id         bigserial primary key,
    run_id     text not null,
    seq        int  not null,
    ask_id     text not null default '',
    answer_key text not null default '',
    status     text not null default 'pending',   -- pending | granted | consumed
    created_at timestamptz not null default now(),
    used_at    timestamptz
);

create index if not exists run_approve_grant_run_idx on mem.run_approve_grant (run_id, seq, id desc);
create index if not exists run_approve_grant_pending_idx on mem.run_approve_grant (status) where status = 'pending';

comment on table mem.run_approve_grant is '决策门 require 的一次性放行凭据：答 A 后置 granted，approve_step 消费后放行本步';
