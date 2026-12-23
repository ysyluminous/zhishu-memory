# 05 · 半开层与碎表决策（向量层 / extract partial / 任务·团队碎表）

> 卡：t-20261223-b3216c（P2，父卡 t-20261223-bbd3c2）｜执行：worker（opencode）｜日期：2026-12-23
> 性质：**只写分析与建议，不改代码开关、不合并表、不做 DDL**。代码引用基于分支 HEAD `7c72800`；线上数字来自父卡 2026-12-23 盘点与 2026-12-04 registry 规格（`spec/mem-entity-registry-20261204.md`），DB 直连 blocked（见 `01-inventory.md` §2），标「待确认」的需 DB 可连后核实。

## 0. 一页结论（建议做 / 建议等）

| 优先级 | 事项 | 建议 | 预估工作量 |
|---|---|---|---|
| P2 先做 | 文案纠偏：`console.py:158` / `panel/src/pages/Overview.jsx:30` 把向量层写成「bge-small · 无 vector 表/代码」；实际代码是 Qwen3-Embedding-4B（2560 维）+ Qdrant/文件队列，默认关 | 改 2 处文案 + 补一条「半开：代码有、开关默认关」，不改开关 | 0.5 小时（另卡） |
| P2 先做 | extract 收口到**单入口**：事件管线 `agent_job_runner`（`nightly_runner.py:450-467` 已有每小时一跳），旧 `queue_daemon` 只做断档告警；补一次 DB 行数与 `agent_job` 状态核对 | 建议做（不需改表）；先 `--dry-run` 抽检再放开 | 0.5~1 天 |
| P3 等 | 向量层：**保持 off，冻结不扩**；若后续要开，优先复用现有 Qwen3-Embedding-4B 链路（pipeline_api + Qdrant `mem_entities`），不建议新引入 bge-small；若 3 个月内没有召回质量证据，再删 | 建议等（先补 bench 证据） | 开：1~2 天验证 + GPU 占用；删：0.5 天 |
| P3 等 | 任务/团队碎表：**不合并**；先给 `org_post` / `org_post_holder` / 3 张 `_bak_*` 标 legacy/退役计划，把 12-05 后新表补登记（卡 02 的 scope=platform），`team_member` vs `team_crew` 只写边界不并表 | 建议等（先补登记与退役清单） | 文档 0.5 天；退役另卡（须备份校验） |

---

## a) 向量层：开（本地 / 外部 embedding）vs 删（靠 recall + PG 词面）

### 现状（代码事实）

代码里有**两套互不连通的向量实现**，都默认不启用、都没有接进线上检索主链路：

| 实现 | 位置 | 模型/维度 | 存储 | 谁在用 | 默认开关 |
|---|---|---|---|---|---|
| 文档向量召回 + RRF 融合 | `app/vec_recall.py:1-136`、`app/hybrid.py:26-50` | 本地 llama-server `127.0.0.1:18501/v1/embeddings`（`vec_recall.py:29`），Qwen3-Embedding-4B，**2560 维硬编码**（`vec_recall.py:44,91`；`hybrid.py` 无维度假设） | 磁盘 npz `app/.cache/vec_index_<user_id>.npz`（`vec_recall.py:31,67-69,94`），零 DDL；query 期 numpy 余弦 top-k（`vec_recall.py:117-136`） | 仅 `tools/bench_v2.py:25,118,141`（bench 脚本）；`app/service.py` / `app/ranking.py` **未引用** vec_recall/hybrid | 无开关；索引不存在或服务不可达 → 返回 `[]` 降级（`vec_recall.py:117-136`） |
| 实体向量流水线（两段式） | `app/pipeline_api.py:39-83,359-431,581-767`、`app/vector_queue.py:1-144` | `mem.llm_model` 行 `mdl-local-embed-0001`（`pipeline_api.py:90-107`，本机 18081 的 Qwen3-Embedding-4B），**2560 维校验**（`pipeline_api.py:80,406-407`）；embed 文本仅 `name + "\n" + kind`（`pipeline_api.py:48,428-430`） | Qdrant 集合 `mem_entities`（`pipeline_api.py:83`）+ 文件队列 `DATA_DIR/vector_queue/embedded\|written\|failed-*.jsonl`（`vector_queue.py:3-6`） | 常驻线程 `start_pipeline_loop` 每 60s 一轮，`enabled=false` 直接跳过（`pipeline_api.py:776-818,794-798`）；配置存在 `mem.prompt_template`，默认 `enabled: False`（`pipeline_api.py:50-73`） | 默认关；`put_config` 可被面板打开 |

其它事实：
- 面板/控制台仍写「向量化·bge-small · off · 无 vector 表/代码」（`app/console.py:158-161`；`panel/src/pages/Overview.jsx:30`）——**与代码不符**：代码早已存在且模型是 Qwen3-Embedding-4B，不是 bge-small；`vector` 层计数硬编码 `0`（`console.py:159`）。
- 线上状态（父卡 2026-12-23 盘点）：vector 层 **off**、count 0（qdrant `mem_entities` 无点 / 无索引）；`bge-small` 只是面板旧标签。
- 词面检索现状：`app/service.py` 走 `pg_trgm` 的 `similarity` / `word_similarity` + `ilike` 过滤（`service.py:514-534,582,695`；迁移 `2026-11-14-search-cn-indexes.sql:1-16` 明确：**无 zhparser/pg_jieba，做不了中文 tsvector 分词**，路线是 pg_trgm + 排序），候选重排由 `app/ranking.py:1-20,186`（IDF/位置/整句精确/覆盖奖励）完成。**所以「靠 recall + PG 全文」严格说是「pg_trgm + ilike + ranking」，不是 tsvector 全文**。
- 写入/更新成本：`vec_recall.build_index` 每次全量扫 `mem.doc`（`vec_recall.py:72-95`），无增量；doc 更新后需重建 npz。`pipeline_api` 实体向量按 `mem.entity` 全量挑未处理，A/B 两段可断点续跑（`pipeline_api.py:581-746`）。

### 选项对比

| 选项 | 做法 | 成本 | 风险 / 代价 | 收益 |
|---|---|---|---|---|
| **A. 开本地 Qwen3-Embedding-4B（复用现有代码）** | 面板打开 `pipeline-embed-entity`（A 识别→文件队列→B 写 Qdrant）；文档向量另跑 `vec_recall.build_index` 并接 `hybrid.fuse` 进 search（**当前未接线，需改 service 检索路径**） | 实体/文档向量化 1 次全量（6675 docs + `mem.entity` 行数待确认；2560 维 float32 ≈ 10KB/条 → 6675 docs ≈ 68MB，Qdrant 另计）；RTX 2080Ti 22GB 与 chat 模型共享 GPU；接线 + 回滚 + bench 约 1~2 天 | ① GPU 争用（18500 chat / 18081·18501 embed 同卡）；② `vec_recall` 2560 维硬编码、npz 全量重建、doc 更新后索引会陈旧；③ 实体向量文本只有 name+kind，语义信号弱；④ 无中文分词不冲突但需实测收益；⑤ 需新增常驻服务与监控 | 语义召回（同义/改写 query）；`hybrid` RRF 已写好（w_lex=1.0 / w_vec=0.5，`hybrid.py:8-11`），接线成本低 |
| **B. 开本地 bge-small** | 另起小模型（CPU 可行、384 维左右），需改 `vec_recall` 2560 硬编码 / Qdrant 集合维度或另建集合 + 重建索引 | 0.5~1 天改代码 + 新服务 + 索引重建 | 代码里没有 bge-small 实现；要新写调用与维度适配；与现有 Qdrant 2560 维不兼容；效果未必比 Qwen3-4B 好 | 省 GPU/内存；但本机已有 4B 模型，性价比低 |
| **C. 外部 embedding API** | 调云端 embedding（如厂商 API） | 按 token 计费 + 出网；需密钥（进本机加密库，不进代码/文档/git）；1~2 天接线 | 费用不可控、隐私（记忆正文出本机）、网络延迟/限流、离线不可用 | 免本地 GPU；但违背「语料不出本机」倾向 |
| **D. 删向量层** | 删 `vec_recall.py` / `hybrid.py` / `vector_queue.py` / `pipeline_api` embed 分支（保留 summarize）及 `pipeline-embed-entity` 配置行、清理面板文案 | 0.5 天 + 回归测试 | 放弃语义召回；以后要再加要重来；需先确认无人依赖 `bench_v2` 与面板 pipeline 入口 | 减代码面、减半开层、少一个 GPU 服务和 Qdrant 依赖；当前检索完全不受影响（因为本就没接线） |

### 推荐

1. **短期（现在）**：保持 **off**，不改代码开关；只做文案纠偏（把「bge-small / 无 vector 表代码」改为「半开：Qwen3-Embedding-4B 代码在、默认关」）。理由：两套实现都未接入线上检索，开了也不会自动生效；先消除「面板说没有、仓库里有两套」的认知差。
2. **若要做向量（有召回质量痛点时）**：选 **A（复用 Qwen3-Embedding-4B）**，不选 B/C。
   - 第一步只开实体向量流水线（`pipeline-embed-entity`：打开 `enabled`、确认 Qdrant `mem_entities` 集合 2560 维 Cosine 存在、先 `stage="embed"` 小批 `limit=20` 验证队列文件、再 `stage="write"` 验证 upsert；`pipeline_api.py:749-767`）。
   - 第二步用 `tools/bench_v2.py` 对比「纯词面 vs 词面+向量 RRF」Top-k 命中；**有正收益再接线** `service.py` 检索路径，并补索引更新策略（当前 `vec_recall` 只支持全量重建，需要加增量或定时重建）。
   - 先确认 GPU 余量（2080Ti 22GB 同时跑 chat 18500 + embed 18081/18501 的显存/延迟）。
3. **若 3 个月内没有正收益证据**：选 **D 删**（先删 `pipeline-embed-entity` 配置与 `vec_recall/hybrid/vector_queue`，保留 `bench_v2` 历史或一并归档）；不要长期留两套半开代码。

---

## b) extract partial 的收口路径

### 现状（代码事实）

- 表与登记：`mem.extract` 有 3 个登记实体 `extract.fact` / `extract.decision` / `extract.summary`（`backfill.sql`，registry 快照）；2026-12-04 规格实测 `extract.kind` = fact 737 / decision 248 / summary 62（共 1047 行，`spec/mem-entity-registry-20261204.md` §0）。
- **矛盾点（待确认）**：`app/console.py:150-153` 的架构层 hint 硬编码「extract 表 1 行；30min 定时提炼未落地（无 reflect 定时任务）」——与 12-04 实测 1047 行不符（文案陈旧或线上被清过，DB 可连后跑 `select kind,count(*) from mem.extract group by 1` 确认）。`panel/src/pages/Overview.jsx:28` 同样是 mock 文案。
- 两条写入路径：
  1. **事件管线（A2，新）**：`app/agent_pipeline.py`：`enqueue`（:199）生成 `mem.agent_job` → `claim_jobs`（:526）/`run_job`（:548）→ 工具 `write_extract`（`_tool_write_extract` :373-395）写 `mem.extract`；`stats`（:599）。执行入口 `tools/agent_job_runner.py:41-53`（`--once --limit N` / `--loop`）。
  2. **旧批处理**：`tools/queue_daemon.py:1-23`（幂等认领 `mem.queue_item` pending → `processing`，失败重试，断档告警写 `mem.queue_alert`）→ 复用 `tools/process_queue.py`（分段 8000 字 `process_queue.py:55`，`insert into mem.extract` :243-262，成功把 queue_item 置 `ready` :272，失败置 `failed` :390）。
- 调度现状：
  - `app/nightly_runner.py` 由 `scripts/nightly_loop.ps1` 以 10 分钟节奏调用（docstring :13-14；该 ps1 不在本仓 `scripts/` 下，**待确认**实际部署位置）；每跳 `tick()`（:427-490）在 `budget_left()` 内按 `pipeline_config.mode()` 决定：`nightly` → `queue_daemon`；`fallback` 且端点不可用 → `queue_daemon`；否则 → `agent_job_runner`（:450-467）。**agent/queue 轮次都按 `last_*` 距现在 ≥60 分钟节流**（:455-458）。
  - `pipeline_config.mode()` 默认 `fallback`（`pipeline_config.py:24-33`）；预算默认 `daily_token_budget=200000`、`per_job_token_limit=8000`、`max_attempts=2`、`review_threshold=0.6`（`pipeline_config.py:45-57`）。
  - 没有 30 分钟一次的 reflect 定时任务（docstring 的「30min」口径在代码里找不到对应调度；nightly_runner 是 10min tick + 60min 节流）。`pipeline_config.py:33` 默认 `fallback`，端点不可用时自动退回旧 `queue_daemon`（可能慢：`process_queue.py:47-55` 记录 1.5B 引擎真实会话 145s~280s+，8000 字分段）。
  - 父卡 gate 待审区线索：「`mem.queue_item` 积压 359 条 pending，16 天未消费」（待审 decision，未审核，**待 DB 确认**）。
- 自迭代/RSI 侧另有 `self_iter_job/log/candidate`、`rsi_metric/rsi_plan`（`tools/self_iterate.py`、`tools/rsi_loop.py`），与 extract 不是同一条链路，不要混为一谈。

### 收口路径选项

| 选项 | 做法 | 成本 | 风险 | 结论 |
|---|---|---|---|---|
| **1. 收口到事件管线单入口（推荐）** | ① DB 可连后先核对 `mem.extract` 行数、`mem.agent_job` 状态分布（pending/running/done/failed）、`mem.queue_item` 积压与 `agent_job_runner --once --limit 5 --dry-run` 抽检（只出 plan 不写回，`agent_job_runner.py:63`）；② 确认 LLM 端点可用（`nightly_runner._endpoint_ok()` :312-317）；③ `pipeline_config.mode()` 设 `event`（`MEM_PIPELINE_MODE=event` 或 `set_mode("event")`，`pipeline_config.py:24-42`），保留 `fallback` 兜底为 `nightly_fallback=true`；④ 观察 `agent_job` 成功率/attempts/预算；⑤ `queue_daemon` 只留 `--check-only` 断档告警，不再消费；⑥ 清掉/迁移 queue_item 积压（先只读统计来源，再决定重放或关闭） | 0.5~1 天（不改表、不改 schema） | ① LLM 端点不稳定/慢（历史 502、145s~280s）；② `agent_job` 只处理 `enqueue` 进来的源（`agent_pipeline.py:199`），需确认 queue_item 积压不会被自动转成 job；③ 预算 20 万 token/日可能截断大批量 | **建议做** |
| 2. 修旧批处理（`queue_daemon` 提到 30min/常驻） | `tools/queue_daemon.py --loop --interval-sec 1800`，用旧 `process_queue` 消化 359 条 | 0.5 天部署；算力时间大（145s+/条 × 359 ≈ 14h+） | 1.5B 模型质量/延迟差；与事件管线并存仍是双轨；`queue_item` 消完还得转 doc/extract 归并 | 不建议主推；只作 fallback |
| 3. 维持 partial | 只改 console 文案为实时计数，不动调度 | 0.5 小时 | 半开层长期挂着，queue_item 积压继续涨 | 最省，但没解决 |

### 推荐（分步）

1. **先核对再动手**（DB 可连后，只读）：`select kind,count(*) from mem.extract group by 1;` / `select state,recipe_key,count(*) from mem.agent_job group by 1,2;` / `select status,count(*) from mem.queue_item group by 1;` / `select count(*) from mem.entity_register_suggestion;`。
2. 把 `app/console.py:150-153` 的硬编码 hint 改成实时计数（与 `console.py:122-143` 已有 `arch_row` 查 `mem.extract` 一致），消除「1 行」误导（另卡小改）。
3. 按选项 1 切 `mode=event`：先 `--dry-run` 抽检 5 条 → 小批 `--limit 5` 真实跑 → 观察 1 周 job 失败率/attempts/日 token → 稳定后 `queue_daemon` 只留断档告警。
4. 若端点长期不可用：保持 `fallback` + `queue_daemon --loop --interval-sec 1800` 作为过渡，但要在文档写清「partial 是端点受限，不是缺代码」。

---

## c) 任务家族 / 团队家族碎表合并建议

### 表清单与引用热度（`mem.<表>` 在 `app/` + `tools/` + `panel/` 的引用计数，脚本统计）

| 表 | 引用数 | 语义 | 建议 | 理由 |
|---|---:|---|---|---|
| `collab_task` | 79 | 多 AI 协作任务卡（含子卡/群聊流程） | **核心，别动** | 协作状态机与 `collab_event`/`task_run_log` 强耦合 |
| `collab_event` | 26 | 协作事件流（dispatch/claim/note/…） | **保留，别并** | 约束里事件白名单与 `task_run_log` 分别演进（`2026-12-02-task-deps.sql:18-25`） |
| `task_run_log` | 40 | 卡运行日志（claim/progress/finish/blocked…） | **保留，别并** | 与 `collab_event` 有事件重名但消费者不同；并表要改 40+ 处 |
| `task_event` | 20 | 看板写审计（`task_board.py` 写，含 auth_fail） | **保留** | 看板审计专用；与 `task_run_log` 语义不同（审计 vs 运行） |
| `task_board` | 35 | 看板卡片（六栏 + plan/ask） | **保留，别动** | `task_board.py:3-12` 明确不与 task/todo/queue_item 合并 |
| `task` | 3 | 外部定时任务注册表 | **保留** | 语义独立（调度定义），引用少但不可并入看板 |
| `todo` | — | 用户待办（`todo_store.py`） | 保留 | 与任务卡不同语义 |
| `org_post` | 6 | 旧组织岗位表 | **标 legacy / 待退役** | `2026-12-21-post-merge.sql:1-31`：字段已并入 `mem.post`，原表「原地保留只读作为备份」；`app/org_supply.py:5` 仍引用 |
| `org_post_holder` | 6 | 旧岗位任职表 | **标 legacy / 待退役** | 同上，已并入 `mem.post_holder`；`org_supply.py:6` 仍引用 |
| `post` | 45 | 岗位定义（新，含组织字段） | **核心，别动** | 12-21 合并后的真源 |
| `post_holder` | 4 | 岗位任职（新） | **补登记**（协作/platform） | 12-21 新增未登记；`team_engine.py:4` 在用 |
| `ai_roster` | 53 | AI 通道画像（含 `post_ids`） | **保留** | 12-21 合并后聚合现任岗位 |
| `team_room` | 4 | 团队群聊房间 | **补登记** | 12-20 新增，群聊引擎真源 |
| `team_member` | 2 | 房间成员快照（AI 绑 post） | **补登记，暂不并** | 与 `team_crew` 有重叠但生命周期不同（房间成员 vs 员工池实例）；先写清边界，若 1~2 个月后无独立读写再评估并入 |
| `team_message` | 8 | 群聊消息流 | **补登记** | 消息流真源 |
| `team_crew` | 13 | 岗位下的员工实例池（boss/worker） | **补登记** | `2026-12-21-team-crew.sql:17-46`，多老大并发核心 |
| `team_flow` | 8 | 接待流程队列（queued/running/done/cancelled） | **补登记** | 同上 :48-60 |
| `team_ws_ticket` | 6 | WebSocket 短期票据 | **补登记（platform）或豁免为瞬态表** | 传输层票据，无实体语义；二选一，倾向登记 platform 以免脚本报未登记 |
| `agent_job` | 50 | Agent/管线任务队列 | **核心，别动** | agent_pipeline + pipeline_api + live_table 共用 |
| `agent_llm_call` | 7 | LLM 调用账本 | **补登记（platform）** | 成本审计 |
| `agent_heartbeat` / `agent_msg` / `agent_task` / `watchdog_log` | 3/1/9/4 | 智能体心跳/通讯/任务/看门狗 | **补登记（platform），暂不并** | `tools/agent_common.py`、`watchdog.py`、`pi_agent.py` 用；`agent_task` 与 `agent_job` 有重叠但消费者不同（pi-a/pi-b vs agent_pipeline），先登记再观察 |
| `agent_run` / `agent_run_step` / `agent_session` / `agent_entity` | 0 | 父卡点名「12-05 后迁移新增」但**本仓 migrations 找不到建表**，代码 0 引用 | **待确认，不并** | DB 可连后用 `01-live-queries.sql` Q1/Q2 确认是否真实存在；若存在且 0 引用，列入退役候选（先备份） |
| `self_iter_job` / `self_iter_log` / `self_iter_candidate` | 5/3/9 | 自迭代 job/日志/候选 | **补登记（platform），别并** | `tools/self_iterate.py` 在用；job/log 可读性上像一对，但合并要改代码且收益低 |
| `rsi_metric` / `rsi_plan` | 6/12 | RSI 指标 / 计划 | **补登记（platform），别并** | `tools/rsi_loop.py`、`rsi_executor.py` 用 |
| `sys_delete` | 13 | 删除审计 | **补登记（platform）** | `app/sys_delete_api.py` 用 |
| `entity_register_suggestion` | 1 | 未登记实体建议（规则 12-05 的登记闭环） | **补登记（治理）** | `app/agent_pipeline.py` 产出；正好是本次收敛的闭环表 |
| `workbuddy_file` | 7 | WorkBuddy 文件记录 | **补登记（platform）** | `tools/ingest_workbuddy.py` / `ingest_md_corpus.py` 用 |
| `client_device` | 11 | 客户端设备 | **补登记（身份/platform）** | `app/client_device.py` 用 |
| `db_change_backup` / `approval_audit` / `run_approve_grant` | 0 | 父卡点名但本仓 migrations 找不到、代码 0 引用 | **待确认，不并** | 同 `agent_run*`；DB 确认后决定登记或退役 |
| `_bak_post_pre_merge_20261221` / `_bak_org_post_20261221` / `_bak_org_post_holder_20261221` | 0 | 12-21 岗位合并前快照 | **不登记；设退役窗口** | 先保留（回滚用），等 `org_supply.py` 切到 `post`/`post_holder` 且稳定 1~2 周后再 drop；drop 前必须备份校验 sha256（硬边界） |
| `flywheel_metric` | 0 | 飞轮指标日打点（迁移头注释「草稿 v3，未执行」） | **待确认是否在线上** | 若线上存在且 0 引用 → 退役候选；若不存在则迁移注释与实际不一致，需订正文档 |

### 合并建议（结论）

1. **能并的（远期，P3）**：
   - `org_post` / `org_post_holder` → 已并入 `post` / `post_holder`（不是「再并」，是**退役旧表**）：先把 `app/org_supply.py` 的读写路径切到新表（或只读兼容），再在 registry 标 `status=deprecated`，最后按备份校验流程 drop。**不要现在 drop**。
   - `team_member` → 若未来 `team_room` 成员完全由 `team_crew` + `post` 派生，可并；当前两边都在写，先别动。
   - `agent_task` → 与 `agent_job` 语义接近，但 `pi_agent`/`rsi_executor` 独立使用；观察后再评估。
2. **别动的**：`collab_task` / `collab_event` / `task_run_log` / `task_event` / `task_board` / `task` / `todo` / `post` / `ai_roster` / `agent_job`（高引用 + 语义已文档化）；任务家族 6 张表（collab_task/collab_event/task_run_log/task_event/task_board/task）各司其职，**不建议为「表数少」强行合并**。
3. **待 DB 确认后再定的**：`agent_run*`、`agent_session`、`agent_entity`、`db_change_backup`、`approval_audit`、`run_approve_grant`、`flywheel_metric`、`team_ws_ticket`（是否豁免）。
4. **本轮不做**：任何 DDL、任何表删除/合并、任何代码开关修改。

---

## 附：待 DB 可连后的一次性核对 SQL（只读）

```sql
-- 向量层
select count(*) from mem.entity;                                     -- 实体向量规模
select key, enabled, model, output_target from mem.prompt_template where key like 'pipeline-%';
-- extract
select kind, count(*) from mem.extract group by 1 order by 2 desc;
select state, recipe_key, count(*) from mem.agent_job group by 1,2 order by 3 desc;
select status, count(*) from mem.queue_item group by 1;
-- 碎表
select table_name from information_schema.tables where table_schema='mem' and table_name in
 ('agent_run','agent_run_step','agent_session','agent_entity','db_change_backup','approval_audit','run_approve_grant','flywheel_metric');
select count(*) from mem.org_post; select count(*) from mem.org_post_holder;
select count(*) from mem.post; select count(*) from mem.post_holder;
```
