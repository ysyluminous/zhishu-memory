"""R4 决策门统一（t-20261217-6e77aa）：免审批白名单 + 危险动作清单 + 统一拦截 + 留痕。

口径（卡内 steps/constraints）：
* 免审批（低危零打扰）：本机只读检索 / dev 副本目录写文件 / 记忆草稿类动作；
* 必批/危险（默认全拦）：删库清库、动线上容器与模型引擎、外发消息、提权、改红线与 AGENTS.md；
* 白名单宁小勿大；不在白名单的动作一律 require_approval，命中危险清单一律 deny；
* 每次拦截写 mem.approval_audit（不记正文，只记 tool/动作摘要/哈希）；
* 策略文件改动留版本：rules/approval_policy.json + audit/approval_policy_history.jsonl（append-only）。

对外只有三个入口：
* ``check``   纯函数判定（不写库），给执行器入口与测试用；
* ``enforce`` check + 落审计，返回 {ok, verdict, reason, policy_version}；
* ``defer_scan`` 非工作时段把 pending 问卡顺延到早间汇总（写 collab_event 留痕）。

本模块不引入第二套问卡/事件机制：留痕走 mem.collab_event（复用 collab._event），
顺延状态用 mem.ask.status='deferred'（pending_asks 本就含 deferred，早间天然可汇总）。
"""
from __future__ import annotations

import json
import logging
import re
from datetime import datetime, time as dtime
from pathlib import Path
from typing import Any

from .config import DATA_DIR, MEM_DSN
from .service import _conn

log = logging.getLogger("zhishu-memory.approval")

POLICY_PATH = DATA_DIR / "rules" / "approval_policy.json"
HISTORY_PATH = DATA_DIR / "audit" / "approval_policy_history.jsonl"

# ai-chat 本地只读工具（t-20261225-336772，winTool 侧自带路径/字节/条数/白名单/超时兜底）。
# 仅这 4 个纳入内置免审批基线；check() 仍先跑 dangerous_action_patterns → 命中即 deny，
# 所以 win_shell 的危险命令不会因白名单放行。
AI_CHAT_READONLY_TOOLS = ("win_list_dir", "win_read_file",
                          "win_list_processes", "win_shell")

# 2026-12-25 R2（t-20261225-018c81 验收）：危险 shell 命令词先判 deny；
# 只认独立 token（前后为空白/引号/括号等），不误伤 dir/type/echo、也不误伤路径里的 move/rm 目录名。
SHELL_DANGER_PATTERN = (
    r"(?<![^\s\"'\[,])(?:del|erase|rd|rmdir|format|shutdown|taskkill|"
    r"reg\s+delete|sc\s+delete|rm|mv|move)(?![^\s\"'\]\},])"
)
# 旧策略文件的 dangerous_action_patterns 也是整表替换；这段作为安全基线并入，避免旧文件漏掉。
BASELINE_DANGEROUS_PATTERNS = (SHELL_DANGER_PATTERN,)

# 默认策略：白名单只放「本机只读检索 / dev 副本目录写文件 / 记忆草稿」这类低危动作。
DEFAULT_POLICY: dict[str, Any] = {
    "version": "1.0",
    "working_hours": {"start": 8, "end": 22, "tz": "local"},
    # 完全免审批的工具名（对应 agent_pipeline.TOOL_WHITELIST 的子集）。
    # wintool_cmd：winTool 长任务步骤的抽象工具名（低危自定义命令；危险命令仍由下方清单拦）。
    # AI_CHAT_READONLY_TOOLS：ai-chat 本地只读工具（t-20261225-336772）；危险动作仍先判 deny。
    "allow_tools": ["read_source", "link_graph", "obs_act", "verify_citation",
                    "request_review", "wintool_cmd", *AI_CHAT_READONLY_TOOLS],
    # 受限写：限定可写路径前缀（dev 副本目录），命中前缀才免审批，否则转人工。
    "scoped_write_tools": {
        "write_extract": {"allow_path_prefixes": ["data/dev/", "D:/dev/", "/app/data/dev/"]},
    },
    # 危险动作正则（动作文本/命令）：命中即 deny（默认全拦）。
    "dangerous_action_patterns": [
        r"(drop|truncate)\s+(table|database|schema)",
        r"delete\s+from\s+[\w.]+",
        r"docker\s+(restart|stop|kill|rm|down)",
        r"\b(restart|stop)\b[^\n]{0,40}(container|容器|engine|引擎|模型服务)",
        r"(webhook|slack|telegram|企业微信|邮件外发|外发消息|send_message)",
        r"\bsudo\b|\b提权\b|\badministrator\b",
        r"(红线|redline|AGENTS\.md|\.cursorrules)",
        SHELL_DANGER_PATTERN,
    ],
    "deny_message": "命中危险动作清单，默认全拦；如确需执行请走人工接管并线下拍板",
}

ALLOW = "allow"
REQUIRE = "require_approval"
DENY = "deny"


def _deep_merge(base: dict, over: dict) -> dict:
    out = dict(base)
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def load_policy() -> dict[str, Any]:
    """文件优先（面板/仓库 rules/approval_policy.json），缺文件用内置默认。绝不静默用别的版本。"""
    p = dict(DEFAULT_POLICY)
    try:
        if POLICY_PATH.exists():
            raw = json.loads(POLICY_PATH.read_text(encoding="utf-8-sig"))
            if isinstance(raw, dict):
                p = _deep_merge(DEFAULT_POLICY, raw)
    except Exception:  # noqa: BLE001
        log.exception("approval_policy 读取失败，回落内置默认")
    # 旧版策略文件的 allow_tools 是整表替换；内置基线兜底这 4 个只读工具，
    # 避免线上旧 approval_policy.json 未增列时静默挡回 ai-chat 工具回环。
    allowed = list(p.get("allow_tools") or [])
    for name in AI_CHAT_READONLY_TOOLS:
        if name not in allowed:
            allowed.append(name)
    p["allow_tools"] = allowed
    # 同理：旧策略文件的 dangerous_action_patterns 整表覆盖会漏掉危险 shell 命令词，
    # 安全基线必须并回（危险动作只增不减）。
    patterns = list(p.get("dangerous_action_patterns") or [])
    for pat in BASELINE_DANGEROUS_PATTERNS:
        if pat not in patterns:
            patterns.append(pat)
    p["dangerous_action_patterns"] = patterns
    return p


def policy_version(policy: dict | None = None) -> str:
    p = policy or load_policy()
    return str(p.get("version") or "?")


def record_change(old: dict | None, new: dict, actor: str = "", note: str = "") -> None:
    """策略文件改动留版本（append-only）。写失败只告警，不阻塞策略本身。"""
    rec = {
        "ts": datetime.now().isoformat(timespec="seconds"),
        "actor": actor,
        "note": note[:300],
        "old_version": str((old or {}).get("version") or ""),
        "new": new,
    }
    try:
        HISTORY_PATH.parent.mkdir(parents=True, exist_ok=True)
        with HISTORY_PATH.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:  # noqa: BLE001
        log.exception("approval_policy 历史写入失败")


# ── 判定 ────────────────────────────────────────────────────────────────────

def is_working_hours(now: datetime | None = None, policy: dict | None = None) -> bool:
    p = policy or load_policy()
    wh = p.get("working_hours") or {}
    try:
        start = int(wh.get("start", 8))
        end = int(wh.get("end", 22))
    except (TypeError, ValueError):
        start, end = 8, 22
    t = (now or datetime.now()).time()
    s, e = dtime(start, 0), dtime(end, 0)
    if start <= end:
        return s <= t < e
    return t >= s or t < e  # 跨午夜班次


def _match_danger(text: str, patterns: list[str]) -> str:
    t = (text or "").strip()
    if not t:
        return ""
    for pat in patterns or []:
        if re.search(pat, t, re.IGNORECASE):
            return pat
    return ""


def _flat_text(obj) -> str:
    r"""把 params 递归摊平成「键 值」空格串，供危险清单做全文匹配。

    不摊平会漏判：params={"command":["docker","restart","pg"]} 序列化后是
    `"docker", "restart"`（带引号逗号），`docker\s+restart` 匹配不上。
    """
    out: list[str] = []

    def walk(o):
        if isinstance(o, dict):
            for k, v in o.items():
                out.append(str(k))
                walk(v)
        elif isinstance(o, (list, tuple, set)):
            for v in o:
                walk(v)
        elif o is not None:
            out.append(str(o))

    walk(obj)
    return " ".join(out)


def check(tool: str = "", params: dict | None = None, action: str = "",
          policy: dict | None = None) -> tuple[str, str]:
    """判定：返回 (verdict, reason)。verdict ∈ allow / require_approval / deny。

    顺序：危险清单先拦（默认全拦）→ 白名单放行 → 受限写按路径前缀 → 其余转人工。
    """
    p = policy or load_policy()
    b = params if isinstance(params, dict) else {}
    act = (action or "").strip()
    text = f"{act} {_flat_text(b)}".strip()

    hit = _match_danger(text, p.get("dangerous_action_patterns") or [])
    if hit:
        return DENY, f"命中危险动作清单（{hit}）：{p.get('deny_message')}"

    tl = (tool or "").strip()
    if not tl:
        # 没有工具名的自由动作：不拦死，转人工（策略宁小勿大）。
        return REQUIRE, "未登记工具名，默认转人工确认"

    allow = set(p.get("allow_tools") or [])
    if tl in allow:
        return ALLOW, "免审批白名单"

    scoped = p.get("scoped_write_tools") or {}
    rule = scoped.get(tl)
    if isinstance(rule, dict):
        prefixes = [str(x).lower() for x in (rule.get("allow_path_prefixes") or [])]
        target = str(b.get("path") or b.get("dir") or b.get("to") or "").replace("\\", "/").lower()
        if target and any(target.startswith(x.replace("\\", "/")) for x in prefixes):
            return ALLOW, "受限写：命中 dev 副本目录前缀"
        return REQUIRE, "受限写：目标不在 dev 副本目录白名单内"

    return REQUIRE, f"工具 {tl} 不在免审批白名单，转人工确认"


def _audit(uid: str, actor: str, tool: str, action: str, verdict: str, reason: str,
           version: str, payload: dict | None = None,
           run_id: str = "", seq: int = 0) -> str:
    """写一行拦截审计，返回 audit id（写失败返回 ''，不阻塞判定）。

    t-20261218-01d6b2 起带 run_id/seq：审计可按 run 串进运行时间线；
    非 step 场景保持默认空值，历史行为不变。
    """
    try:
        import hashlib
        blob = json.dumps(payload or {}, ensure_ascii=False, sort_keys=True).encode()
        digest = hashlib.sha256(blob).hexdigest()[:16]
    except Exception:  # noqa: BLE001
        digest = ""
    try:
        with _conn(MEM_DSN) as c:
            with c.cursor() as cur:
                cur.execute(
                    """insert into mem.approval_audit
                         (user_id, actor, tool, action, verdict, reason, policy_version,
                          payload_hash, run_id, seq)
                       values (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) returning id""",
                    (uid, actor[:80], tool[:80], action[:200], verdict, reason[:300],
                     version, digest, str(run_id or "")[:80], max(0, int(seq or 0))),
                )
                aid = str(cur.fetchone()[0])
            c.commit()
            return aid
    except Exception:  # noqa: BLE001
        log.exception("approval_audit 写入失败（不阻塞判定）")
        return ""


def enforce(user_id: str, actor: str, tool: str = "", params: dict | None = None,
            action: str = "", write_audit: bool = True,
            run_id: str = "", seq: int = 0) -> dict[str, Any]:
    """判定 + 落审计。ok=True 表示放行（allow），False 表示需拦（deny/require）。

    run_id/seq 仅随审计落库（t-20261218-01d6b2），不影响判定本身。
    """
    p = load_policy()
    verdict, reason = check(tool, params, action, p)
    ok = verdict == ALLOW
    audit_id = ""
    if write_audit and verdict != ALLOW:
        audit_id = _audit(user_id or "owner", actor, tool, action, verdict, reason,
                          policy_version(p), params, run_id=run_id, seq=seq)
    return {"ok": ok, "verdict": verdict, "reason": reason,
            "policy_version": policy_version(p), "tool": tool, "audit_id": audit_id}


# ── 超时顺延（非工作时段 → 早间汇总）─────────────────────────────────────────

def defer_scan(user_id: str = "", now: datetime | None = None) -> dict[str, Any]:
    """非工作时段：把仍处 pending 的问卡顺延为 deferred（可逆，早间汇总天然可见）。

    每次调用写 collab_event 留痕；重复调用幂等（只处理 status='pending'）。
    """
    uid = user_id or "owner"
    working = is_working_hours(now)
    if working:
        return {"ok": True, "working_hours": True, "deferred": [], "count": 0}
    rows = _query(
        "select id,ask_key,title,priority from mem.ask "
        "where user_id=%s and status='pending' order by priority desc, created_at limit 100",
        (uid,),
    )
    out: list[dict[str, Any]] = []
    for r in rows:
        n = _exec(
            "update mem.ask set status='deferred',updated_at=now() "
            "where user_id=%s and id=%s and status='pending'", (uid, r["id"]))
        if n:
            out.append({"id": r["id"], "ask_key": r["ask_key"], "title": str(r.get("title") or "")[:120]})
    if out:
        try:
            from . import collab
            collab._event("ask_deferred", from_ai="loop-kernel", task_id="",
                          payload={"count": len(out), "reason": "非工作时段顺延至早间汇总",
                                   "ask_ids": [x["id"] for x in out]}, user_id=uid)
        except Exception:  # noqa: BLE001
            log.exception("ask_deferred 事件写入失败")
    return {"ok": True, "working_hours": False, "deferred": out, "count": len(out)}


def deferred_summary(user_id: str = "", limit: int = 50) -> list[dict[str, Any]]:
    """早间可汇总的顺延清单（含已答/未答）。"""
    uid = user_id or "owner"
    return _query(
        "select id,ask_key,title,status,priority,created_at::text as created_at "
        "from mem.ask where user_id=%s and status in ('deferred','pending') "
        "order by priority desc, created_at limit %s", (uid, max(1, min(int(limit), 100))))


def restore_deferred(user_id: str = "") -> dict[str, Any]:
    """早间（工作时段开始）把昨晚顺延的问卡回置 pending，让它们重新进入触达面。

    只动状态位、可逆；每次调用写 collab_event 留痕（无则不写）。幂等。
    """
    uid = user_id or "owner"
    rows = _query(
        "select id from mem.ask where user_id=%s and status='deferred' "
        "order by priority desc, created_at limit 100", (uid,))
    ids = [r["id"] for r in rows]
    out: list[str] = []
    for rid in ids:
        n = _exec("update mem.ask set status='pending',updated_at=now() "
                  "where user_id=%s and id=%s and status='deferred'", (uid, rid))
        if n:
            out.append(rid)
    if out:
        try:
            from . import collab
            collab._event("ask_restored", from_ai="loop-kernel", task_id="",
                          payload={"count": len(out), "reason": "早间回置待拍板",
                                   "ask_ids": out}, user_id=uid)
        except Exception:  # noqa: BLE001
            log.exception("ask_restored 事件写入失败")
    return {"ok": True, "restored": out, "count": len(out)}


# ── 小工具（避开顶层循环依赖：task_board 已足够，这里只用 service._conn）──────
def _query(sql: str, params: tuple) -> list[dict[str, Any]]:
    from .task_board import _rows
    return _rows(sql, params)


def _exec(sql: str, params: tuple) -> int:
    from .task_board import _exec as ex
    return ex(sql, params)


def audit_list(user_id: str = "", limit: int = 50) -> list[dict[str, Any]]:
    uid = user_id or "owner"
    return _query(
        "select id,ts,actor,tool,action,verdict,reason,policy_version "
        "from mem.approval_audit where user_id=%s order by id desc limit %s",
        (uid, max(1, min(int(limit), 200))))
