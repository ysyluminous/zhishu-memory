-- 回滚：智能体实体（A1 / t-20261217-50e7d7）
-- 幂等；只删本迁移建的表与索引，不动 mem.doc 数据（scope 只是 path 前缀约定）。
-- 库：仅本地 docker（zhishu-mem-pg / db=mem）。

drop index if exists mem.agent_entity_parent_idx;
drop index if exists mem.agent_entity_user_idx;
drop table if exists mem.agent_entity;
