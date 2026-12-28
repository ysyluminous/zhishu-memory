-- 回滚：长期目标实体（注意：会删除 mem.goal 全部数据与任务卡/流程上的 goal_id 关联）。
-- 执行前先备份：create table mem._bak_goal_20261226 as table mem.goal;
BEGIN;

alter table mem.team_flow drop constraint if exists team_flow_intent_ck;
alter table mem.team_flow add constraint team_flow_intent_ck
    check (intent in ('','pending','chat','task'));
alter table mem.team_flow drop column if exists goal_id;

drop index if exists mem.idx_collab_task_goal;
alter table mem.collab_task drop column if exists goal_id;

drop table if exists mem.goal;

COMMIT;
