# OpenMausBot 残留复核 + winTool 磁盘清理（疑似卸载残留）

日期：2026-12-23

## 一、OpenMausBot 残留位置（全盘相关扫描）

| 位置 | 大小/内容 |
|---|---|
| `C:\Users\asywr\.openmausbot` | 6.6 GiB / 78,469 文件（Rust 跳过 reparse 计数；主要 messages.db 116MB、runtime.db 5MB+WAL 4MB、native 2.4GB、checkpoints 1.6GB、task-workspaces 458MB、tools 820MB） |
| `C:\Users\asywr\.openmausbot-companion` | 1 文件 `devices.json`（<1KB） |
| `C:\Users\asywr\AppData\Local\openmausbot-updater` | 0.52 MB（3 文件） |
| `C:\Users\asywr\AppData\Roaming\openmausbot` | 43.59 MB（638 文件，Electron/日志等） |
| `C:\ProgramData\openmausbot-https` | 50.92 MB（caddy.exe/Caddyfile/证书/日志；含 creds.txt） |
| 注册表 | `HKCU\Software\Classes\openmausbot` URL Protocol 1 项 |
| 进程/服务/计划任务/卸载项 | 未发现 OpenMausBot 进程、服务、计划任务、卸载注册表项（`mausbhost/mausbip` 是 Windows MA-USB 驱动，与 OpenMausBot 无关） |

结论：**疑似已卸载，残留合计约 6.76 GiB / 约 7.5 万文件 + 1 个注册表项**；可删除上述 5 个目录 + 1 个注册表键（删除前确认备份策略）。

## 二、数据是否进 mem（复核结果）

1. **会话正文**：本地 `messages.db` 27,087 行，mtime 2026-11-26 16:27，与 `ai-native-private/backups/openmausbot-20261126/messages.db` 内容 digest 完全一致（11-26 后无新增）。
   - 380 个会话、4,431 条有正文消息（user/bot text+digest+options+secret 等）在 `mem.conv_message_all`（`source=mausbot`，`conv.external_id` 380 个全部对应）。当前 `mem.conv_message` 活跃表 mausbot 0 条：因 12-02 归档策略把旧会话正文移入 `_all`（历史检索 scope=history/all 可查），不是丢失。
   - 逐条比对：4,418 条字节一致；13 条为脱敏差异：2 条含 PAT 的用户消息在 mem 中有脱敏前缀/重复痕迹但原文仍完整包含；11 条 bot 长文把占位符 `REPLACE_ME` 脱敏成 `***`（少 7 字符）。无缺失消息/会话。
2. **本次补进 mem.doc**（此前只在私有备份里，不在 mem）：
   - `tool/openmausbot/bot-memory/<bot_id>/<path>`：130 篇非空 bot 记忆（`messages.db.memory_files`，共 164 条其中 34 空）
   - `tool/openmausbot/workspaces/<bot_id>/<rel>`：170 篇非空工作区 md
   - `tool/openmausbot/bot-files/<bot_id>/<rel>`：30 篇非空 bot 文件（SOUL.md 等）
   - `tool/openmausbot/handoffs/<name>`：1 篇交接 md
   - 合计 **331 篇 / 834,201 字符**，标题备注 `[OpenMausBot·…]`。
3. **仍只在私有备份、未进 mem 的非文本/流水资产**：
   - `native/` 2.4GB、`events/` 278MB、`attachments/` 68.6MB、`task-workspaces/` 458MB、`tool-activity/` 64.7MB、`memory-journal/` 16MB、`decisions/2026-11.ndjson`、`runtime.db` 等；
   - 旧备份 `backups/openmausbot-20261126` 已包含这些（约 3.6GB）；但 `runtime.db` 当前含 WAL 增量：assignments 879 / events 4270 / inbox 153（旧备份 870/4196/146）。已补一致快照：
     `C:\Users\asywr\Desktop\kownhow\ai-native-private\backups\openmausbot-20261223-delta\runtime.db`（879/4270/153）。
   - **删 `.openmausbot` 前请保留 `ai-native-private/backups/openmausbot-20261126` 与 `openmausbot-20261223-delta`**；会话正文与 bot/workspace 文档已在 mem。

## 三、winTool 磁盘清理顶级目录

- 导航：顶级 `磁盘清理`（`disk`）→ `疑似卸载残留`（`diskclean`，新页）+ `大文件 / 目录清理`（原 `Cleaner` 移入）；原 AI→工具→垃圾清理移除，启动器保留。
- Rust：`wintool-app/src-tauri/src/diskclean.rs`，命令 `diskclean_scan / diskclean_delete / diskclean_list_backups / diskclean_restore`（已注册到 lib.rs）。
- 参考 LightC leftovers 思路：
  - 已安装映射 = 卸载注册表 DisplayName/InstallLocation + 当前进程（`Get-Process`，避免把运行中应用当残留）；
  - 扫描根：`%LOCALAPPDATA%`、`%APPDATA%`、`%LOCALAPPDATA%Low`、`%ProgramData%` 第一层目录 + 用户主目录点目录；跳过 reparse/junction；系统/驱动/活跃 AI 工具/开发缓存白名单；
  - 同一应用多位置聚合（去点/去 `-updater/-companion/-https` 等后缀）；
  - 注册表残留用 `reg query` 扫 HKCU/HKLM Software/Classes 顶层匹配；
  - 置信度评分：基准 0.20（仅“未安装匹配”）；体积、db/程序文件、uninstaller 残留、长期未改、多位置、注册表残留加分；运行中 -0.45；≥0.75 高置信、≥0.45 疑似；只展示 ≥0.45；
  - 文件元数据预算 500,000（本次实测扫描约 10s，55 个候选：OpenMausBot 唯一高置信 77%，6.6GiB/78,469 文件/5 位置/1 注册表项；其余 54 个疑似）。
- 清理安全：
  - 只允许清理扫描根下第一层残留目录（且主目录仅点开头目录）；白名单/自身目录/系统目录拒绝；
  - 删除前整目录复制备份到 `%APPDATA%\zhishu\tool\diskclean\backups\<stamp>` + `manifest.json`；注册表先 `reg export .reg` 再 `reg delete /f`；
  - 单项 > 2GiB 或总量 > 10GiB 需 `force`（前端二次确认）；默认不勾选，提供「仅勾选高置信项」；
  - 备份页支持恢复（文件复制回原位置、`reg import` 恢复注册表；已存在目标不覆盖）。
- 验收：`cargo test diskclean::tests` 5 passed；`npx tsc --noEmit` / `npm run build` 通过；真实扫描测试已跑（见上）。winTool commit `21e1f66`（前序 UI 改动在 `9003ae0`）。

## 四、CMS softs

- `http://localhost:41000` 当前未监听（仅 41012 在跑）；改查线上 CMS 库 `cms.cms_soft`：原先无 LightC 条目。
- 已新增：id `lc01`，标题 `LightC：轻量高性能 C 盘清理工具`，平台 windows，分类 系统工具，仓库 `https://github.com/Chunyu33/light-c`，官网 `https://www.lightc.app/`，Rust / 5338 stars / latest v2.20.1，描述与正文已写入；DB 回读确认。因本地 41000 未启动，未在页面视觉验收。

## 五、清理规则登记与最终清理（2026-12-23 追加）

- winTool 垃圾清理规则库：`diskclean.rs` 新增 `KNOWN_APP_RULES`（openmausbot：别名 `.openmausbot` / `.openmausbot-companion` / `openmausbot-updater` / `openmausbot-https`、标记 `messages.db/runtime.db/bots.json/workspaces/native`、注册表 `HKCU\Software\Classes\openmausbot`、说明已确认卸载并归档 mem），命中加权 +0.05 并在页面「垃圾清理规则库」展示；新增命令 `diskclean_rules`；commit `578feeb`。
- AI 兼容规则（mem.rule，自动批准）：`cloud/owner/20261223-96b9c73f.md` 标题「OpenMausBot 已卸载清理与历史数据检索规则（2026-12-23）」priority=80 pinned=false approved=true applies_to={}；说明会话只在 `mem.conv_message_all(source=mausbot)`、文档只在 `mem.doc tool/openmausbot/...` 查询，禁止再采集/重复导入；若残留再现用 winTool 磁盘清理高置信提示并备份后清理。
- 删除前补充入库：backup README.md/threads.csv、decisions 117 条（备份与 handover 原件各一份）、delta runtime assignments/inbox 分块 JSON、交接 mausbot 文档；`tool/openmausbot/%` 合计 576 篇 / 4,275,152 字符。
- 随后删除：`.openmausbot`、`.openmausbot-companion`、AppData Local `openmausbot-updater`、AppData Roaming `openmausbot`、ProgramData `openmausbot-https`、注册表 `HKCU\Software\Classes\openmausbot`，以及 `ai-native-private` 下 `backups/openmausbot-20261126`、`openmausbot-20261126.zip`、`openmausbot-20261223-delta`、`交接/mausbot`、`交接/mausbot-原件`、`交接/mausbot-全量交接要求.md`。
- 说明：未进 mem 的原始非文本流水（native/events/attachments/task-workspaces/checkpoints/tool-activity/memory-journal/duckdb）随备份按账号主确认一并删除；对话正文与 576 篇可检索文档仍在 mem。
