-- 回滚：删除团队房间 WS 票表（仅在没有在用的 WS 连接时执行）。
drop table if exists mem.team_ws_ticket;
