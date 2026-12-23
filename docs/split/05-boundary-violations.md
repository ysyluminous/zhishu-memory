# 05 · work → core 边界违例清单（只登记不修存量）

- 检查代码：`tests/test_split_boundaries.py`
- 归属来源：`docs/split/boundary-map.json`（work 33 个模块 → core 31 个模块，含 03 新增 `app/core_server.py`）
- 规则：work 组模块**只允许** import work 同层、shared 基础设施，以及公共 SPI 入口 `app.memory_contract`；直接 import core 私有模块算越界。
- 重跑：`python -m pytest tests/test_split_boundaries.py -q`
- 本卡口径：**只登记，不修存量**；基线登记在 `tests/test_split_boundaries.py::BASELINE_WORK_CORE_VIOLATIONS`，新增越界会让测试失败。

## 计数

- 违例总数：**8 条边（10 处 import），涉及 7 个 work 模块**（top 20 = 全量 8 条）
- 主方向：work 工作流直接 import core 私有实现（`service`、`issues`、`sessions`、`observation`、`vector_queue`）
- 已放行的公共入口：`app.memory_contract`（SPI 契约/registry/providers；当前无存量 work 模块 import 它，属目标入口）
- 口径补记：扫描同时识别 `from app import x` 形式（`app/nightly_runner.py:33` 即此形式；初次扫描漏计，已修正 `scripts/scan_boundary_map.py` 并重生成边界地图，import 边 235 → 241）

## 违例清单（按出现次数/行号，全量 8 条）

| # | work 模块 | → core 私有模块 | 位置（行/方式） | 建议改法 |
|---:|---|---|---|---|
| 1 | `app.maintenance` | `app.issues` | `app/maintenance.py:46`(lazy)、`:91`(lazy)，共 2 处 | 维护循环不直接 import core：经 `memory_contract` 暴露 `issues_maintain()` 门面或调用 core 独立入口 REST（`/issues*`） |
| 2 | `app.agent_pipeline` | `app.observation` | `app/agent_pipeline.py:33`(top)，1 处 | Observation 写入收口到 `memory_contract`（新增 observe 门面）或经 HTTP `/ingest`；去掉顶层 `from . import observation` |
| 3 | `app.maintenance` | `app.sessions` | `app/maintenance.py:91`(lazy)，1 处 | 会话归类走 `memory_contract` 门面或 core REST `/sessions/classify` |
| 4 | `app.nightly_runner` | `app.service` | `app/nightly_runner.py:33`(top)，1 处（`from app import asks, service, todo_store`） | 夜间执行器取记忆/写回经 `memory_contract`（或 core REST），`asks`/`todo_store` 同层保留；移除对 `service` 的直接依赖 |
| 5 | `app.pipeline_api` | `app.vector_queue` | `app/pipeline_api.py:32`(top)，1 处 | 向量队列文件协议若属共享基础设施可下沉 shared（如 `vector_queue_io`），调度侧经契约/HTTP 触发，不直接 import core 模块 |
| 6 | `app.task_board` | `app.service` | `app/task_board.py:46`(top)，1 处（`from .service import _conn`） | `_conn` 是 core 私有 DB 连接助手：上提为 shared `db.py`（或经 `memory_contract` 暴露连接工厂），task_board 不直接碰 service 私有符号 |
| 7 | `app.team_engine` | `app.service` | `app/team_engine.py:812`(lazy)，1 处（`service.doc_get`） | 团队引擎取文档正文改走 `memory_contract`（Provider `doc_get`/search 命中）或 core REST |
| 8 | `app.compat` | `app.rules` | `app/compat.py:188`(lazy)、`:247`(lazy)，共 2 处 | 兼容页规则摘要改经 core REST（`/console/api/rules` 或 rules 门面下沉 shared）；规则层属 core 私有实现 |

## 修复优先级建议（后续卡，不在本卡执行）

1. **`app.task_board` → `app.service._conn`**：只为一个私有连接符号产生耦合，最易解（连接工厂上提 shared / 契约暴露）。
2. **`app.nightly_runner` → `app.service`**：移除顶层 `from app import ... service`，改经 `memory_contract` 门面/HTTP。
3. **`app.maintenance` → `issues`/`sessions`**：两处惰性 import 可统一改成经 `memory_contract` 的门面/HTTP，维护循环对 core 零直接依赖。
4. **`app.pipeline_api` → `vector_queue`**：先判定 `vector_queue` 归属（检索索引 core vs 共享文件协议 shared），再决定下沉 shared 还是走契约。
5. **`app.agent_pipeline` → `observation`**：Observation 写入口收口到 `memory_contract`。
6. **`app.team_engine` → `service.doc_get`**：改走 Provider/HTTP 取文档，可随 team 模块拆分一起做。

## 与 03（core → work）检查的关系

- `scripts/check_core_imports.py` 查反方向（core 私有 import work），同样只登记存量白名单（新增 0 / 存量 7 处）。
- 两个方向的基线合计：work→core 8 条边（10 处）；core→work 6 对（7 处）。拆分推进时按“新增=0、存量逐卡消化”执行。
