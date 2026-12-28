"""上下文归一引擎（Context Engine）——所有 winTool / Flutter / mem 入口共用的上下文组装、压缩与计量。

口径（2026-12-26 账号主拍板，卡 t-20261226-7a0b91）：
  * 唯一入口：AI 对话、团队群聊/任务/目标、本地 Qwen4 runner、DSH 插件都走这一套
    assemble / compact / 分类计量，不再各自维护摘要算法。
  * 数据表：
      mem.ctx_item      上下文分块库（岗位/员工/目标/任务/会话；soft archive，不硬删原始轨迹）
      mem.ctx_snapshot  统一检查点/组装快照 + 分类 token 与缓存命中计量
    知识真源仍是 mem.doc / mem.rule / mem.idea / mem.edge / mem.skill。
  * 预算口径：沿用 CONTEXT-COMPACTION-SPEC 的 40/50/60 阶梯；默认目标 ≤ 上半区
    （常规 ≤50% 窗口占用）；尾部保留比例默认 0.08（可调）。
  * 缓存命中：静态层（系统规则/岗位静态包/技能/工具目录）放最前且保持稳定；
    检查点只在跨阈值/压缩时改写；最近原文与工具结果放尾部。
  * 失败兜底：LLM 摘要失败/不可用 → 确定性摘要（不阻断）；溢出错误走一次压缩重试。
  * 接口（/console/api/context/*，ConsoleAuthMiddleware 鉴权）：
      GET  /context/overview     总览：最新快照 + 历史序列（分类 token/缓存命中/占用）
      GET  /context/snapshots    历史快照列表
      GET  /context/checkpoint   最近一个检查点（如本地 Qwen4 runner 拉取滚动摘要）
      GET  /context/items        上下文块列表（按 scope/type/status/q 过滤）
      POST /context/items        新建上下文块（候选/常驻等；默认 candidate）
      POST /context/items/review 复核块（合并/升降级/归档，软状态，留痕）
      POST /context/snapshot     写入快照（runner/外部 surface 回写）
      POST /context/compact      压缩一段对话并（可选）写检查点快照
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import re
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Iterable, Sequence

from starlette.requests import Request

from .config import DEFAULT_USER
from .console import _one, _rows
from .json_out import SafeJSONResponse as JSONResponse
from .task_board import _exec

log = logging.getLogger("zhishu-memory.context_engine")

TZ = timezone(timedelta(hours=8))
CHARS_PER_TOKEN = 1.7
DEFAULT_LADDER = (40, 50, 60)
DEFAULT_TAIL_RATIO = 0.08
DEFAULT_SUMMARY_MAX_CHARS = 2400
HISTORY_SUMMARY_TITLE = "【历史摘要（较早对话，已压缩）】"
HISTORY_TRUNCATED_NOTE = "【历史截断】最近一条历史消息过长，已按字符预算截断保留开头（末尾标有 …）。"

SCOPE_KINDS = ("global", "post", "crew", "agent", "goal", "task", "session")
ITEM_STATUSES = ("candidate", "active", "pinned", "stale", "archived", "rejected")
STABILITIES = ("static", "semi", "dynamic")
SURFACES = ("ai_chat", "team_chat", "team_flow", "goal", "task", "agent_run",
            "qwen4_runner", "opencode", "other")
SUMMARY_SOURCES = ("none", "llm", "deterministic", "manual")
TRIGGERS = ("assemble", "auto40", "auto50", "auto60", "overflow", "manual", "handover")

# 分类口径对齐 OpenCode 上下文可视化：终端/检查点/技能/思考/未归类/目录/会话/配置与规则
CATEGORY_LABELS: dict[str, str] = {
    "rules": "规则与指令",
    "post_pack": "岗位记忆",
    "skill": "技能",
    "tools": "工具目录",
    "mcp": "MCP 指令",
    "checkpoint": "检查点",
    "messages": "对话消息",
    "tool_output": "终端/工具输出",
    "thinking": "思考",
    "files": "文件与目录",
    "uncategorized": "未归类",
}
CATEGORY_ORDER = tuple(CATEGORY_LABELS.keys())
_CATEGORY_ALIAS = {
    "system": "rules", "instruction": "rules", "instructions": "rules",
    "rule": "rules", "config": "rules", "post": "post_pack", "profile": "post_pack",
    "skills": "skill", "tool": "tools", "tool_catalog": "tools",
    "checkpoint_summary": "checkpoint", "summary": "checkpoint", "handover": "checkpoint",
    "conversation": "messages", "message": "messages",
    "terminal": "tool_output", "tool_result": "tool_output", "tool_outputs": "tool_output",
    "reasoning": "thinking", "directory": "files", "file": "files",
    "other": "uncategorized",
}

# ctx_type → 可视化分类（分类展示口径；块本身的语义类型仍保存在 ctx_type）
CTX_TYPE_CATEGORY = {
    "rule": "rules", "preference": "rules",
    "profile": "post_pack", "procedure": "post_pack", "affinity": "post_pack",
    "skill": "skill",
    "summary": "checkpoint", "handover": "checkpoint", "decision": "checkpoint",
    "fact": "uncategorized",
    "artifact": "files",
    "tool_output": "tool_output",
    "message": "messages",
}
CTX_TYPES = ("rule", "profile", "skill", "procedure", "fact", "decision", "summary",
             "handover", "tool_output", "message", "artifact", "preference", "affinity",
             "uncategorized")

SUMMARY_KEYS = ("objective", "requirements", "decisions", "completed", "active",
                "blocked", "next_move", "relevant_files", "important_context")
_SUMMARY_LIST_KEYS = set(SUMMARY_KEYS) - {"objective"}
SUMMARY_HEADINGS = {
    "objective": "目标",
    "requirements": "需求与约束",
    "decisions": "已做决定",
    "completed": "已完成",
    "active": "进行中",
    "blocked": "阻塞",
    "next_move": "下一步",
    "relevant_files": "相关文件",
    "important_context": "重要上下文",
}
_HEADING_ALIAS = {
    "objective": "objective", "目标": "objective", "总目标": "objective",
    "requirements": "requirements", "requirement": "requirements", "需求与约束": "requirements",
    "需求": "requirements", "约束": "requirements",
    "decisions": "decisions", "decision": "decisions", "已做决定": "decisions", "决定": "decisions", "决策": "decisions",
    "completed": "completed", "已完成": "completed",
    "active": "active", "进行中": "active", "当前进行": "active",
    "blocked": "blocked", "阻塞": "blocked",
    "next_move": "next_move", "next move": "next_move", "下一步": "next_move", "下一步行动": "next_move",
    "relevant_files": "relevant_files", "relevant files": "relevant_files", "相关文件": "relevant_files",
    "important_context": "important_context", "important context": "important_context", "重要上下文": "important_context",
    "additional context": "important_context",
}

SUMMARY_SYSTEM_PROMPT = (
    "你负责把较早对话压缩成给下一轮/下一员工接手使用的结构化检查点。"
    "只输出中文 Markdown，严格使用以下段落（没有就写（无））：\n"
    "## 目标\n## 需求与约束\n## 已做决定\n## 已完成\n## 进行中\n## 阻塞\n## 下一步\n## 相关文件\n## 重要上下文\n"
    "规则：保留精确文件路径、符号、命令、错误串、URL、未答复的问题与待拍板项；"
    "有旧检查点时合并旧检查点，新历史优先；不要重复已完成事项；不要编造未出现的数据；"
    "不要输出密钥/口令/token；不要继续任务或调用工具；不要输出模板标签以外的解释。"
)

# 溢出/过长错误特征（仅用于「压缩后重试一次」判断，不改模型降级规则）
_OVERFLOW_RE = re.compile(
    r"(context[_ ]length|context[_ ]window|maximum context|too many tokens|token limit|"
    r"prompt is too long|input is too long|request too large|payload too large|"
    r"上下文.{0,6}(超|过长|上限)|超过.{0,6}(上下文|token|长度))",
    re.I,
)


# ── 基础工具 ────────────────────────────────────────────────────────────────

def _now() -> datetime:
    return datetime.now(TZ)


def _iso_ts(v: Any) -> str:
    if v is None:
        return ""
    if hasattr(v, "isoformat"):
        try:
            return str(v.isoformat())
        except Exception:  # noqa: BLE001
            return str(v)
    return str(v)


def _as_dict(v: Any) -> dict[str, Any]:
    if isinstance(v, dict):
        return v
    if isinstance(v, str) and v.strip():
        try:
            x = json.loads(v)
            return x if isinstance(x, dict) else {}
        except Exception:  # noqa: BLE001
            return {}
    return {}


def _as_list(v: Any) -> list[Any]:
    if isinstance(v, list):
        return v
    if isinstance(v, tuple):
        return list(v)
    if isinstance(v, str) and v.strip():
        try:
            x = json.loads(v)
            if isinstance(x, list):
                return x
        except Exception:  # noqa: BLE001
            return [v]
    return []


def _new_id(prefix: str) -> str:
    return f"{prefix}-{_now().strftime('%Y%m%d')}-{secrets.token_hex(4)}"


def approx_tokens(text: Any) -> int:
    """字符 → 估算 token（统一口径：中文约 1.7 字符/token，round）。"""
    s = "" if text is None else str(text)
    if not s:
        return 0
    return int(round(len(s) / CHARS_PER_TOKEN))


def content_hash(text: str) -> str:
    raw = re.sub(r"[ \t]+", " ", str(text or "").strip())
    raw = re.sub(r"\n{3,}", "\n\n", raw)
    return "sha256:" + hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _clamp(v: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, v))


def normalize_category(cat: Any) -> str:
    c = str(cat or "").strip().lower().replace("-", "_").replace(" ", "_")
    c = _CATEGORY_ALIAS.get(c, c)
    return c if c in CATEGORY_LABELS else "uncategorized"


def category_for_ctx_type(ctx_type: Any) -> str:
    return CTX_TYPE_CATEGORY.get(str(ctx_type or "").strip().lower(), "uncategorized")


def normalize_categories(categories: Any) -> list[dict[str, Any]]:
    """归一化分类计量数组，去掉重复 key 并重算 pct（无总量时保持原 pct）。"""
    rows = _as_list(categories)
    acc: dict[str, dict[str, Any]] = {}
    for r in rows:
        if not isinstance(r, dict):
            continue
        key = normalize_category(r.get("key") or r.get("category"))
        t = max(0, int(r.get("tokens") or 0))
        c = max(0, int(r.get("chars") or 0))
        cur = acc.setdefault(key, {"key": key, "label": CATEGORY_LABELS.get(key, key),
                                   "tokens": 0, "chars": 0, "pct": 0.0, "items": 0})
        cur["tokens"] += t
        cur["chars"] += c
        cur["items"] += int(r.get("items") or 0)
    total = sum(x["tokens"] for x in acc.values())
    out = []
    for key in CATEGORY_ORDER:
        if key in acc:
            cur = acc[key]
            cur["pct"] = round(100.0 * cur["tokens"] / total, 2) if total > 0 else 0.0
            cur["label"] = CATEGORY_LABELS.get(key, key)
            out.append(cur)
    out.sort(key=lambda x: (-x["tokens"], CATEGORY_ORDER.index(x["key"])))
    return out


# ── 历史裁剪 / 确定性摘要（与 AI 对话 N7 完全同口径）────────────────────────

def _msg_char_cost(m: dict[str, Any]) -> int:
    return len(str(m.get("role") or "")) + len(str(m.get("content") or ""))


def _clip_text_head(text: str, limit: int) -> str:
    if limit <= 0:
        return ""
    t = str(text or "")
    if len(t) <= limit:
        return t
    return t[:limit].rstrip() + "…"


def trim_history_by_char_budget(history: Sequence[dict[str, Any]] | None,
                                budget: int) -> tuple[list[dict[str, Any]], list[dict[str, Any]], bool]:
    """按字符预算从最新向旧保留历史；返回 (kept, dropped, truncated)。

    N7 口径：只保留 role in (user, assistant)；最新一条单条超预算 → 头截断保留；
    更旧的全部进 dropped。used 只计 role+content 字符。
    """
    hist_msgs: list[dict[str, Any]] = []
    for m in history or []:
        if not isinstance(m, dict):
            continue
        role = str(m.get("role") or "")
        if role not in ("user", "assistant"):
            continue
        item: dict[str, Any] = {"role": role, "content": str(m.get("content") or "")}
        if m.get("seq") is not None:
            item["seq"] = m.get("seq")
        if m.get("created_at") is not None:
            item["created_at"] = m.get("created_at")
        hist_msgs.append(item)

    kept_rev: list[dict[str, Any]] = []
    used = 0
    dropped: list[dict[str, Any]] = []
    truncated = False
    for idx in range(len(hist_msgs) - 1, -1, -1):
        m = hist_msgs[idx]
        cost = _msg_char_cost(m)
        if used + cost <= budget:
            kept_rev.append(m)
            used += cost
            continue
        if not kept_rev:
            role = str(m.get("role") or "")
            room = budget - len(role) - 1
            if room >= 0:
                clipped: dict[str, Any] = {
                    "role": role,
                    "content": _clip_text_head(str(m.get("content") or ""), room),
                    "truncated": True,
                }
                for k in ("seq", "created_at"):
                    if m.get(k) is not None:
                        clipped[k] = m[k]
                kept_rev.append(clipped)
                used += _msg_char_cost(clipped)
                dropped = hist_msgs[:idx]
                truncated = True
            else:
                dropped = hist_msgs[:idx + 1]
        else:
            dropped = hist_msgs[:idx + 1]
        break
    return list(reversed(kept_rev)), dropped, truncated


def deterministic_history_summary(dropped: Sequence[dict[str, Any]] | None, *,
                                  title: str = HISTORY_SUMMARY_TITLE,
                                  max_chars: int = 1200, snippet: int = 80) -> str:
    """确定性历史摘要（不调模型，同输入同输出；总长 ≤ max_chars）。

    格式：`【历史摘要（较早对话，已压缩）】（已压缩 N 条较早消息；seq a–b；时间 起 ~ 止）`
    + 每条 `role: content 前 snippet 字`。
    """
    items = list(dropped or [])
    if not items:
        return ""
    n = len(items)
    info = [f"已压缩 {n} 条较早消息"]
    seqs: list[int] = []
    for m in items:
        try:
            if m.get("seq") is not None:
                seqs.append(int(m.get("seq")))
        except (TypeError, ValueError):
            pass
    if seqs:
        lo, hi = min(seqs), max(seqs)
        info.append(f"seq {lo}–{hi}" if lo != hi else f"seq {lo}")
    times = [_iso_ts(m.get("created_at")) for m in items if m.get("created_at") is not None]
    times = [t for t in times if t]
    if times:
        if len(times) > 1 and times[0] != times[-1]:
            info.append(f"时间 {times[0]} ~ {times[-1]}")
        else:
            info.append(f"时间 {times[0]}")
    text = title + "（" + "；".join(info) + "）"
    for m in items:
        role = str(m.get("role") or "")
        body = " ".join(str(m.get("content") or "").split())
        if len(body) > snippet:
            body = body[:snippet] + "…"
        line = f"{role}: {body}"
        if len(text) + 1 + len(line) <= max_chars:
            text += "\n" + line
            continue
        room = max_chars - len(text) - 1
        if room > 1:
            text += "\n" + line[:room - 1] + "…"
        elif room > 0:
            text += "\n…"
        break
    return text[:max_chars]


# ── 结构化检查点（对齐 OpenCode 交接摘要模板）────────────────────────────────

def empty_summary() -> dict[str, Any]:
    out: dict[str, Any] = {k: ("" if k not in _SUMMARY_LIST_KEYS else []) for k in SUMMARY_KEYS}
    return out


def _summary_has_content(s: dict[str, Any]) -> bool:
    if str(s.get("raw") or "").strip():
        return True
    for k in SUMMARY_KEYS:
        v = s.get(k)
        if isinstance(v, list) and any(str(x).strip() for x in v):
            return True
        if isinstance(v, str) and v.strip():
            return True
    return False


def normalize_summary(raw: Any) -> dict[str, Any]:
    """把 dict/JSON/文本归一成固定 9 段结构；无法归段的文本放 raw。"""
    out = empty_summary()
    if raw is None:
        return out
    if isinstance(raw, str):
        t = raw.strip()
        if not t:
            return out
        # 去掉 ```json 围栏后尝试 JSON
        fenced = re.sub(r"^```(?:json)?\s*|\s*```$", "", t, flags=re.I | re.S).strip()
        if fenced.startswith("{"):
            try:
                obj = json.loads(fenced)
                if isinstance(obj, dict):
                    return normalize_summary(obj)
            except Exception:  # noqa: BLE001
                pass
        # 按 Markdown 标题/字段行解析
        cur: str | None = None
        got_any = False
        for line in fenced.splitlines():
            m = re.match(r"^\s{0,3}#{1,6}\s*(.+?)\s*$", line)
            if m:
                hk = _HEADING_ALIAS.get(m.group(1).strip().lower(), _HEADING_ALIAS.get(m.group(1).strip()))
                cur = hk
                continue
            if cur is None:
                continue
            body = re.sub(r"^\s*[-*•]\s*", "", line).strip()
            if not body or body in ("（无）", "(none)", "无"):
                continue
            if cur == "objective":
                out["objective"] = (str(out.get("objective") or "") + " " + body).strip()
            else:
                out[cur].append(body)
            got_any = True
        if got_any:
            return out
        out["raw"] = fenced
        return out
    if isinstance(raw, dict):
        # 中文/别名键映射
        mapped: dict[str, Any] = {}
        for k, v in raw.items():
            kk = _HEADING_ALIAS.get(str(k).strip().lower(), _HEADING_ALIAS.get(str(k).strip()))
            if kk in SUMMARY_KEYS and kk not in mapped:
                mapped[kk] = v
            elif k == "raw":
                mapped["raw"] = v
        if not mapped and isinstance(raw.get("text"), str):
            return normalize_summary(raw["text"])
        for k in SUMMARY_KEYS:
            v = mapped.get(k)
            if k == "objective":
                out["objective"] = str(v or "").strip() if not isinstance(v, list) else "；".join(str(x) for x in v).strip()
            else:
                if v is None:
                    out[k] = []
                elif isinstance(v, list):
                    out[k] = [str(x).strip() for x in v if str(x).strip()]
                else:
                    out[k] = [str(v).strip()] if str(v).strip() else []
        if str(mapped.get("raw") or "").strip():
            out["raw"] = str(mapped["raw"]).strip()
        return out
    return out


def render_summary(summary: Any, *, max_chars: int = DEFAULT_SUMMARY_MAX_CHARS) -> str:
    """把检查点结构渲染成可注入的 Markdown 文本，总长 ≤ max_chars。"""
    s = normalize_summary(summary) if not (isinstance(summary, dict) and all(k in summary for k in SUMMARY_KEYS)) else summary
    if not _summary_has_content(s):
        return ""
    if str(s.get("raw") or "").strip() and not any(
        (str(s.get(k) or "").strip() if k == "objective" else any(str(x).strip() for x in (s.get(k) or [])))
        for k in SUMMARY_KEYS
    ):
        return str(s["raw"])[:max_chars]
    lines: list[str] = []
    for k in SUMMARY_KEYS:
        if k == "objective":
            v = str(s.get("objective") or "").strip()
            if v:
                lines.append(f"## {SUMMARY_HEADINGS[k]}")
                lines.append(v)
        else:
            vals = [str(x).strip() for x in (s.get(k) or []) if str(x).strip()]
            if vals:
                lines.append(f"## {SUMMARY_HEADINGS[k]}")
                lines.extend(f"- {x}" for x in vals)
    text = "\n".join(lines).strip()
    if len(text) > max_chars:
        text = text[: max(0, max_chars - 1)].rstrip() + "…"
    return text


def _message_text_for_summary(m: dict[str, Any], limit: int = 2000) -> str:
    role = str(m.get("role") or "message")
    body = str(m.get("content") or "")
    if len(body) > limit:
        body = body[:limit] + "…"
    return f"[{role}] {body}"


def compact_messages(messages: Sequence[dict[str, Any]] | None, *,
                     keep_recent_tokens: int | None = None,
                     existing_summary: Any = None,
                     llm_call: Callable[[str, str], Any] | None = None,
                     max_summary_chars: int = DEFAULT_SUMMARY_MAX_CHARS,
                     window_tokens: int = 0,
                     trigger: str = "") -> dict[str, Any]:
    """把历史压成「结构化检查点 + 最近尾部原文」。

    - 保留最近尾部按 token 预算（默认窗口 8%，最小 128 token）；
    - dropped 旧消息 → LLM 结构化摘要（可选）→ 失败自动回退确定性摘要；
    - 已有检查点会作为上下文带入新摘要（LLM/确定性均尽量保留）；
    - 覆盖区间 covers_from_seq~covers_to_seq 供幂等与溯源。
    """
    msgs = [m for m in (messages or []) if isinstance(m, dict)]
    if keep_recent_tokens is None:
        base = window_tokens if window_tokens > 0 else 0
        keep_recent_tokens = max(128, int(base * DEFAULT_TAIL_RATIO)) if base > 0 else 2000
    keep_recent_tokens = max(0, int(keep_recent_tokens))

    # 过滤 system/developer（固定前缀不参与压缩，由调用方静态注入）
    convo: list[dict[str, Any]] = []
    for m in msgs:
        role = str(m.get("role") or "").lower()
        if role in ("system", "developer"):
            continue
        convo.append(m)

    def _msg_tokens(m: dict[str, Any]) -> int:
        chars = len(str(m.get("role") or "")) + len(str(m.get("content") or ""))
        if m.get("tool_calls"):
            try:
                chars += len(json.dumps(m.get("tool_calls"), ensure_ascii=False))
            except Exception:  # noqa: BLE001
                pass
        return max(1, int(math.ceil(chars / CHARS_PER_TOKEN))) if chars else 0

    kept_rev: list[dict[str, Any]] = []
    used = 0
    dropped: list[dict[str, Any]] = []
    truncated = False
    for idx in range(len(convo) - 1, -1, -1):
        m = convo[idx]
        cost = _msg_tokens(m)
        if used + cost <= keep_recent_tokens:
            kept_rev.append(m)
            used += cost
            continue
        if not kept_rev and keep_recent_tokens > 0:
            role = str(m.get("role") or "")
            room_chars = int(keep_recent_tokens * CHARS_PER_TOKEN) - len(role) - 1
            if room_chars > 0:
                clipped = dict(m)
                clipped["content"] = _clip_text_head(str(m.get("content") or ""), room_chars)
                clipped["truncated"] = True
                kept_rev.append(clipped)
                used += _msg_tokens(clipped)
                dropped = convo[:idx]
                truncated = True
            else:
                dropped = convo[:idx + 1]
        else:
            dropped = convo[:idx + 1]
        break
    kept = list(reversed(kept_rev))

    old_summary_raw = existing_summary
    old_obj = normalize_summary(old_summary_raw) if old_summary_raw is not None else empty_summary()
    old_text = render_summary(old_obj, max_chars=max_summary_chars)

    if not dropped:
        return {
            "kept": kept,
            "dropped": [],
            "truncated": truncated,
            "summary": old_obj,
            "summary_text": old_text,
            "summary_source": "manual" if old_text else "none",
            "covers_from_seq": None,
            "covers_to_seq": None,
            "kept_tokens": sum(_msg_tokens(m) for m in kept),
            "summary_tokens": approx_tokens(old_text),
            "fallback_error": "",
            "trigger": trigger or "assemble",
        }

    def _seq_of(m: dict[str, Any]) -> int | None:
        try:
            return int(m.get("seq")) if m.get("seq") is not None else None
        except (TypeError, ValueError):
            return None

    seqs = [x for x in (_seq_of(m) for m in dropped) if x is not None]
    covers_from = min(seqs) if seqs else None
    covers_to = max(seqs) if seqs else None

    transcript_parts: list[str] = []
    if old_text:
        transcript_parts.append("## 旧检查点\n" + old_text)
    transcript_parts.append("## 新增较早对话\n" + "\n".join(_message_text_for_summary(m) for m in dropped))
    transcript = "\n\n".join(transcript_parts)
    user_prompt = (
        f"{transcript[:16000]}\n\n"
        f"## 输出要求\n把旧检查点（若有）与新增较早对话合并成新的检查点，"
        f"保持模板各段落，不超过 {max_summary_chars} 字。"
    )

    def _det_summary() -> str:
        det = deterministic_history_summary(dropped, max_chars=max_summary_chars)
        if old_text:
            merged = (old_text + "\n\n" + det).strip()
            if len(merged) > max_summary_chars:
                merged = merged[:max_summary_chars]
            return merged
        return det

    summary_obj = empty_summary()
    summary_text = ""
    source = "deterministic"
    fallback_error = ""
    if llm_call is not None:
        try:
            got = llm_call(SUMMARY_SYSTEM_PROMPT, user_prompt)
            if isinstance(got, tuple):
                got = got[0] if got else ""
            elif isinstance(got, dict):
                got = got.get("content") or got.get("summary_text") or got.get("summary") or ""
            parsed = normalize_summary(got)
            rendered = render_summary(parsed, max_chars=max_summary_chars)
            if _summary_has_content(parsed) and rendered.strip():
                summary_obj, summary_text, source = parsed, rendered, "llm"
            else:
                fallback_error = "LLM 摘要为空，回退确定性摘要"
        except Exception as exc:  # noqa: BLE001
            fallback_error = f"LLM 摘要失败，回退确定性摘要：{type(exc).__name__}"
    if source != "llm":
        det_text = _det_summary()
        summary_text = det_text[:max_summary_chars]
        # 保留旧检查点 + 确定性片段（raw 文本可在 UI 看原样）
        summary_obj = {"raw": summary_text}

    return {
        "kept": kept,
        "dropped": dropped,
        "truncated": truncated,
        "summary": summary_obj,
        "summary_text": summary_text,
        "summary_source": source,
        "covers_from_seq": covers_from,
        "covers_to_seq": covers_to,
        "kept_tokens": sum(_msg_tokens(m) for m in kept),
        "summary_tokens": approx_tokens(summary_text),
        "fallback_error": fallback_error,
        "trigger": trigger or "auto50",
    }


# ── 用量 / 缓存 / 触发阶梯 ───────────────────────────────────────────────────

def _first_int(u: dict[str, Any], *paths: str) -> int:
    for path in paths:
        cur: Any = u
        ok = True
        for part in path.split("."):
            if isinstance(cur, dict) and part in cur:
                cur = cur[part]
            else:
                ok = False
                break
        if ok:
            try:
                if isinstance(cur, bool):
                    continue
                return int(cur)
            except (TypeError, ValueError):
                continue
    return 0


def usage_metrics(usage: dict[str, Any] | None = None, *,
                  prompt_tokens_fallback: int = 0,
                  window_tokens: int = 0) -> dict[str, Any]:
    """从上游 usage（OpenAI 兼容/各供应商）归一 prompt/cached/占比/缓存命中率。"""
    u = usage if isinstance(usage, dict) else {}
    prompt = _first_int(u, "prompt_tokens", "input_tokens", "usage.prompt_tokens", "usage.input_tokens")
    if prompt <= 0:
        prompt = max(0, int(prompt_tokens_fallback or 0))
    completion = _first_int(u, "completion_tokens", "output_tokens", "usage.completion_tokens")
    total = _first_int(u, "total_tokens", "usage.total_tokens") or (prompt + completion)
    cached = _first_int(
        u,
        "prompt_tokens_details.cached_tokens",
        "input_tokens_details.cached_tokens",
        "cache_read_input_tokens",
        "prompt_cache_hit_tokens",
        "cached_tokens",
        "cache_read_tokens",
        "usage.prompt_tokens_details.cached_tokens",
        "usage.cache_read_input_tokens",
        "usage.prompt_cache_hit_tokens",
        "usage.cache_read_tokens",
    )
    win = max(0, int(window_tokens or _first_int(u, "window_tokens") or 0))
    usage_pct = round(min(100.0, 100.0 * prompt / win), 2) if win > 0 else 0.0
    cache_hit_pct = round(min(100.0, 100.0 * cached / prompt), 2) if prompt > 0 and cached > 0 else 0.0
    return {
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "total_tokens": total,
        "cache_read_tokens": cached,
        "window_tokens": win,
        "usage_pct": usage_pct,
        "cache_hit_pct": cache_hit_pct,
    }


def trigger_for_usage(usage_pct: float, *, ladder: Iterable[int] = DEFAULT_LADDER,
                      overflow: bool = False, manual: bool = False) -> str:
    """按占用百分比返回触发档：overflow / manual / auto60 / auto50 / auto40 / 空串。"""
    if overflow:
        return "overflow"
    if manual:
        return "manual"
    pct = float(usage_pct or 0)
    xs = sorted(int(x) for x in ladder)
    if len(xs) >= 3:
        if pct >= xs[2]:
            return "auto60"
        if pct >= xs[1]:
            return "auto50"
        if pct >= xs[0]:
            return "auto40"
    else:
        for x in reversed(xs):
            if pct >= x:
                return f"auto{x}"
    return ""


def is_context_overflow_error(err: Any) -> bool:
    return bool(_OVERFLOW_RE.search(str(err or "")))


def run_with_overflow_retry(call_fn: Callable[[], Any],
                            compact_fn: Callable[[Any], bool],
                            *, max_retries: int = 1) -> Any:
    """溢出兜底：provider 以过长拒绝时压缩一次后重试（最多 max_retries 次）。"""
    tries = 0
    while True:
        try:
            return call_fn()
        except Exception as exc:  # noqa: BLE001
            if tries >= max_retries or not is_context_overflow_error(exc):
                raise
            compacted = bool(compact_fn(exc))
            tries += 1
            if not compacted:
                raise


# ── 块排序 / 预算选择 ────────────────────────────────────────────────────────

def _parse_dt(v: Any) -> datetime | None:
    if isinstance(v, datetime):
        return v if v.tzinfo else v.replace(tzinfo=TZ)
    if isinstance(v, str) and v.strip():
        try:
            d = datetime.fromisoformat(v.strip().replace("Z", "+00:00"))
            return d if d.tzinfo else d.replace(tzinfo=TZ)
        except Exception:  # noqa: BLE001
            return None
    return None


def item_score(item: dict[str, Any], *, relevance: float = 1.0,
               now: datetime | None = None) -> float:
    """最高值打分：相关性 × 证据质量 × 重要度 × 新鲜度 × 复用收益（0..≈）。"""
    status = str(item.get("status") or "active")
    if status in ("archived", "rejected"):
        return 0.0
    q = _clamp(float(item.get("quality") if item.get("quality") is not None else 0.5), 0.0, 1.0)
    try:
        imp = _clamp(float(item.get("importance") or 3), 1.0, 5.0)
    except (TypeError, ValueError):
        imp = 3.0
    cur = now or _now()
    age_days = 0.0
    dt = _parse_dt(item.get("updated_at") or item.get("created_at"))
    if dt is not None:
        try:
            age_days = max(0.0, (cur - dt).total_seconds() / 86400.0)
        except Exception:  # noqa: BLE001
            age_days = 0.0
    recency = 1.0 if age_days <= 7 else max(0.2, math.exp(-(age_days - 7) / 120.0))
    try:
        uses = max(0, int(item.get("use_count") or 0) + int(item.get("hit_count") or 0))
    except (TypeError, ValueError):
        uses = 0
    reuse = 1.0 + min(math.log1p(uses), 1.2) * 0.2
    pinned_bonus = 1.05 if status == "pinned" else 1.0
    val = max(0.0, float(relevance)) * (0.4 + 0.6 * q) * (0.3 + 0.7 * imp / 5.0) \
        * recency * reuse * pinned_bonus
    return round(val, 6)


def _item_relevance(item: dict[str, Any], query: str) -> float:
    q = str(query or "").strip().lower()
    if not q:
        return 1.0
    hay = " ".join([
        str(item.get("title") or ""), str(item.get("body") or ""),
        " ".join(str(x) for x in _as_list(item.get("tags"))),
        str(item.get("scope_id") or ""),
    ]).lower()
    score = 1.0
    if q in hay:
        score += 0.5
    terms = [t for t in re.split(r"[\s,，。/]+", q) if len(t) >= 2]
    if terms:
        hit = sum(1 for t in terms if t in hay)
        score += 0.25 * (hit / len(terms))
    return score


def select_items(items: Sequence[dict[str, Any]] | None, budget_tokens: int = 0, *,
                 query: str = "", now: datetime | None = None) -> dict[str, Any]:
    """按最高值密度选块：pinned 优先，其余按 score/token 降序填入预算（同分用 id 稳定）。"""
    cur = now or _now()
    cand: list[tuple[float, dict[str, Any]]] = []
    seen: set[str] = set()
    for it in items or []:
        if not isinstance(it, dict):
            continue
        status = str(it.get("status") or "active")
        if status not in ("active", "pinned"):
            continue
        exp = _parse_dt(it.get("expires_at"))
        if exp is not None:
            try:
                if exp <= cur:
                    continue
            except Exception:  # noqa: BLE001
                pass
        iid = str(it.get("id") or "")
        if iid and iid in seen:
            continue
        if iid:
            seen.add(iid)
        rel = _item_relevance(it, query)
        cand.append((item_score(it, relevance=rel, now=cur), it))

    budget = int(budget_tokens or 0)
    pinned = sorted([x for x in cand if str(x[1].get("status")) == "pinned"],
                    key=lambda x: (-x[0], str(x[1].get("id") or "")))
    rest = sorted([x for x in cand if str(x[1].get("status")) != "pinned"],
                  key=lambda x: (-(x[0] / max(1, int(x[1].get("tokens_est") or 1))),
                                 -x[0], str(x[1].get("id") or "")))
    selected: list[dict[str, Any]] = []
    omitted: list[dict[str, Any]] = []
    used = 0
    for score, it in pinned + rest:
        tok = max(0, int(it.get("tokens_est") or 1))
        if budget > 0 and used + tok > budget:
            omitted.append({"id": it.get("id"), "tokens_est": tok, "score": score,
                            "reason": "pinned_overflow" if str(it.get("status")) == "pinned" else "budget"})
            continue
        row = dict(it)
        row["_score"] = score
        selected.append(row)
        used += tok
    return {"selected": selected, "omitted": omitted, "used_tokens": used,
            "budget_tokens": budget, "candidate_count": len(cand)}


# ── 分类统计 / 构造 messages ────────────────────────────────────────────────

def aggregate_categories(parts: Sequence[dict[str, Any]] | None, *,
                         total_tokens: int | None = None) -> list[dict[str, Any]]:
    acc: dict[str, dict[str, Any]] = {}
    for p in parts or []:
        if not isinstance(p, dict):
            continue
        key = normalize_category(p.get("category"))
        text = str(p.get("text") or "")
        try:
            tok = int(p.get("tokens")) if p.get("tokens") is not None else approx_tokens(text)
        except (TypeError, ValueError):
            tok = approx_tokens(text)
        cur = acc.setdefault(key, {"key": key, "label": CATEGORY_LABELS.get(key, key),
                                   "tokens": 0, "chars": 0, "items": 0})
        cur["tokens"] += max(0, tok)
        cur["chars"] += len(text)
        cur["items"] += 1
    total = int(total_tokens) if total_tokens is not None else sum(v["tokens"] for v in acc.values())
    out = []
    for key in CATEGORY_ORDER:
        if key in acc:
            cur = acc[key]
            cur["pct"] = round(100.0 * cur["tokens"] / total, 2) if total > 0 else 0.0
            cur["label"] = CATEGORY_LABELS.get(key, key)
            out.append(cur)
    out.sort(key=lambda x: (-x["tokens"], CATEGORY_ORDER.index(x["key"])))
    return out


_STATIC_CATEGORIES = ("rules", "post_pack", "skill", "tools", "mcp")


def prefix_hash_for_parts(parts: Sequence[dict[str, Any]] | None) -> str:
    """静态前缀指纹：只取 rules/post_pack/skill/tools/mcp（缓存稳定层），按传入顺序拼接。"""
    chunks = [str(p.get("text") or "") for p in (parts or [])
              if isinstance(p, dict) and normalize_category(p.get("category")) in _STATIC_CATEGORIES
              and p.get("category") not in ("messages", "tool_output", "thinking")]
    if not chunks:
        return ""
    return "sha256:" + hashlib.sha256("\n\n".join(chunks).encode("utf-8")).hexdigest()


def lookup_model_window(user_id: str | None = None, model_pk: str = "") -> int:
    """只读查 mem.llm_model.context_len；失败返回 0。"""
    pk = str(model_pk or "").strip()
    if not pk:
        return 0
    try:
        row = _one("select context_len from mem.llm_model where user_id=%s and id=%s",
                   (user_id or DEFAULT_USER, pk))
        return max(0, int((row or {}).get("context_len") or 0))
    except Exception:  # noqa: BLE001
        return 0


def messages_to_parts(messages: Sequence[dict[str, Any]] | None) -> list[dict[str, Any]]:
    """把最终 messages 归类为可视化 parts（system→rules，tool→tool_output，其余→messages）。"""
    parts: list[dict[str, Any]] = []
    for m in messages or []:
        if not isinstance(m, dict):
            continue
        role = str(m.get("role") or "").lower()
        cat = normalize_category(m.get("category")) if m.get("category") else (
            "rules" if role in ("system", "developer") else
            "tool_output" if role == "tool" else "messages"
        )
        parts.append({"category": cat, "text": str(m.get("content") or "")})
        if m.get("reasoning_content"):
            parts.append({"category": "thinking", "text": str(m.get("reasoning_content"))})
    return parts


def render_ctx_item(item: dict[str, Any]) -> str:
    title = str(item.get("title") or "").strip()
    body = str(item.get("body") or "").strip()
    ref = str(item.get("ref_path") or "").strip()
    head = f"【{title}】" if title else ""
    text = head + ("\n" if head and body else "") + body
    if ref:
        text += ("\n" if text else "") + f"（来源：{ref}）"
    return text.strip()


def assemble_context(user_id: str | None = None, *,
                     surface: str = "ai_chat",
                     session_id: str = "", goal_id: str = "", task_id: str = "",
                     post_id: str = "", crew_id: str = "", room_id: str = "",
                     ai_id: str = "", model_id: str = "", model_pk: str = "", vendor: str = "",
                     system_prompt: str = "", rules: str = "", post_pack: str = "",
                     skill: str = "", tools: str = "", mcp: str = "",
                     checkpoint: Any = None, checkpoint_text: str = "",
                     history: Sequence[dict[str, Any]] | None = None,
                     user_content: str = "",
                     ctx_items: Sequence[dict[str, Any]] | None = None,
                     query: str = "", window_tokens: int = 0,
                     budget_tokens: int = 0, record: bool = False) -> dict[str, Any]:
    """统一组装：静态前缀放最前（缓存友好），动态检查点/尾部在后，返回 messages + 分类计量。"""
    uid = user_id or DEFAULT_USER
    surf = str(surface or "ai_chat").strip().lower()
    if surf not in SURFACES:
        surf = "other"

    static_parts: list[dict[str, Any]] = []
    dynamic_parts: list[dict[str, Any]] = []
    tail_parts: list[dict[str, Any]] = []

    def _add_static(cat: str, text: Any, label: str = "") -> None:
        t = str(text or "").strip()
        if t:
            static_parts.append({"category": normalize_category(cat), "text": t,
                                 "stability": "static", "label": label})

    _add_static("rules", system_prompt, "system")
    _add_static("rules", rules, "rules")
    _add_static("post_pack", post_pack, "post_pack")
    _add_static("skill", skill, "skill")
    _add_static("tools", tools, "tools")
    _add_static("mcp", mcp, "mcp")

    # 可选：按最高值预算选块；static 块进缓存前缀，dynamic 块放在检查点之后
    selected_items: list[dict[str, Any]] = []
    if ctx_items:
        sel = select_items(ctx_items, budget_tokens if budget_tokens and budget_tokens > 0 else 0, query=query)
        selected_items = sel["selected"]
        s_static = [it for it in selected_items if str(it.get("stability") or "dynamic") == "static"]
        s_dynamic = [it for it in selected_items if str(it.get("stability") or "dynamic") != "static"]
        s_static.sort(key=lambda it: (CATEGORY_ORDER.index(normalize_category(
            it.get("category") or category_for_ctx_type(it.get("ctx_type")))), str(it.get("id") or "")))
        s_dynamic.sort(key=lambda it: (CATEGORY_ORDER.index(normalize_category(
            it.get("category") or category_for_ctx_type(it.get("ctx_type")))), str(it.get("id") or "")))
        for it in s_static:
            cat = normalize_category(it.get("category") or category_for_ctx_type(it.get("ctx_type")))
            static_parts.append({"category": cat, "text": render_ctx_item(it),
                                 "stability": "static", "label": str(it.get("ctx_type") or ""),
                                 "item_id": str(it.get("id") or "")})
        for it in s_dynamic:
            cat = normalize_category(it.get("category") or category_for_ctx_type(it.get("ctx_type")))
            dynamic_parts.append({"category": cat, "text": render_ctx_item(it),
                                  "stability": "semi", "label": str(it.get("ctx_type") or ""),
                                  "item_id": str(it.get("id") or "")})

    checkpoint_parts: list[dict[str, Any]] = []
    cp_text = str(checkpoint_text or "").strip()
    if not cp_text and checkpoint is not None:
        cp_text = render_summary(checkpoint)
    if cp_text:
        checkpoint_parts.append({"category": "checkpoint", "text": cp_text,
                                 "stability": "semi", "label": "checkpoint"})

    tail_parts.extend(checkpoint_parts)
    tail_parts.extend(dynamic_parts)

    history_msgs: list[dict[str, Any]] = []
    for m in history or []:
        if not isinstance(m, dict):
            continue
        role = str(m.get("role") or "").strip().lower()
        if role in ("system", "developer"):
            continue
        content = str(m.get("content") or "")
        cat = normalize_category(m.get("category")) if m.get("category") else (
            "tool_output" if role == "tool" else "messages")
        if m.get("reasoning_content"):
            tail_parts.append({"category": "thinking", "text": str(m.get("reasoning_content"))})
        if content:
            tail_parts.append({"category": cat, "text": content})
        out_m: dict[str, Any] = {"role": role, "content": content}
        if role == "tool" and m.get("tool_call_id"):
            out_m["tool_call_id"] = str(m.get("tool_call_id"))
        history_msgs.append(out_m)

    if user_content:
        tail_parts.append({"category": "messages", "text": str(user_content)})

    all_parts = static_parts + tail_parts
    for p in all_parts:
        p.setdefault("tokens", approx_tokens(p.get("text")))
        p.setdefault("chars", len(str(p.get("text") or "")))
    total_tokens = sum(int(p.get("tokens") or 0) for p in all_parts)
    categories = aggregate_categories(all_parts, total_tokens=total_tokens)
    prefix_text = "\n\n".join(p["text"] for p in static_parts)
    prefix_hash = "sha256:" + hashlib.sha256(prefix_text.encode("utf-8")).hexdigest() if static_parts else ""

    # 组装 messages：非消息类段进唯一 system；历史/工具输出按角色；本轮 user 单独追加
    system_chunks = [p["text"] for p in all_parts
                     if p["category"] not in ("messages", "tool_output", "thinking")]
    messages: list[dict[str, Any]] = []
    system_text = "\n\n".join(system_chunks).strip()
    if system_text:
        messages.append({"role": "system", "content": system_text})
    for m in history_msgs:
        if m["role"] == "tool" or m["role"] == "assistant" or m["role"] == "user":
            messages.append(m)
    if user_content:
        messages.append({"role": "user", "content": str(user_content)})

    usage = usage_metrics({}, prompt_tokens_fallback=total_tokens, window_tokens=window_tokens)
    trig = trigger_for_usage(usage["usage_pct"]) if window_tokens > 0 else ""
    tokens_obj = {
        "used": total_tokens, "window": int(window_tokens or 0),
        "budget_tokens": int(budget_tokens or 0),
        "prompt_tokens_est": total_tokens,
        "usage_pct": usage["usage_pct"],
        "cache_hit_pct": 0.0,
        "categories_tokens": {c["key"]: c["tokens"] for c in categories},
    }
    out: dict[str, Any] = {
        "ok": True,
        "surface": surf,
        "messages": messages,
        "parts": all_parts,
        "system_text": system_text,
        "categories": categories,
        "prompt_prefix_hash": prefix_hash,
        "tokens": tokens_obj,
        "usage_pct": usage["usage_pct"],
        "trigger": trig or "assemble",
        "selected_items": [str(x.get("id") or "") for x in selected_items],
        "checkpoint_used": bool(cp_text),
        "meta": {"user_id": uid, "session_id": session_id, "goal_id": goal_id,
                 "task_id": task_id, "post_id": post_id, "crew_id": crew_id,
                 "room_id": room_id, "ai_id": ai_id, "model_id": model_id,
                 "model_pk": model_pk, "vendor": vendor},
    }
    if record:
        sid = record_snapshot(
            uid, surface=surf, session_id=session_id, goal_id=goal_id, task_id=task_id,
            post_id=post_id, crew_id=crew_id, room_id=room_id, ai_id=ai_id,
            model_id=model_id, model_pk=model_pk, vendor=vendor,
            summary={}, summary_text="", summary_source="none",
            prompt_prefix_hash=prefix_hash, categories=categories, tokens=tokens_obj,
            window_tokens=window_tokens, budget_tokens=budget_tokens,
            trigger=trig or "assemble",
        )
        out["snapshot"] = sid
        out["snapshot_id"] = sid.get("id", "") if isinstance(sid, dict) else str(sid)
    return out


# ── 数据访问：块与快照 ───────────────────────────────────────────────────────

def _row_to_item(r: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": str(r.get("id") or ""),
        "user_id": str(r.get("user_id") or ""),
        "scope_kind": str(r.get("scope_kind") or "global"),
        "scope_id": str(r.get("scope_id") or ""),
        "ctx_type": str(r.get("ctx_type") or "uncategorized"),
        "title": str(r.get("title") or ""),
        "body": str(r.get("body") or ""),
        "ref_path": str(r.get("ref_path") or ""),
        "tokens_est": int(r.get("tokens_est") or 0),
        "stability": str(r.get("stability") or "dynamic"),
        "ctx_source": str(r.get("ctx_source") or "manual"),
        "source_refs": _as_list(r.get("source_refs")),
        "tags": _as_list(r.get("tags")),
        "content_hash": str(r.get("content_hash") or ""),
        "version": int(r.get("version") or 1),
        "supersedes_id": str(r.get("supersedes_id") or ""),
        "quality": float(r.get("quality") if r.get("quality") is not None else 0.5),
        "importance": int(r.get("importance") or 3),
        "use_count": int(r.get("use_count") or 0),
        "hit_count": int(r.get("hit_count") or 0),
        "last_used_at": _iso_ts(r.get("last_used_at")),
        "status": str(r.get("status") or "candidate"),
        "reviewed_by": str(r.get("reviewed_by") or ""),
        "reviewed_at": _iso_ts(r.get("reviewed_at")),
        "review_note": str(r.get("review_note") or ""),
        "expires_at": _iso_ts(r.get("expires_at")),
        "meta": _as_dict(r.get("meta")),
        "created_at": _iso_ts(r.get("created_at")),
        "updated_at": _iso_ts(r.get("updated_at")),
    }


def _row_to_snapshot(r: dict[str, Any]) -> dict[str, Any]:
    summary = _as_dict(r.get("summary"))
    cats = normalize_categories(r.get("categories"))
    tokens = _as_dict(r.get("tokens"))
    return {
        "id": str(r.get("id") or ""),
        "user_id": str(r.get("user_id") or ""),
        "surface": str(r.get("surface") or ""),
        "session_id": str(r.get("session_id") or ""),
        "goal_id": str(r.get("goal_id") or ""),
        "task_id": str(r.get("task_id") or ""),
        "post_id": str(r.get("post_id") or ""),
        "crew_id": str(r.get("crew_id") or ""),
        "room_id": str(r.get("room_id") or ""),
        "ai_id": str(r.get("ai_id") or ""),
        "model_id": str(r.get("model_id") or ""),
        "model_pk": str(r.get("model_pk") or ""),
        "vendor": str(r.get("vendor") or ""),
        "checkpoint_seq": int(r.get("checkpoint_seq") or 0),
        "covers_from_seq": r.get("covers_from_seq"),
        "covers_to_seq": r.get("covers_to_seq"),
        "summary": summary,
        "summary_text": str(r.get("summary_text") or ""),
        "summary_source": str(r.get("summary_source") or "none"),
        "prompt_prefix_hash": str(r.get("prompt_prefix_hash") or ""),
        "categories": cats,
        "tokens": tokens,
        "budget_tokens": int(r.get("budget_tokens") or 0),
        "window_tokens": int(r.get("window_tokens") or 0),
        "usage_pct": float(r.get("usage_pct") or 0),
        "cache_hit_pct": float(r.get("cache_hit_pct") or 0),
        "trigger": str(r.get("trigger") or "manual"),
        "created_at": _iso_ts(r.get("created_at")),
    }


def record_snapshot(user_id: str | None = None, *,
                    surface: str = "ai_chat", session_id: str = "", goal_id: str = "",
                    task_id: str = "", post_id: str = "", crew_id: str = "",
                    room_id: str = "", ai_id: str = "", model_id: str = "",
                    model_pk: str = "", vendor: str = "",
                    checkpoint_seq: int = 0, covers_from_seq: int | None = None,
                    covers_to_seq: int | None = None,
                    summary: Any = None, summary_text: str = "",
                    summary_source: str = "none", prompt_prefix_hash: str = "",
                    categories: Any = None, tokens: Any = None,
                    window_tokens: int = 0, budget_tokens: int = 0,
                    usage_pct: float | None = None, cache_hit_pct: float | None = None,
                    trigger: str = "manual", idempotent: bool = True,
                    exec_fn: Callable[..., Any] | None = None,
                    one_fn: Callable[..., Any] | None = None) -> dict[str, Any]:
    """写入 mem.ctx_snapshot；检查点默认同覆盖区间幂等（返回已有行）。"""
    uid = user_id or DEFAULT_USER
    surf = str(surface or "other").strip().lower()
    if surf not in SURFACES:
        raise ValueError("surface 非法：" + surf)
    src = str(summary_source or "none").strip().lower()
    if src not in SUMMARY_SOURCES:
        raise ValueError("summary_source 只能是 " + "/".join(SUMMARY_SOURCES))
    trig = str(trigger or "manual").strip().lower()
    if trig not in TRIGGERS:
        raise ValueError("trigger 只能是 " + "/".join(TRIGGERS))

    obj = normalize_summary(summary) if summary is not None else empty_summary()
    text = str(summary_text or "").strip()
    if not text and _summary_has_content(obj):
        text = render_summary(obj)
    if not text:
        src = "none" if src in ("none", "") else src
    elif src == "none":
        src = "manual"
    taken = _as_dict(tokens)
    um = usage_metrics(taken, prompt_tokens_fallback=_first_int(taken, "used", "prompt_tokens_est") or 0,
                       window_tokens=window_tokens or _first_int(taken, "window"))
    cache_pct = float(cache_hit_pct) if cache_hit_pct is not None else float(taken.get("cache_hit_pct") or um["cache_hit_pct"] or 0)
    use_pct = float(usage_pct) if usage_pct is not None else float(taken.get("usage_pct") or um["usage_pct"] or 0)
    cache_pct = round(_clamp(cache_pct, 0.0, 100.0), 2)
    use_pct = round(_clamp(use_pct, 0.0, 100.0), 2)
    win = max(0, int(window_tokens or _first_int(taken, "window") or um.get("window_tokens") or 0))
    budget = max(0, int(budget_tokens or taken.get("budget_tokens") or 0))
    enriched_tokens = {
        **taken,
        "used": int(taken.get("used") or taken.get("prompt_tokens_est") or um.get("prompt_tokens") or 0),
        "window": win,
        "budget_tokens": budget,
        "prompt_tokens": um.get("prompt_tokens") or 0,
        "completion_tokens": um.get("completion_tokens") or 0,
        "cache_read_tokens": um.get("cache_read_tokens") or 0,
        "usage_pct": use_pct,
        "cache_hit_pct": cache_pct,
    }
    cats = normalize_categories(categories)

    ex = exec_fn or _exec
    oe = one_fn or _one

    if idempotent and src in ("llm", "deterministic") and covers_from_seq is not None and covers_to_seq is not None:
        where = ["user_id=%s", "surface=%s", "summary_source=%s",
                 "covers_from_seq=%s", "covers_to_seq=%s"]
        args: list[Any] = [uid, surf, src, covers_from_seq, covers_to_seq]
        for k, v in (("session_id", session_id), ("goal_id", goal_id), ("task_id", task_id)):
            if str(v or ""):
                where.append(f"{k}=%s")
                args.append(str(v))
        try:
            existing = oe("select * from mem.ctx_snapshot where " + " and ".join(where) +
                          " order by created_at desc limit 1", tuple(args))
            if existing:
                return _row_to_snapshot(existing)
        except Exception:  # noqa: BLE001
            log.debug("checkpoint idempotent lookup skipped", exc_info=True)

    sid = _new_id("cs")
    sql = """
        insert into mem.ctx_snapshot
          (id, user_id, surface, session_id, goal_id, task_id, post_id, crew_id, room_id,
           ai_id, model_id, model_pk, vendor, checkpoint_seq, covers_from_seq, covers_to_seq,
           summary, summary_text, summary_source, prompt_prefix_hash, categories, tokens,
           budget_tokens, window_tokens, usage_pct, cache_hit_pct, trigger)
        values (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s,%s,%s,%s::jsonb,
                %s::jsonb,%s,%s,%s,%s,%s)
    """
    params = (
        sid, uid, surf, str(session_id or ""), str(goal_id or ""), str(task_id or ""),
        str(post_id or ""), str(crew_id or ""), str(room_id or ""), str(ai_id or ""),
        str(model_id or ""), str(model_pk or ""), str(vendor or ""), int(checkpoint_seq or 0),
        covers_from_seq, covers_to_seq,
        json.dumps(obj, ensure_ascii=False), text, src, str(prompt_prefix_hash or ""),
        json.dumps(cats, ensure_ascii=False), json.dumps(enriched_tokens, ensure_ascii=False),
        budget, win, use_pct, cache_pct, trig,
    )
    ex(sql, params)
    return _row_to_snapshot({
        "id": sid, "user_id": uid, "surface": surf, "session_id": session_id,
        "goal_id": goal_id, "task_id": task_id, "post_id": post_id, "crew_id": crew_id,
        "room_id": room_id, "ai_id": ai_id, "model_id": model_id, "model_pk": model_pk,
        "vendor": vendor, "checkpoint_seq": checkpoint_seq,
        "covers_from_seq": covers_from_seq, "covers_to_seq": covers_to_seq,
        "summary": obj, "summary_text": text, "summary_source": src,
        "prompt_prefix_hash": prompt_prefix_hash, "categories": cats, "tokens": enriched_tokens,
        "budget_tokens": budget, "window_tokens": win, "usage_pct": use_pct,
        "cache_hit_pct": cache_pct, "trigger": trig, "created_at": _now(),
    })


def record_snapshot_safe(user_id: str | None = None, **kw: Any) -> dict[str, Any] | None:
    """best-effort 写快照（未迁移/DB 抖动不阻断主流程）。"""
    try:
        return record_snapshot(user_id, **kw)
    except Exception:  # noqa: BLE001
        log.debug("record_snapshot skipped (best-effort)", exc_info=True)
        return None


def _snapshot_filters(uid: str, *, surface: str = "", session_id: str = "",
                      goal_id: str = "", task_id: str = "", post_id: str = "",
                      crew_id: str = "") -> tuple[list[str], list[Any]]:
    where = ["user_id=%s"]
    args: list[Any] = [uid]
    if str(surface or "").strip():
        where.append("surface=%s")
        args.append(str(surface).strip().lower())
    for k, v in (("session_id", session_id), ("goal_id", goal_id), ("task_id", task_id),
                 ("post_id", post_id), ("crew_id", crew_id)):
        if str(v or "").strip():
            where.append(f"{k}=%s")
            args.append(str(v).strip())
    return where, args


def list_snapshots(user_id: str | None = None, *, surface: str = "",
                   session_id: str = "", goal_id: str = "", task_id: str = "",
                   post_id: str = "", crew_id: str = "", limit: int = 50,
                   checkpoint_only: bool = False) -> dict[str, Any]:
    uid = user_id or DEFAULT_USER
    lim = max(1, min(int(limit or 50), 200))
    where, args = _snapshot_filters(uid, surface=surface, session_id=session_id,
                                    goal_id=goal_id, task_id=task_id, post_id=post_id,
                                    crew_id=crew_id)
    if checkpoint_only:
        where.append("summary_source <> 'none' and summary_text <> ''")
    rows = _rows(
        "select * from mem.ctx_snapshot where " + " and ".join(where) +
        " order by created_at desc, id desc limit %s",
        (*args, lim),
    )
    out = [_row_to_snapshot(r) for r in rows]
    return {"ok": True, "count": len(out), "snapshots": out}


def get_latest_checkpoint(user_id: str | None = None, *, surface: str = "",
                          session_id: str = "", goal_id: str = "", task_id: str = "",
                          post_id: str = "", crew_id: str = "") -> dict[str, Any] | None:
    rows = list_snapshots(user_id, surface=surface, session_id=session_id, goal_id=goal_id,
                          task_id=task_id, post_id=post_id, crew_id=crew_id, limit=1,
                          checkpoint_only=True)
    return (rows.get("snapshots") or [None])[0]


def context_overview(user_id: str | None = None, *, surface: str = "",
                     session_id: str = "", goal_id: str = "", task_id: str = "",
                     post_id: str = "", crew_id: str = "", limit: int = 50) -> dict[str, Any]:
    """OpenCode 式可视化数据：最新快照分类 + 历史序列（按时间升序，最后一项=最新）。"""
    res = list_snapshots(user_id, surface=surface, session_id=session_id, goal_id=goal_id,
                         task_id=task_id, post_id=post_id, crew_id=crew_id, limit=limit)
    snaps = res["snapshots"]
    latest = snaps[0] if snaps else None
    hist = list(reversed(snaps))
    series = [{
        "id": s["id"], "created_at": s["created_at"], "trigger": s["trigger"],
        "used": int(s["tokens"].get("used") or 0),
        "window": int(s["tokens"].get("window") or s["window_tokens"] or 0),
        "usage_pct": s["usage_pct"], "cache_hit_pct": s["cache_hit_pct"],
        "categories": s["categories"],
        "summary_source": s["summary_source"],
    } for s in hist]
    peak = max([int(x["used"] or 0) for x in series], default=0)
    return {
        "ok": True,
        "count": len(snaps),
        "latest": latest,
        "series": series,
        "peak_tokens": peak,
        "categories": latest["categories"] if latest else [],
        "category_labels": CATEGORY_LABELS,
        "tokens": latest["tokens"] if latest else {},
        "usage_pct": latest["usage_pct"] if latest else 0.0,
        "cache_hit_pct": latest["cache_hit_pct"] if latest else 0.0,
        "summary": latest["summary"] if latest else {},
        "summary_text": latest["summary_text"] if latest else "",
    }


# ── 数据访问：上下文块 ───────────────────────────────────────────────────────

def _like_escape(s: str) -> str:
    return str(s or "").replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def create_item(user_id: str | None = None, *, scope_kind: str = "global", scope_id: str = "",
                ctx_type: str = "uncategorized", title: str = "", body: str = "",
                ref_path: str = "", tokens_est: int = 0, stability: str = "dynamic",
                ctx_source: str = "manual", source_refs: Any = None, tags: Any = None,
                quality: float = 0.5, importance: int = 3, status: str = "candidate",
                expires_at: str | None = None, supersedes_id: str = "",
                reviewed_by: str = "", review_note: str = "",
                exec_fn: Callable[..., Any] | None = None,
                one_fn: Callable[..., Any] | None = None) -> dict[str, Any]:
    uid = user_id or DEFAULT_USER
    sk = str(scope_kind or "global").strip().lower()
    if sk not in SCOPE_KINDS:
        raise ValueError("scope_kind 只能是 " + "/".join(SCOPE_KINDS))
    st = str(stability or "dynamic").strip().lower()
    if st not in STABILITIES:
        raise ValueError("stability 只能是 " + "/".join(STABILITIES))
    ss = str(status or "candidate").strip().lower()
    if ss not in ITEM_STATUSES:
        raise ValueError("status 只能是 " + "/".join(ITEM_STATUSES))
    ct = str(ctx_type or "uncategorized").strip().lower()
    if ct not in CTX_TYPES:
        ct = "uncategorized"
    try:
        q = float(quality)
        imp = int(importance)
    except (TypeError, ValueError) as exc:
        raise ValueError("quality/importance 非法") from exc
    if not (0 <= q <= 1) or not (1 <= imp <= 5):
        raise ValueError("quality 需在 0..1，importance 需在 1..5")
    t = str(title or "").strip()
    b = str(body or "").strip()
    if not t and not b and not str(ref_path or "").strip():
        raise ValueError("title/body/ref_path 不能全为空")
    ch = content_hash((t + "\n" + b).strip()) if (t or b) else content_hash(str(ref_path))
    tok = int(tokens_est or 0) or max(1, approx_tokens((t + "\n" + b) or str(ref_path)))
    refs_out = _as_list(source_refs) if not isinstance(source_refs, dict) else [source_refs]
    tags_out = [str(x).strip() for x in (_as_list(tags) if not isinstance(tags, str) else tags.split(",")) if str(x).strip()]
    iid = _new_id("ci")
    ex = exec_fn or _exec
    oe = one_fn or _one
    sql = """
        insert into mem.ctx_item
          (id, user_id, scope_kind, scope_id, ctx_type, title, body, ref_path, tokens_est,
           stability, ctx_source, source_refs, tags, content_hash, supersedes_id, quality,
           importance, status, reviewed_by, review_note, expires_at, meta)
        values (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s::jsonb,%s,%s,%s,%s,%s,%s,%s,%s::timestamptz,%s::jsonb)
    """
    meta = {"source_refs": refs_out, "tags": tags_out}
    params = (iid, uid, sk, str(scope_id or ""), ct, t, b, str(ref_path or ""), tok, st,
              str(ctx_source or "manual"), json.dumps(refs_out, ensure_ascii=False),
              json.dumps(tags_out, ensure_ascii=False), ch, str(supersedes_id or ""), q, imp,
              ss, str(reviewed_by or ""), str(review_note or ""), expires_at,
              json.dumps(meta, ensure_ascii=False))
    ex(sql, params)
    try:
        row = oe("select * from mem.ctx_item where user_id=%s and id=%s", (uid, iid))
        if row:
            return {"ok": True, "item": _row_to_item(row)}
    except Exception:  # noqa: BLE001
        log.debug("create_item readback skipped", exc_info=True)
    fallback = {
        "id": iid, "user_id": uid, "scope_kind": sk, "scope_id": str(scope_id or ""),
        "ctx_type": ct, "title": t, "body": b, "ref_path": str(ref_path or ""),
        "tokens_est": tok, "stability": st, "ctx_source": str(ctx_source or "manual"),
        "source_refs": refs_out, "tags": tags_out, "content_hash": ch,
        "version": 1, "supersedes_id": str(supersedes_id or ""), "quality": q,
        "importance": imp, "use_count": 0, "hit_count": 0, "last_used_at": "",
        "status": ss, "reviewed_by": str(reviewed_by or ""), "reviewed_at": "",
        "review_note": str(review_note or ""), "expires_at": str(expires_at or ""),
        "meta": meta, "created_at": _iso_ts(_now()), "updated_at": _iso_ts(_now()),
    }
    return {"ok": True, "item": fallback}


def list_items(user_id: str | None = None, *, scope_kind: str = "", scope_id: str = "",
               ctx_type: str = "", status: str = "", q: str = "", limit: int = 50,
               rows_fn: Callable[..., Any] | None = None) -> dict[str, Any]:
    uid = user_id or DEFAULT_USER
    lim = max(1, min(int(limit or 50), 200))
    where = ["user_id=%s"]
    args: list[Any] = [uid]
    if str(scope_kind or "").strip():
        where.append("scope_kind=%s")
        args.append(str(scope_kind).strip().lower())
    if str(scope_id or "").strip():
        where.append("scope_id=%s")
        args.append(str(scope_id).strip())
    if str(ctx_type or "").strip():
        where.append("ctx_type=%s")
        args.append(str(ctx_type).strip().lower())
    if str(status or "").strip():
        where.append("status=%s")
        args.append(str(status).strip().lower())
    if str(q or "").strip():
        pat = "%" + _like_escape(str(q).strip()) + "%"
        where.append("(title ilike %s escape '\\' or body ilike %s escape '\\')")
        args.extend([pat, pat])
    rf = rows_fn or _rows
    rows = rf(
        "select * from mem.ctx_item where " + " and ".join(where) +
        " order by case status when 'pinned' then 0 when 'active' then 1 when 'candidate' then 2"
        " when 'stale' then 3 else 4 end, importance desc, updated_at desc, id limit %s",
        (*args, lim),
    )
    out = [_row_to_item(r) for r in rows]
    return {"ok": True, "count": len(out), "items": out}


def review_item(user_id: str | None, item_id: str, *, status: str | None = None,
                quality: float | None = None, importance: int | None = None,
                reviewed_by: str = "", review_note: str = "",
                supersedes_id: str | None = None,
                exec_fn: Callable[..., Any] | None = None,
                one_fn: Callable[..., Any] | None = None) -> dict[str, Any]:
    """复核/整理一个块：改状态/质量/重要度/替代链（软归档，留 reviewed_by/note）。"""
    uid = user_id or DEFAULT_USER
    iid = str(item_id or "").strip()
    if not iid:
        raise ValueError("item_id 必填")
    sets: list[str] = ["reviewed_by=%s", "review_note=%s", "reviewed_at=now()", "updated_at=now()"]
    args: list[Any] = [str(reviewed_by or ""), str(review_note or "")[:500]]
    if status is not None:
        ss = str(status).strip().lower()
        if ss not in ITEM_STATUSES:
            raise ValueError("status 只能是 " + "/".join(ITEM_STATUSES))
        sets.append("status=%s")
        args.append(ss)
    if quality is not None:
        q = float(quality)
        if not (0 <= q <= 1):
            raise ValueError("quality 需在 0..1")
        sets.append("quality=%s")
        args.append(q)
    if importance is not None:
        imp = int(importance)
        if not (1 <= imp <= 5):
            raise ValueError("importance 需在 1..5")
        sets.append("importance=%s")
        args.append(imp)
    if supersedes_id is not None:
        sets.append("supersedes_id=%s")
        args.append(str(supersedes_id or ""))
    ex = exec_fn or _exec
    oe = one_fn or _one
    n = ex(f"update mem.ctx_item set {', '.join(sets)} where user_id=%s and id=%s", (*args, uid, iid))
    row = oe("select * from mem.ctx_item where user_id=%s and id=%s", (uid, iid))
    if not row:
        raise ValueError("上下文块不存在")
    out = {"ok": True, "item": _row_to_item(row)}
    if not n:
        out["unchanged"] = True
    return out


def load_items_for_scope(user_id: str | None = None, *, post_id: str = "",
                         crew_id: str = "", task_id: str = "", goal_id: str = "",
                         query: str = "", budget_tokens: int = 0,
                         limit: int = 100) -> dict[str, Any]:
    """按 scope 收集 active/pinned 块并按预算选最高值（表未迁移时返回空，不阻断）。"""
    uid = user_id or DEFAULT_USER
    scopes: list[tuple[str, str]] = []
    if post_id:
        scopes.append(("post", str(post_id)))
    if crew_id:
        scopes.append(("crew", str(crew_id)))
    if task_id:
        scopes.append(("task", str(task_id)))
    if goal_id:
        scopes.append(("goal", str(goal_id)))
    if not scopes:
        return {"ok": True, "selected": [], "omitted": [], "used_tokens": 0, "error": ""}
    try:
        conds = []
        args: list[Any] = [uid]
        for sk, sid in scopes:
            conds.append("(scope_kind=%s and scope_id=%s)")
            args.extend([sk, sid])
        rows = _rows(
            "select * from mem.ctx_item where user_id=%s and status in ('active','pinned') and ("
            + " or ".join(conds) + ") order by case status when 'pinned' then 0 else 1 end, "
            "importance desc, updated_at desc limit %s", (*args, max(1, min(int(limit or 100), 300))))
        items = [_row_to_item(r) for r in rows]
        sel = select_items(items, budget_tokens, query=query)
        return {"ok": True, "selected": sel["selected"], "omitted": sel["omitted"],
                "used_tokens": sel["used_tokens"], "candidate_count": sel["candidate_count"], "error": ""}
    except Exception as exc:  # noqa: BLE001
        log.debug("load_items_for_scope skipped: %s", type(exc).__name__)
        return {"ok": False, "selected": [], "omitted": [], "used_tokens": 0,
                "candidate_count": 0, "error": str(exc)[:200]}


# ── 服务端 LLM 压缩（可选；失败回退确定性）──────────────────────────────────

def default_llm_call(user_id: str | None, system: str, user: str, *,
                     model_chain: list[dict[str, Any]] | None = None,
                     max_tokens: int = 2000, timeout: float = 120.0) -> tuple[str, dict[str, Any]]:
    """用 model_router 的统一链调用摘要模型（不打印密钥）。"""
    from . import model_router
    chain = list(model_chain or [])
    if not chain:
        mr = model_router.resolve_chain(user_id or DEFAULT_USER)
        if not mr.get("ok"):
            raise RuntimeError(mr.get("error") or "无可用模型")
        chain = mr.get("chain") or []
    if not chain:
        raise RuntimeError("模型路由链为空")
    res = model_router.complete_chain(chain, system, user, max_tokens=max_tokens,
                                      timeout=timeout, temperature=0.2)
    content = str(res.get("content") or "")
    if not content.strip():
        raise RuntimeError("摘要模型空输出")
    return content, res


# ── HTTP 路由 ────────────────────────────────────────────────────────────────

def _uid(request: Request) -> str:
    state = getattr(request, "state", None)
    user = getattr(state, "user", None) if state is not None else None
    if isinstance(user, dict):
        user = user.get("user_id") or user.get("id")
    return str(user or DEFAULT_USER)


def _err(msg: str, code: int = 400) -> JSONResponse:
    return JSONResponse({"ok": False, "error": msg}, status_code=code)


def register_context(mcp) -> None:
    """注册 /console/api/context/* 路由（ConsoleAuthMiddleware 统一鉴权）。"""

    def context_overview_route(request: Request) -> JSONResponse:
        qp = request.query_params
        try:
            lim = int(qp.get("limit", "50"))
        except ValueError:
            lim = 50
        try:
            out = context_overview(
                _uid(request), surface=str(qp.get("surface", "")),
                session_id=str(qp.get("session_id", "")),
                goal_id=str(qp.get("goal_id", "")), task_id=str(qp.get("task_id", "")),
                post_id=str(qp.get("post_id", "")), crew_id=str(qp.get("crew_id", "")),
                limit=lim,
            )
            return JSONResponse(out)
        except Exception as exc:  # noqa: BLE001
            log.warning("context overview failed: %s", type(exc).__name__)
            return _err("查询上下文总览失败（请确认已执行 ctx_item/ctx_snapshot 迁移）", 503)

    def context_snapshots_route(request: Request) -> JSONResponse:
        qp = request.query_params
        try:
            lim = int(qp.get("limit", "50"))
        except ValueError:
            lim = 50
        try:
            return JSONResponse(list_snapshots(
                _uid(request), surface=str(qp.get("surface", "")),
                session_id=str(qp.get("session_id", "")),
                goal_id=str(qp.get("goal_id", "")), task_id=str(qp.get("task_id", "")),
                post_id=str(qp.get("post_id", "")), crew_id=str(qp.get("crew_id", "")),
                limit=lim,
            ))
        except Exception as exc:  # noqa: BLE001
            log.warning("context snapshots failed: %s", type(exc).__name__)
            return _err("查询上下文快照失败", 503)

    def context_checkpoint_route(request: Request) -> JSONResponse:
        qp = request.query_params
        try:
            cp = get_latest_checkpoint(
                _uid(request), surface=str(qp.get("surface", "")),
                session_id=str(qp.get("session_id", "")),
                goal_id=str(qp.get("goal_id", "")), task_id=str(qp.get("task_id", "")),
                post_id=str(qp.get("post_id", "")), crew_id=str(qp.get("crew_id", "")),
            )
            return JSONResponse({"ok": True, "found": bool(cp), "checkpoint": cp,
                                 "summary_text": (cp or {}).get("summary_text", ""),
                                 "summary": (cp or {}).get("summary", {})})
        except Exception as exc:  # noqa: BLE001
            log.warning("context checkpoint failed: %s", type(exc).__name__)
            return _err("查询上下文检查点失败（请确认已执行 ctx_snapshot 迁移）", 503)

    def context_items_route(request: Request) -> JSONResponse:
        qp = request.query_params
        try:
            lim = int(qp.get("limit", "50"))
        except ValueError:
            lim = 50
        try:
            return JSONResponse(list_items(
                _uid(request), scope_kind=str(qp.get("scope_kind", "")),
                scope_id=str(qp.get("scope_id", "")), ctx_type=str(qp.get("ctx_type", "")),
                status=str(qp.get("status", "")), q=str(qp.get("q", "")), limit=lim,
            ))
        except Exception as exc:  # noqa: BLE001
            log.warning("context items list failed: %s", type(exc).__name__)
            return _err("查询上下文块失败", 503)

    async def context_item_create(request: Request) -> JSONResponse:
        body = await request.json()
        if not isinstance(body, dict):
            return _err("请求体必须是 JSON 对象")
        try:
            return JSONResponse(create_item(
                _uid(request), scope_kind=str(body.get("scope_kind", "global")),
                scope_id=str(body.get("scope_id", "")),
                ctx_type=str(body.get("ctx_type", "uncategorized")),
                title=str(body.get("title", "")), body=str(body.get("body", "")),
                ref_path=str(body.get("ref_path", "")),
                tokens_est=int(body.get("tokens_est") or 0),
                stability=str(body.get("stability", "dynamic")),
                ctx_source=str(body.get("ctx_source", "manual")),
                source_refs=body.get("source_refs"), tags=body.get("tags"),
                quality=float(body.get("quality", 0.5)),
                importance=int(body.get("importance", 3)),
                status=str(body.get("status", "candidate")),
                expires_at=body.get("expires_at"), supersedes_id=str(body.get("supersedes_id", "")),
                reviewed_by=str(body.get("reviewed_by", "")),
                review_note=str(body.get("review_note", "")),
            ))
        except ValueError as exc:
            return _err(str(exc), 400)
        except Exception as exc:  # noqa: BLE001
            log.warning("context item create failed: %s", type(exc).__name__)
            return _err("写入上下文块失败（请确认已执行 ctx_item 迁移）", 503)

    async def context_item_review(request: Request) -> JSONResponse:
        body = await request.json()
        if not isinstance(body, dict):
            return _err("请求体必须是 JSON 对象")
        try:
            q = body.get("quality")
            imp = body.get("importance")
            return JSONResponse(review_item(
                _uid(request), str(body.get("id", "")),
                status=body.get("status"), quality=float(q) if q not in (None, "") else None,
                importance=int(imp) if imp not in (None, "") else None,
                reviewed_by=str(body.get("reviewed_by", "")),
                review_note=str(body.get("review_note", "")),
                supersedes_id=body.get("supersedes_id"),
            ))
        except ValueError as exc:
            return _err(str(exc), 400)
        except Exception as exc:  # noqa: BLE001
            log.warning("context item review failed: %s", type(exc).__name__)
            return _err("复核上下文块失败", 503)

    async def context_snapshot_create(request: Request) -> JSONResponse:
        body = await request.json()
        if not isinstance(body, dict):
            return _err("请求体必须是 JSON 对象")
        # 未显式传 summary 时，允许直接用 summary_text 概括（runner 回写滚动摘要）
        summary = body.get("summary")
        summary_text = str(body.get("summary_text", ""))
        if summary is None and summary_text.strip():
            summary = {"raw": summary_text.strip()}
        try:
            snap = record_snapshot(
                _uid(request), surface=str(body.get("surface", "other")),
                session_id=str(body.get("session_id", "")),
                goal_id=str(body.get("goal_id", "")), task_id=str(body.get("task_id", "")),
                post_id=str(body.get("post_id", "")), crew_id=str(body.get("crew_id", "")),
                room_id=str(body.get("room_id", "")), ai_id=str(body.get("ai_id", "")),
                model_id=str(body.get("model_id", "")), model_pk=str(body.get("model_pk", "")),
                vendor=str(body.get("vendor", "")),
                checkpoint_seq=int(body.get("checkpoint_seq") or 0),
                covers_from_seq=body.get("covers_from_seq"),
                covers_to_seq=body.get("covers_to_seq"),
                summary=summary, summary_text=summary_text,
                summary_source=str(body.get("summary_source", "manual")),
                prompt_prefix_hash=str(body.get("prompt_prefix_hash", "")),
                categories=body.get("categories"), tokens=body.get("tokens"),
                window_tokens=int(body.get("window_tokens") or 0),
                budget_tokens=int(body.get("budget_tokens") or 0),
                usage_pct=body.get("usage_pct"), cache_hit_pct=body.get("cache_hit_pct"),
                trigger=str(body.get("trigger", "manual")),
                idempotent=bool(body.get("idempotent", True)),
            )
            return JSONResponse({"ok": True, "snapshot": snap})
        except ValueError as exc:
            return _err(str(exc), 400)
        except Exception as exc:  # noqa: BLE001
            log.warning("context snapshot create failed: %s", type(exc).__name__)
            return _err("写入上下文快照失败（请确认已执行 ctx_snapshot 迁移）", 503)

    async def context_compact(request: Request) -> JSONResponse:
        body = await request.json()
        if not isinstance(body, dict):
            return _err("请求体必须是 JSON 对象")
        uid = _uid(request)
        surface = str(body.get("surface", "other")).strip().lower() or "other"
        history = body.get("messages") or body.get("history") or []
        if not isinstance(history, list):
            return _err("messages/history 必须是数组")
        try:
            win = int(body.get("window_tokens") or 0)
            budget = int(body.get("budget_tokens") or 0)
            krt = body.get("keep_recent_tokens")
            krt_i = int(krt) if krt not in (None, "") else None
        except (TypeError, ValueError):
            return _err("window_tokens/budget_tokens/keep_recent_tokens 必须是整数")
        existing = body.get("existing_summary")
        if existing in (None, ""):
            try:
                cp = get_latest_checkpoint(uid, surface=surface,
                                           session_id=str(body.get("session_id", "")),
                                           goal_id=str(body.get("goal_id", "")),
                                           task_id=str(body.get("task_id", "")))
                if cp:
                    existing = cp.get("summary_text") or cp.get("summary") or ""
            except Exception:  # noqa: BLE001
                existing = None
        use_llm = bool(body.get("llm") or body.get("use_llm"))
        llm_call = None
        if use_llm:
            chain = body.get("model_chain") if isinstance(body.get("model_chain"), list) else None

            def _call(system: str, user: str):
                return default_llm_call(uid, system, user, model_chain=chain)

            llm_call = _call
        trig = "overflow" if body.get("overflow") else (str(body.get("trigger") or "") or "manual")
        res = compact_messages(
            history, keep_recent_tokens=krt_i, existing_summary=existing,
            llm_call=llm_call, max_summary_chars=int(body.get("max_summary_chars") or DEFAULT_SUMMARY_MAX_CHARS),
            window_tokens=win, trigger=trig,
        )
        out: dict[str, Any] = {"ok": True, **res}
        if body.get("save", True):
            try:
                snap = record_snapshot(
                    uid, surface=surface,
                    session_id=str(body.get("session_id", "")),
                    goal_id=str(body.get("goal_id", "")), task_id=str(body.get("task_id", "")),
                    post_id=str(body.get("post_id", "")), crew_id=str(body.get("crew_id", "")),
                    room_id=str(body.get("room_id", "")), ai_id=str(body.get("ai_id", "")),
                    model_id=str(body.get("model_id", "")), model_pk=str(body.get("model_pk", "")),
                    vendor=str(body.get("vendor", "")),
                    checkpoint_seq=int(body.get("checkpoint_seq") or 0),
                    covers_from_seq=res.get("covers_from_seq"),
                    covers_to_seq=res.get("covers_to_seq"),
                    summary=res.get("summary"), summary_text=res.get("summary_text", ""),
                    summary_source=res.get("summary_source", "none"),
                    prompt_prefix_hash=str(body.get("prompt_prefix_hash", "")),
                    categories=body.get("categories"), tokens=body.get("tokens"),
                    window_tokens=win, budget_tokens=budget,
                    trigger=trig if trig in TRIGGERS else "manual",
                )
                out["snapshot"] = snap
                out["snapshot_id"] = snap.get("id", "")
            except Exception as exc:  # noqa: BLE001
                out["snapshot_error"] = f"快照写入失败：{type(exc).__name__}"
        return JSONResponse(out)

    mcp.custom_route("/console/api/context/overview", methods=["GET"])(context_overview_route)
    mcp.custom_route("/console/api/context/snapshots", methods=["GET"])(context_snapshots_route)
    mcp.custom_route("/console/api/context/checkpoint", methods=["GET"])(context_checkpoint_route)
    mcp.custom_route("/console/api/context/items", methods=["GET"])(context_items_route)
    mcp.custom_route("/console/api/context/items", methods=["POST"])(context_item_create)
    mcp.custom_route("/console/api/context/items/review", methods=["POST"])(context_item_review)
    mcp.custom_route("/console/api/context/snapshot", methods=["POST"])(context_snapshot_create)
    mcp.custom_route("/console/api/context/compact", methods=["POST"])(context_compact)
