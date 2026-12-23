# 01 · 线上表 / doc.kind 现状盘点与缺口清单（离线版）

> 卡：t-20261223-13c78a（P0，父卡 t-20261223-bbd3c2）｜执行：worker（opencode）｜日期：2026-12-23
> 产出：本文件 + `docs/superclean/inventory-offline.json`（可 `json.load`）+ `docs/superclean/01-live-queries.sql`（待 DB 可连后跑）
> 复现：`python scripts/registry_inventory_offline.py --print`

## 0. 结论（先看这里）

1. **DB 直连 blocked**：`pg.k3s.lan:31025/mem` 网络可达，但 `docker/.env` 里 `mem_pg_password` 是旧密码，认证失败；CNPG 新密码在 k3s 节点 secret `mem-ha` 的 `superuserSecret`，本机无 kubeconfig / ssh 密码。**本轮按离线可做推进**，线上实时行数/实时表集合标「待确认」，全部写进 `01-live-queries.sql`。
2. **未登记表 26 张**（以脚本解析 `migrations/*.sql` 为准）：
   - 12-05 之后迁移新增且未登记 **22 张**：`agent_heartbeat / agent_job / agent_llm_call / agent_msg / agent_task / client_device / entity_register_suggestion / post_holder / rsi_metric / rsi_plan / self_iter_candidate / self_iter_job / self_iter_log / sys_delete / team_crew / team_flow / team_member / team_message / team_room / team_ws_ticket / watchdog_log / workbuddy_file`
   - 更早迁移里就漏登记 **1 张**：`flywheel_metric`（`2026-11-14-metric.sql:22`，注意文件头注释写「草稿 v3，未执行，schema 变更待用户批红」——**线上是否存在待确认**）
   - `_bak_*` 备份表 **3 张**：`_bak_post_pre_merge_20261221` / `_bak_org_post_20261221` / `_bak_org_post_holder_20261221`（`2026-12-21-post-merge.sql`，备份表，不应登记为实体，待退役）
3. **登记但迁移里不存在的表 = 0**（64 个登记 primary_table 全部能在 migrations 找到 create table）。
4. **doc.kind 缺口 = 1 条可复现**：线上 26 种 kind（6675 条，2026-12-23 MCP 口径），registry 只登记 25 个 `doc.*`，**缺 `doc.log`（线上 62 条）**；反过来「登记了 `doc.*` 但线上 0 条」= 0。
5. 与父卡背景的差异：父卡估「12-05 后约 29 张 + 3 张 `_bak_*`」；本仓 `migrations/*.sql` 实际解析出 22 张（12-05 后）+ 1 张旧漏（flywheel_metric）+ 3 张 `_bak_*` = **26 张未登记**。父卡点名但本仓迁移里**找不到建表语句**的 2 张：`approval_audit`、`run_approve_grant`（`rg` 全仓无 `create table ... mem.approval_audit / mem.run_approve_grant`），标**待确认**（可能来自线上手工 DDL 或其它仓/分支），DB 可连后用 `01-live-queries.sql` Q1/Q2 定论。

## 1. 数据来源与口径

| 数据 | 来源 | 日期 | 可信度 |
|---|---|---|---|
| `mem.entity_registry` 91 行 | `docs/superclean/snapshots/entity-registry-20261204/backfill.sql`（原 `D:\temp\ai\dsh-zhishu-memory\entity-registry-20261204\backfill.sql`，sha256 `b13310cf…a4cd769c`） | 2026-12-04 | 快照；线上现况待 Q3 核对 |
| 迁移里的 `mem.*` 表集合 | `migrations/*.sql` 去注释后正则 `create table [if not exists] mem.<name>` | 当前分支 HEAD `7c72800` | 静态解析；不等于线上实际表 |
| `mem.doc` kind 分布 | 2026-12-23 通过 zhishu-memory MCP 查线上（父卡背景提供） | 2026-12-23 | 线上真实数字，但非直连；无法在本轮重跑 |
| 架构层状态 | 父卡背景：vector off（bge-small, count 0）/ extract partial / quiz partial（quiz_daily 0）/ tombstone 0 | 2026-12-23 | 用于卡 05，不在本卡重查 |

> 快照文件已复制进仓库 `docs/superclean/snapshots/entity-registry-20261204/`（backfill.sql / schema.sql / spec.md），脚本默认读仓内副本，无外部路径依赖。

## 2. DB 直连 blocked 记录（待确认项）

- 现象：`pg.k3s.lan:31025/mem` TCP 可达；用 `D:\code\dsh-zhishu-memory\docker\.env` 的 `mem_pg_password` 连接 **认证失败**（旧密码）。
- 原因：CNPG 新密码只在 k3s 节点 secret `mem-ha` 的 `superuserSecret`；本机没有 kubeconfig，也没有节点 ssh 密码。按任务要求未超过 10 分钟折腾凭据。
- 需要的授权（二选一）：① 把 k3s secret `mem-ha` 的 superuserSecret 解出的密码经本机加密库注入环境变量 `MEM_DSN`；② 给一份只读账号 DSN。
- 拿到后按顺序跑：
  1. `psql "$MEM_DSN" -f docs/superclean/01-live-queries.sql` → 回填本文件第 3/4/5 节「线上实测」列与行数。
  2. `python scripts/check_registry_consistency.py --dsn "$MEM_DSN"`（卡 04 脚本）→ 确认四类差集与白名单。
  3. 核对：`approval_audit` / `run_approve_grant` / `flywheel_metric` / `_bak_*` 是否真在线上；各表行数；`entity_registry` 91 行是否仍是 91 行。

**待确认清单（离线不可知）**：
- 线上 `mem` schema 实际表数（12-04 快照覆盖 65 张含豁免；12-05 后迁移新增 22 张 + 3 张 `_bak_*`，理论 ~90 张，以 Q1 为准）。
- 每张表实际行数（是否 0 行/失联登记）：Q1 估算 + Q7 精确。
- `flywheel_metric` 是否存在于线上（迁移头注释写「未执行」）。
- `approval_audit`、`run_approve_grant` 是否存在于线上、来自哪里。
- `doc.log` 62 条的来源/路径前缀（是否 `cloud/...`），以及尾 11 个 kind 的具体分布是否与 12-23 MCP 一致。

## 3. 缺口 A：未登记表（migrations 有 create table，registry 无 primary_table）

口径：`migrations/*.sql` 解析出 mem 表 91 张；扣掉白名单 `doc_version`（文档版本从表，12-04 起豁免）、`_snapshot_meta`（baseline 快照元数据表，registry 里以同名实体登记过）、`entity_registry`（注册表自身，快照 schema 建表不在 migrations）后 89 张；registry 去重后登记 64 个 primary_table（含 `_snapshot_meta`，扣豁免后 63 张业务表）。`89 - 63 = 26` 张未登记：

| # | 表 | 首次出现（文件:行） | 归类建议 |
|---|---|---|---|
| 1 | `_bak_org_post_20261221` | 2026-12-21-post-merge.sql:38 | 备份表，不登记；待退役（先备份校验） |
| 2 | `_bak_org_post_holder_20261221` | 2026-12-21-post-merge.sql:40 | 备份表，不登记；待退役 |
| 3 | `_bak_post_pre_merge_20261221` | 2026-12-21-post-merge.sql:36 | 备份表，不登记；待退役 |
| 4 | `agent_heartbeat` | 2026-12-07-agent-watchdog.sql:4 | agent 执行账本（platform） |
| 5 | `agent_job` | 2026-12-05-agent-job.sql:10 | agent 执行账本（platform） |
| 6 | `agent_llm_call` | 2026-12-06-agent-llm-call.sql:8 | agent 成本账本（platform） |
| 7 | `agent_msg` | 2026-12-07-agent-watchdog.sql:11 | agent 执行账本（platform） |
| 8 | `agent_task` | 2026-12-07-agent-watchdog.sql:28 | agent 执行账本（platform） |
| 9 | `client_device` | 2026-12-20-client-device.sql:14 | 身份/设备（platform） |
| 10 | `entity_register_suggestion` | 2026-12-05-entity-register-suggestion.sql:8 | 治理（registry 提案） |
| 11 | `flywheel_metric` | 2026-11-14-metric.sql:22 | 评测/运营指标；**注释称未执行，线上待确认** |
| 12 | `post_holder` | 2026-12-21-post-merge.sql:122 | 协作/岗位（12-21 岗位合并后的新表） |
| 13 | `rsi_metric` | 2026-12-07-rsi-loop.sql:5 | RSI 评测（platform） |
| 14 | `rsi_plan` | 2026-12-07-rsi-loop.sql:15 | RSI 评测（platform） |
| 15 | `self_iter_candidate` | 2026-12-06-self-iter.sql:33 | 自迭代（platform） |
| 16 | `self_iter_job` | 2026-12-06-self-iter.sql:5 | 自迭代（platform） |
| 17 | `self_iter_log` | 2026-12-06-self-iter.sql:23 | 自迭代（platform） |
| 18 | `sys_delete` | 2026-12-07-sys-delete.sql:8 | 审计/治理（platform） |
| 19 | `team_crew` | 2026-12-21-team-crew.sql:18 | 团队（platform） |
| 20 | `team_flow` | 2026-12-21-team-crew.sql:49 | 团队（platform） |
| 21 | `team_member` | 2026-12-20-team-room.sql:28 | 团队（platform） |
| 22 | `team_message` | 2026-12-20-team-room.sql:47 | 团队（platform） |
| 23 | `team_room` | 2026-12-20-team-room.sql:14 | 团队（platform） |
| 24 | `team_ws_ticket` | 2026-12-22-team-ws-ticket.sql:8 | 团队/传输票据（platform） |
| 25 | `watchdog_log` | 2026-12-07-agent-watchdog.sql:20 | agent 执行账本（platform） |
| 26 | `workbuddy_file` | 2026-12-05-workbuddy-file.sql:3 | 运营/文件（platform） |

> 白名单理由（与卡 04 脚本共用）：
> - `doc_version`：`mem.doc` 的版本历史从表，没有独立实体语义；12-04 快照即豁免。
> - `_snapshot_meta`：2026-11-29 baseline 快照元数据表，非业务实体；registry 中已作为同名实体登记（`primary_table=mem._snapshot_meta`）。
> - `entity_registry`：注册表自身，不登记自己。

## 4. 缺口 B：登记但迁移里不存在的表

`registered_tables_missing_in_migrations = []`（0 张）。64 个登记 primary_table 全部在 `migrations/*.sql` 有 create table。**注意**：这不等于线上都存在，仍需 Q2 核对。

## 5. 缺口 C：doc.kind ↔ doc.*

### 5.1 线上 doc.kind 分布（2026-12-23 MCP，6675 条，26 种）

| kind | 条数 | 已登记 doc.* | 备注 |
|---|---:|---|---|
| event | 3379 | Y | 前 15 种合计 6622 条 = 99.2% |
| decision | 1176 | Y | |
| artifact | 908 | Y | |
| doc | 231 | Y | |
| note | 223 | Y | |
| rule | 183 | Y | |
| entity | 71 | Y | |
| skill | 69 | Y | |
| report | 69 | Y | |
| spec | 68 | Y | |
| **log** | **62** | **N** | **唯一缺口：`doc.log` 未登记** |
| postmortem | 60 | Y | |
| state | 55 | Y | |
| review | 36 | Y | |
| preset | 32 | Y | |
| fact | 13 | Y | |
| redline | 13 | Y | |
| design | 8 | Y | |
| idea | 7 | Y | |
| plan | 5 | Y | |
| accept | 2 | Y | 尾 11 种（53 条） |
| data | 1 | Y | 尾 11 种 |
| ctx-health | 1 | Y | 尾 11 种 |
| flow | 1 | Y | 尾 11 种 |
| handover | 1 | Y | 尾 11 种 |
| lesson | 1 | Y | 尾 11 种 |

### 5.2 差集

- 未登记 doc.kind（线上有、registry 无）：`["log"]`（62 条）→ 补 `doc.log`（建议归 L1 内容 / L2 文档，`is_source_of_truth=false`，与 `doc.note` 同级；卡 02 改 registry）。
- 已登记 `doc.*` 但线上 0 条：`[]`（25 个 doc.* 线上都有数据）。
- 尾 11 种（accept/data/ctx-health/flow/handover/lesson + 其它低频）是卡 03「doc.kind 归并」的对象；本卡只列事实，不动。

## 6. 91 个 registry 实体（按 L1）

快照 2026-12-04，8 大类：内容 25 / 知识资产 14 / 身份 5 / 协作 12 / 治理权限 8 / 证据审计 14 / 评测 7 / 运营 6 = 91。
### 内容（25）

| entity_key | 名称 | L2 | primary_table | 主键 | SoT |
|---|---|---|---|---|---|
| doc.accept | 验收 | 文档 | mem.doc | path |  |
| doc.artifact | 产物 | 文档 | mem.doc | path |  |
| doc.ctx-health | 上下文健康 | 文档 | mem.doc | path |  |
| doc.data | 数据 | 文档 | mem.doc | path |  |
| doc.decision | 决策 | 文档 | mem.doc | path | Y |
| doc.design | 设计 | 文档 | mem.doc | path |  |
| doc.doc | 通用文档 | 文档 | mem.doc | path |  |
| doc.entity | 实体条目（文档态） | 文档 | mem.doc | path |  |
| doc.event | 事件 | 文档 | mem.doc | path |  |
| doc.fact | 事实（文档态） | 文档 | mem.doc | path |  |
| doc.flow | 流程（文档态） | 文档 | mem.doc | path |  |
| doc.handover | 交接 | 文档 | mem.doc | path |  |
| doc.idea | 想法（文档态） | 文档 | mem.doc | path |  |
| doc.lesson | 经验教训 | 文档 | mem.doc | path |  |
| doc.note | 笔记 | 文档 | mem.doc | path |  |
| doc.plan | 计划 | 文档 | mem.doc | path |  |
| doc.postmortem | 复盘 | 文档 | mem.doc | path |  |
| doc.preset | 预设（文档态） | 文档 | mem.doc | path |  |
| doc.redline | 红线 | 规范 | mem.doc | path | Y |
| doc.report | 报告 | 文档 | mem.doc | path |  |
| doc.review | 评审 | 文档 | mem.doc | path |  |
| doc.rule | 规范 | 规范 | mem.doc | path | Y |
| doc.skill | 技能（文档态） | 文档 | mem.doc | path |  |
| doc.spec | 规格/规范 | 规范 | mem.doc | path |  |
| doc.state | 状态记录 | 文档 | mem.doc | path |  |

### 知识资产（14）

| entity_key | 名称 | L2 | primary_table | 主键 | SoT |
|---|---|---|---|---|---|
| edge | 关系实例 | 图谱 | mem.edge | src,dst,relation |  |
| entity | 实体实例 | 图谱 | mem.entity | id |  |
| extract.decision | 决策（提炼） | 提炼 | mem.extract | id | Y |
| extract.fact | 事实 | 提炼 | mem.extract | id | Y |
| extract.summary | 摘要 | 提炼 | mem.extract | id |  |
| graph_edge | 图谱边 | 图谱 | mem.graph_edge | src,dst,relation |  |
| graph_node | 图谱节点 | 图谱 | mem.graph_node | id |  |
| idea | 想法 | 创意 | mem.idea | id | Y |
| idea_step | 想法步骤 | 创意 | mem.idea_step | id |  |
| preset_registry | 预设注册 | 预设 | mem.preset_registry | key | Y |
| prompt_library | 提示词 | 提示词 | mem.prompt_library | id |  |
| prompt_template | 提示词模板 | 提示词 | mem.prompt_template | key,version |  |
| skill | 技能 | 程序 | mem.skill | id | Y |
| source_item | 源条目 | 来源 | mem.source_item | id |  |

### 身份（5）

| entity_key | 名称 | L2 | primary_table | 主键 | SoT |
|---|---|---|---|---|---|
| ai_roster | AI 名册 | 账号 | mem.ai_roster | id |  |
| app_user | 应用用户 | 账号 | mem.app_user | id | Y |
| conv | 会话 | 会话 | mem.conv | id | Y |
| conv_message | 会话消息 | 会话 | mem.conv_message | omni_id |  |
| fly_ctx_turn | 会话轮次 | 会话 | mem.fly_ctx_turn | id |  |

### 协作（12）

| entity_key | 名称 | L2 | primary_table | 主键 | SoT |
|---|---|---|---|---|---|
| collab_event | 协作事件 | 协作任务 | mem.collab_event | id |  |
| collab_task.group | 任务组 | 协作任务 | mem.collab_task | id |  |
| collab_task.task | 任务 | 协作任务 | mem.collab_task | id | Y |
| org_post | 岗位 | 岗位 | mem.org_post | id | Y |
| org_post_holder | 岗位任职 | 岗位 | mem.org_post_holder | id |  |
| post | 岗位（旧） | 岗位 | mem.post | id |  |
| queue_item | 队列项 | 待办 | mem.queue_item | id | Y |
| task | 定时任务 | 执行 | mem.task | id | Y |
| task_board | 任务看板 | 执行 | mem.task_board | id |  |
| task_event | 任务事件 | 执行 | mem.task_event | id |  |
| task_run_log | 任务运行日志 | 执行 | mem.task_run_log | id |  |
| todo | 待办 | 待办 | mem.todo | id | Y |

### 治理权限（8）

| entity_key | 名称 | L2 | primary_table | 主键 | SoT |
|---|---|---|---|---|---|
| allow_deny_rule | 允许/拒绝规则 | 规则 | mem.allow_deny_rule | id | Y |
| api_key | API 密钥 | 授权 | mem.api_key | key_hash | Y |
| content_grant | 内容授权 | 授权 | mem.content_grant | user_id,content_type,content_id | Y |
| content_policy | 内容策略 | 规则 | mem.content_policy | content_type,content_id | Y |
| ledger | 台账 | 账务 | mem.ledger | id |  |
| lifecycle | 生命周期 | 状态 | mem.lifecycle | source_item_id |  |
| plan_entitlement | 套餐权益 | 权益 | mem.plan_entitlement | plan,capability | Y |
| subscription | 订阅 | 权益 | mem.subscription | id |  |

### 证据审计（14）

| entity_key | 名称 | L2 | primary_table | 主键 | SoT |
|---|---|---|---|---|---|
| _snapshot_meta | 快照元数据 | 快照 | mem._snapshot_meta | snapshot_id |  |
| audit | 审计 | 审计 | mem.audit | id |  |
| ctx_trace | 上下文轨迹 | 轨迹 | mem.ctx_trace | id |  |
| gate_log | 门控日志 | 门控 | mem.gate_log | id |  |
| hindsight_trace | 后见之明轨迹 | 轨迹 | mem.hindsight_trace | id |  |
| item_state | 事项状态 | 状态 | mem.item_state | subject_type,subject_id |  |
| item_state_boundary_guard | 状态边界守卫 | 状态 | mem.item_state_boundary_guard | subject_type |  |
| live_event | 实时事件 | 事件 | mem.live_event | id |  |
| live_event_archive | 事件归档 | 事件 | mem.live_event_archive | id |  |
| queue_alert | 队列告警 | 告警 | mem.queue_alert | id |  |
| supersede | 接替 | 删除留痕 | mem.supersede | superseded_id | Y |
| sync_state | 同步状态 | 同步 | mem.sync_state | name |  |
| sys_message | 系统消息 | 消息 | mem.sys_message | id |  |
| tombstone | 墓碑 | 删除留痕 | mem.tombstone | content_hash | Y |

### 评测（7）

| entity_key | 名称 | L2 | primary_table | 主键 | SoT |
|---|---|---|---|---|---|
| quiz_bank | 考卷题库 | 考卷 | mem.quiz_bank | qid | Y |
| quiz_daily | 每日考卷 | 考卷 | mem.quiz_daily | id |  |
| race_metric | 竞比指标 | 评测 | mem.race_metric | id |  |
| skill_hit | 技能命中 | 评测 | mem.skill_hit | id |  |
| test_report | 测试报告 | 评测 | mem.test_report | id |  |
| token_daily | 每日令牌 | 用量 | mem.token_daily | id |  |
| usage_counter | 用量计数 | 用量 | mem.usage_counter | user_id,metric,period |  |

### 运营（6）

| entity_key | 名称 | L2 | primary_table | 主键 | SoT |
|---|---|---|---|---|---|
| ask | 提问 | 交互 | mem.ask | id |  |
| flow_edge | 流程边 | 流程 | mem.flow_edge | id |  |
| flow_node | 流程节点 | 流程 | mem.flow_node | id |  |
| flow_process | 流程定义 | 流程 | mem.flow_process | id | Y |
| llm_model | 模型 | 模型 | mem.llm_model | id | Y |
| llm_vendor | 模型厂商 | 模型 | mem.llm_vendor | id | Y |

## 7. 复现命令与输出摘要

```text
$ python scripts/registry_inventory_offline.py --print
registry_entities: 91
registry_distinct_primary_tables: 64
migration_mem_tables_total: 91
migration_mem_tables_after_exempt: 89
unregistered_tables: 26
registered_tables_missing_in_migrations: 0
doc_entities: 25
live_doc_kinds: 26
unregistered_doc_kinds: 1  -> [{"kind": "log", "live_count": 62}]
registered_doc_kinds_without_live_data: 0
```

JSON 结构（`docs/superclean/inventory-offline.json`）：`sources / counts / unregistered_tables / registered_tables_missing_in_migrations / doc_kind_gap / entities_by_l1 / all_migration_tables / registry_entities`。

## 8. 下一步（交主智能体 / 后续卡）

1. 拿到只读 DSN 后跑 `docs/superclean/01-live-queries.sql`，把 Q1/Q2 实测表集合与行数回填本文件，确认 26 张未登记表在线上是否都在、`approval_audit` / `run_approve_grant` / `flywheel_metric` 是否存在。
2. 卡 02（DB 写权限）：`entity_registry` 加 `scope=memory|platform`、补 `doc.log`、补 12-05 后新表（或明确哪些是平台账本只做 scope 登记）。
3. 卡 04：DB 可连后 `python scripts/check_registry_consistency.py --dsn "$MEM_DSN"`，确认只报白名单。
