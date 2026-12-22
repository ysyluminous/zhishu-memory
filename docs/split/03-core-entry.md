# 03 · 独立 core 入口（run_memory_core.py / 41018）与导入白名单检查

## 入口

```powershell
# 仓库根目录；默认 127.0.0.1:41018
python run_memory_core.py
curl.exe http://127.0.0.1:41018/health
```

- 端口/绑定：`MEM_CORE_PORT`（默认 `41018`）、`MEM_CORE_HOST`（默认 `127.0.0.1`）；非回环绑定必须同时设 `MEM_ALLOW_REMOTE_BIND=1` + `MEM_REQUIRE_KEY=1`，否则 fail-closed 退出。
- 装配：`app/core_server.py::build_core_mcp()` 复用 `app/mcp_server.py` 的 `@mcp.tool` 函数与 REST 处理函数，只挂：
  - **29 个 core `@mcp.tool`**：search、mem_doc_list、rel_link/update/unlink/list、remember、stats、whoami、help、capabilities、doc_get、review、rule_set、rule_list、related、conv_list/search/get、ingest_event、gate、pending、doc_history、history_verify、feedback、core、observation、memory_attach、memory_tree
  - **32 条 core REST 路径**：`/health` `/healthz` `/search` `/remember` `/stats` `/whoami` `/related` `/queue*` `/prompts*` `/conversations*` `/ingest` `/gate` `/gate/stats` `/keys*` `/admin/review` `/admin/supersede` `/sessions*` `/issues*`
  - **6 个 core register**：`context_plan`、`trash_routes`、`sys_delete_api`、`client_device`、`archive_tools`、`conv_tools`
- 不挂：work 组工具/REST（collab/team/asks/skills/pipeline/org/actions/growth/workbench/todo 等）、work 后台 loop（team ws、pipeline loop、maintenance loop、nightly）。
- 不触碰现有 41012 进程；不启动后台任务。

## 冒烟结果（自测）

- 启动日志：`[dsh-zhishu-memory-core] host=127.0.0.1 port=41018 tools=29 mcp_path=/mcp`
- `GET http://127.0.0.1:41018/health` → **HTTP 200** `{"ok":true,"service":"dsh-zhishu-memory","require_key":false,"bind":"loopback","host":"127.0.0.1","in_container":false,"exposed":"loopback",...}`

## core → work 导入检查

```bash
python scripts/check_core_imports.py          # 人读摘要
python scripts/check_core_imports.py --json   # 机器可读（ASCII JSON）
```

- 扫描对象：`docs/split/boundary-map.json` 中 owner=core 的模块 + `app/core_server.py` + `run_memory_core.py`（当前 32 个）。
- 规则：core 模块 import owner=work 的模块即违规（顶层与函数内惰性都统计）。
- 结论：**新增越界 = 0**；存量白名单 6 对 / 7 处：
  - `app.service → actions(惰性)`、`app.service → agent_pipeline(惰性)`、`app.service → todo_store(顶层)`
  - `app.archive_tools → task_board(惰性 2 处)`
  - `app.sys_delete_api → task_board(顶层)`
  - `app.trash_tools → task_board(顶层)`
- 白名单登记在 `scripts/check_core_imports.py::BASELINE_ALLOWLIST`（只登记不修存量；过期白名单会单独报出）。

## 测试

`python -m pytest tests/test_core_imports.py -q` → 7 passed（绑定默认值/非回环拒绝、core 工具清单与地图一致、只挂 core 工具/路由、检查器新增越界=0、惰性 import 识别）。
