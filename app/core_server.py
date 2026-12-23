"""core 组独立装配：只挂 core 工具与 core REST（拆分边界见 docs/split/01-boundary-map.md）。

设计：
- 工具函数体复用 `app/mcp_server.py` 里已有的 @mcp.tool 定义与处理函数（不复制业务逻辑）；
- 只把 owner=core 的 29 个 @mcp.tool 与 core REST 路由挂到一个新的 FastMCP 实例；
- work 组工具/REST（collab/team/asks/skills/pipeline/org/actions/growth/...）一律不挂；
- 本模块只被 `run_memory_core.py` 与测试导入，不影响现有 41012 服务。
"""
from __future__ import annotations

from typing import Any

from fastmcp import FastMCP

# owner=core 的 29 个 @mcp.tool（与 docs/split/boundary-map.json 对齐；测试会校验一致性）
CORE_TOOL_NAMES: tuple[str, ...] = (
    "capabilities",
    "conv_get",
    "conv_list",
    "conv_search",
    "core",
    "doc_get",
    "doc_history",
    "feedback",
    "gate",
    "help",
    "history_verify",
    "ingest_event",
    "mem_doc_list",
    "memory_attach",
    "memory_tree",
    "observation",
    "pending",
    "rel_link",
    "rel_list",
    "rel_unlink",
    "rel_update",
    "related",
    "remember",
    "review",
    "rule_list",
    "rule_set",
    "search",
    "stats",
    "whoami",
)

# core REST 路由：从 app/mcp_server.py 里复用的处理函数（名字 -> 原模块全局函数）
# (path, methods, handler_name)
CORE_ROUTE_HANDLERS: tuple[tuple[str, tuple[str, ...], str], ...] = (
    ("/health", ("GET",), "health"),
    ("/healthz", ("GET",), "healthz"),
    ("/search", ("GET",), "http_search"),
    ("/remember", ("POST",), "http_remember"),
    ("/stats", ("GET",), "http_stats"),
    ("/whoami", ("GET",), "http_whoami"),
    ("/related", ("GET",), "http_related"),
    ("/queue", ("GET",), "http_queue"),
    ("/queue/add", ("POST",), "http_queue_add"),
    ("/queue/update", ("POST",), "http_queue_update"),
    ("/queue/stats", ("GET",), "http_queue_stats"),
    ("/prompts", ("GET",), "http_prompts"),
    ("/prompts/get", ("GET",), "http_prompt_get"),
    ("/prompts/upsert", ("POST",), "http_prompt_upsert"),
    ("/conversations", ("GET",), "http_conversations"),
    ("/conversations/search", ("GET",), "http_conversation_search"),
    ("/conversations/get", ("GET",), "http_conversation_get"),
    ("/ingest", ("POST",), "http_ingest"),
    ("/gate", ("POST",), "http_gate"),
    ("/gate/stats", ("POST",), "http_gate_stats"),
    ("/keys", ("GET",), "http_keys_list"),
    ("/keys", ("POST",), "http_keys_create"),
    ("/keys/revoke", ("POST",), "http_keys_revoke"),
    ("/admin/review", ("POST",), "http_admin_review"),
    ("/admin/supersede", ("POST",), "http_admin_supersede"),
    ("/sessions", ("GET",), "http_sessions"),
    ("/sessions/stats", ("GET",), "http_sessions_stats"),
    ("/sessions/classify", ("POST",), "http_sessions_classify"),
    ("/issues", ("GET",), "http_issues"),
    ("/issues/assign", ("POST",), "http_issue_assign"),
    ("/issues/link", ("POST",), "http_issue_link"),
    ("/issues/report", ("GET",), "http_issue_report"),
)

# 复用 core 模块自带的 register_*（路由/动态工具），按 (模块名, 函数名) 调用
CORE_REGISTRARS: tuple[tuple[str, str], ...] = (
    ("app.context_plan", "register_context"),
    ("app.trash_routes", "register_trash"),
    ("app.sys_delete_api", "register_sys_delete"),
    ("app.client_device", "register_client_device"),
    ("app.archive_tools", "register_archive_tools"),
    ("app.conv_tools", "register_conv_tools"),
)

_CORE_INSTRUCTIONS = (
    "dsh-zhishu-memory core 组独立入口（记忆底座：文档/会话/实体/gate/规则/检索/审计/回收站）。"
    "做事顺序：先 gate(query=用户原话) 读规则/事项/文档，再执行；收尾 remember 写回。"
)


def build_core_mcp(*, with_dynamic: bool = True) -> FastMCP:
    """构建只含 core 组工具与 REST 的 FastMCP 实例（不启动后台 loop）。"""
    from app import mcp_server as ms

    core = FastMCP("dsh-zhishu-memory-core", instructions=_CORE_INSTRUCTIONS)

    for name in CORE_TOOL_NAMES:
        fn = getattr(ms, name)
        core.add_tool(fn)

    for path, methods, handler_name in CORE_ROUTE_HANDLERS:
        handler = getattr(ms, handler_name)
        core.custom_route(path, methods=list(methods))(handler)

    if with_dynamic:
        for module_name, fn_name in CORE_REGISTRARS:
            mod = __import__(module_name, fromlist=[fn_name])
            getattr(mod, fn_name)(core)

    return core


def core_route_paths() -> list[str]:
    """返回 core REST 路由 path 列表（去重，供测试/文档核对）。"""
    out: list[str] = []
    for path, _methods, _handler in CORE_ROUTE_HANDLERS:
        if path not in out:
            out.append(path)
    return out


def core_tool_names() -> list[str]:
    return list(CORE_TOOL_NAMES)


__all__ = [
    "CORE_REGISTRARS",
    "CORE_ROUTE_HANDLERS",
    "CORE_TOOL_NAMES",
    "build_core_mcp",
    "core_route_paths",
    "core_tool_names",
]
