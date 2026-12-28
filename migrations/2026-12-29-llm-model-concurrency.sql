-- 2026-12-29 mem.llm_model.concurrency（模型并发上限，对齐 zhishu-agent llm_models.concurrency）
-- 说明：报告类/单值配置走列即可，无需新建表；默认 1（本地 qwen/七牛免费模型串行）。
alter table mem.llm_model add column if not exists concurrency integer not null default 1;
comment on column mem.llm_model.concurrency is '同一模型最大并发（1=串行；默认1）';
-- 存量模型统一按 1 串行起步（后续如需放开可按模型单独 update）
update mem.llm_model set concurrency = 1 where concurrency is null or concurrency < 1;
