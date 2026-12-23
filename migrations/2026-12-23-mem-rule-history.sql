-- 2026-12-23 mem.rule_history: 规则变更审计（卡 03 t-20261223-8e870a）
-- 背景：rule_set/update/remove/approve 会改 mem.rule；谁在什么时候把哪条规则的主键字段
--       改成了什么，需要可追溯（防误改、可回滚定位）。history 写失败不影响主写（应用层容错）。
-- 字段：path = mem.rule.path（含已删除/搬迁前的旧 path）；at = 写入时间；
--       by = 操作者（ai/auto/review/...）；action = set|update|remove|approve；
--       diff = {changed:[字段...], before:{...}, after:{...}} 或 {created:true, after:{...}}。
-- 回滚：drop table if exists mem.rule_history;（仅删除审计历史，不影响 mem.rule 主表）

create table if not exists mem.rule_history (
  id     bigserial primary key,
  path   text not null,
  at     timestamptz not null default now(),
  "by"   text not null default '',
  action text not null default 'update',
  diff   jsonb not null default '{}'::jsonb
);

create index if not exists rule_history_path_idx
  on mem.rule_history (path, at desc);

comment on table mem.rule_history is '规则变更审计（mem.rule 的 set/update/remove/approve 留痕；2026-12-23 卡03）';
comment on column mem.rule_history.diff is '{changed:[...], before:{}, after:{}} 或 {created:true, after:{}}';
