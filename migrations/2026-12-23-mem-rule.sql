-- 2026-12-23 mem.rule: 规则层从 /data/audit/rules.jsonl 迁入 PG（B 根治）
-- 背景：prod 2 副本 /data 是 emptyDir，且旧镜像 rules 缓存不刷新：
--       规则写入只落一个 pod、重启即丢、双副本不一致。
-- 现状：rules.jsonl 是「按 path 折叠」的 append-only 事件流；本表存折叠后的当前状态（每 path 一行）。
-- 口径：保留原 rule_list/rule_set 字段语义：path(主键=mem.doc.path), uid, kind, title, summary,
--       priority, pinned, mandatory, project, topics, approved, source, anchor, by, deleted。
-- 2026-12-23 字段完善（多目标 / 增量覆盖用）：
--       scope       global|project|post|tool|agent
--       applies_to  {"tools":[],"posts":[],"agents":[],"projects":[]} 目标白名单；空=按 scope/global
--       review_on   到期复审日（来自规则正文 review_on=YYYY-MM-DD）
--       version     版本号（同 path 每次规则字段更新 +1）
--       supersedes  取代的旧 path（可空）
-- 回滚：drop table if exists mem.rule; （应用侧切回 rules.jsonl 读路径即可）

create table if not exists mem.rule (
  path          text primary key,
  user_id       text not null default 'owner',
  kind          text not null default 'rule',
  title         text not null default '',
  summary       text not null default '',
  priority      int  not null default 50,
  pinned        boolean not null default false,
  mandatory     boolean not null default false,
  project       text not null default '',
  topics        jsonb not null default '[]'::jsonb,
  approved      boolean not null default false,
  source        text not null default '',
  anchor        text not null default '',
  by            text not null default '',
  agent_id      text not null default '',
  deleted       boolean not null default false,
  superseded_by text not null default '',
  created_at    timestamptz not null default now(),
  updated_at    timestamptz not null default now(),
  scope         text not null default 'global',
  applies_to    jsonb not null default '{}'::jsonb,
  review_on     date,
  version       integer not null default 1,
  supersedes    text not null default ''
);

create index if not exists rule_active_idx
  on mem.rule (user_id, approved, deleted, priority desc, pinned desc, updated_at desc);

comment on table mem.rule is '规则/提权层当前状态（由 rules.jsonl 折叠而来，2026-12-23 起为单一真源；原 JSONL 仅作回滚备份）';
comment on column mem.rule.scope is 'global|project|post|tool|agent：该规则默认作用于哪一层；多目标见 applies_to';
comment on column mem.rule.applies_to is '{tools:[],posts:[],agents:[],projects:[]} 目标白名单；空=按 scope/global 生效';
comment on column mem.rule.review_on is '到期复审日；到期前由巡检提示，过期降级/提示复审';
comment on column mem.rule.version is '同 path 每次规则字段更新 +1';
comment on column mem.rule.supersedes is '被本规则取代的旧 path（可空）';
