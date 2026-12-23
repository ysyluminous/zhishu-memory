"""MCP 工具分层 profile 开关测试（t-20261211-c005）。

断言：
  1. core profile：tools/list 只返回 core 集合（≤20），必含 gate/search/doc_get/remember
  2. full profile：tools/list = 全量 112（107 快照 + 2026-12-23 新增 5 个运维/回写工具）
  3. 未知值回退 full 并打 warning
  4. 三层分类覆盖全部 112 个工具：两两不交、并集=快照（无遗漏）
  5. core 下被隐藏的工具 call_tool 直接 NotFoundError（不可见=不可调）

不连 PG：profile 过滤发生在 fastmcp 注册层，tools/list 不触库。
运行：python -m pytest tests/test_mcp_profile.py -q
"""
from __future__ import annotations

import asyncio
import importlib
import logging
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import mcp_profile  # noqa: E402

# 2026-12-11 从 http://mem.k3s.lan/mcp tools/list 实测抓到的全量 107 个工具名。
LIVE_TOOLS_112: frozenset[str] = frozenset({
    "search", "mem_doc_list", "rel_link", "rel_update", "rel_unlink", "rel_list",
    "remember", "stats", "whoami", "help", "capabilities", "doc_get", "review",
    "rule_set", "rule_list", "skill_recall", "skill_list", "skill_get", "skill_save",
    "skill_stats", "ask", "ask_pending", "ask_answers", "ask_answer", "ask_ack",
    "ask_defer", "ask_window", "ask_register", "ask_list", "ask_detail",
    "work_mode_get", "work_mode_set", "archive_move", "archive_rollback",
    "archive_status", "archive_log", "content_void", "content_recover",
    "conv_sync_catpaw", "conv_summarize_once", "conv_summarize_next", "conv_backlog",
    "agent_post_list", "agent_post_get", "agent_post_save", "agent_post_update",
    "agent_post_disable", "handover_get", "handover_refresh", "flow_list", "flow_get",
    "flow_nodes", "test_report_save", "test_report_get", "test_report_list",
    "collab_task_list", "collab_task_claim", "task_deps", "collab_task_heartbeat",
    "collab_task_finish", "collab_task_review_reject", "run_log_list",
    "collab_task_progress", "collab_task_register", "collab_task_update",
    "collab_tasks_detail", "collab_task_get", "task_context", "idea_add", "idea_list",
    "idea_breakdown", "idea_decide", "idea_update", "idea_steps", "idea_to_todos",
    "todo_add", "todo_list", "todo_update", "ledger_add", "ledger_list",
    "ledger_summary", "related", "me_entitlements", "check_access", "consume",
    "conv_list", "conv_search", "conv_get", "ingest_event", "gate", "growth_log",
    "growth_add", "growth_day", "growth_parse", "growth_block_add", "pending",
    "doc_history", "history_verify", "feedback", "core", "observation", "research",
    "memory_maintain", "memory_actions", "memory_attach", "memory_tree",
    "memory_review_mark",
    # 2026-12-23 新增：运维 DB 面 + 回写清扫（full 才见）
    "db_dbs", "db_query", "db_apply", "db_rollback", "writeback_sweep_run",
})


def _listed(mcp) -> set[str]:
    return {t.name for t in asyncio.run(mcp.list_tools())}


def _reload(monkeypatch, profile: str | None):
    """按指定 MEM_MCP_PROFILE 重新加载 app.mcp_server（注册面全量重建）。"""
    import app.mcp_server as ms

    if profile is None:
        monkeypatch.delenv(mcp_profile.MEM_MCP_PROFILE_ENV, raising=False)
    else:
        monkeypatch.setenv(mcp_profile.MEM_MCP_PROFILE_ENV, profile)
    return importlib.reload(ms)


# ── 分类本身：三层覆盖 112、两两不交、core ≤20 且必含四件套 ─────────────────


def test_classification_covers_all_tools():
    core, optional, internal = (mcp_profile.CORE_TOOLS,
                                mcp_profile.OPTIONAL_TOOLS,
                                mcp_profile.INTERNAL_TOOLS)
    assert core.isdisjoint(optional) and core.isdisjoint(internal)
    assert optional.isdisjoint(internal)
    assert core | optional | internal == LIVE_TOOLS_112, "有工具没被归类（无遗漏）"
    assert len(LIVE_TOOLS_112) == 112


def test_core_size_and_must_have():
    core = mcp_profile.CORE_TOOLS
    assert len(core) <= 20, f"core 超过 20 个：{sorted(core)}"
    for must in ("gate", "search", "doc_get", "remember"):
        assert must in core


def test_hidden_set_matches_classification():
    assert mcp_profile.hidden_for("core") == LIVE_TOOLS_112 - mcp_profile.CORE_TOOLS
    assert mcp_profile.hidden_for("full") == set()


# ── resolve_profile：默认 core / 显式 / 无效回退 full + warning ─────────────


def test_resolve_profile_defaults(monkeypatch):
    monkeypatch.delenv(mcp_profile.MEM_MCP_PROFILE_ENV, raising=False)
    assert mcp_profile.resolve_profile() == "core"


@pytest.mark.parametrize("raw,expected", [
    ("core", "core"), ("full", "full"), (" CORE ", "core"), ("Full", "full"),
])
def test_resolve_profile_valid(raw, expected):
    assert mcp_profile.resolve_profile({mcp_profile.MEM_MCP_PROFILE_ENV: raw}) == expected


def test_resolve_profile_invalid_falls_back_with_warning(caplog):
    assert mcp_profile.resolve_profile(
        {mcp_profile.MEM_MCP_PROFILE_ENV: "banana"}) == "full"
    assert any("MEM_MCP_PROFILE" in r.getMessage() and "回退 full" in r.getMessage()
               for r in caplog.records)


# ── 端到端：tools/list 在各 profile 下的实际返回 ───────────────────────────


def test_full_profile_lists_all_112(monkeypatch):
    ms = _reload(monkeypatch, "full")
    assert ms.MCP_PROFILE == "full"
    assert _listed(ms.mcp) == LIVE_TOOLS_112


def test_core_profile_lists_only_core(monkeypatch):
    ms = _reload(monkeypatch, "core")
    assert ms.MCP_PROFILE == "core"
    listed = _listed(ms.mcp)
    assert listed == mcp_profile.CORE_TOOLS
    assert len(listed) <= 20
    for must in ("gate", "search", "doc_get", "remember"):
        assert must in listed


def test_invalid_profile_falls_back_to_full_e2e(monkeypatch, caplog):
    with caplog.at_level(logging.WARNING, logger="dsh-zhishu-memory.mcp_profile"):
        ms = _reload(monkeypatch, "banana")
    assert ms.MCP_PROFILE == "full"
    assert _listed(ms.mcp) == LIVE_TOOLS_112
    assert any("回退 full" in r.getMessage() for r in caplog.records)


def test_core_hidden_tool_not_callable(monkeypatch):
    from fastmcp.exceptions import NotFoundError

    ms = _reload(monkeypatch, "core")
    with pytest.raises(NotFoundError):
        asyncio.run(ms.mcp.call_tool("research", {"query": "x"}))
