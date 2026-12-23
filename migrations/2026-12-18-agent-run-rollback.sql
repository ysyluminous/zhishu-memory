-- 回滚：长任务模型（W1 / t-202612-18-agent-run.sql）
-- 幂等；先删 step（有外键），再删 run。索引随表删除。

drop table if exists mem.agent_run_step;
drop table if exists mem.agent_run;
