"""团队群聊引擎（Manager-Workers · 语义理解版，2026-12-20）。

目标（对齐 AgentTeams 的群聊形态，落地在 zhishu-memory 服务端）：
    群里发一句话 → Manager（阿统）语义判定意图
      ├─ chat：自然答复，仍写进消息流
      └─ task：LLM 生成任务卡交底 → 自动拆 DAG 子卡 → 派单给带岗位记忆的 AI
            → 各 AI 执行时注入自己的记忆（post.rules_refs / context_pack /
               handover_doc + 库内 doc 正文）→ 交付物回写事件流与锚点。

复用而非重造：collab.task_create / dispatch / claim / progress / finish /
rel_link（depends-on）/ role_preflight_block，service.doc_get，llm_config。
状态机口径完全沿用 collab_task（pending→dispatched→claimed→running→done）。

路由用 mcp.custom_route（同 collab.py），/console/api/* 由 ConsoleAuthMiddleware
统一鉴权；owner x-api-key 与登录会话等价（console_auth.api_key_owner，已上线）。
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.request import Request as UrlRequest, urlopen

from starlette.requests import Request

from . import context_engine, context_p1, goals, llm_config, model_router, team_crew, team_ws
from .config import DEFAULT_USER, MEM_DSN
from .console import _conn, _one, _rows
from .json_out import SafeJSONResponse as JSONResponse
from .task_board import _exec

log = logging.getLogger("zhishu-memory.team_engine")

TZ = timezone(timedelta(hours=8))

MANAGER_NAME = "阿统"
DEFAULT_ROOM = "team-default"

# ── LLM ────────────────────────────────────────────────────────────────────

def _endpoint() -> llm_config.Endpoint | None:
    try:
        return llm_config.get_endpoint()
    except Exception:  # noqa: BLE001 —— 配置缺失不能拖垮群聊
        log.exception("get_endpoint failed")
        return None


def _chat(system: str, user: str, max_tokens: int = 2400,
          timeout: float = 180.0, model_chain: list[dict[str, Any]] | None = None,
          return_meta: bool = False):
    """OpenAI 兼容补全。

    model_chain 非空时走统一 ModelRouter（多供应商 + 失败降级），return_meta=True
    返回 (content, meta)（实际命中的 model/vendor/fallback_from 供 task_run_log 记账）。
    未传 model_chain 保持旧行为（默认端点，供旧调用与离线测试兼容）。
    """
    if model_chain:
        res = model_router.complete_chain(model_chain, system, user,
                                          max_tokens=max_tokens, timeout=timeout)
        return (res.get("content", ""), res) if return_meta else res.get("content", "")
    ep = _endpoint()
    if not ep or not ep.configured:
        raise RuntimeError("未配置 LLM 端点（llm_vendor/环境变量/registry 均无默认）")
    base = str(ep.base or "").rstrip("/")
    headers = {"Content-Type": "application/json"}
    if ep.key:
        headers["Authorization"] = f"Bearer {ep.key}"
    budgets = [max(800, int(max_tokens)), min(int(max_tokens) * 2, 16000)]
    last = ""
    seen: set[int] = set()
    for budget in budgets:
        if budget in seen:
            continue
        seen.add(budget)
        payload = {
            "model": ep.model,
            "messages": [{"role": "system", "content": system},
                         {"role": "user", "content": user}],
            "max_tokens": budget,
            "reasoning_effort": "low",
        }
        req = UrlRequest(f"{base}/chat/completions",
                         data=json.dumps(payload).encode("utf-8"),
                         headers=headers, method="POST")
        try:
            with urlopen(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except Exception as exc:  # noqa: BLE001
            last = f"请求失败：{exc}"
            continue
        try:
            content = str(data["choices"][0]["message"]["content"] or "")
        except Exception:  # noqa: BLE001
            last = f"响应结构异常：{str(data)[:200]}"
            continue
        if content.strip():
            if return_meta:
                return content, {"model": ep.model, "model_pk": "",
                                 "vendor_key": "", "fallback_from": None}
            return content
        usage = data.get("usage") or {}
        last = (f"空正文（budget={budget} finish="
                f"{data['choices'][0].get('finish_reason')} usage={usage}）")
    raise RuntimeError(last or "LLM 无输出")


def _pick_json(text: str) -> dict[str, Any] | None:
    """从模型输出里抽第一个 JSON 对象（容忍 ```json 围栏与前后废话）。"""
    if not text:
        return None
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        return None
    try:
        obj = json.loads(m.group(0))
        return obj if isinstance(obj, dict) else None
    except Exception:  # noqa: BLE001
        return None


def _pick_array(text: str) -> list[Any] | None:
    """从模型输出里抽 JSON 数组（计划类契约是数组，与 [_pick_json] 分开）。

    顺序：先整串直接 parse（```json 围栏也能被 strip 掉的情况），失败再正则
    抓最大的 [ ... ] 块 parse；都失败返回 None。
    """
    if not text:
        return None
    candidates = [text.strip()]
    m = re.search(r"\[.*\]", text, re.S)
    if m:
        candidates.append(m.group(0))
    for cand in candidates:
        try:
            arr = json.loads(cand)
            return arr if isinstance(arr, list) else None
        except Exception:  # noqa: BLE001
            continue
    return None


def available() -> bool:
    return bool(_endpoint() and _endpoint().configured)  # type: ignore[union-attr]


# ── 房间 / 成员 / 消息 ─────────────────────────────────────────────────────

def room_get(user_id: str, room_id: str = DEFAULT_ROOM) -> dict[str, Any]:
    rid = (room_id or "").strip() or DEFAULT_ROOM
    row = _one("select * from mem.team_room where user_id=%s and id=%s", (user_id, rid))
    if not row:
        _exec("insert into mem.team_room (id, user_id, title, kind) values (%s,%s,%s,'team') "
              "on conflict (id) do nothing", (rid, user_id, "团队群聊"))
        row = _one("select * from mem.team_room where user_id=%s and id=%s", (user_id, rid))
    return dict(row or {"id": rid, "title": "团队群聊"})


def _member_sync(room_id: str, user_id: str) -> None:
    """把启用的 AI 花名册同步进成员表（岗位=记忆绑定，显示名取 roster）。"""
    rows = _rows("select id, name, meta from mem.ai_roster where user_id=%s and enabled "
                 "order by preferred_order, id", (user_id,))
    for r in rows:
        aid = str(r["id"])
        name = str(r.get("name") or aid)
        post_id = str((r.get("meta") or {}).get("migrated_to") or "") if isinstance(r.get("meta"), dict) else ""
        post_id = post_id if post_id.startswith("post:") else ""
        _exec("""insert into mem.team_member (room_id, user_id, ai_id, post_id, name, role)
                 values (%s,%s,%s,%s,%s,'worker')
                 on conflict (room_id, ai_id) where ai_id <> ''
                 do update set name=excluded.name, post_id=excluded.post_id""",
              (room_id, user_id, aid, post_id, name))


def member_list(room_id: str, user_id: str) -> dict[str, Any]:
    rows = _rows("select ai_id, post_id, name, role from mem.team_member "
                 "where user_id=%s and room_id=%s order by role desc, joined_at",
                 (user_id, room_id))
    out = [{"ai_id": "", "post_id": "", "name": "我", "role": "human"}]
    out += [{"ai_id": str(r["ai_id"] or ""), "post_id": str(r["post_id"] or ""),
             "name": str(r["name"] or ""), "role": str(r["role"] or "worker")}
            for r in rows]
    return {"ok": True, "room_id": room_id, "members": out}


def message_insert(room_id: str, user_id: str, sender: str, kind: str,
                   body: str, task_id: str = "") -> dict[str, Any]:
    with _conn(MEM_DSN) as c:
        with c.cursor() as cur:
            cur.execute(
                """insert into mem.team_message (room_id, user_id, sender, sender_kind, body, task_id)
                   values (%s,%s,%s,%s,%s,%s) returning id, ts""",
                (room_id, user_id, sender[:60], kind, body, task_id),
            )
            row = cur.fetchone()
    _exec("update mem.team_room set updated_at=now() where user_id=%s and id=%s",
          (user_id, room_id))
    out = {"id": int(row[0]), "ts": row[1].isoformat() if row[1] else ""}
    # WS 广播收口在此：human/AI/system 所有写入都经过 message_insert。
    try:
        team_ws.broadcast_message(room_id, {
            "id": out["id"], "sender": sender[:60], "kind": kind,
            "body": body, "task_id": task_id, "ts": out["ts"]})
    except Exception:  # noqa: BLE001 —— 广播失败不许拖垮落库
        log.exception("team ws broadcast failed room=%s", room_id)
    return out


def message_list(room_id: str, user_id: str, after_id: int = 0,
                 limit: int = 50) -> dict[str, Any]:
    lim = max(1, min(int(limit), 200))
    rows = _rows(
        """select id, sender, sender_kind, body, task_id, ts
             from mem.team_message
            where user_id=%s and room_id=%s and id > %s
            order by id desc limit %s""",
        (user_id, room_id, int(after_id or 0), lim))
    msgs = [{"id": int(r["id"]), "sender": str(r["sender"]), "kind": str(r["sender_kind"]),
             "body": str(r["body"]), "task_id": str(r["task_id"] or ""),
             "ts": r["ts"].isoformat() if r["ts"] else ""} for r in rows]
    msgs.reverse()
    return {"ok": True, "room_id": room_id, "messages": msgs,
            "next_after": msgs[-1]["id"] if msgs else int(after_id or 0)}


def _recent(room_id: str, user_id: str, limit: int = 10) -> list[str]:
    rows = _rows("select sender, body from mem.team_message where user_id=%s and room_id=%s "
                 "order by id desc limit %s", (user_id, room_id, limit))
    return [f"{r['sender']}: {r['body']}" for r in reversed(rows)]


# ── 群聊查询（确定性 SQL，不走 LLM；t-20261221-46c5a7）──────────────────────
#
# 起因：手机群聊问「查询 mem 任务卡」，Manager 只能凭近期对话猜卡号。
# 口径：命中查询词 → 直接查库并如实回复；绝不使用 LLM 推测 id/名单。

_QUERY_HINT = re.compile(r"(查询|查一下|查看|列出|列一下|清单|有哪些|多少张|列表|进度)")
_QUERY_TASKISH = re.compile(
    r"(创建|新建|生成|写一[个份]|做一[个份]|执行|运行|部署|修复|改一|安排|派发)")
_QUERY_NOT_OURS = re.compile(r"(文档|资料|报告|网页|搜索|检索)")
_QUERY_TARGETS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("goals", re.compile(r"(目标|goal)", re.I)),
    ("member", re.compile(r"(成员|员工|花名册|名单|同事)")),
    ("post", re.compile(r"(岗位|职能|角色)")),
    ("cards", re.compile(r"(任务卡|卡片|卡\b|task)", re.I)),
)


def parse_query_intent(body: str) -> str:
    """判断是否走结构化查询：返回 target(cards/post/member) 或 ''（不查）。"""
    text = (body or "").strip()
    if not text or not _QUERY_HINT.search(text):
        return ""
    # 明显是干活而非查询的，交回原 task/chat 通道
    if _QUERY_TASKISH.search(text):
        return ""
    # 查文档/搜索类不是本分支目标；若同时提到卡/岗位/成员则仍按查询处理
    if _QUERY_NOT_OURS.search(text) and not any(p.search(text) for _, p in _QUERY_TARGETS):
        return ""
    for target, pat in _QUERY_TARGETS:
        if pat.search(text):
            return target
    return "cards"  # 只说「查一下」没说对象时默认任务卡


def _ts(v: Any) -> str:
    return v.isoformat() if hasattr(v, "isoformat") else str(v or "")


def _roster_names(user_id: str) -> dict[str, str]:
    rows = _rows("select id, name from mem.ai_roster where user_id=%s", (user_id,))
    return {str(r["id"]): str(r.get("name") or r["id"]) for r in rows}


def _post_names(user_id: str) -> dict[str, str]:
    rows = _rows("select id, name from mem.post where user_id=%s", (user_id,))
    return {str(r["id"]): str(r.get("name") or r["id"]) for r in rows}


def team_query(user_id: str, q: str, limit: int = 20) -> dict[str, Any]:
    """查询任务卡 / 岗位 / 成员。全部走确定性 SQL，返回精简结构供群聊渲染。"""
    target = parse_query_intent(q) or "cards"
    lim = max(1, min(int(limit), 50))
    if target == "goals":
        # 目标查询：去掉查询/对象词后按关键词查；去掉为空则列全部
        kw = re.sub(r"(查询|查一下|查看|列出|列一下|有哪些|多少|目标|goals?|进度|状态|"
                    r"清单|列表|的|吗|呢|[？?，。\s])", "", q, flags=re.I).strip()
        if kw:
            res = goals.goal_query(user_id, kw, lim)
        else:
            res = goals.goal_list(user_id, limit=lim)
        items = [{"id": g["id"], "title": g["title"], "status": g["status"],
                  "progress": g["progress"], "task_count": g["task_count"],
                  "done_count": g["done_count"], "main_card": g["main_card"],
                  "updated_at": g.get("updated_at", "")}
                 for g in (res.get("goals") or [])]
        return {"ok": True, "query": q, "target": target, "count": len(items),
                "items": items}
    if target == "post":
        rows = _rows("""select p.id, p.name, p.role, p.bound_tool, p.enabled,
                               p.duties, p.rules_refs, p.context_pack_path,
                               p.handover_doc_path, p.updated_at
                          from mem.post p
                         where p.user_id=%s
                         order by p.role, p.name""", (user_id,))
        rosters = _rows("select id, name, (meta->>'migrated_to') as post_id, enabled "
                        "from mem.ai_roster where user_id=%s", (user_id,))
        members_by_post: dict[str, list[str]] = {}
        for r in rosters:
            pid = str(r.get("post_id") or "")
            if pid:
                members_by_post.setdefault(pid, []).append(
                    str(r.get("name") or r["id"]))
        items = []
        for r in rows:
            refs = r.get("rules_refs") or []
            items.append({
                "id": str(r["id"]),
                "name": str(r.get("name") or ""),
                "role": str(r.get("role") or ""),
                "bound_tool": str(r.get("bound_tool") or ""),
                "enabled": bool(r.get("enabled")),
                "duties": str(r.get("duties") or "")[:300],
                "rules_refs": [{"note": str(x.get("note") or ""),
                                "path": str(x.get("path") or "")}
                               for x in refs if isinstance(x, dict)][:8],
                "context_pack_path": str(r.get("context_pack_path") or ""),
                "handover_doc_path": str(r.get("handover_doc_path") or ""),
                "members": members_by_post.get(str(r["id"]), []),
                "updated_at": _ts(r.get("updated_at")),
            })
    elif target == "member":
        rows = _rows("""select r.id, r.name, r.model, r.vendor, r.role, r.enabled,
                               r.health_status, r.current_task_id, r.updated_at,
                               (r.meta->>'migrated_to') as post_id, p.name as post_name
                          from mem.ai_roster r
                          left join mem.post p
                            on p.user_id=r.user_id and p.id=(r.meta->>'migrated_to')
                         where r.user_id=%s
                         order by r.preferred_order, r.id""", (user_id,))
        items = [{"id": str(r["id"]), "name": str(r.get("name") or r["id"]),
                  "model": str(r.get("model") or ""), "vendor": str(r.get("vendor") or ""),
                  "role": str(r.get("role") or ""), "enabled": bool(r.get("enabled")),
                  "health_status": str(r.get("health_status") or "unknown"),
                  "current_task_id": str(r.get("current_task_id") or ""),
                  "post_id": str(r.get("post_id") or ""),
                  "post_name": str(r.get("post_name") or ""),
                  "updated_at": _ts(r.get("updated_at"))} for r in rows]
    else:
        rows = _rows("""select id, title, kind, state, want_ai, want_post, parent_card,
                               deadline, created_at, updated_at
                          from mem.collab_task
                         where user_id=%s
                         order by created_at desc limit %s""", (user_id, lim))
        ai_names = _roster_names(user_id)
        post_names = _post_names(user_id)
        items = []
        for r in rows:
            wai = str(r.get("want_ai") or "")
            wpo = str(r.get("want_post") or "")
            owner = ai_names.get(wai) or post_names.get(wpo) or ""
            items.append({
                "id": str(r["id"]), "title": str(r.get("title") or ""),
                "kind": str(r.get("kind") or ""),
                "state": str(r.get("state") or ""),
                "owner": owner, "want_ai": wai, "want_post": wpo,
                "parent_card": str(r.get("parent_card") or ""),
                "deadline": _ts(r.get("deadline")),
                "created_at": _ts(r.get("created_at")),
                "updated_at": _ts(r.get("updated_at")),
            })
    return {"ok": True, "query": q, "target": target, "count": len(items), "items": items}


_STATE_MARK = {"done": "✅", "running": "🟢", "dispatched": "🟡", "claimed": "🔵",
               "pending": "⚪", "failed": "❌", "escalated": "⚠️"}


def render_query_reply(res: dict[str, Any], max_lines: int = 20) -> str:
    """把 team_query 的结果渲染成群聊可读文本（不含密钥，可安全入消息流）。"""
    target = str(res.get("target") or "cards")
    items = list(res.get("items") or [])
    head = {"cards": "任务卡", "post": "岗位", "member": "成员",
            "goals": "目标"}.get(target, "记录")
    if not items:
        return f"查过了：当前没有{head}记录。"
    lines = [f"查到 {len(items)} 条{head}："]
    if target == "goals":
        for x in items[:max_lines]:
            lines.append(f"- {x['id']} [{x['status']}] {x['title']}"
                         f"（进度 {x['progress']}%，{x['done_count']}/{x['task_count']} 卡）")
    elif target == "post":
        for x in items[:max_lines]:
            members = "、".join(x.get("members") or []) or "暂无成员"
            refs = x.get("rules_refs") or []
            extra = f"；规则 {len(refs)} 条" if refs else ""
            lines.append(f"- {x['id']} {x['name']}（{x['role']}/{x['bound_tool']}）"
                         f"成员：{members}{extra}")
    elif target == "member":
        for x in items[:max_lines]:
            post = f"；岗位：{x['post_name']}" if x.get("post_name") else ""
            lines.append(f"- {x['id']} {x['name']}（{x['vendor']}/{x['model']}，"
                         f"{x['health_status']}）{post}")
    else:
        for x in items[:max_lines]:
            mark = _STATE_MARK.get(str(x.get("state") or ""), "•")
            owner = str(x.get("owner") or "未派")
            lines.append(f"{mark} {x['id']} [{x['state']}] {x['title']}（{owner}）")
    if len(items) > max_lines:
        lines.append(f"… 其余 {len(items) - max_lines} 条略")
    return "\n".join(lines)


# ── 岗位详情聚合（t-20261221-2331ae；2026-12-21 方案 A 收敛后 v2）─────────────
#
# 岗位定义唯一真源 = mem.post。组织岗位收敛（2026-12-21）已把 org_post 的
# title/description/do_rules/dont_rules/plan_refs/context_pack/deliverable_spec/status
# 字段级并入 mem.post，任职迁到 mem.post_holder（一人多职在 ai_roster.post_ids）。
# mem.org_post / org_post_holder 仅作备份审计，**本接口不再读它们**。
# 兼容：响应仍是 post/org/members 三段；org 段改由 mem.post 新列填充（老客户端
# 照旧渲染），post 段追加新字段；未并过 org 的行 org_source_id 为空 → org=None。


def resolve_post(user_id: str, post_ref: str) -> dict[str, Any] | None:
    """按 id（post:x 或裸 x）或 name 定位 mem.post 行，找不到返回 None。"""
    ref = (post_ref or "").strip()
    if not ref:
        return None
    row = _one("select * from mem.post where user_id=%s and id=%s", (user_id, ref))
    if row is None and ":" not in ref:
        row = _one("select * from mem.post where user_id=%s and id=%s",
                   (user_id, "post:" + ref))
    if row is None:
        row = _one("select * from mem.post where user_id=%s and lower(name)=lower(%s) "
                   "order by preferred_order limit 1", (user_id, ref))
    return row


def _post_holders(user_id: str, post_id: str) -> list[dict[str, Any]]:
    """mem.post_holder 的现任（可多人），按 started_at 倒序。"""
    rows = _rows("""select h.roster_id, h.provider_desc, h.started_at, h.switch_reason,
                           r.name as roster_name
                      from mem.post_holder h
                      left join mem.ai_roster r on r.user_id=h.user_id and r.id=h.roster_id
                     where h.user_id=%s and h.post_id=%s and h.ended_at is null
                     order by h.started_at desc""", (user_id, post_id))
    return [{
        "roster_id": str(r.get("roster_id") or ""),
        "roster_name": str(r.get("roster_name") or ""),
        "provider_desc": str(r.get("provider_desc") or ""),
        "started_at": _ts(r.get("started_at")),
        "switch_reason": str(r.get("switch_reason") or ""),
    } for r in rows]


def _ref_text(ref: Any) -> str:
    """规则引用归一成纯文本（org 段给老客户端用；mem.post.rules_refs 原本是
    字符串数组，合并后可能混入 {note,path} 对象）。"""
    if isinstance(ref, dict):
        return str(ref.get("note") or ref.get("path") or "").strip()
    return str(ref or "").strip()


def _post_members(user_id: str, post_id: str) -> list[dict[str, Any]]:
    """mem.post 的成员 = ai_roster 里 meta.migrated_to 指向该岗位的通道。"""
    rows = _rows("""select id, name, vendor, model, role, enabled, health_status
                      from mem.ai_roster
                     where user_id=%s and (meta->>'migrated_to')=%s
                     order by preferred_order, id""", (user_id, post_id))
    return [{"id": str(r["id"]), "name": str(r.get("name") or r["id"]),
             "vendor": str(r.get("vendor") or ""), "model": str(r.get("model") or ""),
             "role": str(r.get("role") or ""), "enabled": bool(r.get("enabled")),
             "health_status": str(r.get("health_status") or "unknown")}
            for r in rows]


def post_detail(user_id: str, post_ref: str) -> dict[str, Any]:
    """聚合单个岗位：mem.post（唯一真源）+ mem.post_holder 现任 + 通道成员名单。"""
    row = resolve_post(user_id, post_ref)
    if row is None:
        raise ValueError(f"岗位不存在：{post_ref}")
    pid = str(row["id"])
    post = {
        "id": pid,
        "name": str(row.get("name") or ""),
        "role": str(row.get("role") or ""),
        "enabled": bool(row.get("enabled")),
        "duties": str(row.get("duties") or ""),
        "rules_refs": row.get("rules_refs") or [],
        "context_pack_path": str(row.get("context_pack_path") or ""),
        "handover_doc_path": str(row.get("handover_doc_path") or ""),
        "bound_tool": str(row.get("bound_tool") or ""),
        "migrated_from": str(row.get("migrated_from") or ""),
        "updated_at": _ts(row.get("updated_at")),
        # 2026-12-21 方案 A 并入的新字段（旧字段名保持不变，老客户端无感）
        "post_key": str(row.get("post_key") or ""),
        "title": str(row.get("title") or ""),
        "description": str(row.get("description") or ""),
        "do_rules": str(row.get("do_rules") or ""),
        "dont_rules": str(row.get("dont_rules") or ""),
        "plan_refs": row.get("plan_refs") or [],
        "context_pack": row.get("context_pack") or {},
        "deliverable_spec": str(row.get("deliverable_spec") or ""),
        "status": str(row.get("status") or ""),
        "org_source_id": str(row.get("org_source_id") or ""),
        "merged_at": _ts(row.get("merged_at")),
    }
    holders = _post_holders(user_id, pid)
    # 未并过 org 的行（如 post:java-backend）依旧如实留空，不拿职能层字段冒充组织层
    org: dict[str, Any] | None = None
    if str(row.get("org_source_id") or "") != "":
        org = {
            "id": str(row.get("org_source_id") or "") or pid,
            "post_key": str(row.get("post_key") or ""),
            "title": str(row.get("title") or ""),
            "description": str(row.get("description") or ""),
            "do_rules": str(row.get("do_rules") or ""),
            "dont_rules": str(row.get("dont_rules") or ""),
            "rule_refs": [t for t in (_ref_text(x) for x in (row.get("rules_refs") or [])) if t],
            "plan_refs": row.get("plan_refs") or [],
            "context_pack": row.get("context_pack") or {},
            "deliverable_spec": str(row.get("deliverable_spec") or ""),
            "status": str(row.get("status") or ""),
            "current_holder": holders[0] if holders else None,
            "holders": holders,
        }
    return {"ok": True, "query": post_ref, "post": post, "org": org,
            "members": _post_members(user_id, pid)}


# ── 成员详情聚合（t-20261221-b888a7）─────────────────────────────────────────
#
# 手机群聊/面板要看单个 AI 的全貌：花名册画像 + 岗位职能 + 名下任务卡统计。
# 口径：id 或 name 精确定位；任务归属按 ai_id / want_ai 双字段（承接过即算名下），
# 状态计数走 group by，绝不逐条拉全表。

def resolve_member(user_id: str, member_ref: str) -> dict[str, Any] | None:
    """按 ai_roster.id 或 name 定位成员，找不到返回 None。"""
    ref = (member_ref or "").strip()
    if not ref:
        return None
    row = _one("select * from mem.ai_roster where user_id=%s and id=%s",
               (user_id, ref))
    if row is None:
        row = _one("select * from mem.ai_roster where user_id=%s and lower(name)=lower(%s) "
                   "order by preferred_order limit 1", (user_id, ref))
    return row


def _member_post(user_id: str, roster_row: dict[str, Any]) -> dict[str, Any] | None:
    """花名册 meta.migrated_to 指向的职能岗位（可空）。"""
    meta = roster_row.get("meta")
    pid = str(meta.get("migrated_to") or "") if isinstance(meta, dict) else ""
    if not pid.startswith("post:"):
        return None
    return _one("select * from mem.post where user_id=%s and id=%s", (user_id, pid))


def _member_task_counts(user_id: str, ai_id: str) -> dict[str, Any]:
    """按状态统计该 AI 名下的任务卡（ai_id=当前承接，want_ai=被指派）。"""
    rows = _rows("""select state, count(*) as n
                     from mem.collab_task
                    where user_id=%s and (ai_id=%s or coalesce(want_ai,'')=%s)
                    group by state""", (user_id, ai_id, ai_id))
    by_state = {str(r["state"]): int(r["n"]) for r in rows}
    return {"total": sum(by_state.values()), "by_state": by_state}


def _member_recent_tasks(user_id: str, ai_id: str, limit: int = 5) -> list[dict[str, Any]]:
    lim = max(1, min(int(limit), 20))
    rows = _rows("""select id, title, kind, state, parent_card, created_at, updated_at
                     from mem.collab_task
                    where user_id=%s and (ai_id=%s or coalesce(want_ai,'')=%s)
                    order by updated_at desc, created_at desc limit %s""",
                 (user_id, ai_id, ai_id, lim))
    return [{"id": str(r["id"]), "title": str(r.get("title") or ""),
             "kind": str(r.get("kind") or ""), "state": str(r.get("state") or ""),
             "parent_card": str(r.get("parent_card") or ""),
             "created_at": _ts(r.get("created_at")), "updated_at": _ts(r.get("updated_at"))}
            for r in rows]


def member_detail(user_id: str, member_ref: str) -> dict[str, Any]:
    """聚合单个成员：ai_roster 画像 + 职能岗位 + 名下任务卡统计与最近卡。"""
    row = resolve_member(user_id, member_ref)
    if row is None:
        raise ValueError(f"成员不存在：{member_ref}")
    ai_id = str(row["id"])
    meta = row.get("meta") if isinstance(row.get("meta"), dict) else {}
    profile = {
        "id": ai_id,
        "name": str(row.get("name") or ai_id),
        "vendor": str(row.get("vendor") or ""),
        "model": str(row.get("model") or ""),
        "role": str(row.get("role") or ""),
        "tool_type": str(row.get("tool_type") or ""),
        "base_url": str(row.get("base_url") or ""),
        "health_status": str(row.get("health_status") or "unknown"),
        "current_task_id": str(row.get("current_task_id") or ""),
        "enabled": bool(row.get("enabled")),
        "is_free": bool(row.get("is_free")),
        "preferred_order": int(row.get("preferred_order") or 0),
        "post_id": str(meta.get("migrated_to") or ""),
        "updated_at": _ts(row.get("updated_at")),
    }
    post_row = _member_post(user_id, row)
    post: dict[str, Any] | None = None
    if post_row is not None:
        post = {
            "id": str(post_row["id"]),
            "name": str(post_row.get("name") or ""),
            "role": str(post_row.get("role") or ""),
            "enabled": bool(post_row.get("enabled")),
            "duties": str(post_row.get("duties") or ""),
            "rules_refs": post_row.get("rules_refs") or [],
            "context_pack_path": str(post_row.get("context_pack_path") or ""),
            "handover_doc_path": str(post_row.get("handover_doc_path") or ""),
            "bound_tool": str(post_row.get("bound_tool") or ""),
        }
    return {"ok": True, "query": member_ref, "profile": profile, "post": post,
            "tasks": _member_task_counts(user_id, ai_id),
            "recent_tasks": _member_recent_tasks(user_id, ai_id)}


# ── Manager 意图判定 ────────────────────────────────────────────────────────

_INTENT_SYSTEM = (
    "你是团队负责人阿统，正在群里和成员对话。用户消息可能是一项需要拆解执行的任务、"
    "一个需要跨多轮持续推进的长期目标，也可能是闲聊/问答/澄清。请判断意图并直接给出给用户看的中文回复："
    "需要长期持续推进的目标（明确说长期目标/跨多轮/持续跟踪/长期推进/反复复盘迭代） → intent=goal（用 title 给一句话目标标题）；"
    "需要拆解执行的具体目标 → intent=task（并用 title 给一句话任务标题）；"
    "否则 → intent=chat。只输出一个 JSON 对象："
    '{"intent":"goal|task|chat","reply":"给用户的中文回复","title":"仅 goal/task 时填"}，不要输出多余文字。')


def _parse_intent(raw: str) -> tuple[str, str, str]:
    """从模型输出解析 (intent, reply, title)；无法解析时保守归 chat。"""
    obj = _pick_json(raw) or {}
    intent = str(obj.get("intent") or "").strip().lower()
    if intent not in ("task", "chat", "goal"):
        intent = "chat"
    return intent, str(obj.get("reply") or "").strip(), str(obj.get("title") or "").strip()


def _judge(recent: list[str], body: str) -> tuple[str, str, str]:
    raw = _chat(_INTENT_SYSTEM, f"近期对话：\n{chr(10).join(recent)}\n\n用户最新消息：{body}",
                max_tokens=1500)
    return _parse_intent(raw)


# ── 任务卡与 DAG ────────────────────────────────────────────────────────────

_BRIEF_SYSTEM = (
    "你是团队负责人阿统。把用户的任务目标整理成一张任务卡交底包，让承接 AI 零上下文也能开工。"
    "只输出 JSON 对象，键：background(背景)、goal(一句话目标)、constraints(约束数组)、"
    "acceptance(验收标准数组)、deliverables(交付物数组)、review_by(超时找谁，可空)。"
    "不要编造用户没提的事实，保持中文。")


def _make_brief(goal: str, ctx: str = "", model_chain: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    try:
        user = f"{ctx}\n\n{goal}" if ctx.strip() else goal
        raw = (_chat(_BRIEF_SYSTEM, user, max_tokens=2000, model_chain=model_chain)
               if model_chain else _chat(_BRIEF_SYSTEM, user, max_tokens=2000))
        obj = _pick_json(raw) or {}
    except Exception:  # noqa: BLE001
        obj = {}
    brief = {
        "background": str(obj.get("background") or goal)[:1200],
        "goal": str(obj.get("goal") or goal)[:400],
        "constraints": [str(x)[:300] for x in (obj.get("constraints") or [])][:8] or ["先调研后动手"],
        "acceptance": [str(x)[:300] for x in (obj.get("acceptance") or [])][:8] or ["交付物可核验"],
        "deliverables": [str(x)[:300] for x in (obj.get("deliverables") or [])][:8],
        "template_version": "v1",
    }
    return brief


_PLAN_SYSTEM = (
    "你是团队负责人阿统。把任务拆成可并行执行的工作节点，每个节点给一个承接角色"
    "（从给定候选里选名字，选不到就用最贴切的候选名，不要自造新人）。"
    "只输出 JSON 数组：[{\"title\":\"节点名\",\"assignee\":\"候选人名字\",\"deps\":[前置节点下标]}]\n"
    "deps 为该节点依赖的前置节点在数组中的下标（从 0 起）；无依赖给 []。"
    "首节点 deps 必须是 []。控制在 2~8 个节点。")


def _candidate_names(user_id: str) -> str:
    rows = _rows("select r.name, r.id, p.name as post_name from mem.ai_roster r "
                 "left join mem.post p on p.user_id=r.user_id "
                 "and p.id = (r.meta->>'migrated_to') "
                 "where r.user_id=%s and r.enabled order by r.preferred_order", (user_id,))
    names = []
    for r in rows:
        nm = str(r.get("name") or r["id"])
        pj = str(r.get("post_name") or "")
        names.append(f"{nm}（工具 {r['id']}，岗位 {pj or '未绑'}）" if pj else f"{nm}（工具 {r['id']}）")
    return "；".join(names) or "（无可用 AI，需要先配 roster）"


def _match_assignee(name: str, user_id: str) -> tuple[str, str]:
    """把 LLM 给的 assignee 名字模糊匹配回 ai_id / post_id。返回 (want_ai, want_post)。"""
    if not name.strip():
        return "", ""
    rows = _rows("""select r.id as ai_id, r.name as ai_name,
                           p.id as post_id, p.name as post_name
                      from mem.ai_roster r
                      left join mem.post p on p.user_id=r.user_id
                           and p.id = (r.meta->>'migrated_to')
                     where r.user_id=%s and r.enabled""", (user_id,))
    key = name.strip().lower()
    best: tuple[int, str, str] = (0, "", "")
    for r in rows:
        for cand, kind in ((str(r.get("ai_name") or ""), "ai"), (str(r.get("post_name") or ""), "post")):
            c = cand.lower()
            if not c:
                continue
            score = 2 if c == key else (1 if (key in c or c in key) else 0)
            if score > best[0]:
                best = (score, str(r.get("ai_id") or ""), str(r.get("post_id") or ""))
    if best[0]:
        return best[1], best[2]
    # 退而求其次：名字整体当作 capability，交给 dispatch 自动选
    return "", ""


def spawn_task_flow(room_id: str, user_id: str, goal: str, title: str,
                    sender: str = "", ctx: str = "",
                    goal_id: str = "", model_policy: dict[str, Any] | None = None) -> dict[str, Any]:
    """建主任务 → LLM 拆 DAG 子卡 → 依赖边 → 就绪节点派单 → 群聊回执。

    sender/ctx：接待 boss 员工的花名与自有上下文（多老大并行时各记各的，
    不串味）；缺省沿用 MANAGER_NAME，老调用方行为不变。
    goal_id：非空时主卡与所有子卡都挂到该长期目标（mem.collab_task.goal_id）。
    model_policy：{primary: mdl-*|alias, fallbacks?: [...]}；主卡/子卡 want_model
                  统一存 canonical model_pk，规划/拆解也走该模型链（失败自动降级）。
    """
    from .collab import rel_link, task_create, dispatch, _event  # 局部导入避免循环

    who = (sender or "").strip() or MANAGER_NAME
    gid = (goal_id or "").strip()
    model_chain = None
    primary_model: dict[str, Any] | None = None
    canonical_policy: dict[str, Any] | None = None
    want_model = ""
    if isinstance(model_policy, dict) and (model_policy.get("primary") or model_policy.get("fallbacks")):
        refs = []
        if model_policy.get("primary"):
            refs.append(str(model_policy["primary"]))
        refs.extend(model_router._parse_refs(model_policy.get("fallbacks")))
        mr = model_router.resolve_chain(user_id, explicit_refs=refs)
        if not mr.get("ok"):
            raise ValueError(mr.get("error") or "模型不可用")
        model_chain = mr["chain"]
        primary_model = mr["primary"]
        canonical_policy = mr["policy"]
        want_model = str(primary_model.get("model_pk") or "")
    brief = _make_brief(goal, ctx, model_chain=model_chain)
    if canonical_policy:
        brief["model_policy"] = canonical_policy
    main = task_create(title=title[:200], kind="task", requirement=goal,
                       brief=brief, template="v1", goal_id=gid,
                       want_model=want_model, user_id=user_id)
    main_id = str(main["id"])

    nodes_raw: list[dict[str, Any]] = []
    aff_route: dict[str, Any] = {}
    try:
        aff_route = context_p1.affinity_route(user_id, f"{title}\n{goal}") or {}
    except Exception:  # noqa: BLE001
        aff_route = {}
    aff_hint = ""
    if aff_route.get("post_id"):
        aff_hint = (f"\n\n相关岗位记忆命中（按最高值/标签亲和）：岗位 {aff_route.get('post_id')} "
                    f"{aff_route.get('post_name') or ''}，员工 {aff_route.get('crew_id') or '同岗位空闲员工'}；"
                    "匹配到相关经验的节点请优先给该岗位/员工。")
    try:
        plan_prompt = (f"候选：{_candidate_names(user_id)}\n\n"
                       f"你自己的历史工作记录：\n{ctx or '（无）'}\n\n"
                       f"任务：{title}\n{goal}{aff_hint}")
        plan_raw = (_chat(_PLAN_SYSTEM, plan_prompt, max_tokens=2400, model_chain=model_chain)
                    if model_chain else _chat(_PLAN_SYSTEM, plan_prompt, max_tokens=2400))
        # 计划契约是 JSON 数组，必须用 _pick_array：_pick_json 只抽对象，
        # 用在数组上会永远落空 → 拆节点静默退化成单节点。
        arr = _pick_array(plan_raw) or []
        if isinstance(arr, list):
            nodes_raw = [x for x in arr if isinstance(x, dict)][:8]
    except Exception:  # noqa: BLE001
        log.exception("plan failed main=%s", main_id)
    if not nodes_raw:
        nodes_raw = [{"title": title[:80], "assignee": "", "deps": []}]

    made: list[dict[str, Any]] = []
    for i, n in enumerate(nodes_raw):
        nt = str(n.get("title") or f"步骤{i + 1}")[:120]
        want_ai, want_post = _match_assignee(str(n.get("assignee") or ""), user_id)
        if not want_post and not want_ai and aff_route.get("post_id"):
            want_post = str(aff_route["post_id"])
        sub_brief = {
            "background": brief["background"][:600],
            "goal": nt,
            "constraints": brief["constraints"],
            "acceptance": brief["acceptance"],
            "parent": main_id,
            "template_version": "v1",
        }
        if canonical_policy:
            sub_brief["model_policy"] = canonical_policy
        sub = task_create(title=nt, kind="task", capability=str(n.get("assignee") or ""),
                          requirement=goal, parent_card=main_id, brief=sub_brief,
                          want_ai=want_ai, want_post=want_post, template="v1",
                          goal_id=gid, want_model=want_model, user_id=user_id)
        sid = str(sub["id"])
        deps = [int(d) for d in (n.get("deps") or []) if isinstance(d, int) and 0 <= d < i]
        for d in deps:
            if d < len(made):
                rel_link(user_id, "depends-on", sid, made[d]["id"])
        made.append({"id": sid, "index": i, "title": nt,
                     "assignee": str(n.get("assignee") or ""), "deps": deps})

    # 就绪节点（无依赖或前置已 done——首轮即无依赖）直接派单
    dispatched: list[str] = []
    for m in made:
        if not m["deps"]:
            try:
                r = dispatch(m["id"], user_id=user_id)
                if r.get("ok"):
                    dispatched.append(str(r.get("ai_id") or ""))
            except Exception:  # noqa: BLE001
                log.exception("dispatch failed %s", m["id"])
    _event("note", from_ai=who, task_id=main_id,
           payload={"kind": "team.spawn", "nodes": len(made),
                    "dispatched": dispatched, "affinity": aff_route or None}, user_id=user_id)

    ack = (f"收到。「{title}」已建卡 {main_id}，拆成 {len(made)} 个节点："
           + "；".join(f"{x['title']}→{x['assignee'] or '自动选'}" for x in made[:8])
           + (f"。已派 {len(dispatched)} 个。" if dispatched else "。")
           + (f" 模型：{primary_model.get('label') or primary_model.get('model')}（{primary_model.get('vendor_key')}）"
              f" id={primary_model.get('model_pk')}；失败按模型链自动降级。" if primary_model else "")
           + (f" 已纳入长期目标 {gid}，可持续推进。" if gid else ""))
    message_insert(room_id, user_id, who, "ai", ack, task_id=main_id)
    return {"ok": True, "created": main_id, "nodes": made, "dispatched": dispatched,
            "sender": who, "goal_id": gid,
            "model": primary_model, "model_policy": canonical_policy}


def _start_goal_flow(room: str, uid: str, text: str, title: str, sender: str,
                     ctx: str, owner_post: str = "",
                     model_policy: dict[str, Any] | None = None) -> dict[str, Any]:
    """群聊识别到长期目标：先立目标（mem.goal）再建卡拆 DAG 并挂到目标，记账一轮。"""
    started = time.monotonic()
    gmeta: dict[str, Any] = {"source": "team_chat"}
    if isinstance(model_policy, dict) and model_policy:
        gmeta["model_policy"] = model_policy
    g = goals.goal_create(
        title=(title or text[:60])[:200],
        objective=text[:8000],
        description="由团队群聊识别为长期目标并自动建卡推进",
        owner_post=owner_post,
        room_id=room,
        meta=gmeta,
        user_id=uid,
    )
    gid = str(g["goal"]["id"])
    f = spawn_task_flow(room, uid, text, title or text[:40], sender=sender, ctx=ctx,
                        goal_id=gid, model_policy=model_policy)
    elapsed_ms = int((time.monotonic() - started) * 1000)
    goals.goal_record_turn(gid, time_ms=elapsed_ms, user_id=uid)
    try:
        goals.goal_update(gid, main_card=str(f.get("created") or ""), user_id=uid)
    except Exception:  # noqa: BLE001 —— 主卡回填失败不影响建卡
        log.exception("goal main_card backfill failed id=%s", gid)
    f["goal_id"] = gid
    return f


def advance(main_id: str, user_id: str | None = None) -> dict[str, Any]:
    """心跳推进：某子卡 done 后，把它解锁的后继派出去（幂等，可反复调）。"""
    from .collab import depends_on, dispatch
    uid = user_id or DEFAULT_USER
    subs = _rows("select id from mem.collab_task where user_id=%s and parent_card=%s",
                 (uid, main_id))
    out: list[dict[str, Any]] = []
    for s in subs:
        tid = str(s["id"])
        st = str((_one("select state from mem.collab_task where user_id=%s and id=%s",
                       (uid, tid)) or {}).get("state") or "")
        if st != "pending":
            continue
        dep = depends_on(tid, uid)
        if dep.get("blocked"):
            continue
        r = dispatch(tid, user_id=uid)
        out.append({"id": tid, "ok": bool(r.get("ok")), "ai_id": r.get("ai_id")})
    return {"ok": True, "advanced": out}


# ── 服务端执行器：AI 带着自己的岗位记忆交付 ────────────────────────────────

def _post_of(task: dict[str, Any], uid: str) -> dict[str, Any] | None:
    wp = str(task.get("want_post") or "").strip()
    if not wp:
        aid = str(task.get("ai_id") or "").strip()
        if aid:
            row = _one("select meta from mem.ai_roster where user_id=%s and id=%s", (uid, aid))
            if row and isinstance(row.get("meta"), dict):
                wp = str(row["meta"].get("migrated_to") or "")
    if not wp:
        return None
    return _one("select * from mem.post where user_id=%s and id=%s", (uid, wp))


def _doc_excerpt(path: str, uid: str, max_chars: int = 2500) -> str:
    try:
        from . import service
        r = service.doc_get(uid, path, max_chars=max_chars)
        if r.get("ok"):
            body = str(r.get("body") or "")
            return f"\n【记忆文档 {path}】\n{body[:max_chars]}"
    except Exception:  # noqa: BLE001
        log.exception("doc_get failed %s", path)
    return ""


def build_worker_context_parts(task: dict[str, Any], uid: str) -> list[dict[str, Any]]:
    """该 AI 的记忆包（分类版）：岗位职责/规则/文档/统一 ctx_item/检查点/上游交付摘要。

    上下文归一 P0：新增 ctx_item（post/crew/task/goal scope）与统一 ctx_snapshot 检查点；
    表未迁移或查询失败自动回退原有岗位记忆（不阻断执行）。
    """
    from .collab import role_preflight_block
    parts: list[dict[str, Any]] = []
    post = _post_of(task, uid)
    if post:
        block = role_preflight_block(post)
        if block:
            parts.append({"category": "post_pack", "text": block, "label": "role_preflight"})
        for ref in (post.get("rules_refs") or []):
            if isinstance(ref, dict) and ref.get("path"):
                doc = _doc_excerpt(str(ref["path"]), uid, 1200)
                if doc:
                    parts.append({"category": "rules", "text": doc, "label": str(ref["path"])})
        if post.get("context_pack_path"):
            doc = _doc_excerpt(str(post["context_pack_path"]), uid, 3000)
            if doc:
                parts.append({"category": "post_pack", "text": doc, "label": "context_pack"})
        if post.get("handover_doc_path"):
            doc = _doc_excerpt(str(post["handover_doc_path"]), uid, 2000)
            if doc:
                parts.append({"category": "checkpoint", "text": doc, "label": "handover_doc"})
    # 统一 ctx_item（最高值预算选中；未迁移返回空）
    try:
        post_id = str((post or {}).get("id") or task.get("want_post") or "")
        sel = context_engine.load_items_for_scope(
            uid, post_id=post_id, crew_id=str(task.get("crew_id") or ""),
            task_id=str(task.get("id") or ""), goal_id=str(task.get("goal_id") or ""),
            query=f"{task.get('title') or ''} {task.get('requirement') or ''}",
            budget_tokens=2400,
        )
        for it in (sel.get("selected") or []):
            text = context_engine.render_ctx_item(it)
            if text:
                parts.append({
                    "category": context_engine.category_for_ctx_type(it.get("ctx_type")),
                    "text": text, "label": f"ctx_item:{it.get('id')}",
                })
    except Exception:  # noqa: BLE001
        log.debug("worker ctx_item load skipped", exc_info=True)
    # 统一检查点（按 goal 优先，其次当前 task；未迁移/无快照返回空）
    try:
        cp = None
        if task.get("goal_id"):
            cp = context_engine.get_latest_checkpoint(uid, surface="task", goal_id=str(task.get("goal_id") or ""))
        if not cp and task.get("id"):
            cp = context_engine.get_latest_checkpoint(uid, surface="task", task_id=str(task.get("id") or ""))
        cp_text = str((cp or {}).get("summary_text") or "").strip()
        if cp_text:
            parts.append({"category": "checkpoint", "text": "【上下文检查点】\n" + cp_text, "label": "ctx_snapshot"})
    except Exception:  # noqa: BLE001
        log.debug("worker checkpoint load skipped", exc_info=True)
    # 上游交付（同主卡下已 done 的子卡，按 id 排序取最近 3 张）
    main_id = str(task.get("parent_card") or "")
    if main_id:
        rows = _rows("""select id, title, anchor from mem.collab_task
                         where user_id=%s and parent_card=%s and state='done'
                         order by finished_at desc limit 3""", (uid, main_id))
        for r in rows:
            if str(r["id"]) == str(task["id"]):
                continue
            anchor = str(r.get("anchor") or "")[:600]
            parts.append({"category": "checkpoint",
                          "text": f"\n【上游交付 {r['id']}·{r['title']}】\n{anchor}",
                          "label": f"upstream:{r['id']}"})
    return parts


def build_worker_context(task: dict[str, Any], uid: str) -> str:
    """该 AI 的记忆包（字符串兼容接口）：由 build_worker_context_parts 拼成。"""
    parts = build_worker_context_parts(task, uid)
    return "\n".join(str(p.get("text") or "") for p in parts if str(p.get("text") or "").strip())


_RUN_SYSTEM = (
    "你是团队中的承接 AI，带着你自己的岗位记忆与规则工作。请完成给你的节点任务，"
    "输出可直接交付的中文内容（Markdown）。要求：先在记忆与上游交付中找依据，不要编造；"
    "引用库内事实时带上来源 id/path；交付末尾用一行【证据】给出可核验锚点（文件:行号 / 文档 path / 命令）。")


def run_node(task_id: str, user_id: str | None = None,
             force: bool = False) -> dict[str, Any]:
    """服务端托管执行：认领 → 带岗位记忆生成交付物 → 进度留痕 → 完成。"""
    from .collab import claim, dispatch, finish, progress
    uid = user_id or DEFAULT_USER
    t = _one("select * from mem.collab_task where user_id=%s and id=%s", (uid, task_id))
    if not t:
        raise ValueError(f"任务不存在: {task_id}")
    state = str(t.get("state") or "")
    if state == "done" and not force:
        return {"ok": False, "error": "已完成", "id": task_id}
    # 终态/异常态直接回明话，别硬往下 claim/progress（会撞归属与状态校验，
    # 错误信息还误导成「执行失败」）。force 也只对未终态的卡有意义。
    if state in ("failed", "escalated", "cancelled"):
        return {"ok": False, "error": f"任务处于 {state} 态，不能执行；先救援或重开",
                "id": task_id, "state": state}
    # 只在真的未派过时补派：这里的 t 是派单前的快照，不能拿它的 ai_id 判断
    # （否则已 dispatched 的卡会被重复派单、撞上 collab 的防重防线）。
    if state in ("pending", ""):
        r = dispatch(task_id, user_id=uid, force=force)
        if not r.get("ok"):
            return {"ok": False, "error": r.get("error") or "派单失败", "id": task_id}
    aid = str(t.get("ai_id") or "")
    if not aid:
        t2 = _one("select ai_id from mem.collab_task where user_id=%s and id=%s", (uid, task_id))
        aid = str((t2 or {}).get("ai_id") or "")
    st = str((_one("select state from mem.collab_task where user_id=%s and id=%s",
                   (uid, task_id)) or {}).get("state") or "")
    t_cur = _one("select * from mem.collab_task where user_id=%s and id=%s", (uid, task_id)) or t
    mr = model_router.resolve_chain(uid, task=t_cur, roster_ai=aid)
    if not mr.get("ok"):
        return {"ok": False, "error": mr.get("error") or "模型路由失败",
                "id": task_id, "model_error": True}
    model_chain = mr["chain"]
    prim = mr["primary"]
    if st == "dispatched":
        c = claim(task_id, aid, uid, via="team_engine",
                  model=str(prim.get("model") or ""), vendor=str(prim.get("vendor_key") or ""))
        if not c.get("ok"):
            return {"ok": False, "error": c.get("error") or "认领失败", "id": task_id}
    ctx_parts = build_worker_context_parts(t, uid)
    mem = "\n".join(str(p.get("text") or "") for p in ctx_parts if str(p.get("text") or "").strip())
    goal = f"团队目标：{t.get('requirement') or ''}\n本节点：{t.get('title') or ''}\n" \
           f"验收：{json.dumps((t.get('brief') or {}).get('acceptance') or [], ensure_ascii=False)}"
    user_prompt = (f"{mem}\n\n{'=' * 24}\n{goal}" if mem else goal)
    prompt_parts = [{"category": "rules", "text": _RUN_SYSTEM}]
    prompt_parts.extend(p for p in ctx_parts if isinstance(p, dict))
    prompt_parts.append({"category": "messages", "text": user_prompt if not mem else goal})
    try:
        res = _chat(_RUN_SYSTEM, user_prompt, max_tokens=6000,
                    model_chain=model_chain, return_meta=True)
    except Exception as exc:  # noqa: BLE001 —— 模型链全部失败：失败留痕，不把卡永远挂 claimed/running
        log.exception("run_node model call failed task=%s", task_id)
        try:
            finish(task_id, ok=False, msg=f"模型调用失败：{exc}"[:300],
                   ai_id=aid, user_id=uid)
        except Exception:  # noqa: BLE001
            log.exception("run_node fail-close failed task=%s", task_id)
        return {"ok": False, "error": f"模型调用失败：{exc}", "id": task_id,
                "model_error": True}
    if isinstance(res, tuple):
        content, mm = res
    else:
        content, mm = str(res), {}
    actual_model = str(mm.get("model") or prim.get("model") or "")
    actual_pk = str(mm.get("model_pk") or prim.get("model_pk") or "")
    actual_vendor = str(mm.get("vendor_key") or prim.get("vendor_key") or "")
    fallback_from = mm.get("fallback_from")
    head = content.strip().splitlines()[0][:120] if content.strip() else ""
    # 上下文归一 P0：记录本次节点组装的分类/用量/实际模型（best-effort，不阻断交付）
    try:
        cats = context_engine.aggregate_categories(prompt_parts)
        est = sum(int(c.get("tokens") or 0) for c in cats)
        win = context_engine.lookup_model_window(uid, actual_pk)
        um = context_engine.usage_metrics(mm.get("usage") if isinstance(mm, dict) else {},
                                          prompt_tokens_fallback=est, window_tokens=win)
        trig = context_engine.trigger_for_usage(um["usage_pct"]) or "assemble"
        context_engine.record_snapshot_safe(
            uid, surface="task", task_id=task_id, goal_id=str(t.get("goal_id") or ""),
            post_id=str(t.get("want_post") or ""), crew_id=str(t.get("crew_id") or ""),
            ai_id=aid, model_id=actual_model, model_pk=actual_pk, vendor=actual_vendor,
            prompt_prefix_hash=context_engine.prefix_hash_for_parts(prompt_parts),
            categories=cats, tokens={
                "used": um["prompt_tokens"] or est,
                "prompt_tokens": um["prompt_tokens"],
                "completion_tokens": um["completion_tokens"],
                "total_tokens": um["total_tokens"],
                "cache_read_tokens": um["cache_read_tokens"],
                "window": win,
            }, window_tokens=win, trigger=trig, idempotent=False,
        )
    except Exception:  # noqa: BLE001
        log.debug("run_node ctx snapshot skipped", exc_info=True)
    note = f"交付 {len(content)} 字，开头：{head}；model={actual_model}({actual_pk}) vendor={actual_vendor}"
    if fallback_from:
        note += f"；fallback_from={fallback_from.get('model_pk') or fallback_from.get('model') or ''}"
    progress(task_id, ai_id=aid, note=note, user_id=uid, via="team_engine",
             model=actual_model, vendor=actual_vendor)
    anchor = json.dumps({"chars": len(content), "head": head,
                         "post": str(t.get("want_post") or ""),
                         "model": actual_model, "model_pk": actual_pk,
                         "vendor": actual_vendor, "fallback_from": fallback_from,
                         "artifact": content[:4000]}, ensure_ascii=False)
    fin = finish(task_id, ok=True, anchor=anchor,
                 msg=f"team_engine 交付（model={actual_model} vendor={actual_vendor}）",
                 ai_id=aid, user_id=uid, model=actual_model, vendor=actual_vendor)
    return {"ok": True, "id": task_id, "ai_id": aid, "chars": len(content),
            "head": head, "finish": fin, "model": actual_model,
            "model_pk": actual_pk, "vendor": actual_vendor, "fallback_from": fallback_from}


# ── 多老大并行接待（2026-12-21 P1）──────────────────────────────────────────
#
# 用户口径：岗位（mem.post）是模板，员工（mem.team_crew）是岗位下的实例
# （总裁1号/总裁2号…）；一条消息一个 boss 员工接待，多条消息并行；
# 没有空闲 boss 就按需新建（有上限），流程进 team_flow 队列排队。
# 打断：每条流程独立，可单独取消；不再存在全局 busy 把后续消息堵死。

TEAM_BOSS_CONCURRENCY = max(1, int(os.getenv("TEAM_BOSS_CONCURRENCY") or "4"))
TEAM_WORKER_CONCURRENCY = max(1, int(os.getenv("TEAM_WORKER_CONCURRENCY") or "6"))
TEAM_LOOP_SEC = max(1, int(os.getenv("TEAM_LOOP_SEC") or "2"))

_pools_lock = threading.Lock()
_boss_pool: ThreadPoolExecutor | None = None
_worker_pool: ThreadPoolExecutor | None = None
_inflight: set[str] = set()
_inflight_lock = threading.Lock()


def _get_boss_pool() -> ThreadPoolExecutor:
    global _boss_pool
    with _pools_lock:
        if _boss_pool is None:
            _boss_pool = ThreadPoolExecutor(max_workers=TEAM_BOSS_CONCURRENCY,
                                             thread_name_prefix="team-boss")
        return _boss_pool


def _get_worker_pool() -> ThreadPoolExecutor:
    global _worker_pool
    with _pools_lock:
        if _worker_pool is None:
            _worker_pool = ThreadPoolExecutor(max_workers=TEAM_WORKER_CONCURRENCY,
                                              thread_name_prefix="team-worker")
        return _worker_pool


def _bind_worker_crew(task_id: str, user_id: str) -> dict[str, Any] | None:
    """给子卡分配一名执行员工（岗位名下复用/新建）。失败返回 None（不阻塞执行）。"""
    uid = user_id or DEFAULT_USER
    t = _one("select id, title, want_post, crew_id from mem.collab_task "
             "where user_id=%s and id=%s", (uid, task_id))
    if not t or str(t.get("crew_id") or ""):
        return None
    wp = str(t.get("want_post") or "").strip()
    if not wp:
        return None
    crew = team_crew.acquire(uid, wp, team_crew.ROLE_WORKER, flow_id="", allow_create=True)
    if not crew:
        log.warning("no worker crew available for %s, fallback to plain ai", wp)
        return None
    n = _exec("update mem.collab_task set crew_id=%s, ai_id=%s "
              "where user_id=%s and id=%s and crew_id=''",
              (str(crew["id"]), str(crew.get("ai_id") or ""), uid, task_id))
    if int(n or 0) != 1:
        team_crew.release(str(crew["id"]), user_id=uid)
        return None
    team_crew.ctx_append(str(crew["id"]), f"接到节点「{str(t.get('title') or '')}」", user_id=uid)
    return crew


def _execute_node(task_id: str, user_id: str = "") -> dict[str, Any]:
    """执行一张子卡：绑定/释放本轮执行员工，其余交给 run_node。"""
    uid = user_id or DEFAULT_USER
    crew = _bind_worker_crew(task_id, uid)
    try:
        return run_node(task_id, uid)
    finally:
        if crew:
            team_crew.release(str(crew["id"]), main_card=task_id, user_id=uid)


def run_flow(flow_id: str, user_id: str = "") -> dict[str, Any]:
    """一条接待流程：占一名 boss 员工 → 判定意图 → chat 答复 / task 建卡拆 DAG。

    原子点：acquire（抢 idle 员工）+ flow_start（queued→running），
    抢不到员工说明池满，流程留在 queued，下一轮再试——队列语义。
    """
    uid = user_id or DEFAULT_USER
    flow = team_crew.flow_get(flow_id, uid)
    if not flow:
        return {"ok": False, "error": "流程不存在"}
    if str(flow.get("state") or "") != "queued":
        return {"ok": False, "error": f"流程状态={flow.get('state')}，不可接待"}
    crew = team_crew.acquire(uid, "", team_crew.ROLE_BOSS, flow_id)
    if not crew:
        return {"ok": False, "pending": True, "error": "boss 池已满，留队重试"}
    if not team_crew.flow_start(flow_id, str(crew["id"]), uid):
        team_crew.release(str(crew["id"]), user_id=uid)
        return {"ok": False, "error": "流程状态已被改，放弃本轮"}
    room = str(flow.get("room_id") or DEFAULT_ROOM)
    msg_id = int(flow.get("msg_id") or 0)
    src = _one("select body from mem.team_message where user_id=%s and id=%s",
               (uid, msg_id)) if msg_id else None
    text = str((src or {}).get("body") or "")
    main_card = ""
    title = ""
    try:
        recent = _recent(room, uid)
        ctx = team_crew.ctx_block(str(crew["id"]), uid)
        who = str(crew.get("label") or MANAGER_NAME)
        mi = model_router.parse_model_intent(uid, text)
        model_policy = None
        if mi.get("requested") and not mi.get("ok"):
            reply = str(mi.get("error") or "指定模型不可用")
            message_insert(room, uid, who, "ai", reply)
            team_crew.flow_finish(flow_id, "chat", "", "", "done", user_id=uid)
            team_crew.ctx_append(str(crew["id"]), f"接待「{text[:160]}」→ 模型不可用", user_id=uid)
            return {"ok": True, "flow": flow_id, "crew": who, "intent": "chat",
                    "main_card": "", "reply": reply, "model_error": True}
        if mi.get("model"):
            model_policy = {"primary": mi["model"]["model_pk"], "fallbacks": []}
        try:
            intent, reply, title = _judge(recent, text)
        except Exception as exc:  # noqa: BLE001 —— 通道异常降级为「已收到」
            log.exception("flow judge failed %s", flow_id)
            intent = "goal" if goals.looks_like_goal(text) else "chat"
            reply = f"收到。（智能判定暂不可用：{exc}）"
        if intent == "task" and goals.looks_like_goal(text):
            # 明确在立长期目标的，即使模型保守判成 task 也提升为 goal（目标层仍会建卡执行）
            intent = "goal"
        if model_policy and intent == "chat" and re.search(r"(做|执行|跑|完成|整理|处理|生成|写|建|安排|负责)", text):
            intent = "task"
            title = title or text[:60]
        if intent == "goal":
            f = _start_goal_flow(room, uid, text, title or text[:60], who, ctx,
                                 owner_post=str(crew.get("post_id") or ""),
                                 model_policy=model_policy)
            main_card = str(f.get("created") or "")
            title = title or text[:60]
            team_crew.flow_finish(flow_id, "goal", title, main_card, "done",
                                  goal_id=str(f.get("goal_id") or ""), user_id=uid)
        elif intent == "task":
            f = spawn_task_flow(room, uid, text, title or text[:40],
                                sender=who, ctx=ctx, model_policy=model_policy)
            main_card = str(f.get("created") or "")
            team_crew.flow_finish(flow_id, "task", title, main_card, "done", user_id=uid)
        else:
            message_insert(room, uid, str(crew.get("label") or MANAGER_NAME), "ai",
                           reply or "收到。有具体目标随时说，我来拆解推进。")
            team_crew.flow_finish(flow_id, "chat", "", "", "done", user_id=uid)
        team_crew.ctx_append(str(crew["id"]),
                             f"接待「{text[:160]}」→ {intent}"
                             + (f"｜建卡 {main_card}" if main_card else ""), user_id=uid)
        log.info("flow done %s crew=%s intent=%s main=%s", flow_id,
                 crew.get("label"), intent, main_card or "-")
        return {"ok": True, "flow": flow_id, "crew": str(crew.get("label") or ""),
                "intent": intent, "main_card": main_card}
    except Exception as exc:  # noqa: BLE001
        log.exception("flow failed %s", flow_id)
        team_crew.flow_finish(flow_id, "failed", title, main_card, "failed",
                              error=str(exc), user_id=uid)
        return {"ok": False, "flow": flow_id, "error": str(exc)}
    finally:
        team_crew.release(str(crew["id"]), main_card=main_card, user_id=uid)


def scheduler_tick(user_id: str = "") -> dict[str, Any]:
    """一轮调度：把排队流程丢进 boss 池；把已派发子卡并发丢进 worker 池。"""
    uid = user_id or DEFAULT_USER
    out: dict[str, Any] = {"flows": [], "ran": []}
    for fid in team_crew.queued_ids(uid, limit=20):
        try:
            _get_boss_pool().submit(run_flow, fid, uid)
            out["flows"].append(fid)
        except Exception:  # noqa: BLE001
            log.exception("submit flow failed %s", fid)
    subs = _rows(
        """select t.id, t.parent_card from mem.collab_task t
             join (select distinct task_id as pid from mem.team_message
                    where task_id <> '') m on m.pid = t.parent_card
            where t.user_id=%s and t.state='dispatched'
              and t.title not like '【验收打回】%%'
            order by t.created_at limit 40""",
        (uid,),
    )
    for s in subs:
        tid = str(s["id"])
        with _inflight_lock:
            if tid in _inflight:
                continue
            _inflight.add(tid)
        try:
            _get_worker_pool().submit(_worker_job, tid, str(s["parent_card"]), uid)
            out["ran"].append(tid)
        except Exception:  # noqa: BLE001
            with _inflight_lock:
                _inflight.discard(tid)
            log.exception("submit node failed %s", tid)
    return out


def _worker_job(task_id: str, main_card: str, user_id: str = "") -> dict[str, Any]:
    """worker 池里跑一张卡：执行 → 交付回流群聊 → 解锁后继派发。"""
    uid = user_id or DEFAULT_USER
    try:
        r = _execute_node(task_id, uid)
        if not r.get("ok"):
            return r
        name = _roster_name(str(r.get("ai_id") or ""))
        trow = _one("select title from mem.collab_task where user_id=%s and id=%s",
                    (uid, task_id))
        title = str((trow or {}).get("title") or task_id)
        head = str(r.get("head") or "")
        message_insert(_task_room(main_card), uid, name, "ai",
                       f"「{title}」完成（{name}，{r.get('chars', 0)} 字）：{head[:120]}",
                       task_id=task_id)
        try:
            adv = advance(main_card, uid)
            for a in (adv.get("advanced") or []):
                if not a.get("ok"):
                    continue
                aid = str(a.get("ai_id") or "")
                arow = _one("select title, capability from mem.collab_task "
                            "where user_id=%s and id=%s", (uid, str(a.get("id"))))
                message_insert(
                    _task_room(main_card), uid, MANAGER_NAME, "system",
                    f"已解锁并派发：{str((arow or {}).get('title') or '')}→{_roster_name(aid)}",
                    task_id=str(a.get("id")))
        except Exception:  # noqa: BLE001
            log.exception("advance failed main=%s", main_card)
        return r
    except Exception as exc:  # noqa: BLE001
        log.exception("worker job failed %s", task_id)
        return {"ok": False, "id": task_id, "error": str(exc)}
    finally:
        with _inflight_lock:
            _inflight.discard(task_id)


def cancel_tree(main_card: str, user_id: str = "", task_id: str = "") -> dict[str, Any]:
    """取消一棵任务树（主任务 + 未终态子卡）。用于「打断当前这件事」。"""
    uid = user_id or DEFAULT_USER
    target = (task_id or "").strip()
    if not target:
        return {"ok": False, "error": "需要 id（主任务或子卡）"}
    row = _one("select parent_card from mem.collab_task where user_id=%s and id=%s",
               (uid, target))
    main = str((row or {}).get("parent_card") or "") or target
    n = _exec(
        """update mem.collab_task set state='cancelled', fail_msg='用户取消',
            finished_at=coalesce(finished_at, now()), updated_at=now()
            where user_id=%s and (id=%s or parent_card=%s)
              and state in ('pending','dispatched','claimed','running')""",
        (uid, main, main),
    )
    _event("note", from_ai=MANAGER_NAME, task_id=main,
           payload={"kind": "team.cancel", "count": int(n or 0)}, user_id=uid)
    log.info("cancel tree main=%s cards=%s", main, n)
    return {"ok": True, "main_card": main, "cancelled": int(n or 0)}


# ── 后台异步执行器（2026-12-20）─────────────────────────────────────────────
#
# 手机群聊的「异步」语义：发一句话 → Manager 建卡派单 → 各节点在服务端后台
# 自行执行（带岗位记忆生成交付物）→ 结果作为消息回流到群里，App 轮询即可看到。
# 多副本下靠 collab.claim 的条件更新防重（rowcount=0 即别的副本已认领），
# 不需要额外分布式锁；单轮异常只记日志，下一轮再来。

TEAM_WORKER_INTERVAL_SEC = max(5, int(os.getenv("TEAM_WORKER_INTERVAL_SEC") or "20"))
TEAM_WORKER_DELAY_SEC = max(0, int(os.getenv("TEAM_WORKER_DELAY_SEC") or "30"))


def _roster_name(ai_id: str) -> str:
    if not ai_id:
        return MANAGER_NAME
    row = _one("select name from mem.ai_roster where user_id=%s and id=%s",
               (DEFAULT_USER, ai_id))
    return str((row or {}).get("name") or ai_id)


def _task_room(parent_id: str, fallback: str = DEFAULT_ROOM) -> str:
    """子卡所属群：Manager 建卡回执写了 main_id，从消息流反查房间。"""
    row = _one("select room_id from mem.team_message where task_id=%s order by id limit 1",
               (parent_id,))
    return str((row or {}).get("room_id") or fallback)


def worker_tick(user_id: str = "") -> dict[str, Any]:
    """跑一轮：执行所有「团队流」已派发子卡 → 交付回流群聊 → 解锁后继派发。

    只认 team_message 里出现过的父卡（即 Manager 建过的卡），避免把 collab
    验收打回等其它 parent_card 子卡误当团队任务自动跑掉。
    """
    uid = user_id or DEFAULT_USER
    subs = _rows(
        """select t.id, t.parent_card from mem.collab_task t
             join (select distinct task_id as pid from mem.team_message
                    where task_id <> '') m on m.pid = t.parent_card
            where t.user_id=%s and t.state='dispatched'
              and t.title not like '【验收打回】%%'
            order by t.created_at limit 20""",
        (uid,),
    )
    ran: list[str] = []
    for s in subs:
        tid = str(s["id"])
        main = str(s["parent_card"])
        try:
            r = _execute_node(tid, uid)
        except Exception:  # noqa: BLE001 —— 单卡失败不拖垮整轮
            log.exception("team worker run failed %s", tid)
            continue
        if not r.get("ok"):
            continue
        name = _roster_name(str(r.get("ai_id") or ""))
        trow = _one("select title from mem.collab_task where user_id=%s and id=%s",
                    (uid, tid))
        title = str((trow or {}).get("title") or tid)
        head = str(r.get("head") or "")
        message_insert(_task_room(main), uid, name, "ai",
                       f"「{title}」完成（{name}，{r.get('chars', 0)} 字）：{head[:120]}",
                       task_id=tid)
        ran.append(tid)
        try:
            adv = advance(main, uid)
            for a in (adv.get("advanced") or []):
                if not a.get("ok"):
                    continue
                aid = str(a.get("ai_id") or "")
                arow = _one("select title, capability from mem.collab_task "
                            "where user_id=%s and id=%s", (uid, str(a.get("id"))))
                message_insert(
                    _task_room(main), uid, MANAGER_NAME, "system",
                    f"已解锁并派发：{str((arow or {}).get('title') or '')}→{_roster_name(aid)}",
                    task_id=str(a.get("id")))
        except Exception:  # noqa: BLE001
            log.exception("team worker advance failed %s", main)
    return {"ok": True, "ran": ran}


def start_worker_loop(user_id: str = "") -> threading.Thread | None:
    """启动后台 daemon：boss 接待循环 + worker 并发调度循环。

    开关：TEAM_BOSS_LOOP=0 / TEAM_WORKER_LOOP=0（默认都开）。
    boss 循环间隔 TEAM_LOOP_SEC（默认 2s），worker 循环沿用
    TEAM_WORKER_INTERVAL_SEC（默认 20s，可用 TEAM_SCHEDULE_SEC 覆盖加快）。
    """
    uid = user_id or DEFAULT_USER
    sched_interval = max(1, int(os.getenv("TEAM_SCHEDULE_SEC") or TEAM_WORKER_INTERVAL_SEC))
    threads: list[threading.Thread] = []

    if os.getenv("TEAM_BOSS_LOOP", "1").strip() != "0":
        def boss_loop() -> None:
            time.sleep(max(0, min(TEAM_WORKER_DELAY_SEC, 10)))
            while True:
                try:
                    for fid in team_crew.queued_ids(uid, limit=20):
                        try:
                            _get_boss_pool().submit(run_flow, fid, uid)
                        except Exception:  # noqa: BLE001
                            log.exception("submit flow failed %s", fid)
                except Exception:  # noqa: BLE001
                    log.exception("boss loop tick failed")
                time.sleep(TEAM_LOOP_SEC)

        t = threading.Thread(target=boss_loop, name="team-boss-loop", daemon=True)
        t.start()
        threads.append(t)
        log.info("team boss loop started (interval %ss, concurrency %s)",
                 TEAM_LOOP_SEC, TEAM_BOSS_CONCURRENCY)
    else:
        log.info("team boss loop disabled by TEAM_BOSS_LOOP=0")

    if os.getenv("TEAM_WORKER_LOOP", "1").strip() != "0":
        def worker_loop() -> None:
            time.sleep(TEAM_WORKER_DELAY_SEC)
            while True:
                try:
                    scheduler_tick(uid)
                except Exception:  # noqa: BLE001
                    log.exception("team scheduler tick failed")
                time.sleep(sched_interval)

        t = threading.Thread(target=worker_loop, name="team-scheduler", daemon=True)
        t.start()
        threads.append(t)
        log.info("team scheduler loop started (initial %ss, interval %ss, concurrency %s)",
                 TEAM_WORKER_DELAY_SEC, sched_interval, TEAM_WORKER_CONCURRENCY)
    else:
        log.info("team worker loop disabled by TEAM_WORKER_LOOP=0")
    return threads[0] if threads else None


# ── 消息入口（秒回执）────────────────────────────────────────────────────────

def receive_message(user_id: str, room_id: str, sender: str, text: str) -> dict[str, Any]:
    """群聊消息入口：落库 → （查询类直接答 | 其余入队回执）。

    非查询消息只做两次本地写（team_message + team_flow），不调 LLM，
    因此毫秒级返回；判定/建卡/拆 DAG 全在后台 boss 池并发行。
    """
    uid = user_id or DEFAULT_USER
    rid = (room_id or DEFAULT_ROOM).strip()
    room_get(uid, rid)
    _member_sync(rid, uid)
    message_insert(rid, uid, sender, "human", text)
    # 查询类先走确定性 SQL（不经过 LLM，杜绝编造卡号/名单）
    query_target = parse_query_intent(text)
    if query_target:
        try:
            res = team_query(uid, text)
            reply = render_query_reply(res)
            message_insert(rid, uid, MANAGER_NAME, "ai", reply)
            return {"ok": True, "intent": "query", "target": query_target,
                    "reply": reply, "result": res}
        except Exception as exc:  # noqa: BLE001
            log.exception("team query failed")
            reply = f"收到。查询失败：{exc}"
            message_insert(rid, uid, MANAGER_NAME, "ai", reply)
            return {"ok": True, "intent": "query", "target": query_target,
                    "reply": reply, "error": str(exc)}
    # 其余：入队即回执
    last = _one("select id from mem.team_message where user_id=%s "
                "order by id desc limit 1", (uid,))
    flow = team_crew.flow_create(uid, rid, int((last or {}).get("id") or 0))
    if not flow:
        # 兜底：队列写不进去也不能丢消息，退化为同步老路
        log.error("flow_create failed, fallback sync")
        recent = _recent(rid, uid)
        mi = model_router.parse_model_intent(uid, text)
        model_policy2 = None
        if mi.get("requested") and not mi.get("ok"):
            msg = str(mi.get("error") or "指定模型不可用")
            message_insert(rid, uid, MANAGER_NAME, "ai", msg)
            return {"ok": True, "intent": "chat", "reply": msg, "model_error": True}
        if mi.get("model"):
            model_policy2 = {"primary": mi["model"]["model_pk"], "fallbacks": []}
        try:
            intent, reply, title = _judge(recent, text)
        except Exception as exc:  # noqa: BLE001
            log.exception("fallback judge failed")
            intent = "goal" if goals.looks_like_goal(text) else "chat"
            reply = f"收到。（智能判定暂不可用：{exc}）"
        if intent == "task" and goals.looks_like_goal(text):
            intent = "goal"
        if model_policy2 and intent == "chat" and re.search(r"(做|执行|跑|完成|整理|处理|生成|写|建|安排|负责)", text):
            intent = "task"
            title = title or text[:60]
        if intent == "goal":
            try:
                f = _start_goal_flow(rid, uid, text, title or text[:60], MANAGER_NAME, "",
                                     model_policy=model_policy2)
                return {"ok": True, "intent": "goal", **f}
            except Exception as exc:  # noqa: BLE001
                log.exception("fallback goal spawn failed")
                msg = f"收到。立长期目标/建卡拆解失败：{exc}"
                message_insert(rid, uid, MANAGER_NAME, "ai", msg)
                return {"ok": True, "intent": "goal", "reply": msg, "error": str(exc)}
        if intent == "task":
            try:
                f = spawn_task_flow(rid, uid, text, title or text[:40], model_policy=model_policy2)
                return {"ok": True, "intent": "task", **f}
            except Exception as exc:  # noqa: BLE001
                log.exception("fallback spawn failed")
                msg = f"收到。建卡拆解失败：{exc}"
                message_insert(rid, uid, MANAGER_NAME, "ai", msg)
                return {"ok": True, "intent": "task", "reply": msg, "error": str(exc)}
        message_insert(rid, uid, MANAGER_NAME, "ai",
                       reply or "收到。有具体目标随时说，我来拆解推进。")
        return {"ok": True, "intent": "chat", "reply": reply}
    ack = f"收到，正在安排老大接待（流程 {flow['id']}）…"
    message_insert(rid, uid, MANAGER_NAME, "system", ack)
    return {"ok": True, "intent": "pending", "flow": flow["id"],
            "reply": ack, "queued": True}


# ── 路由 ────────────────────────────────────────────────────────────────────

def _uid(request: Request) -> str:
    # 与 collab.py 同口径：优先中间件放进 request.state 的用户，其次 query 兜底。
    u = getattr(request.state, "user", None) or request.query_params.get("user") or DEFAULT_USER
    return str(u)


def register_team(mcp) -> None:
    """把团队群聊路由挂到 console（由 app/mcp_server.py 调用，模式同 register_collab）。"""

    async def team_status(request: Request) -> JSONResponse:
        ep = _endpoint()
        return JSONResponse({
            "ok": True,
            "llm": {"configured": bool(ep and ep.configured),
                    "source": getattr(ep, "source", "") if ep else "",
                    "model": getattr(ep, "model", "") if ep else ""},
            "manager": MANAGER_NAME,
        })

    def team_rooms(request: Request) -> JSONResponse:
        uid = _uid(request)
        room = room_get(uid, (request.query_params.get("room") or DEFAULT_ROOM).strip())
        _member_sync(str(room["id"]), uid)
        return JSONResponse({"ok": True, "room": room, **member_list(str(room["id"]), uid)})

    def team_messages(request: Request) -> JSONResponse:
        uid = _uid(request)
        rid = (request.query_params.get("room") or DEFAULT_ROOM).strip()
        room_get(uid, rid)
        return JSONResponse(message_list(rid, uid,
                                         after_id=int(request.query_params.get("after") or 0),
                                         limit=int(request.query_params.get("limit") or 50)))

    async def team_message_send(request: Request) -> JSONResponse:
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            return JSONResponse({"ok": False, "error": "body 必须是 JSON"}, status_code=400)
        uid = _uid(request)
        rid = str((body or {}).get("room") or DEFAULT_ROOM).strip()
        sender = str((body or {}).get("sender") or "我").strip()[:60]
        text = str((body or {}).get("body") or "").strip()
        if not text:
            return JSONResponse({"ok": False, "error": "消息不能为空"}, status_code=400)
        try:
            return JSONResponse(receive_message(uid, rid, sender, text))
        except Exception as exc:  # noqa: BLE001
            log.exception("message receive failed")
            return JSONResponse({"ok": True, "intent": "chat",
                                 "reply": f"收到。（处理异常：{exc}）"})

    async def team_node_run(request: Request) -> JSONResponse:
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            return JSONResponse({"ok": False, "error": "body 必须是 JSON"}, status_code=400)
        try:
            return JSONResponse(run_node(str((body or {}).get("id") or ""),
                                          _uid(request),
                                          force=bool((body or {}).get("force", False))))
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        except Exception as exc:  # noqa: BLE001
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)

    async def team_advance(request: Request) -> JSONResponse:
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            return JSONResponse({"ok": False, "error": "body 必须是 JSON"}, status_code=400)
        try:
            return JSONResponse(advance(str((body or {}).get("id") or ""), _uid(request)))
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)

    def team_query_api(request: Request) -> JSONResponse:
        uid = _uid(request)
        q = (request.query_params.get("q") or "").strip()
        if not q:
            return JSONResponse({"ok": False, "error": "缺少 q 参数"}, status_code=400)
        try:
            return JSONResponse(team_query(uid, q,
                                           limit=int(request.query_params.get("limit") or 20)))
        except Exception as exc:  # noqa: BLE001
            log.exception("team query api failed")
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)

    def team_post_detail_api(request: Request) -> JSONResponse:
        uid = _uid(request)
        ref = (request.query_params.get("post") or "").strip()
        if not ref:
            return JSONResponse({"ok": False, "error": "缺少 post 参数"}, status_code=400)
        try:
            return JSONResponse(post_detail(uid, ref))
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=404)
        except Exception as exc:  # noqa: BLE001
            log.exception("team post detail api failed")
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)

    def team_member_detail_api(request: Request) -> JSONResponse:
        uid = _uid(request)
        ref = (request.query_params.get("id") or "").strip()
        if not ref:
            return JSONResponse({"ok": False, "error": "缺少 id 参数"}, status_code=400)
        try:
            return JSONResponse(member_detail(uid, ref))
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=404)
        except Exception as exc:  # noqa: BLE001
            log.exception("team member detail api failed")
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)

    def team_flows(request: Request) -> JSONResponse:
        uid = _uid(request)
        state = (request.query_params.get("state") or "").strip()
        return JSONResponse({"ok": True,
                             "flows": team_crew.flow_list(uid, state=state)})

    def team_crews(request: Request) -> JSONResponse:
        uid = _uid(request)
        post = (request.query_params.get("post") or "").strip()
        role = (request.query_params.get("role") or "").strip()
        boss = team_crew.boss_post(uid)
        return JSONResponse({"ok": True,
                             "boss_post": {"id": str(boss.get("id") or ""),
                                           "name": str(boss.get("name") or "")} if boss else None,
                             "crews": team_crew.crew_list(uid, post_id=post, role=role)})

    async def team_flow_cancel(request: Request) -> JSONResponse:
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            return JSONResponse({"ok": False, "error": "body 必须是 JSON"}, status_code=400)
        fid = str((body or {}).get("flow") or (body or {}).get("id") or "").strip()
        if not fid:
            return JSONResponse({"ok": False, "error": "缺少 flow/id"}, status_code=400)
        return JSONResponse(team_crew.flow_cancel(fid, _uid(request)))

    async def team_task_cancel(request: Request) -> JSONResponse:
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            return JSONResponse({"ok": False, "error": "body 必须是 JSON"}, status_code=400)
        tid = str((body or {}).get("task") or (body or {}).get("id") or "").strip()
        if not tid:
            return JSONResponse({"ok": False, "error": "缺少 task/id"}, status_code=400)
        try:
            return JSONResponse(cancel_tree("", _uid(request), task_id=tid))
        except Exception as exc:  # noqa: BLE001
            log.exception("task cancel failed")
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)

    async def team_ws_ticket(request: Request) -> JSONResponse:
        """WS 换票：浏览器（wintool WebView）不能自定义 header，Rust 侧拿
        x-api-key 调这里换一次性 ticket，把 path 拼到自己的 mem base 后给前端直连。"""
        tok = team_ws.issue_ticket()
        if not tok:
            return JSONResponse({"ok": False, "error": "ticket 发放失败（库不可用？）",
                                 "kind": "server"}, status_code=503)
        path = f"/console/api/team/ws?room={DEFAULT_ROOM}&ticket={tok}"
        return JSONResponse({"ok": True, "ticket": tok, "path": path,
                             "expires_in": team_ws.TICKET_TTL_SEC})

    mcp.custom_route("/console/api/team/status", methods=["GET"])(team_status)
    mcp.custom_route("/console/api/team/query", methods=["GET"])(team_query_api)
    mcp.custom_route("/console/api/team/post/detail", methods=["GET"])(team_post_detail_api)
    mcp.custom_route("/console/api/team/member/detail", methods=["GET"])(team_member_detail_api)
    mcp.custom_route("/console/api/team/rooms", methods=["GET"])(team_rooms)
    mcp.custom_route("/console/api/team/messages", methods=["GET"])(team_messages)
    mcp.custom_route("/console/api/team/message/send", methods=["POST"])(team_message_send)
    mcp.custom_route("/console/api/team/node/run", methods=["POST"])(team_node_run)
    mcp.custom_route("/console/api/team/task/advance", methods=["POST"])(team_advance)
    mcp.custom_route("/console/api/team/flows", methods=["GET"])(team_flows)
    mcp.custom_route("/console/api/team/ws/ticket", methods=["POST"])(team_ws_ticket)
    mcp.custom_route("/console/api/team/crews", methods=["GET"])(team_crews)
    mcp.custom_route("/console/api/team/flow/cancel", methods=["POST"])(team_flow_cancel)
    mcp.custom_route("/console/api/team/task/cancel", methods=["POST"])(team_task_cancel)
