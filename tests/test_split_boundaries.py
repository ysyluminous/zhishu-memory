"""work -> core 边界检查（静态 AST 扫描，只登记不修存量）。

规则：owner=work 的模块只允许 import：
  - work 模块（同层）
  - shared 模块（infra/装配）
  - `app.memory_contract`（公共 SPI 入口，白名单）
不得直接 import owner=core 的私有模块。

现状存量违例登记在 `BASELINE_WORK_CORE_VIOLATIONS`（与 docs/split/05-boundary-violations.md 对齐）；
新增违例会失败。运行：python -m pytest tests/test_split_boundaries.py -q
"""
from __future__ import annotations

import ast
import json
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BOUNDARY_MAP = ROOT / "docs" / "split" / "boundary-map.json"
VIOLATIONS_DOC = ROOT / "docs" / "split" / "05-boundary-violations.md"
ALLOWED_PUBLIC_ENTRY = "memory_contract"

# 存量 work -> core 违例（只登记不修存量；新代码不得新增）
BASELINE_WORK_CORE_VIOLATIONS: dict[tuple[str, str], str] = {
    ("app.agent_pipeline", "app.observation"):
        "agent_pipeline.py:33 顶层 import observation（写 Observation 模型）",
    ("app.maintenance", "app.issues"):
        "maintenance.py:46/91 惰性 import issues（整理事项树）",
    ("app.maintenance", "app.sessions"):
        "maintenance.py:91 惰性 import sessions（会话归类）",
    ("app.nightly_runner", "app.service"):
        "nightly_runner.py:33 顶层 from app import asks, service, todo_store（service 属 core）",
    ("app.pipeline_api", "app.vector_queue"):
        "pipeline_api.py:32 顶层 import vector_queue（向量文件队列）",
    ("app.task_board", "app.service"):
        "task_board.py:46 顶层 from .service import _conn（复用私有连接）",
    ("app.team_engine", "app.service"):
        "team_engine.py:812 惰性 import service（service.doc_get）",
    ("app.compat", "app.rules"):
        "compat.py:188/247 惰性 import rules（兼容页按 scope/applies_to 出规则摘要）",
}


def load_owner_map() -> dict[str, str]:
    data = json.loads(BOUNDARY_MAP.read_text(encoding="utf-8"))
    return {Path(m["path"]).stem: m["owner"] for m in data["modules"]}


def collect_internal_imports(source: str, filename: str = "<src>") -> list[dict]:
    """收集 Python 源码里的仓库内 app.* import（top / lazy），带行号。"""
    tree = ast.parse(source, filename=filename)
    out: list[dict] = []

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
            if t:
                out.append({"target": t, "line": getattr(node, "lineno", 0), "kind": kind})

    for node in tree.body:
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            _add(node, "top")
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            for sub in ast.walk(node):
                if isinstance(sub, (ast.Import, ast.ImportFrom)):
                    _add(sub, "lazy")
    return out


def is_work_to_core_violation(target: str, owners: dict[str, str]) -> bool:
    """work 代码 import target：target 为 core 私有模块即违例；memory_contract 是公共入口白名单。"""
    if target == ALLOWED_PUBLIC_ENTRY:
        return False
    return owners.get(target) == "core"


def scan_work_to_core() -> list[dict]:
    owners = load_owner_map()
    violations: list[dict] = []
    for path in sorted((ROOT / "app").glob("*.py")):
        name = path.stem
        if owners.get(name) != "work":
            continue
        source = path.read_text(encoding="utf-8")
        for imp in collect_internal_imports(source, str(path)):
            target = imp["target"]
            if is_work_to_core_violation(target, owners):
                violations.append({
                    "from": f"app.{name}",
                    "to": f"app.{target}",
                    "file": f"app/{name}.py",
                    "line": imp["line"],
                    "kind": imp["kind"],
                })
    return violations


def test_boundary_map_has_both_owners():
    owners = load_owner_map()
    assert sum(1 for v in owners.values() if v == "work") == 33
    # 30 个基线 core 模块 + 03 新增 app/core_server.py
    assert sum(1 for v in owners.values() if v == "core") == 31


def test_no_new_work_to_core_violations():
    violations = scan_work_to_core()
    pairs = {(v["from"], v["to"]) for v in violations}
    baseline = set(BASELINE_WORK_CORE_VIOLATIONS)
    new = sorted(pairs - baseline)
    stale = sorted(baseline - pairs)
    assert new == [], f"新增 work->core 越界 import：{new}"
    assert stale == [], f"基线登记已消失，请同步更新基线与文档：{stale}"


def test_violation_counts_match_documented_report():
    violations = scan_work_to_core()
    pairs = Counter((v["from"], v["to"]) for v in violations)
    files = {v["from"] for v in violations}
    assert len(pairs) == 8 and len(violations) == 10 and len(files) == 7
    assert VIOLATIONS_DOC.exists(), "缺少 docs/split/05-boundary-violations.md"
    doc = VIOLATIONS_DOC.read_text(encoding="utf-8")
    assert "8 条边" in doc and "10 处" in doc and "7 个 work 模块" in doc
    for src, dst in pairs:
        assert f"`{src}`" in doc and f"`{dst}`" in doc, f"文档漏登记：{src} -> {dst}"


def test_memory_contract_is_allowed_public_entry():
    owners = load_owner_map()
    assert is_work_to_core_violation("service", owners) is True
    assert is_work_to_core_violation("task_board", owners) is False   # 同层 work
    assert is_work_to_core_violation("config", owners) is False       # shared
    assert is_work_to_core_violation(ALLOWED_PUBLIC_ENTRY, owners) is False
    sample = "from app.memory_contract import get_provider\nfrom app import service\n"
    found = collect_internal_imports(sample)
    flagged = [i["target"] for i in found if is_work_to_core_violation(i["target"], owners)]
    assert flagged == ["service"]


def test_detects_new_violation_in_lazy_import():
    owners = load_owner_map()
    sample = (
        "def f():\n"
        "    from . import graph_core_private\n"
        "    return graph_core_private\n"
    )
    found = collect_internal_imports(sample)
    assert found and found[0]["kind"] == "lazy" and found[0]["line"] == 2
    owners["graph_core_private"] = "core"
    assert is_work_to_core_violation(found[0]["target"], owners) is True
