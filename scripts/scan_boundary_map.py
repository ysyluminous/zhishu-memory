#!/usr/bin/env python3
"""扫描 app/*.py 与 mcp_server.py 的 @mcp.tool，生成拆分边界地图。

用法（在仓库根目录）：
    python scripts/scan_boundary_map.py

只读扫描，不改任何源码；输出：
    docs/split/boundary-map.json
    docs/split/01-boundary-map.md
"""
from __future__ import annotations

import ast
import glob
import json
import os
import re
import subprocess
from datetime import datetime, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APP = os.path.join(ROOT, "app")

# ---------------------------------------------------------------------------
# 模块 owner 归类表（core=记忆底座 / work=工作流与协作 / shared=基础设施）
# 每项带一句理由；新增模块必须显式归类，否则脚本报错（防止漏归）。
# ---------------------------------------------------------------------------
MODULE_OWNER: dict[str, tuple[str, str]] = {
    # ---- shared：基础设施 / 装配入口 ----
    "__init__.py": ("shared", "包初始化文件（空文件），无业务语义"),
    "apikey_crypto.py": ("shared", "API key 静态加解密工具，被 core(keys) 与 work(llm/pipeline) 共用"),
    "boot.py": ("shared", "启动台账 lifecycle JSONL 落盘，属运行基础设施"),
    "config.py": ("shared", "环境变量与路径配置，全局基础设施"),
    "core_server.py": ("core", "core 组独立入口装配：只挂 core 工具/REST（卡 03 新增）"),
    "console.py": ("shared", "跨域只读控制台聚合（core+work 表混读，边界模糊，建议后续拆分）"),
    "console_auth.py": ("shared", "控制台登录鉴权中间件，接入层基础设施"),
    "json_out.py": ("shared", "统一 JSON 序列化出口"),
    "jsonl.py": ("shared", "JSONL/文本语料统一读取入口"),
    "llm_config.py": ("shared", "LLM 端点配置统一收口（共享基础设施，供 core/work 共用）"),
    "llm_panel_source.py": ("shared", "从面板配置读取 LLM 默认端点，属配置基础设施"),
    "logging_setup.py": ("shared", "服务日志轮转/开关/清理，基础设施"),
    "mcp_server.py": ("shared", "MCP 装配入口，core+work 67 个工具同文件（拆分目标就是把它按组拆开）"),
    # ---- core：记忆底座 ----
    "archive_tools.py": ("core", "归档与作废面（doc/tombstone/supersede），属记忆底座文档治理"),
    "client_device.py": ("core", "API key 设备注册与停用（身份接入台账），与 keys 同域；边界略模糊"),
    "context_plan.py": ("core", "上下文组装/压缩接口（ctx_trace），属记忆上下文面"),
    "conv_tools.py": ("core", "会话采集/摘要/欠账维护三件套，属会话记忆面"),
    "core.py": ("core", "P5 core 常驻记忆注册表（gate 常驻），属记忆底座"),
    "doc_version.py": ("core", "文档版本/当前版标记/到期复审，属记忆底座"),
    "fly_telemetry.py": ("core", "上下文遥测（fly_ctx_turn/gate_log），属记忆审计观测"),
    "history.py": ("core", "文档变更历史 append-only JSONL + 哈希链，属记忆审计"),
    "hybrid.py": ("core", "召回融合层（RRF），属检索底座"),
    "issues.py": ("core", "事项（Issue）实体：聚类、判定、关联、退化检查，属记忆底座"),
    "keys.py": ("core", "个人 API key 创建/列表/吊销（mem.api_key），属身份密钥底座"),
    "keys_console.py": ("core", "API Key 管理面板接口，属 keys 域"),
    "mcp_audit.py": ("core", "MCP 调用审计中间件（谁调了什么），属记忆审计底座"),
    "observation.py": ("core", "Observation 写入模型（append-only），属记忆底座"),
    "projects.py": ("core", "项目开工必读清单（gate 自动推送），属 gate 上下文配置"),
    "quality.py": ("core", "P3 有用率反馈 + P4 写入前词法去重，属记忆质量底座"),
    "query_clean.py": ("core", "检索前查询清洗，属检索底座"),
    "ranking.py": ("core", "检索排序层，属检索底座"),
    "rules.py": ("core", "规则/经验权重层（JSONL），属规则底座"),
    "service.py": ("core", "核心记忆服务（文档/会话/实体/检索/gate 主实现，4878 行）"),
    "session_sources.py": ("core", "会话采集纯解析层（Pi/Paseo/妙手），属会话 ingest"),
    "sessions.py": ("core", "会话状态机（归类/合并/复盘），属会话记忆面"),
    "supersede.py": ("core", "supersede 作废机制，属记忆底座"),
    "sys_delete_api.py": ("core", "预删除台账 API（sys_delete），属删除/回收底座"),
    "themes.py": ("core", "主题（theme）稳定分类，属记忆分类底座"),
    "trash_routes.py": ("core", "回收站路由注册，属 trash 底座"),
    "trash_tools.py": ("core", "回收站汇总/还原/彻底删除，属 trash 底座"),
    "vec_recall.py": ("core", "向量召回层，属检索底座"),
    "vector_queue.py": ("core", "向量两段式文件队列，属检索索引管线"),
    "visibility.py": ("core", "统一可见性出口（supersede 过滤），属记忆底座"),
    # ---- work：工作流与协作 ----
    "actions.py": ("work", "自动动作注册表（时机/开关/审计），属调度编排面"),
    "actions_ui.py": ("work", "动作面板 HTML 页面，属调度编排展示面"),
    "agent_jobs_api.py": ("work", "智能体工作队列 API（agent_job），属 agent 工作流"),
    "agent_pipeline.py": ("work", "Agentic 自维护记忆管线核心（LLM 抽取/图谱建议），属 agent 工作流"),
    "asks.py": ("work", "决策请示台账（五段式请示/用户确认），属协作请示工作流"),
    "collab.py": ("work", "多 AI 协作指挥台（任务卡/验收/改派/超时），属协作工作流"),
    "compat.py": ("work", "跨工具指令落地（写各 AI 工具常驻指令文件），对接通道的规则分发；边界略模糊"),
    "compat_coverage.py": ("work", "智能体规则覆盖检查与报警，属通道规则分发工作流"),
    "compat_rules.py": ("work", "通道端规则库（JSONL 文件型），属通道规则分发"),
    "curator.py": ("work", "LLM 策展人（记忆整理判断），属自动维护工作流"),
    "flow_tools.py": ("work", "Flow MCP 工具（流程编排），属工作流"),
    "growth_llm.py": ("work", "一句话记一笔的模型兜底，属个人时间账本业务（非记忆底座）"),
    "growth_log.py": ("work", "时间账本（growth.time_entry），属个人账本业务（非记忆底座）"),
    "handover_tools.py": ("work", "Handover 交接包生成，属协作工作流"),
    "maintenance.py": ("work", "维护循环（归类/整理/策展调度），属后台 loop 编排"),
    "nightly_runner.py": ("work", "连夜自动执行器（思路→决策/待办/计划循环），属夜间 loop"),
    "org_supply.py": ("work", "组织体系（供应商/模型/岗位），属组织/岗位协作"),
    "pipeline_api.py": ("work", "摘要/向量两条流水线后端（配置/进度/日志/常驻执行），属工作流"),
    "pipeline_config.py": ("work", "Agentic 管线配置层，属工作流配置"),
    "post_tools.py": ("work", "岗位（post）管理 MCP 工具，属组织/岗位协作"),
    "presets.py": ("work", "预设在线管理（preset_registry），属协作预设工作流"),
    "skills.py": ("work", "Skill 库（数据库真源/元数据/审计），属技能域"),
    "skills_api.py": ("work", "Skill 库 HTTP 端点，属技能域"),
    "skills_mcp.py": ("work", "Skill 库 MCP 工具，属技能域"),
    "task_board.py": ("work", "任务看板读写 + console API，属任务工作流"),
    "team_crew.py": ("work", "岗位→员工实例池 + 接待队列，属团队协作"),
    "team_engine.py": ("work", "团队群聊引擎（Manager-Workers），属团队协作"),
    "team_ws.py": ("work", "团队房间 WebSocket + 跨副本中继，属团队协作"),
    "test_report_tools.py": ("work", "MCP test_report 工具（测试/验收报告），属任务验收工作流"),
    "todo_store.py": ("work", "待办统一存 growth.time_entry，属个人待办业务"),
    "work_mode.py": ("work", "工作模式单一真源（free/decision），属协作工作模式"),
    "work_window.py": ("work", "用户时段口径（看板优先级/工作时段），属任务调度口径"),
    "writeback_routes.py": ("work", "写回缺口上报/查询（task_event），属任务写回工作流"),
}

TOOL_OWNER: dict[str, tuple[str, str]] = {
    # core
    "search": ("core", "记忆检索主入口"),
    "mem_doc_list": ("core", "文档确定性列举"),
    "rel_link": ("core", "实体关系边写入"),
    "rel_update": ("core", "实体关系边修改"),
    "rel_unlink": ("core", "实体关系边删除"),
    "rel_list": ("core", "实体关系边列举"),
    "remember": ("core", "写入一条记忆/决策"),
    "stats": ("core", "用户记忆统计"),
    "whoami": ("core", "解析当前 API key 用户"),
    "help": ("core", "记忆服务工具选型引导（服务自省）"),
    "capabilities": ("core", "服务能力清单（服务自省）"),
    "doc_get": ("core", "读取记忆正文"),
    "review": ("core", "待审记忆自审（pass/reject/force）"),
    "rule_set": ("core", "记忆提权为规则"),
    "rule_list": ("core", "列出规则/权重"),
    "related": ("core", "权限感知的相关节点检索"),
    "conv_list": ("core", "会话列表"),
    "conv_search": ("core", "会话内消息检索"),
    "conv_get": ("core", "按 id 读取会话消息"),
    "ingest_event": ("core", "即时采集一轮对话边界"),
    "gate": ("core", "任务第一步记忆门控（规则/事项/文档）"),
    "pending": ("core", "待审积压统计"),
    "doc_history": ("core", "文档变更时间线（哈希链）"),
    "history_verify": ("core", "校验文档历史哈希链"),
    "feedback": ("core", "记录记忆有用率反馈"),
    "core": ("core", "常驻记忆标记（gate 必推）"),
    "observation": ("core", "Observation 存储查看"),
    "memory_attach": ("core", "把事项挂到事项树分支"),
    "memory_tree": ("core", "事项树结构查看"),
    # shared（独立接入/计费面，边界模糊）
    "me_entitlements": ("shared", "用户套餐/配额/到期（内容权限计费面，边界模糊暂归 shared）"),
    "check_access": ("shared", "内容访问权限检查（权限计费面）"),
    "consume": ("shared", "配额原子扣减（权限计费面）"),
    # work
    "collab_task_list": ("work", "协作任务列表"),
    "collab_task_claim": ("work", "认领协作任务"),
    "task_deps": ("work", "任务依赖查询"),
    "collab_task_heartbeat": ("work", "任务心跳"),
    "collab_task_finish": ("work", "任务收口"),
    "collab_task_review_reject": ("work", "验收打回并生成修复子卡"),
    "run_log_list": ("work", "任务执行日志"),
    "collab_task_progress": ("work", "任务过程进度上报"),
    "collab_task_register": ("work", "登记协作任务"),
    "collab_task_update": ("work", "修改任务元信息/ROI"),
    "collab_tasks_detail": ("work", "任务列表+最近执行摘要"),
    "collab_task_get": ("work", "单卡详情"),
    "task_context": ("work", "任务详情+关联文档展开"),
    "idea_add": ("work", "记录思路"),
    "idea_list": ("work", "思路列表"),
    "idea_breakdown": ("work", "思路拆解步骤"),
    "idea_decide": ("work", "记录思路决策"),
    "idea_update": ("work", "推进思路状态"),
    "idea_steps": ("work", "思路步骤列表"),
    "idea_to_todos": ("work", "思路步骤转待办"),
    "todo_add": ("work", "新增待办"),
    "todo_list": ("work", "待办列表"),
    "todo_update": ("work", "更新待办"),
    "ledger_add": ("work", "记账一笔"),
    "ledger_list": ("work", "账目列表"),
    "ledger_summary": ("work", "账目汇总"),
    "growth_log": ("work", "一句话记时间账"),
    "growth_add": ("work", "保存已解析时间账条目"),
    "growth_day": ("work", "按天列时间账"),
    "growth_parse": ("work", "时间账解析预演"),
    "growth_block_add": ("work", "记录时间块"),
    "research": ("work", "多源调研（外部并发检索）"),
    "memory_maintain": ("work", "跑一轮记忆维护（编排工作流）"),
    "memory_actions": ("work", "自动动作面板数据源"),
    "memory_review_mark": ("work", "每日复盘收尾记录"),
}


def _module_imports(src: str) -> list[str]:
    tree = ast.parse(src)
    mods: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                if a.name.startswith("app."):
                    mods.add(a.name[4:].split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            if node.level > 0:
                if node.module:
                    mods.add(node.module.split(".")[0])
                else:
                    for a in node.names:
                        mods.add(a.name.split(".")[0])
            elif node.module and node.module.startswith("app"):
                rest = node.module[4:]
                if rest:
                    mods.add(rest.split(".")[0])
                else:
                    for a in node.names:
                        mods.add(a.name.split(".")[0])
    mods.discard("")
    return sorted(m for m in mods if m != "memory_contract")


def _tables(src: str) -> list[str]:
    return sorted(set(re.findall(r"\bmem\.([a-z_][a-z0-9_]*)", src)))


def _custom_route_count(src: str) -> int:
    return len(re.findall(r"custom_route", src)) + len(re.findall(r"register_\w+\(mcp\)", src))


def scan_modules() -> list[dict]:
    files = sorted(glob.glob(os.path.join(APP, "*.py")))
    out = []
    for path in files:
        name = os.path.basename(path)
        if name not in MODULE_OWNER:
            raise SystemExit(f"未归类模块: app/{name}，请在 MODULE_OWNER 中显式归类")
        owner, reason = MODULE_OWNER[name]
        src = open(path, encoding="utf-8").read()
        tree = ast.parse(src)
        doc = (ast.get_docstring(tree) or "").strip().splitlines()
        out.append({
            "path": f"app/{name}",
            "module": f"app.{name[:-3]}" if name != "__init__.py" else "app",
            "owner": owner,
            "reason": reason,
            "lines": len(src.splitlines()),
            "bytes": len(src.encode("utf-8")),
            "doc": doc[0][:120] if doc else "",
            "imports": _module_imports(src),
            "tables": _tables(src),
            "custom_route_mentions": _custom_route_count(src),
        })
    return out


def scan_tools() -> list[dict]:
    path = os.path.join(APP, "mcp_server.py")
    src = open(path, encoding="utf-8").read()
    tree = ast.parse(src)
    out = []
    for node in tree.body:
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        is_tool = any("mcp.tool" in ast.unparse(d) for d in node.decorator_list)
        if not is_tool:
            continue
        name = node.name
        if name not in TOOL_OWNER:
            raise SystemExit(f"未归类 MCP 工具: {name}，请在 TOOL_OWNER 中显式归类")
        owner, reason = TOOL_OWNER[name]
        doc = (ast.get_docstring(node) or "").strip().splitlines()
        out.append({
            "name": name,
            "owner": owner,
            "reason": reason,
            "defined_in": "app/mcp_server.py",
            "line": node.lineno,
            "doc": doc[0][:120] if doc else "",
        })
    return out


def git_head() -> str:
    try:
        return subprocess.check_output(["git", "rev-parse", "--short", "HEAD"], cwd=ROOT).decode().strip()
    except Exception:
        return ""


def render_markdown(data: dict) -> str:
    mods = data["modules"]
    tools = data["tools"]
    by_owner = {"core": [], "work": [], "shared": []}
    for m in mods:
        by_owner[m["owner"]].append(m)
    L = []
    L.append("# 01 · dsh-zhishu-memory 拆分边界地图")
    L.append("")
    L.append(f"- 生成方式：`python scripts/scan_boundary_map.py`（只读 AST 扫描，可重跑）")
    L.append(f"- 扫描基线：commit `{data['baseline_commit']}`；生成时间 {data['generated_at']}")
    L.append(f"- 扫描范围：`app/*.py` **{data['summary']['app_py_total']}** 个 + `app/mcp_server.py` 的 `@mcp.tool` **{data['summary']['mcp_tool_total']}** 个")
    L.append(f"- 归属统计（模块）：core={len(by_owner['core'])} / work={len(by_owner['work'])} / shared={len(by_owner['shared'])}，覆盖率 {data['summary']['module_owner_coverage']}")
    L.append(f"- 归属统计（MCP 工具）：core={data['summary']['tool_owner_counts'].get('core', 0)} / work={data['summary']['tool_owner_counts'].get('work', 0)} / shared={data['summary']['tool_owner_counts'].get('shared', 0)}，覆盖率 {data['summary']['tool_owner_coverage']}")
    L.append("")
    if data["notes"]:
        L.append("> 口径说明")
        for n in data["notes"]:
            L.append(f"> - {n}")
        L.append("")
    for owner, title in (("core", "core · 记忆底座"), ("work", "work · 工作流与协作"), ("shared", "shared · 基础设施 / 装配")):
        rows = sorted(by_owner[owner], key=lambda x: -x["lines"])
        L.append(f"## {title}（{len(rows)} 个模块，{sum(r['lines'] for r in rows)} 行）")
        L.append("")
        L.append("| 模块 | 行数 | 理由 | 内部依赖数 | 涉及表（mem.*） |")
        L.append("|---|---:|---|---:|---|")
        for r in rows:
            tbl = ", ".join(r["tables"][:6]) + ("…" if len(r["tables"]) > 6 else "") or "—"
            L.append(f"| `{r['path']}` | {r['lines']} | {r['reason']} | {len(r['imports'])} | {tbl} |")
        L.append("")
    L.append("## MCP 工具归属（67 个）")
    L.append("")
    L.append("| 工具 | owner | 定义行 | 理由 |")
    L.append("|---|---|---:|---|")
    for t in tools:
        L.append(f"| `{t['name']}` | {t['owner']} | L{t['line']} | {t['reason']} |")
    L.append("")
    L.append("## 依赖关系（import 图）")
    L.append("")
    L.append("```mermaid")
    L.append("graph LR")
    for owner in ("core", "work", "shared"):
        L.append(f"  subgraph {owner}[\"{owner}\"]")
        for r in sorted(by_owner[owner], key=lambda x: x["path"]):
            nid = r["path"][4:-3]
            L.append(f"    {nid}[\"{nid} ({r['lines']})\"]")
        L.append("  end")
    for m in mods:
        src = m["path"][4:-3]
        for dep in m["imports"]:
            if dep == src:
                continue
            L.append(f"  {src} --> {dep}")
    L.append("```")
    L.append("")
    L.append("## 跨 owner 依赖（拆分时首先要在接口层收口的边）")
    L.append("")
    owner_of = {m["path"][4:-3]: m["owner"] for m in mods}
    cross: dict[tuple[str, str], int] = {}
    for m in mods:
        src = m["path"][4:-3]
        for dep in m["imports"]:
            if dep in owner_of and owner_of[dep] != m["owner"]:
                key = (m["owner"], owner_of[dep])
                cross[key] = cross.get(key, 0) + 1
    L.append("| 方向 | 边数 |")
    L.append("|---|---:|")
    for (a, b), n in sorted(cross.items(), key=lambda kv: -kv[1]):
        L.append(f"| {a} → {b} | {n} |")
    L.append("")
    L.append("## 边界口径与判定依据")
    L.append("")
    L.append("- **core（记忆底座）**：文档 doc、会话 conv、实体/关系 entity/graph、gate、上下文 ctx、规则 rules、决策/待审 review/pending、supersede、trash、会话 ingest、keys、检索/排序/召回、审计（mcp_audit、history、fly_telemetry）。")
    L.append("- **work（工作流与协作）**：collab、team_*、task_*、org/岗位 post、技能 skills、pipeline、asks、presets、计划/调度/nightly/loop、RSI、research、agent_job、growth/ledger/todo 个人账本、compat 通道规则分发。")
    L.append("- **shared（基础设施）**：config/db/logging/json 输出、装配入口 mcp_server.py、跨域只读控制台 console.py、LLM 配置与加解密工具。")
    L.append("- 边界模糊项已在表内理由列注明：`client_device.py`（keys 接入，归 core）、`compat*.py`（通道规则分发，归 work）、`actions*.py`（自动动作注册表，归 work）、`console.py`（跨域聚合，归 shared）、`memory_maintain`（维护编排，归 work，但当前直接调用 core 内部函数）。")
    L.append(f"- 已知与建卡时口径的差异：建卡时按主工作区统计为 86 个 `app/*.py`（含未提交新增）；本 worktree 基线 `7c72800` 为 75 个，加上 `03` 新增的 `app/core_server.py` 共 **{len(mods)}** 个，本表覆盖 {len(mods)}/{len(mods)}（另 `app/__init__.py` 为空文件）。")
    L.append("")
    return "\n".join(L) + "\n"


def main() -> None:
    mods = scan_modules()
    tools = scan_tools()
    missing = [m["path"] for m in mods if not m["owner"]]
    if missing:
        raise SystemExit(f"模块缺 owner: {missing}")
    miss_tools = [t["name"] for t in tools if not t["owner"]]
    if miss_tools:
        raise SystemExit(f"工具缺 owner: {miss_tools}")
    edges = []
    for m in mods:
        for dep in m["imports"]:
            edges.append({"from": m["path"], "to": f"app/{dep}.py", "kind": "import"})
    mod_owner_counts: dict[str, int] = {}
    for m in mods:
        mod_owner_counts[m["owner"]] = mod_owner_counts.get(m["owner"], 0) + 1
    tool_owner_counts: dict[str, int] = {}
    for t in tools:
        tool_owner_counts[t["owner"]] = tool_owner_counts.get(t["owner"], 0) + 1
    data = {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "baseline_commit": git_head(),
        "scanner": "scripts/scan_boundary_map.py",
        "notes": [
            "owner 取值：core=记忆底座，work=工作流与协作，shared=基础设施/装配",
            "表名来自源码正则 mem.<table>，含注释/SQL 字符串，仅作『涉及表』参考",
            "import 关系只统计仓库内 app.* 相对/绝对 import（含 from app import x 形式；不含 app.memory_contract 新包）",
            "建卡时主工作区口径 86 个 app/*.py；本 worktree 基线 7c72800 为 75 个，加 03 新增 app/core_server.py 共 76 个，已全覆盖",
        ],
        "summary": {
            "app_py_total": len(mods),
            "total_lines": sum(m["lines"] for m in mods),
            "module_owner_counts": mod_owner_counts,
            "module_owner_coverage": f"{len(mods)}/{len(mods)}",
            "mcp_tool_total": len(tools),
            "tool_owner_counts": tool_owner_counts,
            "tool_owner_coverage": f"{len(tools)}/{len(tools)}",
            "import_edge_count": len(edges),
        },
        "modules": mods,
        "tools": tools,
        "edges": edges,
    }
    out_dir = os.path.join(ROOT, "docs", "split")
    os.makedirs(out_dir, exist_ok=True)
    with open(os.path.join(out_dir, "boundary-map.json"), "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    with open(os.path.join(out_dir, "01-boundary-map.md"), "w", encoding="utf-8") as f:
        f.write(render_markdown(data))
    print(json.dumps(data["summary"], ensure_ascii=False))


if __name__ == "__main__":
    main()
