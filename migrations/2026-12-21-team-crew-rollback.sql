-- 2026-12-21 团队群聊「岗位 → 员工实例」并发层 · 回滚
--
-- 与 2026-12-21-team-crew.sql 对应。执行前建议先备份：
--   create table mem._bak_team_crew_<ts> as select * from mem.team_crew;
--   create table mem._bak_team_flow_<ts> as select * from mem.team_flow;
-- 本脚本只删表与本迁移新增的列；历史卡与消息流不动。

BEGIN;

alter table mem.collab_task drop column if exists crew_id;
drop table if exists mem.team_flow;
drop table if exists mem.team_crew;

COMMIT;
