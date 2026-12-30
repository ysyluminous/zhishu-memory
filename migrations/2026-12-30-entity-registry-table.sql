-- mem.entity_registry：实体注册表（init.sql 覆盖度比对发现的唯一缺口）
--
-- 背景：init.sql 在一次性空库上从零执行后，与线上库逐表比对，
--       线上有而新库无的表只剩这一张 —— 它的建表语句从未进入任何迁移文件
--       （历史 ad-hoc 建库遗留），导致新装环境缺这张表。
--
-- 结构由线上库 information_schema / pg_indexes 原样导出：
--   id / entity_key 双唯一键；l1_category 为一级分类，l2_category 可空；
--   lifecycle_cols / relations 为 jsonb；is_source_of_truth 标记唯一真源。

create table if not exists mem.entity_registry (
  id                  text primary key,
  entity_key          text not null,
  name_cn             text not null,
  l1_category         text not null,
  l2_category         text,
  parent_key          text,
  sort_order          integer not null default 0,
  description         text,
  primary_table       text not null,
  primary_key_col     text,
  lifecycle_cols      jsonb,
  relations           jsonb,
  is_source_of_truth  boolean not null default false,
  retention           text,
  owner_user          text not null default 'owner',
  status              text not null default 'active',
  created_at          timestamptz not null default now(),
  updated_at          timestamptz not null default now(),
  scope               text not null default 'platform'
);

create unique index if not exists entity_registry_entity_key_key
  on mem.entity_registry (entity_key);

comment on table mem.entity_registry is
  '实体注册表：全库实体清单与唯一真源标记。init.sql 覆盖度比对补录（2026-12-30）。';
