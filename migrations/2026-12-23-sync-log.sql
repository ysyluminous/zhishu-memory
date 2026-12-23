-- 2026-12-23 mem.sync_log：兼容 AI 上下行同步审计日志（卡 L1 t-20261223-68f9c8）
-- 背景：Windows 本地脚本 tools/local_sync.py 负责三工具（opencode / workbuddy / catpaw）
--       会话+记忆 MD 上行与规则块下行；服务端容器读不到 Windows home，所以日志落 PG，
--       面板 GET /console/api/sync_log 只读展示。
-- 口径：direction=up（上行：会话/文档进 mem）| down（下行：规则块写本地文件）；
--       action=sessions|docs（up）/ block|rules（down）；
--       count=消息条数(up sessions)/文档数(up docs)/规则条数(down)；
--       bytes=文本字节；hash=下行规则 hash（sha256 前 12）；run_id=一次脚本运行的 uuid；
--       error 只放短错误（不含 DSN/密钥）。
-- 回滚：drop table if exists mem.sync_log; （脚本日志写入失败会自动降级为 stderr 提醒，不影响主流程）

create table if not exists mem.sync_log (
  id         bigserial primary key,
  at         timestamptz not null default now(),
  direction  text not null check (direction in ('up', 'down')),
  tool       text not null default '',
  action     text not null default '',
  target     text not null default '',
  count      int  not null default 0,
  bytes      bigint not null default 0,
  ok         boolean not null default true,
  hash       text not null default '',
  run_id     text not null default '',
  error      text not null default '',
  meta       jsonb not null default '{}'::jsonb
);

create index if not exists sync_log_tool_dir_at_idx
  on mem.sync_log (tool, direction, at desc);

create index if not exists sync_log_at_idx
  on mem.sync_log (at desc);

comment on table mem.sync_log is '兼容 AI 上下行同步日志（tools/local_sync.py 写入；面板 /console/api/sync_log 只读）';
comment on column mem.sync_log.direction is 'up=上行（会话/记忆MD→mem）；down=下行（规则块→工具指令文件）';
comment on column mem.sync_log.hash is '下行规则摘要 hash（sha256 前 12；工具+active规则(path,title,priority,pinned)+提示词）';
comment on column mem.sync_log.run_id is '一次 local_sync.py 运行的 uuid（同轮多条日志共用）';
