# 01 · dsh-zhishu-memory 拆分边界地图

- 生成方式：`python scripts/scan_boundary_map.py`（只读 AST 扫描，可重跑）
- 扫描基线：commit `8d3a909`；生成时间 2026-12-22T15:32:48+00:00
- 扫描范围：`app/*.py` **76** 个 + `app/mcp_server.py` 的 `@mcp.tool` **67** 个
- 归属统计（模块）：core=31 / work=33 / shared=12，覆盖率 76/76
- 归属统计（MCP 工具）：core=29 / work=35 / shared=3，覆盖率 67/67

> 口径说明
> - owner 取值：core=记忆底座，work=工作流与协作，shared=基础设施/装配
> - 表名来自源码正则 mem.<table>，含注释/SQL 字符串，仅作『涉及表』参考
> - import 关系只统计仓库内 app.* 相对/绝对 import（含 from app import x 形式；不含 app.memory_contract 新包）
> - 建卡时主工作区口径 86 个 app/*.py；本 worktree 基线 7c72800 为 75 个，加 03 新增 app/core_server.py 共 76 个，已全覆盖

## core · 记忆底座（31 个模块，12865 行）

| 模块 | 行数 | 理由 | 内部依赖数 | 涉及表（mem.*） |
|---|---:|---|---:|---|
| `app/service.py` | 4878 | 核心记忆服务（文档/会话/实体/检索/gate 主实现，4878 行） | 18 | api_key, app_user, content_grant, content_policy, conv, conv_message… |
| `app/issues.py` | 1378 | 事项（Issue）实体：聚类、判定、关联、退化检查，属记忆底座 | 7 | doc |
| `app/doc_version.py` | 571 | 文档版本/当前版标记/到期复审，属记忆底座 | 3 | doc, doc_current, doc_version, supersede |
| `app/session_sources.py` | 536 | 会话采集纯解析层（Pi/Paseo/妙手），属会话 ingest | 0 | conv, conv_message |
| `app/context_plan.py` | 528 | 上下文组装/压缩接口（ctx_trace），属记忆上下文面 | 3 | ctx_trace |
| `app/conv_tools.py` | 423 | 会话采集/摘要/欠账维护三件套，属会话记忆面 | 4 | conv, conv_message_all, task_run_log |
| `app/mcp_audit.py` | 398 | MCP 调用审计中间件（谁调了什么），属记忆审计底座 | 2 | — |
| `app/archive_tools.py` | 371 | 归档与作废面（doc/tombstone/supersede），属记忆底座文档治理 | 5 | conv_message, conv_message_all, doc, doc_current, supersede, tombstone |
| `app/observation.py` | 368 | Observation 写入模型（append-only），属记忆底座 | 4 | doc |
| `app/sys_delete_api.py` | 322 | 预删除台账 API（sys_delete），属删除/回收底座 | 4 | agent_job, collab_event, conv, conv_message, doc, edge… |
| `app/client_device.py` | 315 | API key 设备注册与停用（身份接入台账），与 keys 同域；边界略模糊 | 4 | api_key, client_device |
| `app/sessions.py` | 298 | 会话状态机（归类/合并/复盘），属会话记忆面 | 2 | conv, doc, item_state |
| `app/trash_tools.py` | 240 | 回收站汇总/还原/彻底删除，属 trash 底座 | 4 | conv, conv_message, doc, gate_log, item_state, task_event… |
| `app/rules.py` | 231 | 规则/经验权重层（JSONL），属规则底座 | 3 | supersede |
| `app/ranking.py` | 216 | 检索排序层，属检索底座 | 0 | doc |
| `app/keys.py` | 166 | 个人 API key 创建/列表/吊销（mem.api_key），属身份密钥底座 | 1 | api_key, app_user |
| `app/themes.py` | 165 | 主题（theme）稳定分类，属记忆分类底座 | 2 | doc |
| `app/query_clean.py` | 150 | 检索前查询清洗，属检索底座 | 0 | gate_log |
| `app/vector_queue.py` | 144 | 向量两段式文件队列，属检索索引管线 | 0 | entity |
| `app/core_server.py` | 143 | core 组独立入口装配：只挂 core 工具/REST（卡 03 新增） | 1 | — |
| `app/vec_recall.py` | 136 | 向量召回层，属检索底座 | 0 | doc |
| `app/projects.py` | 124 | 项目开工必读清单（gate 自动推送），属 gate 上下文配置 | 1 | — |
| `app/history.py` | 114 | 文档变更历史 append-only JSONL + 哈希链，属记忆审计 | 2 | — |
| `app/core.py` | 112 | P5 core 常驻记忆注册表（gate 常驻），属记忆底座 | 2 | — |
| `app/quality.py` | 108 | P3 有用率反馈 + P4 写入前词法去重，属记忆质量底座 | 2 | — |
| `app/supersede.py` | 105 | supersede 作废机制，属记忆底座 | 3 | — |
| `app/fly_telemetry.py` | 93 | 上下文遥测（fly_ctx_turn/gate_log），属记忆审计观测 | 1 | fly_ctx_turn, gate_log |
| `app/keys_console.py` | 80 | API Key 管理面板接口，属 keys 域 | 2 | api_key |
| `app/trash_routes.py` | 60 | 回收站路由注册，属 trash 底座 | 2 | task_event, tombstone |
| `app/hybrid.py` | 50 | 召回融合层（RRF），属检索底座 | 0 | — |
| `app/visibility.py` | 42 | 统一可见性出口（supersede 过滤），属记忆底座 | 1 | — |

## work · 工作流与协作（33 个模块，14659 行）

| 模块 | 行数 | 理由 | 内部依赖数 | 涉及表（mem.*） |
|---|---:|---|---:|---|
| `app/collab.py` | 2822 | 多 AI 协作指挥台（任务卡/验收/改派/超时），属协作工作流 | 5 | ai_roster, allow_deny_rule, ask, collab_event, collab_task, doc… |
| `app/team_engine.py` | 1502 | 团队群聊引擎（Manager-Workers），属团队协作 | 9 | ai_roster, collab_task, org_post, post, post_holder, team_crew… |
| `app/asks.py` | 935 | 决策请示台账（五段式请示/用户确认），属协作请示工作流 | 7 | ask |
| `app/pipeline_api.py` | 893 | 摘要/向量两条流水线后端（配置/进度/日志/常驻执行），属工作流 | 5 | agent_job, doc, entity, llm_model, llm_vendor, prompt_template |
| `app/skills.py` | 881 | Skill 库（数据库真源/元数据/审计），属技能域 | 4 | doc, skill, skill_hit |
| `app/growth_log.py` | 845 | 时间账本（growth.time_entry），属个人账本业务（非记忆底座） | 2 | api_key |
| `app/task_board.py` | 608 | 任务看板读写 + console API，属任务工作流 | 4 | item_state, queue_item, task, task_board, task_event, todo… |
| `app/agent_pipeline.py` | 602 | Agentic 自维护记忆管线核心（LLM 抽取/图谱建议），属 agent 工作流 | 4 | agent_job, agent_llm_call, edge, entity_register_suggestion, entity_registry, extract… |
| `app/nightly_runner.py` | 520 | 连夜自动执行器（思路→决策/待办/计划循环），属夜间 loop | 6 | app_user |
| `app/org_supply.py` | 438 | 组织体系（供应商/模型/岗位），属组织/岗位协作 | 5 | ai_roster, llm_model, llm_vendor, org_post, org_post_holder |
| `app/work_mode.py` | 373 | 工作模式单一真源（free/decision），属协作工作模式 | 3 | ask, collab_event, item_state |
| `app/team_crew.py` | 357 | 岗位→员工实例池 + 接待队列，属团队协作 | 3 | post, team_crew, team_flow |
| `app/team_ws.py` | 347 | 团队房间 WebSocket + 跨副本中继，属团队协作 | 4 | team_ws_ticket |
| `app/compat.py` | 302 | 跨工具指令落地（写各 AI 工具常驻指令文件），对接通道的规则分发；边界略模糊 | 1 | — |
| `app/compat_coverage.py` | 289 | 智能体规则覆盖检查与报警，属通道规则分发工作流 | 4 | — |
| `app/actions.py` | 283 | 自动动作注册表（时机/开关/审计），属调度编排面 | 2 | conv, doc |
| `app/growth_llm.py` | 275 | 一句话记一笔的模型兜底，属个人时间账本业务（非记忆底座） | 1 | — |
| `app/handover_tools.py` | 233 | Handover 交接包生成，属协作工作流 | 2 | ai_roster, ask, collab_event, collab_task, conv, doc… |
| `app/todo_store.py` | 227 | 待办统一存 growth.time_entry，属个人待办业务 | 1 | — |
| `app/agent_jobs_api.py` | 220 | 智能体工作队列 API（agent_job），属 agent 工作流 | 4 | agent_job, agent_llm_call, collab_event, edge, extract |
| `app/curator.py` | 210 | LLM 策展人（记忆整理判断），属自动维护工作流 | 3 | — |
| `app/post_tools.py` | 208 | 岗位（post）管理 MCP 工具，属组织/岗位协作 | 2 | ai_roster |
| `app/compat_rules.py` | 207 | 通道端规则库（JSONL 文件型），属通道规则分发 | 2 | — |
| `app/skills_api.py` | 152 | Skill 库 HTTP 端点，属技能域 | 2 | — |
| `app/maintenance.py` | 148 | 维护循环（归类/整理/策展调度），属后台 loop 编排 | 4 | — |
| `app/presets.py` | 129 | 预设在线管理（preset_registry），属协作预设工作流 | 2 | doc, preset_registry |
| `app/actions_ui.py` | 122 | 动作面板 HTML 页面，属调度编排展示面 | 0 | — |
| `app/work_window.py` | 114 | 用户时段口径（看板优先级/工作时段），属任务调度口径 | 0 | — |
| `app/test_report_tools.py` | 108 | MCP test_report 工具（测试/验收报告），属任务验收工作流 | 2 | test_report |
| `app/skills_mcp.py` | 106 | Skill 库 MCP 工具，属技能域 | 1 | — |
| `app/pipeline_config.py` | 82 | Agentic 管线配置层，属工作流配置 | 1 | entity_registry |
| `app/writeback_routes.py` | 61 | 写回缺口上报/查询（task_event），属任务写回工作流 | 2 | task_event |
| `app/flow_tools.py` | 60 | Flow MCP 工具（流程编排），属工作流 | 2 | flow_edge, flow_node, flow_process |

## shared · 基础设施 / 装配（12 个模块，5036 行）

| 模块 | 行数 | 理由 | 内部依赖数 | 涉及表（mem.*） |
|---|---:|---|---:|---|
| `app/mcp_server.py` | 2610 | MCP 装配入口，core+work 67 个工具同文件（拆分目标就是把它按组拆开） | 41 | collab_task, doc, edge, flow_process, item_state, post… |
| `app/console.py` | 942 | 跨域只读控制台聚合（core+work 表混读，边界模糊，建议后续拆分） | 9 | ask, collab_task, conv, conv_message, conv_message_all, ctx_trace… |
| `app/llm_config.py` | 320 | LLM 端点配置统一收口（共享基础设施，供 core/work 共用） | 2 | llm_model, llm_vendor |
| `app/console_auth.py` | 313 | 控制台登录鉴权中间件，接入层基础设施 | 2 | — |
| `app/config.py` | 199 | 环境变量与路径配置，全局基础设施 | 0 | — |
| `app/logging_setup.py` | 174 | 服务日志轮转/开关/清理，基础设施 | 0 | — |
| `app/jsonl.py` | 137 | JSONL/文本语料统一读取入口 | 0 | — |
| `app/llm_panel_source.py` | 104 | 从面板配置读取 LLM 默认端点，属配置基础设施 | 3 | llm_model, llm_vendor |
| `app/apikey_crypto.py` | 98 | API key 静态加解密工具，被 core(keys) 与 work(llm/pipeline) 共用 | 1 | llm_vendor |
| `app/boot.py` | 73 | 启动台账 lifecycle JSONL 落盘，属运行基础设施 | 1 | — |
| `app/json_out.py` | 66 | 统一 JSON 序列化出口 | 0 | ctx_trace |
| `app/__init__.py` | 0 | 包初始化文件（空文件），无业务语义 | 0 | — |

## MCP 工具归属（67 个）

| 工具 | owner | 定义行 | 理由 |
|---|---|---:|---|
| `search` | core | L196 | 记忆检索主入口 |
| `mem_doc_list` | core | L218 | 文档确定性列举 |
| `rel_link` | core | L234 | 实体关系边写入 |
| `rel_update` | core | L254 | 实体关系边修改 |
| `rel_unlink` | core | L271 | 实体关系边删除 |
| `rel_list` | core | L281 | 实体关系边列举 |
| `remember` | core | L296 | 写入一条记忆/决策 |
| `stats` | core | L331 | 用户记忆统计 |
| `whoami` | core | L341 | 解析当前 API key 用户 |
| `help` | core | L351 | 记忆服务工具选型引导（服务自省） |
| `capabilities` | core | L363 | 服务能力清单（服务自省） |
| `doc_get` | core | L372 | 读取记忆正文 |
| `review` | core | L382 | 待审记忆自审（pass/reject/force） |
| `rule_set` | core | L392 | 记忆提权为规则 |
| `rule_list` | core | L405 | 列出规则/权重 |
| `collab_task_list` | work | L633 | 协作任务列表 |
| `collab_task_claim` | work | L661 | 认领协作任务 |
| `task_deps` | work | L685 | 任务依赖查询 |
| `collab_task_heartbeat` | work | L702 | 任务心跳 |
| `collab_task_finish` | work | L719 | 任务收口 |
| `collab_task_review_reject` | work | L750 | 验收打回并生成修复子卡 |
| `run_log_list` | work | L768 | 任务执行日志 |
| `collab_task_progress` | work | L796 | 任务过程进度上报 |
| `collab_task_register` | work | L815 | 登记协作任务 |
| `collab_task_update` | work | L866 | 修改任务元信息/ROI |
| `collab_tasks_detail` | work | L882 | 任务列表+最近执行摘要 |
| `collab_task_get` | work | L895 | 单卡详情 |
| `task_context` | work | L914 | 任务详情+关联文档展开 |
| `idea_add` | work | L1006 | 记录思路 |
| `idea_list` | work | L1018 | 思路列表 |
| `idea_breakdown` | work | L1028 | 思路拆解步骤 |
| `idea_decide` | work | L1037 | 记录思路决策 |
| `idea_update` | work | L1046 | 推进思路状态 |
| `idea_steps` | work | L1055 | 思路步骤列表 |
| `idea_to_todos` | work | L1064 | 思路步骤转待办 |
| `todo_add` | work | L1073 | 新增待办 |
| `todo_list` | work | L1085 | 待办列表 |
| `todo_update` | work | L1094 | 更新待办 |
| `ledger_add` | work | L1104 | 记账一笔 |
| `ledger_list` | work | L1114 | 账目列表 |
| `ledger_summary` | work | L1123 | 账目汇总 |
| `related` | core | L1132 | 权限感知的相关节点检索 |
| `me_entitlements` | shared | L1155 | 用户套餐/配额/到期（内容权限计费面，边界模糊暂归 shared） |
| `check_access` | shared | L1164 | 内容访问权限检查（权限计费面） |
| `consume` | shared | L1173 | 配额原子扣减（权限计费面） |
| `conv_list` | core | L1380 | 会话列表 |
| `conv_search` | core | L1392 | 会话内消息检索 |
| `conv_get` | core | L1412 | 按 id 读取会话消息 |
| `ingest_event` | core | L1491 | 即时采集一轮对话边界 |
| `gate` | core | L1525 | 任务第一步记忆门控（规则/事项/文档） |
| `growth_log` | work | L1639 | 一句话记时间账 |
| `growth_add` | work | L1653 | 保存已解析时间账条目 |
| `growth_day` | work | L1698 | 按天列时间账 |
| `growth_parse` | work | L1708 | 时间账解析预演 |
| `growth_block_add` | work | L1765 | 记录时间块 |
| `pending` | core | L1932 | 待审积压统计 |
| `doc_history` | core | L1941 | 文档变更时间线（哈希链） |
| `history_verify` | core | L1951 | 校验文档历史哈希链 |
| `feedback` | core | L1960 | 记录记忆有用率反馈 |
| `core` | core | L1975 | 常驻记忆标记（gate 必推） |
| `observation` | core | L1993 | Observation 存储查看 |
| `research` | work | L2188 | 多源调研（外部并发检索） |
| `memory_maintain` | work | L2274 | 跑一轮记忆维护（编排工作流） |
| `memory_actions` | work | L2290 | 自动动作面板数据源 |
| `memory_attach` | core | L2304 | 把事项挂到事项树分支 |
| `memory_tree` | core | L2335 | 事项树结构查看 |
| `memory_review_mark` | work | L2349 | 每日复盘收尾记录 |

## 依赖关系（import 图）

```mermaid
graph LR
  subgraph core["core"]
    archive_tools["archive_tools (371)"]
    client_device["client_device (315)"]
    context_plan["context_plan (528)"]
    conv_tools["conv_tools (423)"]
    core["core (112)"]
    core_server["core_server (143)"]
    doc_version["doc_version (571)"]
    fly_telemetry["fly_telemetry (93)"]
    history["history (114)"]
    hybrid["hybrid (50)"]
    issues["issues (1378)"]
    keys["keys (166)"]
    keys_console["keys_console (80)"]
    mcp_audit["mcp_audit (398)"]
    observation["observation (368)"]
    projects["projects (124)"]
    quality["quality (108)"]
    query_clean["query_clean (150)"]
    ranking["ranking (216)"]
    rules["rules (231)"]
    service["service (4878)"]
    session_sources["session_sources (536)"]
    sessions["sessions (298)"]
    supersede["supersede (105)"]
    sys_delete_api["sys_delete_api (322)"]
    themes["themes (165)"]
    trash_routes["trash_routes (60)"]
    trash_tools["trash_tools (240)"]
    vec_recall["vec_recall (136)"]
    vector_queue["vector_queue (144)"]
    visibility["visibility (42)"]
  end
  subgraph work["work"]
    actions["actions (283)"]
    actions_ui["actions_ui (122)"]
    agent_jobs_api["agent_jobs_api (220)"]
    agent_pipeline["agent_pipeline (602)"]
    asks["asks (935)"]
    collab["collab (2822)"]
    compat["compat (302)"]
    compat_coverage["compat_coverage (289)"]
    compat_rules["compat_rules (207)"]
    curator["curator (210)"]
    flow_tools["flow_tools (60)"]
    growth_llm["growth_llm (275)"]
    growth_log["growth_log (845)"]
    handover_tools["handover_tools (233)"]
    maintenance["maintenance (148)"]
    nightly_runner["nightly_runner (520)"]
    org_supply["org_supply (438)"]
    pipeline_api["pipeline_api (893)"]
    pipeline_config["pipeline_config (82)"]
    post_tools["post_tools (208)"]
    presets["presets (129)"]
    skills["skills (881)"]
    skills_api["skills_api (152)"]
    skills_mcp["skills_mcp (106)"]
    task_board["task_board (608)"]
    team_crew["team_crew (357)"]
    team_engine["team_engine (1502)"]
    team_ws["team_ws (347)"]
    test_report_tools["test_report_tools (108)"]
    todo_store["todo_store (227)"]
    work_mode["work_mode (373)"]
    work_window["work_window (114)"]
    writeback_routes["writeback_routes (61)"]
  end
  subgraph shared["shared"]
    __init__["__init__ (0)"]
    apikey_crypto["apikey_crypto (98)"]
    boot["boot (73)"]
    config["config (199)"]
    console["console (942)"]
    console_auth["console_auth (313)"]
    json_out["json_out (66)"]
    jsonl["jsonl (137)"]
    llm_config["llm_config (320)"]
    llm_panel_source["llm_panel_source (104)"]
    logging_setup["logging_setup (174)"]
    mcp_server["mcp_server (2610)"]
  end
  actions --> config
  actions --> jsonl
  agent_jobs_api --> config
  agent_jobs_api --> console
  agent_jobs_api --> json_out
  agent_jobs_api --> task_board
  agent_pipeline --> config
  agent_pipeline --> llm_config
  agent_pipeline --> observation
  agent_pipeline --> pipeline_config
  apikey_crypto --> config
  archive_tools --> config
  archive_tools --> doc_version
  archive_tools --> service
  archive_tools --> supersede
  archive_tools --> task_board
  asks --> config
  asks --> console
  asks --> console_auth
  asks --> json_out
  asks --> task_board
  asks --> work_mode
  asks --> work_window
  boot --> config
  client_device --> config
  client_device --> console
  client_device --> json_out
  client_device --> service
  collab --> config
  collab --> console
  collab --> handover_tools
  collab --> json_out
  collab --> task_board
  compat --> config
  compat_coverage --> asks
  compat_coverage --> compat
  compat_coverage --> compat_rules
  compat_coverage --> config
  compat_rules --> compat
  compat_rules --> config
  console --> compat
  console --> compat_coverage
  console --> compat_rules
  console --> config
  console --> conv_tools
  console --> doc_version
  console --> json_out
  console --> mcp_audit
  console --> service
  console_auth --> config
  console_auth --> service
  context_plan --> config
  context_plan --> json_out
  context_plan --> service
  conv_tools --> config
  conv_tools --> llm_config
  conv_tools --> llm_panel_source
  conv_tools --> session_sources
  core --> config
  core --> jsonl
  core_server --> mcp_server
  curator --> config
  curator --> growth_llm
  curator --> llm_config
  doc_version --> config
  doc_version --> jsonl
  doc_version --> service
  flow_tools --> collab
  flow_tools --> config
  fly_telemetry --> config
  growth_llm --> llm_config
  growth_log --> config
  growth_log --> growth_llm
  handover_tools --> collab
  handover_tools --> config
  history --> config
  history --> jsonl
  issues --> config
  issues --> jsonl
  issues --> observation
  issues --> quality
  issues --> service
  issues --> supersede
  issues --> themes
  keys --> config
  keys_console --> console_auth
  keys_console --> keys
  llm_config --> apikey_crypto
  llm_config --> llm_panel_source
  llm_panel_source --> apikey_crypto
  llm_panel_source --> config
  llm_panel_source --> llm_config
  maintenance --> actions
  maintenance --> curator
  maintenance --> issues
  maintenance --> sessions
  mcp_audit --> config
  mcp_audit --> service
  mcp_server --> actions
  mcp_server --> actions_ui
  mcp_server --> agent_jobs_api
  mcp_server --> archive_tools
  mcp_server --> asks
  mcp_server --> client_device
  mcp_server --> collab
  mcp_server --> config
  mcp_server --> console
  mcp_server --> console_auth
  mcp_server --> context_plan
  mcp_server --> conv_tools
  mcp_server --> core
  mcp_server --> flow_tools
  mcp_server --> growth_log
  mcp_server --> handover_tools
  mcp_server --> history
  mcp_server --> issues
  mcp_server --> keys
  mcp_server --> keys_console
  mcp_server --> logging_setup
  mcp_server --> maintenance
  mcp_server --> mcp_audit
  mcp_server --> observation
  mcp_server --> org_supply
  mcp_server --> pipeline_api
  mcp_server --> post_tools
  mcp_server --> presets
  mcp_server --> quality
  mcp_server --> service
  mcp_server --> sessions
  mcp_server --> skills
  mcp_server --> skills_mcp
  mcp_server --> supersede
  mcp_server --> sys_delete_api
  mcp_server --> task_board
  mcp_server --> team_engine
  mcp_server --> test_report_tools
  mcp_server --> trash_routes
  mcp_server --> work_mode
  mcp_server --> writeback_routes
  nightly_runner --> asks
  nightly_runner --> llm_config
  nightly_runner --> pipeline_config
  nightly_runner --> service
  nightly_runner --> todo_store
  nightly_runner --> work_window
  observation --> config
  observation --> jsonl
  observation --> quality
  observation --> supersede
  org_supply --> apikey_crypto
  org_supply --> config
  org_supply --> console
  org_supply --> json_out
  org_supply --> task_board
  pipeline_api --> apikey_crypto
  pipeline_api --> config
  pipeline_api --> json_out
  pipeline_api --> task_board
  pipeline_api --> vector_queue
  pipeline_config --> config
  post_tools --> collab
  post_tools --> config
  presets --> console
  presets --> task_board
  projects --> config
  quality --> config
  quality --> jsonl
  rules --> config
  rules --> jsonl
  rules --> supersede
  service --> actions
  service --> agent_pipeline
  service --> config
  service --> conv_tools
  service --> core
  service --> doc_version
  service --> fly_telemetry
  service --> history
  service --> issues
  service --> jsonl
  service --> observation
  service --> projects
  service --> quality
  service --> query_clean
  service --> rules
  service --> supersede
  service --> todo_store
  service --> visibility
  sessions --> config
  sessions --> issues
  skills --> config
  skills --> console
  skills --> skills_api
  skills --> task_board
  skills_api --> skills
  skills_api --> task_board
  skills_mcp --> skills
  supersede --> config
  supersede --> history
  supersede --> jsonl
  sys_delete_api --> config
  sys_delete_api --> console
  sys_delete_api --> json_out
  sys_delete_api --> task_board
  task_board --> config
  task_board --> console_auth
  task_board --> json_out
  task_board --> service
  team_crew --> config
  team_crew --> console
  team_crew --> task_board
  team_engine --> collab
  team_engine --> config
  team_engine --> console
  team_engine --> json_out
  team_engine --> llm_config
  team_engine --> service
  team_engine --> task_board
  team_engine --> team_crew
  team_engine --> team_ws
  team_ws --> config
  team_ws --> console
  team_ws --> console_auth
  team_ws --> task_board
  test_report_tools --> collab
  test_report_tools --> config
  themes --> config
  themes --> issues
  todo_store --> config
  trash_routes --> json_out
  trash_routes --> trash_tools
  trash_tools --> config
  trash_tools --> console
  trash_tools --> supersede
  trash_tools --> task_board
  visibility --> supersede
  work_mode --> config
  work_mode --> json_out
  work_mode --> task_board
  writeback_routes --> json_out
  writeback_routes --> task_board
```

## 跨 owner 依赖（拆分时首先要在接口层收口的边）

| 方向 | 边数 |
|---|---:|
| work → shared | 53 |
| core → shared | 41 |
| shared → work | 23 |
| shared → core | 22 |
| work → core | 7 |
| core → work | 6 |

## 边界口径与判定依据

- **core（记忆底座）**：文档 doc、会话 conv、实体/关系 entity/graph、gate、上下文 ctx、规则 rules、决策/待审 review/pending、supersede、trash、会话 ingest、keys、检索/排序/召回、审计（mcp_audit、history、fly_telemetry）。
- **work（工作流与协作）**：collab、team_*、task_*、org/岗位 post、技能 skills、pipeline、asks、presets、计划/调度/nightly/loop、RSI、research、agent_job、growth/ledger/todo 个人账本、compat 通道规则分发。
- **shared（基础设施）**：config/db/logging/json 输出、装配入口 mcp_server.py、跨域只读控制台 console.py、LLM 配置与加解密工具。
- 边界模糊项已在表内理由列注明：`client_device.py`（keys 接入，归 core）、`compat*.py`（通道规则分发，归 work）、`actions*.py`（自动动作注册表，归 work）、`console.py`（跨域聚合，归 shared）、`memory_maintain`（维护编排，归 work，但当前直接调用 core 内部函数）。
- 已知与建卡时口径的差异：建卡时按主工作区统计为 86 个 `app/*.py`（含未提交新增）；本 worktree 基线 `7c72800` 为 75 个，加上 `03` 新增的 `app/core_server.py` 共 **76** 个，本表覆盖 76/76（另 `app/__init__.py` 为空文件）。

