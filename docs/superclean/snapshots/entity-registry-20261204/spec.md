# 实体类型注册表（mem.entity_registry）· 治理规格 v1

> 卡：t-20261204-5e81eb　|　执行：workbuddy（数据治理）　|　2026-12-04
> 目标：把「实体类型」一次理清 —— 只登记**东西是什么**；状态机与关系词表是该实体的**属性**，不另起实体行。

## 0. 盘点结论（与卡面数字的差异已上报）

复跑卡面线索 SQL，实测：

| 项 | 卡面 | 实测 | 结论 |
|---|---|---|---|
| mem 库表数 | 71 | **65** | ⚠️ 不一致（见 §6） |
| doc.kind 种数 | 12 | **25** | ⚠️ 不一致（卡面少算，实际更多） |
| extract.kind | 3 | 3（fact 737 / decision 248 / summary 62） | ✅ |
| collab_task.kind / state | 2 / 7 | 2 / 7 | ✅ |
| edge.relation | 12 | 12 | ✅ |
| queue_item.source_type | 3 | 3 | ✅ |
| quiz_bank.qtype | 2 | 2 | ✅ |
| task.schedule_type | 5 | 5 | ✅ |
| 是否存在实体类型目录表 | 无 | **无**（preset_registry/_snapshot_meta 均不是） | ✅ 已新建 |

doc.kind 实测 25 种：event 3238 / artifact 854 / decision 578 / note 190 / rule 136 / skill 68 /
state 50 / report 45 / postmortem 39 / entity 36 / preset 32 / review 30 / spec 11 / redline 9 /
doc 7 / idea 7 / fact 4 / plan 3 / accept 2 / flow 1 / ctx-health 1 / lesson 1 / data 1 / handover 1 / design 1。

## 1. 治理口径

- **只登记实体类型**（"东西是什么"）。`state/status/schedule_type` 等**状态机**、`relation` 等**关系词表**，
  一律作为该实体行的 `lifecycle_cols` / `relations` 属性，**不另起实体行**。
- **三层**：L1 大类（8 类）→ L2 子类 → 具体实体类型（`entity_key`）。
- **L1 八类**：内容 / 知识资产 / 协作 / 身份 / 治理权限 / 证据审计 / 评测 / 运营。
- 每个实体一行，必含：中英名、L1/L2、sort、父类、描述、主表+主键、生命周期列、关系、是否真源、保留策略、负责人、状态。

## 2. DDL（幂等，可整表 DROP 回滚）

```sql
CREATE TABLE IF NOT EXISTS mem.entity_registry (
  id               text PRIMARY KEY,
  entity_key       text NOT NULL UNIQUE,          -- 英文稳定标识，如 doc.event / extract.fact
  name_cn          text NOT NULL,
  l1_category      text NOT NULL,                 -- 内容/知识资产/协作/身份/治理权限/证据审计/评测/运营
  l2_category      text,
  parent_key       text,
  sort_order       integer NOT NULL DEFAULT 0,
  description      text,
  primary_table    text NOT NULL,                 -- 物理主表 mem.<t>
  primary_key_col  text,                          -- 主键列（复合用逗号）
  lifecycle_cols   jsonb,                         -- 状态机/生命周期列
  relations        jsonb,                         -- 关系词表/关联列
  is_source_of_truth boolean NOT NULL DEFAULT false,
  retention        text,
  owner_user       text NOT NULL DEFAULT 'owner',
  status           text NOT NULL DEFAULT 'active',
  created_at       timestamptz NOT NULL DEFAULT now(),
  updated_at       timestamptz NOT NULL DEFAULT now()
);
```
脚本：`schema.sql`（DDL）、`backfill.sql`（幂等 `INSERT … ON CONFLICT(entity_key) DO UPDATE`）。

## 3. 覆盖数字

- **实体类型 91 行**（卡面要求 ≥45）。
- L1 分布：内容 25 / 知识资产 14 / 证据审计 14 / 协作 12 / 治理权限 8 / 评测 7 / 运营 6 / 身份 5。
- **物理表覆盖 64/65**（唯一未覆盖：`mem.doc_version`，见 §5 豁免）。
- **枚举全覆盖**：doc.kind 25/25、extract.kind 3/3、collab_task.kind 2/2、edge.relation 12/12、
  queue_item.source_type 3/3、quiz_bank.qtype 2/2、task.schedule_type 5/5。

## 4. 口语 → 实体映射（账号主口径对齐）

| 口语词 | 实际落在哪 | entity_key |
|---|---|---|
| **事实** | extract.kind='fact'（真源）；另有文档态 doc.fact | `extract.fact`（+ `doc.fact`） |
| **记忆** | 三层：稳定事实=`extract.fact`；决策=`extract.decision`；摘要=`extract.summary`；文档态=`mem.doc` | `extract.*` / `doc.*` |
| **项目** | 无独立"项目"实体；由 `conv.project`（会话所属项目）+ `entity`（图谱项目节点）+ `doc.artifact` 承载 | `entity` / `conv.project` |
| **事项** | `item_state`（事项状态）+ `queue_item`（待处理事项）+ `doc.*` | `queue_item` / `item_state` |
| **任务** | 三层：协作任务=`collab_task.task`；定时任务=`task`；待办=`todo`；队列=`queue_item` | `collab_task.task` / `task` / `todo` |
| **规范** | doc.kind='rule'（规范）+ 'redline'（红线）+ 'spec'（规格）+ 权限侧 `allow_deny_rule`/`content_policy`/`content_grant` | `doc.rule` / `doc.redline` / `allow_deny_rule` |
| **待办** | `todo`（用户待办）+ `queue_item` 中 `status='ready'` 的可领取项 | `todo` / `queue_item` |

> 结论：**"事实"= `extract.fact`；"待办" = `todo` + `queue_item.ready`；"规范" = `doc.rule` + `allow_deny_rule` + `content_policy`**
> ——与卡面预期一致，其余口语词是多表分布，已在注册表按真源标注。

## 5. 校验结果（步骤⑤）

| 校验项 | 结果 |
|---|---|
| entity_key 唯一约束 | **0 重复** |
| primary_table 存在性 | **64/64 存在**（0 bad_table） |
| 物理表覆盖率 | 64/65（98.5%） |
| doc.kind 覆盖率 | 25/25（100%） |
| 抽查 13 实体主表行数 | 12 有数据；`tombstone`=0（墓碑表尚未使用，符合预期） |

抽查明细：conv 3553 / conv_message 96676 / extract.fact 737 / extract.summary 62 / flow_process 2 /
graph_node 9201 / idea 90 / llm_model 98 / preset_registry 35 / queue_item 1082 / quiz_bank 20 /
skill 69 / todo 3 / **tombstone 0**。

### 豁免与说明
- **`mem.doc_version` 未登记为实体**：它是 `doc.*` 的**版本链**（`prev_id`/`version`），按口径属"生命周期属性"，
  已写在 doc.* 各行的 `lifecycle_cols`（`version/prev_id 版本链`）里，故不另起实体行。
- **`mem.entity` 不是类型目录**：它是图谱实体**实例**（1801 行），已登记为 `entity` 实体类型。
- **关系词表不是实体**：`edge.relation` 12 种、`graph_edge.relation` 词表，登记在 `edge`/`graph_edge` 的 `relations` 列。
- **状态机不是实体**：`collab_task.state`(7)、`task.schedule_type`(5)、`queue_item.status` 等均写在对应行的 `lifecycle_cols`。

## 6. ⚠️ 与卡面数字不一致（已上报）

1. **表数 65 ≠ 卡面 71**：实测 `information_schema.tables` (BASE TABLE, schema=mem) = 65。
   可能卡面统计口径含视图/外部表，或统计时点不同。**以实测 65 为准**，未自行改动任何现有表。
2. **doc.kind 25 种 ≠ 卡面 12 种**：实测 25 种（含 spec/redline/doc/idea/fact/plan/accept/flow/ctx-health/lesson/data/handover/design 等 13 种卡面未列）。
   已**全部登记**（doc.* 25 行）。

## 7. 回填来源附录（逐行可复现）

| 来源 | 命令/位置 |
|---|---|
| doc.* （25 行） | `select distinct kind from mem.doc` |
| extract.* （3 行） | `select distinct kind from mem.extract` |
| collab_task.task/group | `select distinct kind,state from mem.collab_task` |
| edge/graph_* | `select distinct relation from mem.edge`（12 种） |
| queue_item | `select distinct source_type from mem.queue_item`（3 种） |
| quiz_bank / task | `select distinct qtype from mem.quiz_bank`；`select distinct schedule_type from mem.task` |
| 其余物理实体 | `information_schema.tables where table_schema='mem'` 逐表 + 主键 `information_schema.table_constraints` |
| 主键列 | `information_schema.key_column_usage`（复合主键用逗号连接） |

脚本：`D:/temp/ai/dsh-zhishu-memory/entity-registry-20261204/{schema.sql,backfill.sql,build_registry.py}`

## 8. next_action（不在本卡）

1. 把 `entity_registry` 接入校验器（`tools/task_card_validate.py` 风格）：新增实体类型必须有 registry 行。
2. 面板加「实体类型」只读页，供人与 AI 查询。
3. `entity_key` 建议作为后续 `doc.doc_key`、`collab_task.anchor` 等外键引用的目标。
