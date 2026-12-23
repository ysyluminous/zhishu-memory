"""跨工具指令落地（2026-11-25 用户定）。

为什么要有这个模块：DSH 插件是「中间件钩子」，能在模型调用前直接注入；WorkBuddy /
Claude Code / Codex 这类 MCP 客户端是**拉取式**的——模型不调 gate，服务端推不过去。
唯一能常态生效的办法，是把同一段「记忆服务使用顺序」写进它们每次会话必读的本地
指令文件（MEMORY.md / CLAUDE.md / AGENTS.md …）。

约束（用户定）：
- 只读扫描在前；写入必须人工点击，写前给 diff，写后留备份。
- 幂等：用 `<!-- zhishu-memory:begin vN --> … <!-- zhishu-memory:end -->` 包住，
  已存在只替换块内内容，绝不改用户其它内容。
- 提示词在线化、单一真源：存 `data/compat/prompt.json`，面板可编辑并升版本。
- 只认注册表里的固定路径，不接受任意路径输入（不做通用文件写工具）。
"""
from __future__ import annotations

import json
import os
import re
from datetime import datetime
from pathlib import Path
from typing import Any

from .config import DATA_DIR

_DIR = Path(DATA_DIR) / "compat"
_PROMPT = _DIR / "prompt.json"
_BACKUPS = _DIR / "backups"

BEGIN = "<!-- zhishu-memory:begin v{version} -->"
END = "<!-- zhishu-memory:end -->"
_BLOCK_RE = re.compile(
    r"<!--\s*zhishu-memory:begin\s+v(\d+)\s*-->[\s\S]*?<!--\s*zhishu-memory:end\s*-->")

DEFAULT_PROMPT = """## 记忆服务使用顺序（强制，先依据后动作）

你有 zhishu-memory MCP。**每个任务的第一步**先调 `gate(query=用户原话)`，再动手：

1. **规则/红线**：先读返回的 rules；与任务冲突时以 rule/redline 和最新 decision 为准。
2. **事项**：看 `context` 里的「事项导航 / 事项路径」，确认这活属于哪一支、做到哪。
3. **文档**：读该事项下的口径/方案；文档不全就先深挖或补文档，不许凭记忆直接开工。
4. **做完写回**：`remember(kind=decision|rule, 正文带出处) + 更新事项状态 + 复盘`。

未调 gate 不许动手；会话原文只在显式 `conv_search` 时读，不再自动注入。"""


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _read_prompt() -> dict[str, Any]:
    try:
        data = json.loads(_PROMPT.read_text(encoding="utf-8"))
        if isinstance(data, dict) and data.get("text"):
            return {"version": int(data.get("version") or 1),
                    "text": str(data["text"]), "updated_at": data.get("updated_at") or ""}
    except Exception:
        pass
    return {"version": 1, "text": DEFAULT_PROMPT, "updated_at": ""}


def prompt() -> dict[str, Any]:
    """当前提示词（版本 + 正文 + 存储位置）。"""
    data = _read_prompt()
    return {**data, "path": str(_PROMPT)}


def save_prompt(text: str) -> dict[str, Any]:
    """保存提示词并升版本；版本一变，所有已写块都会被判为「旧版本」待更新。"""
    body = (text or "").strip()
    if not body:
        raise ValueError("提示词不能为空")
    old = _read_prompt()
    version = int(old.get("version") or 1) + 1
    _DIR.mkdir(parents=True, exist_ok=True)
    payload = {"version": version, "text": body, "updated_at": _now()}
    tmp = _PROMPT.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, _PROMPT)
    return {**payload, "path": str(_PROMPT)}


def _home() -> Path:
    return Path(os.path.expanduser("~"))


def tools() -> list[dict[str, Any]]:
    """注册表：工具 → 每次会话必读的指令文件。路径固定，不接外部输入。

    2026-11-30 广适配修订：
    - WorkBuddy 纠偏：真正的用户级规则镜像在 `user-<id>-personal/MEMORY.md`
      （`~/.workbuddy/MEMORY.md` 只是空壳）；写前仍按实际存在性探测。
    - 新增 Qoder（用户级规则 `~/.qoder/rules/*.md`，需 YAML frontmatter）、
      Qoder CN（`~/.qoder-cn/rules/`）、spaced 的 Codex/Gemini 别名等。
    - 不存在的目录保持如实标注 parent_exists=false，不猜路径、不自动建。
    """
    home = _home()
    wb_personal = home / ".workbuddy" / "user-b75f438a-2366-45ff-9952-840591b1e7d9-personal" / "MEMORY.md"
    wb_fallback = home / ".workbuddy" / "MEMORY.md"
    wb_path = wb_personal if wb_personal.parent.exists() else wb_fallback
    return [
        {"id": "pi", "name": "Pi", "path": home / ".pi" / "agent" / "AGENTS.md",
         "auto": False, "note": "Pi 用户级 AGENTS.md，每次启动自动加载"},
        {"id": "dsh", "name": "DSH（插件）", "path": "", "auto": True,
         "note": "插件走 pre-step 钩子自动注入，不需要写文件"},
        {"id": "workbuddy", "name": "WorkBuddy", "path": wb_path,
         "auto": False, "note": "用户级长期约定（personal/MEMORY.md），跨项目生效"},
        {"id": "claude", "name": "Claude Code", "path": home / ".claude" / "CLAUDE.md",
         "auto": False, "note": "用户级 CLAUDE.md"},
        {"id": "codex", "name": "Codex", "path": home / ".codex" / "AGENTS.md",
         "auto": False, "note": "用户级 AGENTS.md"},
        {"id": "gemini", "name": "Gemini / Antigravity", "path": home / ".gemini" / "GEMINI.md",
         "auto": False, "note": "用户级 GEMINI.md"},
        {"id": "opencode", "name": "opencode", "path": home / ".config" / "opencode" / "AGENTS.md",
         "auto": False, "note": "全局 AGENTS.md；插件已主动注入，本文件为补充"},
        {"id": "cursor", "name": "Cursor", "path": home / ".cursor" / "rules" / "zhishu-memory.mdc",
         "auto": False, "note": "全局 rules（.mdc）"},
        {"id": "windsurf", "name": "Windsurf", "path": home / ".windsurf" / ".windsurfrules",
         "auto": False, "note": "全局 .windsurfrules"},
        {"id": "trae", "name": "Trae", "path": home / ".trae" / "rules" / "zhishu-memory.md",
         "auto": False, "note": "全局 rules"},
        {"id": "copilot", "name": "GitHub Copilot", "path": home / ".github" / "copilot-instructions.md",
         "auto": False, "note": "用户级 copilot-instructions.md"},
        {"id": "qoder", "name": "Qoder", "path": home / ".qoder" / "rules" / "zhishu-memory.md",
         "auto": False, "format": "frontmatter",
         "note": "Qoder 用户级规则（始终生效），需 YAML frontmatter"},
        {"id": "qoder-cn", "name": "Qoder CN", "path": home / ".qoder-cn" / "rules" / "zhishu-memory.md",
         "auto": False, "format": "frontmatter",
         "note": "Qoder CN 用户级规则（始终生效），需 YAML frontmatter"},
    ]


# Qoder 规则文件要求顶部有 YAML frontmatter 才「始终生效」；
# 块标记必须能在 frontmatter 之外被识别，所以两种格式共用同一 END，BEGIN 兼容 vN。
_FRONTmatter = (
    "---\n"
    "description: zhishu-memory 记忆服务使用顺序（始终生效）\n"
    "alwaysApply: true\n"
    "---\n"
)


def _render_block(item: dict[str, Any], version: int, text: str,
                  digest: str = "") -> str:
    """按工具格式渲染整块：普通工具用 HTML 注释，Qoder 用 frontmatter + 注释。"""
    core = block(version, text, digest)
    if item.get("format") == "frontmatter":
        return _FRONTmatter + "\n" + core
    return core


def _tool(tool_id: str) -> dict[str, Any]:
    for item in tools():
        if item["id"] == tool_id:
            return item
    raise ValueError(f"未知工具：{tool_id}")


def block(version: int, text: str, digest: str = "") -> str:
    """标记块正文；digest（规则摘要）非空时接在提示词之后（仍只改标记块内部）。"""
    body = (text or "").strip()
    dg = (digest or "").strip()
    if dg:
        body = body + "\n\n" + dg
    return f"{BEGIN.format(version=version)}\n{body}\n{END}"


# ── 规则摘要（2026-12-23 卡 04 t-20261223-c88291）──────────────────────────
# 非 MCP 工具（Claude/Codex/WorkBuddy/opencode/cursor…）读的是静态指令块，
# 以前只能拿到「记忆服务使用顺序」，看不到 mem.rule 里当前生效的规则。
# 这里把 active 规则按 tool 过滤（applies_to 为空=全局；仅本工具/全局），
# 取 mandatory/pinned/priority 排序后的前 N 条，压成 ≤1500 字摘要放进块里。
DIGEST_MAX_CHARS = 1500
DIGEST_LIMIT = 30
DIGEST_SUMMARY_CHARS = 80
DIGEST_TITLE_CHARS = 80


def format_rule_digest(rows: list[dict[str, Any]] | None, *, tool: str = "",
                       max_chars: int = DIGEST_MAX_CHARS,
                       limit: int = DIGEST_LIMIT) -> str:
    """纯函数：把规则记录格式化成摘要素（预算 ≤ max_chars、条数 ≤ limit）。

    过滤：rule/redline、未删除、applies_to 与 tool 匹配（空 applies_to = 全局；
    带 posts/projects/agents 限制的规则留给 gate，不进全局文件）。
    """
    try:
        from . import rules as _rules
    except Exception:
        return ""
    picked = []
    for rec in rows or []:
        if not isinstance(rec, dict):
            continue
        if rec.get("deleted") or rec.get("approved") is False:
            continue
        if (rec.get("kind") or "rule") not in ("rule", "redline"):
            continue
        if not _rules.rule_matches(rec, tool=tool):
            continue
        picked.append(rec)
    picked.sort(key=lambda r: (bool(r.get("mandatory")), bool(r.get("pinned")),
                               int(r.get("priority") or 0), str(r.get("ts") or "")),
                reverse=True)
    header = "## 当前规则摘要（mem.rule · 按工具过滤；完整正文用 gate/doc_get）"
    try:
        max_chars = max(0, int(max_chars))
        limit = max(0, int(limit))
    except (TypeError, ValueError):
        return ""
    if max_chars <= len(header):
        return ""
    lines: list[str] = []
    used = len(header)
    for rec in picked:
        if len(lines) >= limit:
            break
        title = str(rec.get("title") or "").strip().replace("\n", " ")
        if not title:
            continue
        if len(title) > DIGEST_TITLE_CHARS:
            title = title[:DIGEST_TITLE_CHARS] + "…"
        summary = str(rec.get("summary") or "").strip().replace("\n", " ")
        if summary:
            if len(summary) > DIGEST_SUMMARY_CHARS:
                summary = summary[:DIGEST_SUMMARY_CHARS] + "…"
            summary = "：" + summary
        tag = " 强制" if rec.get("mandatory") else (" pin" if rec.get("pinned") else "")
        line = (f"- [{rec.get('kind') or 'rule'}/{int(rec.get('priority') or 0)}{tag}] "
                f"{title}{summary}")
        if used + 1 + len(line) > max_chars:
            break
        lines.append(line)
        used += 1 + len(line)
    if not lines:
        return ""
    return header + "\n" + "\n".join(lines)


def rule_digest(tool: str = "", *, max_chars: int = DIGEST_MAX_CHARS,
                limit: int = DIGEST_LIMIT) -> str:
    """从 mem.rule 取当前 active 规则生成摘要（DB/规则层异常时返回空串，不拖垮写入）。"""
    if (os.getenv("MEM_COMPAT_RULE_DIGEST", "1") or "1").strip().lower() in (
            "0", "off", "false", "no"):
        return ""
    try:
        from . import rules as _rules
        from .config import DEFAULT_USER
        rows = _rules.active(DEFAULT_USER)
        return format_rule_digest(rows, tool=tool, max_chars=max_chars, limit=limit)
    except Exception:
        return ""


def _render_onto(item: dict[str, Any], raw: str, version: int, text: str,
                 digest: str | None = None) -> tuple[str, str]:
    """把新块套到原文上，返回 (after, 变化说明)。frontmatter 工具整文件重写。"""
    if digest is None:
        digest = rule_digest(item.get("id") or "")
    core = block(version, text, digest)
    hit = _BLOCK_RE.search(raw)
    if item.get("format") == "frontmatter":
        # Qoder 规则文件是我们独占的，整文件重写；frontmatter 放最顶；不保留旧正文。
        after = _render_block(item, version, text, digest) + "\n"
        if hit:
            diff = (f"- 旧块 v{int(hit.group(1))}（{len(hit.group(0))} 字）\n"
                    f"+ 新块 v{version}（{len(core)} 字，含 frontmatter）")
        else:
            diff = f"+ 新建 Qoder 规则 v{version}（含 alwaysApply frontmatter）"
        return after, diff
    if hit:
        old = hit.group(0)
        after = raw[:hit.start()] + core + raw[hit.end():]
        diff = f"- 旧块 v{int(hit.group(1))}（{len(old)} 字）\n+ 新块 v{version}（{len(core)} 字）"
    else:
        after = raw + ("" if not raw or raw.endswith("\n") else "\n") + ("\n" if raw else "") + core + "\n"
        diff = f"+ 追加块 v{version}（{len(core)} 字）"
    return after, diff


def _status(path: Path, version: int) -> dict[str, Any]:
    """no_file / no_block / stale / current / unreadable。"""
    if not path.exists():
        return {"status": "no_file", "block_version": None, "mtime": ""}
    try:
        raw = path.read_text(encoding="utf-8")
    except Exception as exc:
        return {"status": "unreadable", "error": str(exc), "block_version": None, "mtime": ""}
    hit = _BLOCK_RE.search(raw)
    mtime = datetime.fromtimestamp(path.stat().st_mtime).astimezone().isoformat(timespec="seconds")
    if not hit:
        return {"status": "no_block", "block_version": None, "mtime": mtime, "chars": len(raw)}
    found = int(hit.group(1))
    return {"status": "current" if found == version else "stale",
            "block_version": found, "mtime": mtime, "chars": len(raw)}


def scan() -> dict[str, Any]:
    """只读扫描：每个工具当前有没有块、是不是最新版。"""
    p = _read_prompt()
    out = []
    for item in tools():
        if item["auto"]:
            out.append({**item, "path": "", "status": "auto", "block_version": None,
                        "writable": False, "parent_exists": True})
            continue
        path = Path(item["path"])
        st = _status(path, p["version"])
        out.append({**item, "path": str(path), **st,
                    "parent_exists": path.parent.exists(),
                    "writable": st["status"] != "unreadable" and (path.exists() or path.parent.exists())})
    counts = {}
    for row in out:
        counts[row["status"]] = counts.get(row["status"], 0) + 1
    return {"ok": True, "version": p["version"], "prompt_chars": len(p["text"]),
            "prompt_path": str(_PROMPT), "tools": out, "counts": counts}


def preview(tool_id: str) -> dict[str, Any]:
    """给面板看「点追加会多出/替换什么」——不落盘。"""
    item = _tool(tool_id)
    if item.get("auto"):
        return {"ok": True, "id": tool_id, "path": "", "status": "auto", "next": "", "diff": ""}
    path = Path(item["path"])
    p = _read_prompt()
    st = _status(path, p["version"])
    raw = path.read_text(encoding="utf-8") if path.exists() else ""
    after, diff = _render_onto(item, raw, p["version"], p["text"])
    return {"ok": True, "id": tool_id, "path": str(path), "status": st["status"],
            "exists": path.exists(), "diff": diff, "next": after}


def apply(tool_id: str) -> dict[str, Any]:
    """幂等写入：有块替换、无块追加；写前备份，写后回状态。"""
    item = _tool(tool_id)
    if item.get("auto"):
        return {"ok": True, "id": tool_id, "status": "auto", "written": False,
                "note": "自动注入工具，不需要写文件"}
    path = Path(item["path"])
    if not path.exists() and not path.parent.exists():
        return {"ok": False, "id": tool_id, "status": "no_parent",
                "error": f"目录不存在，不猜路径：{path.parent}"}
    p = _read_prompt()
    st = _status(path, p["version"])
    if st["status"] == "unreadable":
        return {"ok": False, "id": tool_id, "status": "unreadable", "error": st.get("error")}

    raw = path.read_text(encoding="utf-8") if path.exists() else ""
    after, _ = _render_onto(item, raw, p["version"], p["text"])
    if after == raw:
        return {"ok": True, "id": tool_id, "status": "current", "written": False,
                "path": str(path)}

    backup = ""
    if path.exists():
        _BACKUPS.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        bak = _BACKUPS / f"{tool_id}-{stamp}{path.suffix or '.txt'}.bak"
        bak.write_bytes(path.read_bytes())
        backup = str(bak)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(after, encoding="utf-8")
    os.replace(tmp, path)
    return {"ok": True, "id": tool_id, "status": "current", "written": True,
            "path": str(path), "version": p["version"], "backup": backup,
            "chars_before": len(raw), "chars_after": len(after)}


def apply_all(only_stale: bool = True) -> dict[str, Any]:
    """一键覆盖：把所有可写工具刷到当前版本（2026-11-30 用户要求）。

    only_stale=True 时跳过已是最新且无变化的工具；每个工具独立备份、独立报错，
    单个失败不影响其它工具。返回逐工具结果 + 汇总。
    """
    results = []
    for item in tools():
        if item.get("auto"):
            results.append({"id": item["id"], "status": "auto", "written": False})
            continue
        try:
            if only_stale:
                p = _read_prompt()
                st = _status(Path(item["path"]), p["version"])
                if st["status"] == "current":
                    results.append({"id": item["id"], "status": "current", "written": False})
                    continue
            r = apply(item["id"])
            results.append({"id": item["id"], "status": r["status"],
                            "written": bool(r.get("written")),
                            "error": r.get("error", "")})
        except Exception as exc:
            results.append({"id": item["id"], "status": "error", "written": False,
                            "error": str(exc)[:200]})
    written = sum(1 for r in results if r.get("written"))
    failed = sum(1 for r in results if r["status"] in ("error", "no_parent", "unreadable"))
    return {"ok": True, "results": results, "written": written, "failed": failed,
            "version": _read_prompt()["version"]}
