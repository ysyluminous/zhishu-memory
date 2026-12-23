"""core 独立入口与 core→work 边界检查单测。

运行：python -m pytest tests/test_core_imports.py -q
不连库、不连网络；不启动 41018 服务（探活冒烟见 docs/split/07-acceptance.md）。
"""
from __future__ import annotations

import asyncio
import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app import core_server  # noqa: E402
import run_memory_core  # noqa: E402


def _load_checker_module():
    path = ROOT / "scripts" / "check_core_imports.py"
    spec = importlib.util.spec_from_file_location("check_core_imports", path)
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    return mod


def _boundary_map() -> dict:
    return json.loads((ROOT / "docs" / "split" / "boundary-map.json").read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# run_memory_core.py
# ---------------------------------------------------------------------------
def test_core_entry_default_bind_is_41018(monkeypatch):
    monkeypatch.delenv("MEM_CORE_HOST", raising=False)
    monkeypatch.delenv("MEM_CORE_PORT", raising=False)
    assert run_memory_core.resolve_bind() == ("127.0.0.1", 41018)


def test_core_entry_port_and_host_env(monkeypatch):
    monkeypatch.setenv("MEM_CORE_PORT", "49918")
    monkeypatch.delenv("MEM_CORE_HOST", raising=False)
    assert run_memory_core.resolve_bind() == ("127.0.0.1", 49918)

    monkeypatch.setenv("MEM_CORE_PORT", "abc")
    with pytest.raises(SystemExit):
        run_memory_core.resolve_bind()

    monkeypatch.setenv("MEM_CORE_PORT", "41018")
    monkeypatch.setenv("MEM_CORE_HOST", "0.0.0.0")
    monkeypatch.delenv("MEM_ALLOW_REMOTE_BIND", raising=False)
    monkeypatch.delenv("MEM_REQUIRE_KEY", raising=False)
    with pytest.raises(SystemExit):
        run_memory_core.resolve_bind()

    monkeypatch.setenv("MEM_ALLOW_REMOTE_BIND", "1")
    monkeypatch.setenv("MEM_REQUIRE_KEY", "1")
    assert run_memory_core.resolve_bind() == ("0.0.0.0", 41018)


# ---------------------------------------------------------------------------
# core 工具/路由清单与边界地图一致
# ---------------------------------------------------------------------------
def test_core_tool_names_match_boundary_map():
    data = _boundary_map()
    core_tools = {t["name"] for t in data["tools"] if t["owner"] == "core"}
    assert len(core_tools) == 29
    assert set(core_server.CORE_TOOL_NAMES) == core_tools
    assert len(core_server.CORE_TOOL_NAMES) == len(set(core_server.CORE_TOOL_NAMES))


def test_core_route_handlers_exist_on_mcp_server():
    from app import mcp_server as ms

    for path, methods, handler_name in core_server.CORE_ROUTE_HANDLERS:
        assert path.startswith("/"), path
        assert methods, path
        fn = getattr(ms, handler_name, None)
        assert callable(fn), f"缺 core REST 处理函数：{handler_name}（{path}）"


def test_build_core_mcp_mounts_only_core_tools():
    data = _boundary_map()
    work_tools = {t["name"] for t in data["tools"] if t["owner"] == "work"}
    core = core_server.build_core_mcp()
    mounted = asyncio.run(core._list_tools())
    names = {t.name for t in mounted}
    assert set(core_server.CORE_TOOL_NAMES) <= names
    assert names.isdisjoint(work_tools), f"work 工具混入 core 入口：{sorted(names & work_tools)}"

    app = core.http_app(path="/mcp", stateless_http=True)
    paths = {getattr(r, "path", "") for r in app.routes}
    assert "/mcp" in paths and "/health" in paths
    # work 组 REST 不应挂到 core 入口
    for work_path in ("/actions", "/actions/run", "/growth/add", "/maintenance/run", "/workbench"):
        assert work_path not in paths, f"work 路由混入 core 入口：{work_path}"


# ---------------------------------------------------------------------------
# scripts/check_core_imports.py
# ---------------------------------------------------------------------------
def test_check_core_imports_no_new_violations():
    script = ROOT / "scripts" / "check_core_imports.py"
    proc = subprocess.run(
        [sys.executable, str(script), "--json"],
        cwd=str(ROOT), capture_output=True, text=True, encoding="utf-8",
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    result = json.loads(proc.stdout)
    assert result["ok"] is True
    assert result["new_violations_count"] == 0
    assert result["core_files_scanned"] >= 30
    # 存量白名单每条都必须仍在现状中出现（避免白名单腐烂）
    assert result["stale_allowlist"] == []


def test_checker_collects_lazy_imports(tmp_path):
    checker = _load_checker_module()
    sample = tmp_path / "sample.py"
    sample.write_text(
        "from . import config\n"
        "def f():\n"
        "    from . import collab as _c\n"
        "    return _c\n",
        encoding="utf-8",
    )
    imports = checker._collect_imports(sample)
    pairs = {(i["module"], i["kind"]) for i in imports}
    assert ("config", "top") in pairs
    assert ("collab", "lazy") in pairs
    assert checker._module_name("app/service.py") == "app.service"
    assert checker._module_name("app/core_server.py") == "app.core_server"
    assert checker._module_name("run_memory_core.py") == "run_memory_core"
