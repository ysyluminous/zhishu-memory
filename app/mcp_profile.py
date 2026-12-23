"""MCP 工具分层与 profile 开关（t-20261211-c005，2026-12-11）。

三层分类（112 个工具全覆盖，分类真源就是本文件的三个集合）：
  core     日常闭环默认暴露：开工 gate → 检索 search → 读文档 doc_get → 写回
           remember → idea/todo/collab 写回面，加 help/whoami/stats/capabilities
           基础自检，共 18 个（≤20 上限）
  optional 高级按需：skill 库 / 请示台账 / 归档 / 流程 / 岗位 / 交接包 / 测试报告 /
           账本 / 时间账本 / 会话原文 / 多源调研 / 记忆维护 / 关系边 / 规则面 /
           权益面 / 工作模式 / collab 高级写面——都是正经 AI 可用工具，但日常
           五类任务用不到，full 才见
  internal 运维审计诊断面：run_log_list / pending / doc_history / history_verify /
           feedback / core / observation——主要服务面板与巡检，AI 不该日常调

开关：环境变量 MEM_MCP_PROFILE=core|full，默认 core；无效值回退 full 并打 warning。
实现：fastmcp Visibility transform（在 app/mcp_server.py 末尾调用 apply_profile）——
不改工具注册、不改签名，core 下 tools/list 与 call_tool 都看不到被隐藏的工具；
  full=全量 112，行为与改造前完全一致（不改语义、保留全量兼容）。
"""
from __future__ import annotations

import logging
import os
from typing import Any

logger = logging.getLogger("dsh-zhishu-memory.mcp_profile")

MEM_MCP_PROFILE_ENV = "MEM_MCP_PROFILE"

# ── core：日常闭环（默认暴露，≤20）──────────────────────────────────────────
CORE_TOOLS: frozenset[str] = frozenset({
    "gate",                # 每个任务第一步：规则/红线/事项导航/文档
    "search",              # 记忆检索（personal/public/auto）
    "doc_get",             # 按 path 读文档全文（search 只出摘要）
    "remember",            # 【做完必须写回】写 decision/rule/postmortem
    "help",                # 工具选型引导
    "whoami",              # x-api-key 解析出的当前用户
    "stats",               # 用户文档/会话/工具用量统计
    "capabilities",        # 服务能力清单（工具/检索链路/身份口径）
    "idea_add",            # 记一条 idea（思路沉淀闭环）
    "idea_list",           # 列 idea
    "todo_add",            # 加待办
    "todo_list",           # 列待办
    "collab_task_list",    # 列协作任务（开工先看有没有派给我的活）
    "collab_task_get",     # 单卡详情（brief 交底包 + 岗位画像 + run_log）
    "collab_task_claim",   # 认领任务（原子防重 + 依赖前置校验）
    "collab_task_progress",  # 过程进度上报（每完成一块记一条）
    "collab_task_finish",  # 收口任务（done/失败改派）
    "task_deps",           # 任务依赖（认领前看前置是否解除）
})

# ── optional：高级按需（full 才见）──────────────────────────────────────────
OPTIONAL_TOOLS: frozenset[str] = frozenset({
    # 文档全量清单 / 关系边
    "mem_doc_list", "rel_link", "rel_update", "rel_unlink", "rel_list",
    # 审核与规则面
    "review", "rule_set", "rule_list",
    # skill 库（召回/浏览/取全文/固化/复盘）
    "skill_recall", "skill_list", "skill_get", "skill_save", "skill_stats",
    # 请示台账（五段式请示全链路）
    "ask", "ask_pending", "ask_answers", "ask_answer", "ask_ack",
    "ask_defer", "ask_window", "ask_register", "ask_list", "ask_detail",
    # 工作模式
    "work_mode_get", "work_mode_set",
    # 归档与作废面
    "archive_move", "archive_rollback", "archive_status", "archive_log",
    "content_void", "content_recover",
    # 会话维护（采集/摘要/欠账）
    "conv_sync_catpaw", "conv_summarize_once", "conv_summarize_next",
    "conv_backlog",
    # 岗位管理
    "agent_post_list", "agent_post_get", "agent_post_save",
    "agent_post_update", "agent_post_disable",
    # 交接包 / 流程
    "handover_get", "handover_refresh",
    "flow_list", "flow_get", "flow_nodes",
    # 测试报告
    "test_report_save", "test_report_get", "test_report_list",
    # collab 高级写面
    "collab_task_heartbeat", "collab_task_review_reject",
    "collab_task_register", "collab_task_update", "collab_tasks_detail",
    "task_context",
    # idea 高级面
    "idea_breakdown", "idea_decide", "idea_update", "idea_steps",
    "idea_to_todos",
    # todo 高级面
    "todo_update",
    # 账本 / 权益面 / 会话原文
    "ledger_add", "ledger_list", "ledger_summary",
    "related", "me_entitlements", "check_access", "consume",
    "conv_list", "conv_search", "conv_get", "ingest_event",
    # 时间账本
    "growth_log", "growth_add", "growth_day", "growth_parse",
    "growth_block_add",
    # 多源调研 / 记忆维护
    "research",
    "memory_maintain", "memory_actions", "memory_attach", "memory_tree",
    "memory_review_mark",
})

# ── internal：运维审计诊断面（full 才见，AI 不该日常调）──────────────────────
INTERNAL_TOOLS: frozenset[str] = frozenset({
    "run_log_list",     # 任务执行日志审计（时间线/完成项/验收结果）
    "pending",          # 待审积压统计（多少条等审、最老多久）
    "doc_history",      # 单文档变更时间线（JSONL + 哈希链）
    "history_verify",   # 全量 doc_history 哈希链校验（防篡改）
    "feedback",         # 记忆质量反馈（useful + 分项评分）
    "core",             # gate 常驻注册表管理（core 文档标记）
    "observation",      # Observation 存储检视（active/superseded/证据）
    # 运维 DB 面（2026-12-23）：只读查询/变更/回滚，危险动作需 confirm+备份
    "db_dbs", "db_query", "db_apply", "db_rollback",
    # 回写清扫（长任务回写补漏，dry-run 优先）
    "writeback_sweep_run",
})


def resolve_profile(env: dict[str, str] | None = None) -> str:
    """读 MEM_MCP_PROFILE：core|full，默认 core；无效值回退 full 并打 warning。

    env 传 dict 可注入（测试用）；默认读 os.environ。
    """
    source = os.environ if env is None else env
    if MEM_MCP_PROFILE_ENV not in source:
        return "core"  # 未设置 = 默认 core
    raw = str(source[MEM_MCP_PROFILE_ENV]).strip().lower()
    if raw in ("core", "full"):
        return raw
    logger.warning(
        "MEM_MCP_PROFILE=%r 无效（只支持 core|full），回退 full：全量暴露 %d 个工具",
        raw, len(CORE_TOOLS) + len(OPTIONAL_TOOLS) + len(INTERNAL_TOOLS),
    )
    return "full"


def hidden_for(profile: str) -> set[str]:
    """该 profile 下应从 tools/list 隐藏的工具名集合。"""
    if profile == "core":
        return set(OPTIONAL_TOOLS) | set(INTERNAL_TOOLS)
    return set()  # full：全量兼容，不隐藏任何工具


def apply_profile(mcp: Any) -> str:
    """按 MEM_MCP_PROFILE 给 mcp 实例挂 Visibility transform，返回解析后的 profile。

    core：隐藏 optional+internal（tools/list 与 call_tool 均不可见）；
    full（含默认回退）：不挂 transform，行为与改造前一致。
    必须在所有工具注册完之后调用（app/mcp_server.py 末尾）。
    """
    profile = resolve_profile()
    hidden = hidden_for(profile)
    if hidden:
        from fastmcp.server.transforms.visibility import Visibility

        mcp.add_transform(Visibility(False, names=hidden, components={"tool"}))
        logger.info("MCP profile=core：tools/list 只暴露 %d 个核心工具（隐藏 %d 个）",
                    len(CORE_TOOLS), len(hidden))
    else:
        logger.info("MCP profile=full：全量 %d 个工具", len(CORE_TOOLS))
    return profile
