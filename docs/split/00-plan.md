# 00 · 拆分总方案：可插拔 Memory Provider + 工作流两层

- 分支：`feat/memory-split-20261222`（worktree `D:\code\dsh-zhishu-memory-wt\split`，基线 `7c72800`）
- 父卡：`t-20261222-6e83e0`；子卡 01~06 全部落地，未部署生产（夜间禁部署）
- 相关文档：`01-boundary-map.md`、`04-hyatlas-provider.md`、`05-boundary-violations.md`、`06-deploy-runbook.md`、`07-acceptance.md`

## 目标架构

```
                 ┌──────────────────────────── 客户端（DSH 插件 / MCP / REST / 面板）────────────────────────────┐
                 │  /mcp + core REST（41018，可选独立部署）        /mcp + work REST + /console/api（41012）       │
                 └───────────────┬───────────────────────────────────────────┬──────────────────────────────────┘
                                 │                                           │
                    ┌────────────▼────────────┐                 ┌────────────▼────────────┐
                    │  memory-core（core 组）  │                 │  mem-work（work 组）     │
                    │  Memory Provider SPI     │◀── 只走契约 ────│  collab/team/asks/       │
                    │  self provider（默认）    │  memory_contract│  task_board/skills/      │
                    │  ├─ 文档/会话/实体/gate   │  + HTTP        │  pipeline/org/growth/... │
                    │  ├─ 规则/待审/检索/审计   │                 │  （含 /console 管理面）   │
                    │  └─ 回收站/supersede      │                 └─────────────────────────┘
                    └────────────┬────────────┘
                                 │ 可切换（MEMORY_PROVIDER）
                    ┌────────────▼────────────┐
                    │ 外部 Provider：HyAtlas   │  REST /api/v1/add|search|list|forget + /healthz
                    │ （REST 适配器，能力降级） │  rules=False/pending=False，归属仅 user_id/agent_id
                    └─────────────────────────┘

  数据/基础设施：pg16（mem.*，现有表不变） + qdrant（向量库） + 文件型存储（data/ audit/jsonl）
  前端：panel（静态 + /console/api 反代，41013）
```

### 两层职责

| 层 | 内容 | 归属依据 |
|---|---|---|
| **memory-core（记忆底座）** | doc/conv/entity/graph/gate/ctx/规则/决策/待审/supersede/trash/ingest/keys/检索/审计/回收站 | `docs/split/01-boundary-map.md` core 31 模块（含新增 `app/core_server.py`）+ 29 个 core MCP 工具 |
| **mem-work（工作流与协作）** | collab/team/task_board/asks/presets/skills/pipeline/org/岗位/flow/agent_job/nightly loop/RSI/research/growth 账本/compat | 01 地图 work 33 模块 + 35 个 work MCP 工具 |
| **shared（基础设施）** | config/logging/json/jsonl/LLM 配置/装配入口 `mcp_server.py`/控制台聚合 | 01 地图 shared 12 模块 + 3 个 shared 工具（entitlements/access/consume） |
| **Memory Provider SPI** | `app/memory_contract/`：`MemoryItem` / `SearchQuery` / `SearchHit` / `ProviderCapabilities` / `MemoryProvider` 抽象 + registry（`MEMORY_PROVIDER`，默认 `self`） | 02；内置 `self` 与 `hyatlas` 两个 provider（04） |

### 演进阶段

| 阶段 | 内容 | 状态 |
|---|---|---|
| **P0 契约先行** | 01 边界地图（76/76 模块、67/67 工具）→ 02 SPI 契约 + registry + self provider（懒加载现有 service，零行为改动） | ✅ 已完成（commit 50a6193、0df8119） |
| **P1 可独立启动 + 外部 provider** | 03 独立 core 入口 `run_memory_core.py`（41018，仅 core 工具/REST）+ core→work 静态检查；04 HyAtlas REST provider + mock 单测 + 缺口文档；05 work→core 边界检查 + 违例清单 | ✅ 已完成（d75e47c、8d3a909、41d4b11） |
| **P2 生产灰度（需授权，未做）** | 镜像构建补 `run_memory_core.py` → 先同镜像双进程/新 Deployment 起 core 41018 → 网关按路由切流 → 观测 → 可选切 `MEMORY_PROVIDER=hyatlas` | ⏸ 走 `06-deploy-runbook.md`，需用户明确授权 |
| **P3 存量违例消化（后续卡）** | 按 `05-boundary-violations.md` 优先级把 work→core / core→work 直接 import 改为 memory_contract 门面或 HTTP；`service.py` 按 core 域继续分模块 | ⏸ 只登记未修 |

## 设计原则

1. **契约先行、可替换**：所有跨层记忆调用走 `app/memory_contract`；provider 能力用 `ProviderCapabilities` 显式声明（rules/graph/reversible/pending/multi_tenant），工作流按能力降级，不假设外部 provider 有全部特性。
2. **零行为改动**：现有 41012 路由与 `mcp_server.py` 行为未改；`self` provider 只懒加载转发现有 `service` 函数，不复制业务逻辑；不新增依赖（仅标准库 dataclass/abc/urllib）。
3. **可回滚**：全部新增文件 + 新分支；回滚 = 不部署/切回原镜像 tag 或 `git checkout` 旧分支；无数据库 schema 改动、无数据删除。
4. **边界机器可查**：`scripts/scan_boundary_map.py`（可重跑生成地图）、`scripts/check_core_imports.py`（core→work 新增=0）、`tests/test_split_boundaries.py`（work→core 新增=0）。
5. **只登记存量**：存量越界 import 分别入白名单/基线（core→work 7 处；work→core 7 边 8 处），新代码不得新增。

## 已知缺口与风险

- HyAtlas 适配器**未连真实例**验证（按卡只用本地 mock）；能力缺口（无 MCP、无 gate/rules/pending、归属仅 user_id/agent_id、forget 按 text）见 `04-hyatlas-provider.md`。
- `01-boundary-map.md` 建卡口径 86 个 `app/*.py` 是主工作区（含未提交新增）数字；本 worktree 基线 75 个 + 03 新增 1 个 = 76 个，已 76/76 全覆盖并在文档注明。
- `shared` 组里 `console.py` 跨 core+work 聚合、`client_device.py` 近 keys、`compat*.py` 近通道规则分发，边界略模糊，已在 01 表理由列标注。
- 核心入口 `run_memory_core.py` 启动时仍通过 `app.mcp_server` 复用工具函数（会 import 全部模块但不挂 work 工具/路由/后台 loop）；真正物理拆仓/拆包留到 P3。
