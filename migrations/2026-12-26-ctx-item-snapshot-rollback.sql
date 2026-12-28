-- 回滚 2026-12-26-ctx-item-snapshot.sql（上下文归一 P0）
-- 注意：会删除 mem.ctx_item 与 mem.ctx_snapshot 的全部数据。
-- 执行前先备份（若表存在）：
--   create table mem._bak_ctx_item_20261226 as table mem.ctx_item;
--   create table mem._bak_ctx_snapshot_20261226 as table mem.ctx_snapshot;
-- 不改动任何存量表/列/数据。
BEGIN;

drop table if exists mem.ctx_snapshot;
drop table if exists mem.ctx_item;

COMMIT;
