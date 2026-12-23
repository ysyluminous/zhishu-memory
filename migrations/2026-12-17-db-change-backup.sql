-- 智枢记忆：结构化数据操作层的变更备份台账（B1 / t-20261217-8b7d5f，父卡 t-20261217-eab943）
--
-- 背景：常规 agent 用 MCP 连库要写 python；B1 提供受控 SQL 工具 db_query/db_apply
--       （只读放行；DML 走 dry-run→preview→apply 三步）。本表只服务写路径：
--       每次 DML 执行前把「受影响行」的前后镜像落这里，供 db_rollback 精确还原。
-- 口径：
--   · before_rows = 执行前受影响行（UPDATE/DELETE 取旧值；INSERT 为空数组）；
--   · after_rows  = 执行后受影响行（UPDATE/INSERT 取新值；DELETE 为空数组）；
--   · stmt_hash   = sha256(stmt)[:16]，用于幂等核查（同一语句短期内重复执行告警）；
--   · rolled_back = 该备份是否已被回滚使用（仅标记，不物理删行，保留审计链）；
--   · table_name/pk_cols = 用于 db_rollback 定位还原点（v1 只对能确定主键的行做精确还原；
--     UPDATE 只有 after 镜像，故 db_rollback 会拒绝并提示人工处理——不假装能精确还原）。
-- 幂等；回滚见 2026-12-17-db-change-backup-rollback.sql。库：仅本地 docker（zhishu-mem-pg / db=mem）。

create table if not exists mem.db_change_backup (
    id          bigint generated always as identity primary key,
    db_key      text not null,                     -- 白名单库 key（mem/zhishu/creator_dev…）
    stmt        text not null,                     -- 实际执行的 DML 原文（不含尾部分号）
    table_name  text not null default '',          -- 目标表（含 schema，如 mem.collab_task）
    pk_cols     jsonb not null default '[]',       -- 主键列名（db_rollback 定位用）
    stmt_hash   text not null,                     -- sha256(stmt)[:16]
    before_rows jsonb not null default '[]',       -- 执行前受影响行
    after_rows  jsonb not null default '[]',       -- 执行后受影响行
    affected    int  not null default 0,           -- 影响行数
    by_ai       text not null default '',          -- 调用方自报 ai_id
    by_user     text not null default 'owner',
    card_id     text not null default '',
    rolled_back boolean not null default false,
    created_at  timestamptz not null default now()
);

create index if not exists db_change_backup_hash_idx on mem.db_change_backup (db_key, stmt_hash);
create index if not exists db_change_backup_created_idx on mem.db_change_backup (created_at desc);

comment on table mem.db_change_backup is 'B1 结构化数据操作层：DML 变更前后行备份，供 db_rollback 还原与审计';
comment on column mem.db_change_backup.stmt_hash is 'sha256(去注释去分号后的语句)[:16]，用于同语句重复执行核查';
