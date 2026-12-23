# 任务卡模板 v2（字段级规范）

> 目的：把「先查库→再查谷歌→再执行」与「结论落到哪些实体」变成建卡时的硬性字段，
> 不再依赖 AI 自觉或事后补。v1 规范继续有效（见 `task-card-template-v1.md`）。
> 状态：v2 定稿 2026-12-17（B3 / t-20261217-7d8109）。落地方式=应用层校验，不改表结构（沿用 brief jsonb）。

## 一、为什么是这三个新键

| 键 | 解决的问题 |
|---|---|
| `entity_target` | 「如果我不说，就永远不会写回别的实体入库」——建卡时就必须声明结论落位到哪些已登记实体 |
| `precheck_flow` | 「每次任务应固定先查库、再查谷歌、再执行」——引用标准开工流 `flow:precheck-v1`（或自定义步骤串），顺序固化 |
| `lifecycle` | B7「临时工 vs 长任务」——`transient`（一次性、可独立验收、单轮内完成）/ `persistent`（长任务、多轮心跳）；缺省 persistent |

## 二、必填键（v1 的 12 项 + 新增 3 项 = 15 项）

v1 必填（缺失即不合格，口径与 `tools/task_card_validate.py` 对齐）：
`role_prerequisite` · `background` · `goal` · `steps` · `clues` · `constraints` ·
`acceptance` · `deliverables` · `writeback` · `reply_format` · `handoff_script` · `verify_tool`

v2 追加（建卡时强制，MCP `collab_task_register(template="v2")` 与 `collab.task_create(template="v2")` 双处校验）：

| 键 | 类型 | 要求 |
|---|---|---|
| `entity_target` | array[string] | 非空；**每项必须已在 `mem.entity_registry` 登记**（status=active）。未登记者一律拒绝建卡并提示先走 B2 建议登记；禁止自造实体名 |
| `precheck_flow` | string | 引用流程 id（如 `flow:precheck-v1`）或自定义步骤串（≥4 字）。以 `flow:` 开头时必须存在于 `mem.flow_process` |
| `lifecycle` | string | `transient` \| `persistent`（缺省 persistent）。transient 的判定口径见 B7 卡：有交付物、可独立验收、无需多轮、无跨天 deadline |

同时写 `template_version: "v2"`（系统自动注入）。

## 三、标准开工流（precheck_flow 默认引用）

`app/flow_presets.py` 定义、服务启动幂等播种，落在 `flow_process(id=flow:precheck-v1)` +
9 个 `flow_node`，并镜像成 `prompt_template(key=flow.precheck-v1)` 动作序列块：

1. 读角色规则与契约（mandatory）
2. gate 查记忆（rules + 事项路径）
3. **db_query 查库核实现状**（为空/不可达 → 转 web，禁止凭记忆编数据）
4. **web/search 调研**（不可达 → 交付标注「未联网」，禁编造）
5. 对照 entity_registry 确认 entity_target（key 未登记 → 先建议登记）
6. claim 认领 + run_log claim（冲突停手）
7. 执行 + progress 心跳
8. 回写四件套（remember 带 anchor + 产物 + run_log finish + done）
9. 独立验收（reviewer，勿自验自结）

短版话术（派单/镜像用）：`flow_presets.block_text()`。

## 四、校验与兼容

- MCP `collab_task_register` 新增参数 `template`（默认 `v1`）：传 `v2` 才强制新键；不传保持历史行为，旧卡零影响。
- `tools/task_card_validate.py --check <id>` 自动识别版本；`--coverage` 输出 v1 覆盖 + v2 新增键覆盖（分母=v2 卡数）。
- 派单器对 2026-12-17 后新建、缺 `entity_target` 的卡留一行 `progress` 提醒（**不阻塞**），历史卡不追责。
- 只读校验，不做批量更新；覆盖率报告写 `mem.doc review/task-card-coverage-<date>.md`。

## 五、迁移策略（防批量事故）

1. 新卡一律 v2（MCP 传 template="v2"），不再产生无 entity_target 的新卡。
2. 存量卡按象限分批升级：Q1/Q2 优先，逐卡 `jsonb_set` 补三键 + `--check` 验证 + run_log 留痕；禁止一条 UPDATE 改多卡。
3. 拿不准的 entity_target 标「待补」并在报告列出，不编造。
