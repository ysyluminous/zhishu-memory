# 07 · 验收证据汇总（夜间执行体自测，待独立验收）

- 分支：`feat/memory-split-20261222`（worktree `D:\code\dsh-zhishu-memory-wt\split`，基线 `7c72800`）
- 工作区纪律：只在本 worktree 新增/提交；未触碰主工作区 `D:\code\dsh-zhishu-memory`；未部署 k3s / 未改线上表结构 / 未删数据 / 未改现有 41012 路由行为 / 未改 `docker/` 现有配置
- 本文件所在提交（06 卡）hash 见 `git log --oneline -1 -- docs/split/07-acceptance.md`（自引用无法写自身 hash）

## 子卡状态总览

| 卡 | 任务 | 状态 | commit | 主要产物 |
|---|---|---|---|---|
| 01 | `t-20261222-739f3f` app 边界地图 | ✅ done | `50a6193` | `scripts/scan_boundary_map.py`、`docs/split/boundary-map.json`、`docs/split/01-boundary-map.md` |
| 02 | `t-20261222-0552b2` Provider 契约 + registry + self | ✅ done | `0df8119` | `app/memory_contract/{__init__,contract,registry}.py`、`providers/self_provider.py`、`tests/test_memory_contract.py`；文档 `docs/split/02-memory-provider-contract.md` |
| 03 | `t-20261222-408614` 独立 core 入口 41018 | ✅ done | `d75e47c` | `run_memory_core.py`、`app/core_server.py`、`scripts/check_core_imports.py`、`tests/test_core_imports.py`；文档 `docs/split/03-core-entry.md` |
| 04 | `t-20261222-f68ffa` HyAtlas REST provider | ✅ done | `8d3a909` | `app/memory_contract/providers/hyatlas_provider.py`、`tests/test_hyatlas_provider.py`、`docs/split/04-hyatlas-provider.md` |
| 05 | `t-20261222-884d77` work→core 边界检查 | ✅ done | `41d4b11` | `tests/test_split_boundaries.py`、`docs/split/05-boundary-violations.md`（+扫描器修正与地图重生成） |
| 06 | `t-20261222-4dab2e` 落地 runbook + 验收报告 | ✅ done | 见 git log | `docs/split/00-plan.md`、`docs/split/06-deploy-runbook.md`、`docs/split/07-acceptance.md` |

无 blocked 卡（全部按卡完成）；未做项均为按卡明确禁止或需另行授权（见末节）。

## 逐卡证据

### 01 · 边界地图（50a6193）

- 命令：`python scripts/scan_boundary_map.py`
- 输出摘要：`{"app_py_total": 76（含 03 新增 core_server.py 重生成后；01 首次提交时 75）, "mcp_tool_total": 67, "module_owner_counts": {"core": 30→31, "work": 33, "shared": 12}, "module_owner_coverage": "75/75"（重生成 76/76）, "tool_owner_counts": {"core": 29, "work": 35, "shared": 3}, "tool_owner_coverage": "67/67", "import_edge_count": 235→241}`
- `python -c "import json; json.load(open('docs/split/boundary-map.json', encoding='utf-8'))"` 通过
- `01-boundary-map.md` 含每个模块 owner+理由+行数+涉及表、67 工具归属表、` ```mermaid ` 依赖图（subgraph core/work/shared）与跨 owner 边统计
- 口径说明：建卡时主工作区统计 86 个 `app/*.py`（含 15 个未提交改动中的新增）；本 worktree 基线 75 个（另 03 新增 `app/core_server.py` = 76），已全部覆盖并在文档显式注明

### 02 · 契约 + registry + self provider（0df8119）

- `python -m pytest tests/test_memory_contract.py -q` → **17 passed, 1 warning in 0.23s**
- `python -c "import app.memory_contract"` → 成功（无 DB/配置/网络副作用）
- 契约：`MemoryItem`/`SearchQuery`/`SearchHit`/`ProviderCapabilities(name,rules,graph,reversible,pending,multi_tenant)`/`MemoryProvider`（remember/search/recall/forget/list/health/capabilities）
- registry：`get_provider(name=None)` 读 `MEMORY_PROVIDER`（默认 `self`）、`register_provider`（重名拒绝/可 overwrite）、实例缓存与 `reset_provider_cache`
- SelfProvider：懒加载现有 `app.service` / `app.trash_tools`（不复制逻辑）；health 走 `MEM_SELF_HEALTH_URL`（默认 `http://127.0.0.1:41012/health`）；能力全 True
- 现有零回归抽查：`pytest tests/test_gate_rules.py tests/test_keys.py tests/test_jsonl_cache.py tests/test_doc_version.py -q` → **26 passed, 4 skipped**；`tests/test_work_mode.py` 1 例为依赖库/环境的基线失败（本次未改其代码）

### 03 · 独立 core 入口（d75e47c）

- `python -m pytest tests/test_core_imports.py -q` → **7 passed, 1 warning in 10.18s**
- `python scripts/check_core_imports.py` → `core 模块扫描 32 个；越界 import（新增）= 0；存量豁免 = 7`（白名单 6 对：`service→actions/agent_pipeline/todo_store`、`archive_tools→task_board`、`sys_delete_api→task_board`、`trash_tools→task_board`，共 7 处）
- 本地 41018 起服务并 curl `/health`：
  - 启动日志：`[dsh-zhishu-memory-core] host=127.0.0.1 port=41018 tools=29 mcp_path=/mcp` + `Uvicorn running on http://127.0.0.1:41018`
  - `GET /health` → **HTTP 200**，响应摘要：
    ```json
    {"ok":true,"service":"dsh-zhishu-memory","require_key":false,"bind":"loopback","host":"127.0.0.1","in_container":false,"exposed":"loopback","auth_today":{"day":"2026-12-22","counts":{},"rows":0},"gate_partial_today":{"day":"2026-12-22","total":0,"partial":0,"alert":false}}
    ```
- 只挂 core：29 个 `@mcp.tool`（core 组）+ 32 个 core REST 路径 + 6 个 core register（context/trash/sys_delete/client_device/archive/conv），单测断言挂载工具集与 work 工具集无交集、且无 work 路由；不启动 work 后台 loop
- 说明：`run_memory_core.py` 通过 `app.mcp_server` 复用现有工具处理函数（import 全量模块但不挂 work 工具/路由）

### 04 · HyAtlas REST provider（8d3a909）

- `python -m pytest tests/test_hyatlas_provider.py -q` → **14 passed, 1 warning in 6.02s**；与契约测试合跑 → **31 passed**
- 映射：remember→`POST /api/v1/add`；search→`POST /api/v1/search`；list→`POST /api/v1/list`；forget→`POST /api/v1/forget`；health→`GET /healthz`；`HYATLAS_URL` 默认 `http://127.0.0.1:19528`
- 能力：`graph=True, rules=False, reversible=True, pending=False, multi_tenant=False`；`MEMORY_PROVIDER=hyatlas` 时 registry 选中 `HyAtlasProvider`（测试覆盖）
- mock 覆盖成功/HTTP 500 失败/超时（100ms 超时 vs 600ms 慢 handler），不连真 HyAtlas/真 key/真 DB
- 缺口文档：`docs/split/04-hyatlas-provider.md`（无 MCP、无 gate/rules/pending、归属仅 user_id/agent_id、forget 按 text 非 id、public scope 不支持、list 无 path_prefix/pending）

### 05 · work→core 边界检查（41d4b11）

- `python -m pytest tests/test_split_boundaries.py -q` → **5 passed, 1 warning in 0.57s**
- 四组新测试合跑：`pytest tests/test_memory_contract.py tests/test_hyatlas_provider.py tests/test_core_imports.py tests/test_split_boundaries.py -q` → **43 passed, 1 warning in 17.13s**
- 全量收集：`python -m pytest tests -q --collect-only` → **237 tests collected**（基线 194 + 新增 43）
- 违例现状：**7 条边（8 处 import），6 个 work 模块**（top 20 = 全量）：`maintenance→issues`(2 处)、`maintenance→sessions`、`agent_pipeline→observation`、`nightly_runner→service`、`pipeline_api→vector_queue`、`task_board→service`、`team_engine→service`；新增越界 = 0（基线登记在 `BASELINE_WORK_CORE_VIOLATIONS`）
- 顺带修正：扫描器识别 `from app import x` 形式（`nightly_runner.py:33`），重生成 `boundary-map.json`（75→76 模块、235→241 边）与 `01-boundary-map.md`

### 06 · 规划与 runbook（本提交）

- `docs/split/00-plan.md`：目标架构（memory-core / mem-work / panel / pg16 / qdrant / HyAtlas）+ 演进阶段 P0~P3 + 设计原则与已知缺口
- `docs/split/06-deploy-runbook.md`：本地验证 → 备份 → 镜像 tag → k3s rollout（阶段 A/B/C）→ 回滚，逐项标注「需授权」
- 本文件 `07-acceptance.md`：每卡证据、pytest/冒烟输出、commit、未做项

## 未完成 / blocked / 需授权（如实登记）

| 项 | 状态 | 原因 |
|---|---|---|
| 生产 k3s 部署 / 镜像推送 / 新建 mem-core Deployment | ⏸ 未做（按卡禁部署） | 需用户授权；见 `06-deploy-runbook.md` 授权清单 |
| `docker/app.Dockerfile` 未 COPY `run_memory_core.py` | ⏸ 未改 | 卡要求不动 `docker/` 现有 41012/41023 配置；runbook 2.1 已列前置补丁 |
| HyAtlas 真实例联调 / 真 key | ⏸ 未做 | 卡要求 mock 单测、不依赖真服务；`04` 已列能力缺口 |
| 存量越界 import（core→work 7 处；work→core 7 边 8 处） | ⏸ 只登记不修 | 03/05 卡明确「只登记不修存量」；清单见白名单与 `05-boundary-violations.md` |
| 建卡口径 86 个 `app/*.py` vs worktree 76 个 | 📝 已注明差异 | 主工作区含未提交新增；worktree 基线 75 + 03 新增 1，已全覆盖 |
| 20261222 独立验收 | ⏳ 待用户/独立验收方 | 所有结果均为执行体自测，不代签 `passed` |

## 下一个 agent 接着做什么

1. 独立验收：重跑 `pytest tests/test_memory_contract.py tests/test_hyatlas_provider.py tests/test_core_imports.py tests/test_split_boundaries.py -q` 与 `python scripts/check_core_imports.py`，核对本文件数字。
2. 审阅 `00-plan.md`/`06-deploy-runbook.md`，由用户决定是否授权阶段 A（镜像 tag）与是否补 `docker/app.Dockerfile` 的 `run_memory_core.py`。
3. 若继续拆：按 `05-boundary-violations.md` 优先级消化存量违例（先 `task_board→service._conn`、`nightly_runner→service`），并评估把 `service.py` 中 work 相关函数（idea/todo 包装等）迁出 core。
4. 若要启用 HyAtlas：先起真实例按 `04-hyatlas-provider.md` 联调 search/remember/forget，再评估是否补 gate/rules 兜底。
