#!/usr/bin/env python3
"""dsh-zhishu-memory core 组独立入口。

用法（在仓库根目录）：
    python run_memory_core.py

默认监听 127.0.0.1:41018（MEM_CORE_PORT 可改端口，MEM_CORE_HOST 可改绑定）。
只挂 core 组 MCP 工具（29 个）+ core REST；work 组工具/路由/后台 loop 均不加载。
不触碰现有 41012 进程；不连线即不写库，探活 /health 由 /health 自身实现决定。
"""
from __future__ import annotations

import os
from typing import Any

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 41018
_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1", "localhost.localdomain"}


def resolve_bind() -> tuple[str, int]:
    """解析 core 入口监听地址/端口；非回环绑定必须显式放行（fail-closed）。"""
    host = (os.environ.get("MEM_CORE_HOST") or DEFAULT_HOST).strip()
    raw_port = os.environ.get("MEM_CORE_PORT") or str(DEFAULT_PORT)
    try:
        port = int(raw_port)
    except (TypeError, ValueError):
        raise SystemExit(f"[core] 致命：MEM_CORE_PORT 不是合法整数：{raw_port!r}")
    if not (1 <= port <= 65535):
        raise SystemExit(f"[core] 致命：MEM_CORE_PORT 越界：{port}")
    if host not in _LOOPBACK_HOSTS:
        allow_remote = os.environ.get("MEM_ALLOW_REMOTE_BIND", "").strip() == "1"
        require_key = os.environ.get("MEM_REQUIRE_KEY", "").strip() == "1"
        if not (allow_remote and require_key):
            raise SystemExit(
                f"[core] 致命：MEM_CORE_HOST={host} 不是本机地址；对外绑定必须同时设置 "
                "MEM_ALLOW_REMOTE_BIND=1 且 MEM_REQUIRE_KEY=1（与 app/config.py 同口径）"
            )
    return host, port


def make_app() -> Any:
    """构建 core 组 ASGI app（/mcp + core REST）。"""
    from app.core_server import build_core_mcp

    core = build_core_mcp()
    return core.http_app(path="/mcp", stateless_http=True)


def main() -> None:
    host, port = resolve_bind()
    import uvicorn

    from app.core_server import CORE_TOOL_NAMES

    app = make_app()
    print(
        f"[dsh-zhishu-memory-core] host={host} port={port} tools={len(CORE_TOOL_NAMES)} "
        f"mcp_path=/mcp",
        flush=True,
    )
    uvicorn.run(app, host=host, port=port, log_level=os.environ.get("MEM_CORE_LOG_LEVEL", "info"))


if __name__ == "__main__":
    main()
