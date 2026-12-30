# memory-mcp/migrations 说明

本目录放 mem / zhishu 两个库的结构变更脚本，命名 `YYYY-MM-DD-<主题>.sql` + 同名 `-rollback.sql`。
**执行前要用户批红**；脚本一律写成幂等（`if not exists` / `if exists`），回滚脚本同等对待。

## 已落地

| 日期 | 脚本 | 库 / schema | 说明 |
|---|---|---|---|
| 2026-11-14 | `2026-11-14-gate-log.sql` | mem | 每次 gate 的召回日志（数据飞轮埋点） |
| 2026-11-14 | `2026-11-14-search-cn-indexes.sql` | mem | pg_trgm 中文检索索引（配额/分层那次检索升级的配套） |
| 2026-11-15 | `2026-11-15-guoxue-sh.sql`（含 `-seed.py`） | zhishu · guoxue | 伤寒论条文/注解/章节三表 + 种子 |
| 2026-11-15 | `2026-11-15-guoxue-sh-annotation-song.sql` | zhishu · guoxue | 注解补 `song`（宋本对照）列 |
| 2026-11-16 | `2026-11-16-activity-log-end-nullable.sql` | zhishu · growth | 计划块允许没有 `end_at`；实做缺 end 由触发器拒 |
| 2026-11-16 | `2026-11-16-growth-bill.sql` | zhishu · growth | 账单表 `growth.bill`（老站 pim_bill 迁入） |
| 2026-11-16 | `2026-11-16-ai-call-media.sql` | zhishu · ai | `ai.call` 媒体扩列 9 列（图/视频记账）——**已于 2026-11-16 由用户批红、智枢后端执行**；配套 [回填方案](../../docs/org/tech/ai-call-media-backfill.md) |
| 2026-12-01 | `2026-12-01-skill.sql` | mem | `mem.skill`（skill 元数据注册表：分类/标签/适合与不适合场景/优先级）+ `mem.skill_hit`（命中审计，供复盘哪些 skill 从没被用）。正文存 `mem.doc(kind='skill')` 复用版本历史。**已于 2026-12-01 由用户批红、本机执行** |
| 2026-12-02 | `2026-12-02-conv-message-archive.sql` | mem · back | 聊天原文冷热分层：建 `back` schema + `back.conv_message`（LIKE 热表含默认值，只加 (conversation_id, seq) 小索引）+ 读取视图 `mem.conv_message_all`。数据搬迁由 `tools/archive_conv_message.py` 分批原子执行（14 天前原文搬冷），nightly_runner 每日一跳。**已于 2026-12-02 本机执行**：hot 96,503 + cold 136,374 = 232,877 恒等式成立 |
| 2026-12-02 | `2026-12-02-task-run-log.sql` | mem | 任务执行日志真源 `mem.task_run_log`（t-20261202-6a183f）：claim/heartbeat/progress/finish/fail/timeout/handoff/reassign/escalate/import 事件行，含 model/vendor/tool/via/done_items/undone_items/acceptance_result；claim 用条件 update + rowcount 原子防重。**已于 2026-12-02 本机执行** |
| 2026-12-17 | `2026-12-17-agent-session.sql` | mem | `mem.agent_session`：智能体的执行实例（身份/规则/记忆挂 agent_entity，会话降级为可弃记录，不存正文）；建会话时快照 `sys_prompt_digest`。**已于 2026-12-17 本机执行** |
| 2026-12-18 | `2026-12-18-agent-run.sql` | mem | 长任务模型（W1 / t-20261218-821d56）：`mem.agent_run`（某 agent_session 内的一串可调度 step；queued/running/paused/blocked/done/failed/cancelled；idem_key 部分唯一索引）+ `mem.agent_run_step`（seq 连续、step_cursor 断点续跑、result/payload jsonb 不存正文）。配套 `app/agent_run.py` `/console/api/run/*` 15 端点，验收 a~e 全通过。**已于 2026-12-18 由用户授权、本机 docker（zhishu-mem-pg/db=mem）执行** |
| 2026-12-20 | `2026-12-20-team-room.sql` | mem | 团队群聊三表（AgentTeams 式群聊 + 岗位记忆执行）：`mem.team_room`（id/user_id/title/kind=team\|rescue）、`mem.team_member`（room 内 AI 成员；`(room_id, ai_id)` 部分唯一；post_id 即绑定的记忆岗位）、`mem.team_message`（sender/sender_kind=human\|ai\|system/body/task_id/ts）。纯建表幂等（`if not exists`），无外键、不动存量数据。配套 `app/team_engine.py`（意图判定→建卡拆 DAG→带岗位记忆执行）+ `/console/api/team/*` 6 端点。**2026-12-20 在本机 docker（zhishu-mem-pg/db=mem）与 k3s prod（CloudNativePG mem-ha，经 Pod 内 psycopg 用 MEM_DSN 执行）均已落地**（脚本含 `drop constraint if exists` 幂等块，仅重建 check 约束）。同批加入**服务端异步执行器**（`team_engine.worker_tick` / `start_worker_loop`，run.py 装配）：Manager 建卡派单后 `dispatched` 子卡在后台自动执行、交付与「已解锁并派发」写回群聊消息流；多副本靠 `collab.claim` 条件更新防重。开关 `TEAM_WORKER_LOOP=0` 关，间隔 `TEAM_WORKER_INTERVAL_SEC`（默认 20s）、首跑延迟 `TEAM_WORKER_DELAY_SEC`（默认 30s）。prod 部署镜像 `zhishu-mem-app:20261220team3`（2026-12-20 现网实测：spawn 后 t+5s 子卡 claimed、t+10s done，群里出现「完成」消息）。**每次 rollout 的固定动作**：`/data` 是 emptyDir，会被清空；其中 `secrets/apikey.key` 是 LLM 供应商密钥的解密主钥，必须先把旧 Pod 的 `/data` 拷到 master（如 `/root/mem-backup/pre-<tag>/data`），rollout 后回灌到新 Pod 并重启容器进程（容器无 kill/pkill，用 `python -c "import os,signal; os.kill(1, signal.SIGTERM)"`，kubelet 重启同容器且保留 `/data`）。漏了这步 server 会用新生成的主钥永久缓存在进程里 → 上游 LLM 401 |
| 2026-12-21 | `2026-12-20-client-device.sql` | mem | 多端协同设备注册表 `mem.client_device`：幂等建表 + `platform` check + 唯一 `(user_id,device_uuid)` 与 `(user_id,revoked_at)` 索引。**2026-12-21 由账号主授权，经 Pod 内 psycopg 用 `MEM_DSN` 在 k3s prod（CloudNativePG `mem-ha`）执行**（首跑/二跑自检均 1/1/1，`count(*)=0`）；同批 rollout 镜像 `zhishu-mem-app:20261221client`（`/console/api/client/*` 四端点），§6 验证通过（401/200/upsert/touch/revoke，Pod loopback 与裸 IP 双通道）。 |
| 2026-12-21 | `2026-12-21-post-merge.sql`（+ `-rollback.sql`） | mem | 方案 A 组织岗位收敛：`mem.org_post`/`org_post_holder` 字段级**增量并入** `mem.post`（新增 `post_key/title/description/do_rules/dont_rules/plan_refs/context_pack/deliverable_spec/status/org_source_id/merged_at`）、新建 `mem.post_holder`（post_id 改指 `mem.post.id`，来源留痕）、`ai_roster.post_ids`；org_* 原表**原地保留只读**作备份。本地真库验证 **PASS**（逐字段无损 / 二跑幂等 / 任职全迁含一人多职 / 回滚精确还原），prod 只读预检 5/5 有映射、无同名冲突。**2026-12-21 经用户批红「放线上」后已在 prod 执行**：因 Pod 内 `import psycopg` 挂起（`psycopg2` 缺失），改走 CloudNativePG 主节点 `mem-ha-3` 的 `psql`（`cat sql | kubectl exec -i ... psql "$MEM_DSN" -v ON_ERROR_STOP=1 -f -`），RC=0/COMMIT；自检 `org_rows=5 = post_with_org_source=5`、`holder_lost=0`、`post_holder=5`、`roster_with_post_ids=3`、`duties_kept=0`、rules_refs 超集校验 `lost_refs=0`（frontend/president 为增量并入）、`title/do/dont/desc/deliverable/status` 差异均 0；备份表 `_bak_*_20261221` 5/5/5 保留，org_* 原表未动。Pod 重启数不变（1/2），`/console/api/team/post/detail` 4 例复核正常。临时脚本与 master/Pod `/tmp` 产物已清理。后续 A.6 代码改造另立小步。 |
| 2026-12-21 | `2026-12-21-team-crew.sql`（+ `-rollback.sql`） | mem | P1 群聊多老大并行：`mem.team_crew`（岗位→员工实例池：role=boss\|worker、label 总裁N号、state=idle\|busy\|retired、flow_id/main_card/meta.history；唯一索引 `(user_id,post_id,label)` 防跨进程撞号）、`mem.team_flow`（消息级队列 queued\|running\|done\|failed\|cancelled）、`mem.collab_task.crew_id`；纯新增表/列带默认值、幂等。**2026-12-21 经账号主批「full」后在 prod 执行**：因 Pod 内 `import psycopg` 挂起，走 CloudNativePG 主节点 `mem-ha-3` 的 `psql` stdin（`ON_ERROR_STOP=1`），RC=0/COMMIT；复核 team_crew=1/team_flow=1/crew_id=1/`idx_team_crew_label`=1、两表 count=0。同批 rollout 镜像 `zhishu-mem-app:20261221teamcrew`（`/console/api/team/{flows,crews,flow/cancel,task/cancel}` 四路由 + message/send 秒回执），§6 验证全绿：无 key 401 / 带 key 200；两条连发 83ms/77ms `queued=true` 且 flow 不同；**总裁1号 + 总裁2号并行 running**（各建主卡 t-20261221-879083 / t-20261221-75a944，12s 双 done）；`flow/cancel` 置 cancelled；worker（复盘·审计专家1号等）产出「完成」回流。`/data` Fernet 主钥备份回灌 sha 一致（`8b874cb2…`）；备份 `/root/mem-backup/pre-20261221teamcrew/`；测试流程 sender=`verify-p1` 保留在 team-default 作线上证据（未删用户数据）。 |

| 2026-12-26 | `2026-12-26-mem-goal.sql`（+ `-rollback.sql`） | mem | 长期目标 Goal（对齐妙手 GoalMode）：新建 `mem.goal`（objective/status=active\|paused\|complete\|blocked\|usage_limited\|turn_limited/turns_used/max_goal_turns/tokens_used/time_used_ms/priority/owner_post/room_id/main_card/meta），`mem.collab_task.goal_id` 关联主/子任务卡，`mem.team_flow.goal_id` + intent 约束扩为 `goal`。配套 `app/goals.py`（`/console/api/goals` 六端点）+ `team_engine` 目标意图（群聊立目标→建主卡拆子卡→轮次记账）+ `collab.task_create/list` goal_id 支持。**2026-12-26 经账号主授权上线**：在 CNPG 主库（`pg.k3s.lan:31025/mem`，凭据取 buildd sys_config `mem.pg.k3s`，内存解密不回显）连续执行 2 轮均成功（幂等），自检 goal_table/task_goal_col/flow_goal_col/goal_idx/task_goal_idx 全 1，约束 `team_flow_intent_ck` 含 `goal`；迁移前后 `collab_task` 541 行、`team_flow` 20 行、`team_message` 109 行未变。同批 kaniko 构建 `zhishu-mem-app:20261226goal` 并三节点导入，rollout prod 2/2 Ready（回滚 tag `20261226night`）。报告 `D:\code\github\winTool\wintool-app\docs\software-reports\goal-mode-go-live-20261226.md`。 |

| 2026-12-26 | `2026-12-26-ctx-item-snapshot.sql`（+ `-rollback.sql`） | mem | 上下文归一 P0（卡 `t-20261226-6e651c`）：新增 `mem.ctx_item`（岗位/员工/目标/任务/会话上下文分块：scope/type/body/ref_path/tokens_est/stability/source_refs/tags/content_hash/version/supersedes/quality/use_count/status/复核字段）与 `mem.ctx_snapshot`（统一检查点/组装快照 + categories/tokens/usage_pct/cache_hit_pct/trigger）。纯 additive 两新表 + 索引，不改存量表/不迁数据；幂等 + rollback。**2026-12-26 经账号主授权（任务 t-20261226-7a0b91，owner_grant grant-20261226-4cfa18 第 2 次消费）已在 prod 执行**：备份 `/root/mem-backup/pre-20261226ctx1/`（data 两副本 sha `074068f8…dd97`；表备份 sha `e02c98f1…64cd2`）；CNPG 直连执行 2 轮幂等成功；自检 `ctx_item_table=1/ctx_snapshot_table=1/idx=6+6/constraints=10`，goal=3、collab_task=573、team_flow=23、team_crew=4、team_message=129、owner_grant=2、doc=10603、rule=269 全部未变，新表 0 行。同批镜像 `zhishu-mem-app:20261226ctx1` 三节点导入、prod rollout **2/2 Ready**（回滚 tag `20261226router2`）；报告 `D:\\code\\github\\winTool\\wintool-app\\docs\\software-reports\\context-normalization-p0-golive-20261226.md`。** |

| 2026-12-27 | `2026-12-27-task-work-log.sql`（+ `-rollback.sql`） | mem | 任务卡工作日志子表（卡 `t-20261227-35eb65`）：新增 `mem.task_work_log`（task_id/seq/ai_id/post_id/model/vendor/phase/event/level/title/note/detail/anchor/duration_ms/started_at/ended_at/created_at）+ 5 索引（task/ai/post/model/created）；纯 additive 与 `task_run_log` 状态机日志互补；幂等 + rollback；配套 `app/work_log.py` 三路由（POST `/collab/task/work-log`、GET `/collab/work-logs`、GET `/collab/work-logs/facets`）与 `tests/test_work_log.py`。**2026-12-27 已在 prod 执行**（任务 t-20261227-347616/35eb65，owner_grant grant-20261226-4cfa18 第 5 次消费）：镜像 `zhishu-mem-app:20261227worklog` 三节点导入并零中断 rollout 2/2 Ready（探针 health 177/177、API 177/177，回滚 tag `20261226ctxp2`）；备份 `/root/mem-backup/pre-20261227worklog/`（data sha `65667d4f…f7b5`、表备份 sha `40279935…a61f`）；`task_work_log` 表/6 索引/2 约束自检通过；历史 266 轮 Qwen 回填 1064 条工作日志（claim/model_output/artifact/finish），新轮次每轮写 8 阶段（含 prompt/compact/checkpoint/state）。 |
| 2026-12-30 | `2026-12-30-search-doc-index.sql`（+ `-rollback.sql`） | mem | **搜索倒排层补进版本控制**（此前 `mem.search_doc` 表、`mem.sd_terms()`、`mem.sync_search_doc()`、`search_doc_doc_ai` 触发器**只存在于线上库、未入 git**，环境重建/迁移/新集群部署会静默丢失 → 出现「有 doc 无 search_doc」或「倒排不刷新」）。本脚本把这层完整固化：建表 + GIN(terms) + `search_doc.path` 外键指向 `doc.path`（ON DELETE/UPDATE CASCADE，删文档自动清倒排、绝不产生孤儿）+ `doc` 表上的 AFTER INSERT/DELETE/UPDATE 触发器（倒排永远由 doc 派生）+ `sd_terms()` 分词（中文 2-gram + 小写英文词，口径对齐查询侧 `app/service.py::_gram_terms`）+ 幂等回填。两个函数定义由线上 `pg_get_functiondef` **原样导出**（非手抄，避免正则转义出错）。**已知局限（未修，待拍板）**：`sd_terms()` 的 `array_agg` 无 `ORDER BY` + 末尾 `[1:512]` 截断，在 token 总数 >512 的长文档上会随机丢弃正文实词 —— 实测 974 条超限文档平均丢 81.6% 正文实词、标题实词保留率仅 10%（未超限对照组 0% 丢失）。修法见 2026-12-30 决策卡。 |

## ⚠ `growth.activity_log` 的 id 空洞：不是数据缺失，勿清理、勿重排

2026-11-16 核过一次：表里只有 id `2–12` 和 `29`，中间 `13–28` 是空的。

**原因是 PostgreSQL 的序列不参与事务回滚**：`nextval()` 在事务外生效，所以
「插入被约束/触发器拒绝」和「整段事务 ROLLBACK」都会照样吃掉一个序号。

**定性（幕后大佬 2026-11-16）：13–28 就是今天我们自己验收时消耗的**，不是别人的测试残留——
为验证「计划块可以没有 end_at」这条约束，在事务里反复插入再 `ROLLBACK`，序号就吃了。
我能点名的是：`26` 我插的计划块（已删）、`27` 「实做缺 end_at」被触发器拒（从未落行）、`28` MCP 端到端计划块（已删）；
其余 `13–25` 是 11-15 / 11-16 两轮事务内演练回滚掉的插入占掉的。

**`29` 不是脏数据，别清**：那是知行助理验通后写的真数据
（2026-11-15「成长.写投稿文章」计划块，`end_at` 空、`duration_min` null）。

结论与处置：

- **13–28 没有数据**，`select * from growth.activity_log where id between 13 and 28` 返回空集；
- 不要 `setval` 重排序列 —— `last_value=29` 与表内 `max(id)=29` 已一致，重排反而可能撞主键；
- id 只是代理键，`growth_day` / `v_day_blocks` 按 id 排序不受跳号影响；
- 以后再看到空洞，先查 `select max(id), (select last_value from growth.activity_log_id_seq)`，两者一致就是正常。

（同类空洞也可能出现在别的 `bigserial` 表上，成因一样，不要当脏数据清。）
