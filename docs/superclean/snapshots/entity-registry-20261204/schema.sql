-- t-20261204-5e81eb · 实体类型注册表（只新建 1 张表，可整表 DROP 回滚）
CREATE TABLE IF NOT EXISTS mem.entity_registry (
  id               text PRIMARY KEY,
  entity_key       text NOT NULL UNIQUE,          -- 英文稳定标识，如 doc.event / extract.fact
  name_cn          text NOT NULL,                 -- 中文名
  l1_category      text NOT NULL,                 -- L1 大类：内容/知识资产/协作/身份/治理权限/证据审计/评测/运营
  l2_category      text,                          -- L2 子类
  parent_key       text,                          -- 父实体 entity_key
  sort_order       integer NOT NULL DEFAULT 0,
  description      text,
  primary_table    text NOT NULL,                 -- 物理主表（mem.<t>）
  primary_key_col  text,                          -- 主键列（复合用逗号）
  lifecycle_cols   jsonb,                         -- 状态机/生命周期列（该实体的属性，不另起实体行）
  relations        jsonb,                         -- 关系词表/关联列
  is_source_of_truth boolean NOT NULL DEFAULT false,  -- 是否该语义的唯一真源
  retention        text,                          -- 保留策略
  owner_user       text NOT NULL DEFAULT 'owner', -- 负责人（默认账号主）
  status           text NOT NULL DEFAULT 'active',-- active / deprecated
  created_at       timestamptz NOT NULL DEFAULT now(),
  updated_at       timestamptz NOT NULL DEFAULT now()
);
COMMENT ON TABLE mem.entity_registry IS '实体类型注册表（t-20261204-5e81eb）：只登记"东西是什么"；状态机与关系词表是实体属性。';
