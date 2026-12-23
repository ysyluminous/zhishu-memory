-- 回滚：智能体会话（A3 / t-20261217-512c49）
-- 幂等；只删本迁移建的表与索引，不动 agent_entity / doc / conv。
-- 库：仅本地 docker（zhishu-mem-pg / db=mem）。

drop index if exists mem.agent_session_status_idx;
drop index if exists mem.agent_session_agent_idx;
drop table if exists mem.agent_session;
