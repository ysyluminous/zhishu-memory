# 兼容 AI 上行质量治理 + 本地 MD 100% 覆盖（2026-12-23）

对应任务：三工具（opencode / WorkBuddy / 妙手 catpaw）上行质量深挖；本地 MD 全量覆盖并按项目归档到 `mem.doc`。

## 一、上行质量规则（`tools/local_sync.py`）

在**截断之前**先剥离工具注入的上下文/模板；剥完为空即整条不入库：

| 工具 | 去掉的垃圾/注入 | 保留 |
|---|---|---|
| opencode | MausBot 系统提示（422）、其他角色系统提示（161）、CAPTURE/ORGANIZE/TIDY 记忆流水线提示（446）、`Context from OpenMausBot`（125）、`<background-result>`（136） | 真实对话/自动化任务提示 |
| WorkBuddy | `<system-reminder …>` 注入块（工作区身份/文件上下文）；`<cb_summary>`/`<conversation_history_summary>` 压缩摘要；剥离后取 `<user_query>…</user_query>` 真正用户原话；截断上限由 8k 提到 **200k**，且**先清洗后截断**（修掉旧版 8k 截断把 user_query 切掉的问题） | 真实会话文本；5 个 >64MB 的 `projects/**/*.jsonl` 改为**逐行流式**读取（不再整文件读入/跳过） |
| 妙手 | `This session is being continued…` 续接摘要整条丢弃；`<expert_instructions>` / `<sandbox_context>` / `<memory_context>` / `<automation_context>` / `<automation_memory_instruction>` 等每轮模板剥离，模板之后的真实任务提示保留 | 真实会话 + 角色任务原文 |

一次性存量清洗（`--clean-existing`，写前 JSONL 备份）：
- opencode/catpaw：删除 1,584 条（opencode 1,290 条注入/系统提示 + catpaw 294 条续接摘要）；catpaw 475 条保留真实任务的模板消息改写为任务原文。
- WorkBuddy：旧口径 2,090 条改写（还原 `<user_query>`/去 `<system-reminder>`）、160 条删除（纯上下文）；旧导入非 text 残留删除 42 条 tool-result/cb_summary 等、改写 4 条。
- 5 个 >64MB jsonl 流式补采：写入 11,521 条（清洗跳过 113 条垃圾），没有丢整文件。
- 清洗备份：`D:/code/dsh-zhishu-memory/data/compat/backups/sessions-clean-20261223-*.jsonl`；重跑 `--clean-existing --dry-run` 为 0 变更（幂等）。

清洗后 DB 核对（2026-12-23 16:0x）：
- `mem.conv_message`：opencode 13,332 条 / WorkBuddy 37,432 条 / catpaw 8,579 条；空文本 0；系统注入/续接/摘要/`expert_instructions` 前缀命中 0（仅剩少量正文里自然提到标签的合法 assistant 文本）。
- 三个来源非前缀会话（local_sync 口径）`conv.message_count` 与 `conv_message` 实际条数差值 0。

## 二、本地 MD 文档 100% 覆盖（mem.doc）

标题统一加来源备注：`[WorkBuddy·<项目>] …` / `[opencode] …` / `[妙手] …`；`path` 规则：

- WorkBuddy 全局根文档：`tool/workbuddy/{MEMORY,SOUL,USER,BOOTSTRAP,IDENTITY}.md`；根 `memory/**`、`memery/**`；发现的所有 `.workbuddy/memory/**/*.md` 归到 `tool/workbuddy/projects/<project>/memory/<origin>/<rel>`。
- opencode：`tool/opencode/AGENTS.md`、`tool/opencode/agents/*.md`。
- 妙手：`tool/catpaw/memory/**`、`tool/catpaw/desk/automations/**`、`tool/catpaw/desk_default_workspace/**`。

实际入库 177 篇（`body` 与本地原文逐字节核对 177/177 一致）：
- WorkBuddy 135 篇（含根 6 篇、全局 memory/memery 4 篇，以及 78 个 `.workbuddy/memory` 目录中的非空 md；17 个 0 字节 md 跳过；总 1,085,256 字符），覆盖 `C:\Users\asywr` 与 `D:\code` 全部子目录（含 `WorkBuddy.trash-20261205` 归档和 `~/.workbuddy/projects/*`）。
- opencode 5 篇（AGENTS.md + agents/*.md），13,288 字符。
- 妙手 37 篇（memory/daily 23 + MEMORY.md + automations 5 + desk_default_workspace 10），822,177 字符。

项目关联（AI 逐个读内容归类，映射表在 `tools/local_sync.py` 的 `WORKBUDDY_SESSION_PROJECTS`/`WORKBUDDY_SLUG_PROJECTS`；仓库内 `.workbuddy` 走路径推断）：
- `dsh-zhishu-memory`：仓库根 `.workbuddy`、`~/.dsh/zhishu-memory/service`、及多段 WorkBuddy 会话/归档；
- `yunxiao/zhishu`、`yunxiao/ysy-new`（含 money）、`yunxiao/x-observe-probe`、`yunxiao/zdt`、`yunxiao/buildd`、`yunxiao/photo`、`yunxiao/zhishu-build-8eba803`；
- `ai-native-self`、`zhishu-local-ai`、`winTool`、`nas-organizer`、`libtv-video`、`tcm-video`、`x-creator`、`xlf`、`devops`（Docker/Clash/Windows 死机排查等）、`x-observe-probe` 归档等；
- `_global`（全局根文档/记忆）与 `archive/*`（无法归具体项目的历史归档会话）。

## 三、验证与复跑

- 新增单测 `tests/test_local_sync_quality.py`：6 passed（覆盖三工具清洗、user_query 提取、模板剥离保留任务、截断前清洗逻辑）。
- 复跑 `python tools/local_sync.py --only up --json`：opencode docs 0 变更、WorkBuddy 401 文件 0 消息/0 文档变更、catpaw docs 0 变更（仅正常新增 1 条新消息）；`--clean-existing --dry-run` 0 变更。
- 本次纯本地脚本 + PG 数据修复，不需要重打/重部署服务端镜像；winTool 的「上行」按钮调用主仓库 `D:/code/dsh-zhishu-memory/tools/local_sync.py`，该文件已同步本版。
