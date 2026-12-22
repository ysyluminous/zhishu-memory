#!/usr/bin/env python3
"""检查 core 组模块不得 import work 组模块（静态 AST 扫描）。

用法（仓库根目录）：
    python scripts/check_core_imports.py            # 人读摘要
    python scripts/check_core_imports.py --json     # 机器可读 JSON

口径：
- core 模块取自 `docs/split/boundary-map.json`（owner=core）+ 新增的 core 入口文件
  `app/core_server.py`、`run_memory_core.py`；`app/memory_contract/**` 是跨组共享契约，不在检查内。
- 统计模块级（顶层）与函数内惰性 import；目标模块 owner=work 即违规。
- 存量违规登记在 `BASELINE_ALLOWLIST`（只登记不修存量）；出现不在白名单的新违规时退出码 1。
"""
from __future__ import annotations

import ast
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BOUNDARY_MAP = ROOT / "docs" / "split" / "boundary-map.json"

# 新增的 core 入口（不在 app/*.py 边界地图内）
EXTRA_CORE_FILES = ("app/core_server.py", "run_memory_core.py")

# 存量 core -> work import（只登记不修存量；新代码不得新增，新增会退出码 1）
BASELINE_ALLOWLIST: dict[tuple[str, str], str] = {
    ("app.service", "actions"): "存量：service.py 惰性调用 actions 记自动动作审计",
    ("app.service", "agent_pipeline"): "存量：service.py 惰性调用 agent_pipeline.enqueue_from_queue_item",
    ("app.service", "todo_store"): "存量：service.py 待办包装直接转发 todo_store（idea_to_todos/todo_*）",
    ("app.archive_tools", "task_board"): "存量：归档/作废审计写 task_board.audit",
    ("app.sys_delete_api", "task_board"): "存量：预删除台账复用 task_board._exec",
    ("app.trash_tools", "task_board"): "存量：回收站软删/还原审计写 task_board.audit",
}


def _module_name(rel_path: str) -> str:
    rel = rel_path.replace("\\", "/")
    if rel.endswith(".py"):
        rel = rel[:-3]
    parts = rel.split("/")
    if parts[0] == "app":
        parts = parts[1:]
    if rel.startswith("app/"):
        return ".".join(["app", *parts])
    return ".".join(parts)


def _collect_imports(path: Path) -> list[dict]:
    """收集文件内所有 app.* import（区分 top / lazy），带行号。"""
    src = path.read_text(encoding="utf-8")
    tree = ast.parse(src)
    found: list[dict] = []

    def _add(node: ast.AST, kind: str) -> None:
        targets: list[str] = []
        if isinstance(node, ast.Import):
            for a in node.names:
                if a.name.startswith("app."):
                    targets.append(a.name[4:].split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            if node.level > 0:
                if node.module:
                    targets.append(node.module.split(".")[0])
                else:
                    for a in node.names:
                        targets.append(a.name.split(".")[0])
            elif node.module and node.module.startswith("app"):
                rest = node.module[4:]
                if rest:
                    targets.append(rest.split(".")[0])
                else:
                    for a in node.names:
                        targets.append(a.name.split(".")[0])
        for t in targets:
            if t and t not in ("memory_contract",):
                found.append({"module": t, "kind": kind, "line": getattr(node, "lineno", 0)})

    for node in tree.body:
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            _add(node, "top")
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            for sub in ast.walk(node):
                if isinstance(sub, (ast.Import, ast.ImportFrom)):
                    _add(sub, "lazy")
    return found


def run_check() -> dict:
    if not BOUNDARY_MAP.exists():
        raise SystemExit(f"缺少边界地图：{BOUNDARY_MAP}（先跑 python scripts/scan_boundary_map.py）")
    data = json.loads(BOUNDARY_MAP.read_text(encoding="utf-8"))
    owners: dict[str, str] = {}
    for m in data.get("modules", []):
        name = Path(m["path"]).stem
        owners[name] = m.get("owner", "")

    core_files: list[Path] = [
        ROOT / "app" / f"{name}.py" for name, owner in sorted(owners.items()) if owner == "core"
    ]
    for rel in EXTRA_CORE_FILES:
        p = ROOT / rel
        if p.exists():
            core_files.append(p)
        elif rel.startswith("app/"):
            raise SystemExit(f"缺少 core 入口文件：{rel}")

    violations: list[dict] = []
    for path in core_files:
        rel = path.relative_to(ROOT).as_posix()
        src_mod = _module_name(rel)
        for imp in _collect_imports(path):
            target = imp["module"]
            if owners.get(target) == "work":
                violations.append({
                    "from": src_mod,
                    "to": target,
                    "file": rel,
                    "line": imp["line"],
                    "kind": imp["kind"],
                    "baseline": (src_mod, target) in BASELINE_ALLOWLIST,
                })

    new_violations = [v for v in violations if not v["baseline"]]
    exempt_hit = {(v["from"], v["to"]) for v in violations if v["baseline"]}
    stale_allowlist = sorted(f"{a}->{b}" for (a, b) in BASELINE_ALLOWLIST if (a, b) not in exempt_hit)
    result = {
        "ok": not new_violations,
        "core_files_scanned": len(core_files),
        "violations_total": len(violations),
        "baseline_exempt": len(violations) - len(new_violations),
        "new_violations_count": len(new_violations),
        "violations": violations,
        "new_violations": new_violations,
        "allowlist": {f"{a}->{b}": why for (a, b), why in BASELINE_ALLOWLIST.items()},
        "stale_allowlist": stale_allowlist,
    }
    return result


def main(argv: list[str] | None = None) -> int:
    args = argv if argv is not None else sys.argv[1:]
    result = run_check()
    if "--json" in args:
        # ensure_ascii=True：机器读的 JSON 纯 ASCII，不受 Windows 控制台编码影响
        print(json.dumps(result, ensure_ascii=True, indent=2))
    else:
        print(
            f"core 模块扫描 {result['core_files_scanned']} 个；"
            f"越界 import（新增）= {result['new_violations_count']}；"
            f"存量豁免 = {result['baseline_exempt']}"
        )
        for v in result["new_violations"]:
            print(f"  [新增违规] {v['from']} -> {v['to']} ({v['file']}:{v['line']}, {v['kind']})")
        for v in result["violations"]:
            if v["baseline"]:
                print(f"  [存量豁免] {v['from']} -> {v['to']} ({v['file']}:{v['line']}, {v['kind']})")
        if result["stale_allowlist"]:
            print(f"  [白名单失效] {result['stale_allowlist']}")
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
