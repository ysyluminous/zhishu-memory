-- 团队房间 WS 一次性连接票落库（2026-12-22）。
--
-- 背景：P2 上线后 ticket 存进程内存，prod 双副本下 Traefik 负载均衡
-- 会把 WS 连接分到另一副本 → 该副本没见过这张票 → 403。改为共享存储
-- （PG 表），所有副本都能校验/消费，一次性语义靠 DELETE ... RETURNING。
--
-- 应用侧同口径幂等自建见 app/team_ws.py ensure_schema（if not exists，重复执行不报错）。
create table if not exists mem.team_ws_ticket (
    ticket    text        not null primary key,
    user_id   text        not null,
    expires_at timestamptz not null
);
create index if not exists team_ws_ticket_expires_idx on mem.team_ws_ticket (expires_at);

-- 历史残留清理（表首次建立时本就是空的；若从内存版升级，清掉过期票）
delete from mem.team_ws_ticket where expires_at <= now();
