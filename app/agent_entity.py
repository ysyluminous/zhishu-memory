"""智能体实体层（A1 / t-20261217-50e7d7，父卡 t-20261217-bd95e2）。

要解决的问题：现有产品把「会话」当成智能体用——新建会话即白板，规则与记忆散落在
会话上下文里，自动压缩后漂移/丢失。本模块建立持久「智能体实体」：身份、派生链、
记忆 scope。**会话降级为执行实例**是 A3 的范围，这里只做实体与记忆分层。

记忆分层口径（零 DDL，由 mem.doc.path 前缀推导，权威）：
    agents/<agent_id>/…  该 agent 私有记忆
    shared/…             所有 agent 共享
    其余                 用户公共底层（对全部 agent 可见）

检索入口：
    scope_prefixes(agent_id) → ["agents/<id>/", "shared/", "__public__"]；空 id → None（不过滤=旧行为）
    path_in_scope(path, keys) → bool
    scope_of_path(path) → "agent:<id>" | "shared" | "public"

端点（/console/api/agent*，ConsoleAuthMiddleware 统一鉴权）：
    GET  /console/api/agent/list?status=
    POST /console/api/agent/create {name, parent_agent_id?, model?, vendor?, brief?, memory_scope?}
    GET  /console/api/agent/get?id=
    GET  /console/api/agent/children?parent=
    GET  /console/api/agent/scopes?agent=     各层记忆条数/样例
"""
from __future__ import annotations

import hashlib
import json
import logging
import secrets
from datetime import datetime, timezone
from typing import Any

from .config import DEFAULT_USER
from .json_out import SafeJSONResponse as JSONResponse
from .task_board import _exec, _one, _rows

log = logging.getLogger("dsh-zhishu-memory.agent")

AGENT_PREFIX = "agents/"
SHARED_PREFIX = "shared/"
PUBLIC_KEY = "__public__"          # scope_keys 中的公共底层占位键
MAX_LIMIT = 200


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def new_agent_id() -> str:
    return f"a-{datetime.now(timezone.utc).strftime('%Y%m%d')}-{secrets.token_hex(3)}"


# ── scope 语义（纯函数，检索层共用）─────────────────────────────────────────
def scope_of_path(path: str) -> str:
    p = (path or "").strip()
    if p.startswith(AGENT_PREFIX):
        rest = p[len(AGENT_PREFIX):]
        aid = rest.split("/", 1)[0]
        if aid:
            return f"agent:{aid}"
    if p.startswith(SHARED_PREFIX):
        return "shared"
    return "public"


def scope_prefixes(agent_id: str) -> list[str] | None:
    """该 agent 可见的 path 前缀集合；空 id → None（不过滤，保持旧行为）。"""
    aid = (agent_id or "").strip()
    if not aid:
        return None
    return [f"{AGENT_PREFIX}{aid}/", SHARED_PREFIX, PUBLIC_KEY]


def path_in_scope(path: str, keys: list[str] | None) -> bool:
    if keys is None:
        return True
    p = (path or "").strip()
    for k in keys:
        if k == PUBLIC_KEY:
            if not p.startswith(AGENT_PREFIX) and not p.startswith(SHARED_PREFIX):
                return True
        elif p.startswith(k):
            return True
    return False


def _agent_row(row: dict[str, Any] | None) -> dict[str, Any]:
    if not row:
        return {}
    out = dict(row)
    ms = out.get("memory_scope")
    if isinstance(ms, str):
        try:
            out["memory_scope"] = json.loads(ms)
        except Exception:  # noqa: BLE001
            out["memory_scope"] = {}
    return out


# ── 实体 CRUD ──────────────────────────────────────────────────────────────
def create(user_id: str, name: str, parent_agent_id: str = "", model: str = "",
           vendor: str = "", brief: str = "", memory_scope: dict | None = None,
           ruleset_ref: str = "", created_by: str = "") -> dict[str, Any]:
    uid = user_id or DEFAULT_USER
    nm = (name or "").strip()
    if not nm:
        raise ValueError("name 不能为空")
    pid = (parent_agent_id or "").strip()
    if pid:
        parent = _one("select id from mem.agent_entity where user_id=%s and id=%s", (uid, pid))
        if not parent:
            raise ValueError(f"父智能体不存在：{pid}")
    aid = new_agent_id()
    ms = json.dumps(memory_scope or {"inherit_shared": True}, ensure_ascii=False)
    _exec(
        """insert into mem.agent_entity
             (id,user_id,name,parent_agent_id,model,vendor,status,memory_scope,ruleset_ref,brief,created_by)
           values (%s,%s,%s,%s,%s,%s,'active',%s::jsonb,%s,%s,%s)""",
        (aid, uid, nm, pid, (model or "").strip(), (vendor or "").strip(),
         ms, (ruleset_ref or "").strip(), (brief or "").strip(), (created_by or uid).strip()),
    )
    log.info("agent created id=%s name=%s parent=%s", aid, nm, pid or "-")
    return get(uid, aid)


def get(user_id: str, agent_id: str) -> dict[str, Any]:
    uid = user_id or DEFAULT_USER
    row = _one("select * from mem.agent_entity where user_id=%s and id=%s", (uid, (agent_id or "").strip()))
    if not row:
        return {"ok": False, "error": "not found", "id": agent_id}
    out = _agent_row(row)
    parent = ""
    if out.get("parent_agent_id"):
        p = _one("select name from mem.agent_entity where user_id=%s and id=%s",
                 (uid, out["parent_agent_id"]))
        parent = str(p.get("name") or "") if p else ""
    return {"ok": True, "agent": out, "parent_name": parent}


def chain(user_id: str, agent_id: str, max_depth: int = 12) -> dict[str, Any]:
    """实体的派生链（self → 顶），供规则继承、界面展示与 digest。

    与 ``service._agent_chain`` 同口径：从自身向上收集父 id、去环、读失败返回已收集部分。
    这里额外带 name/ruleset_ref/model/vendor/status 展示字段，并返回 chain_ids（含自身）。
    """
    uid = user_id or DEFAULT_USER
    aid = (agent_id or "").strip()
    empty = {"ok": False, "error": "agent_id 不能为空", "agent_id": aid,
             "chain": [], "chain_ids": []}
    if not aid:
        return empty
    nodes: list[dict[str, Any]] = []
    seen: set[str] = set()
    cur = aid
    for _ in range(max(1, int(max_depth)) + 1):
        row = _one("select id,name,parent_agent_id,ruleset_ref,model,vendor,status "
                   "from mem.agent_entity where user_id=%s and id=%s", (uid, cur))
        if not row:
            break
        nodes.append({k: ("" if row.get(k) is None else str(row.get(k)))
                      for k in ("id", "name", "parent_agent_id", "ruleset_ref",
                                "model", "vendor", "status")})
        seen.add(cur)
        pid = str(row.get("parent_agent_id") or "")
        if not pid or pid in seen:
            break
        cur = pid
    if not nodes:
        return {"ok": False, "error": "not found", "agent_id": aid,
                "chain": [], "chain_ids": []}
    return {"ok": True, "agent_id": aid, "chain": nodes,
            "chain_ids": [n["id"] for n in nodes]}


def rule_digest(rows: list[dict[str, Any]]) -> str:
    """规则集指纹：只看影响注入结果的字段，按 path 排序，保证同一 agent 可复现。

    刻意不含 ts——同一规则没被改写就不该让指纹漂移；标题/优先级/强制位变了才变。
    """
    keyed = sorted(
        (str(r.get("path") or ""), str(r.get("kind") or ""), str(r.get("title") or ""),
         int(r.get("priority") or 0), bool(r.get("mandatory")), bool(r.get("pinned")),
         str(r.get("agent_id") or ""))
        for r in rows)
    blob = json.dumps(keyed, ensure_ascii=False)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


def ruleset_view(user_id: str, agent_id: str, limit: int = 200) -> dict[str, Any]:
    """实体的有效规则集（含祖先链私有规则的继承）+ 指纹。

    给 winTool 开工前拉取、以及「同一 agent 跨会话规则一致」的验收比对用。
    私有规则只在所属 agent 及其子孙链上可见（rules.active 已实现）。
    """
    uid = user_id or DEFAULT_USER
    aid = (agent_id or "").strip()
    ch = chain(uid, aid)
    if not ch.get("ok"):
        return {"ok": False, "error": ch.get("error") or "not found", "agent_id": aid}
    chain_ids = ch.get("chain_ids") or []
    try:
        from . import rules as _rules
        rows = _rules.active(uid, agent_id=aid, chain=chain_ids)
    except Exception:  # noqa: BLE001
        rows = []
    lim = max(1, min(int(limit or 200), 500))
    by_owner: dict[str, list[dict[str, Any]]] = {}
    out_rows: list[dict[str, Any]] = []
    for r in rows:
        owner = str(r.get("agent_id") or "") or "_global"
        item = {
            "path": str(r.get("path") or ""),
            "kind": str(r.get("kind") or ""),
            "title": str(r.get("title") or ""),
            "summary": str(r.get("summary") or "")[:240],
            "priority": int(r.get("priority") or 0),
            "pinned": bool(r.get("pinned")),
            "mandatory": bool(r.get("mandatory")),
            "agent_id": owner,
            "ts": str(r.get("ts") or ""),
        }
        by_owner.setdefault(owner, []).append(item)
        out_rows.append(item)
    return {
        "ok": True,
        "agent_id": aid,
        "chain": ch.get("chain") or [],
        "chain_ids": chain_ids,
        "count": len(out_rows),
        "truncated": len(out_rows) > lim,
        "rule_digest": rule_digest(rows),
        "by_owner": by_owner,
        "rules": out_rows[:lim],
    }


def children(user_id: str, parent_agent_id: str = "", limit: int = 50) -> dict[str, Any]:
    uid = user_id or DEFAULT_USER
    lim = max(1, min(int(limit or 50), MAX_LIMIT))
    pid = (parent_agent_id or "").strip()
    rows = _rows(
        "select id,name,status,model,vendor,created_at::text,last_active::text "
        "from mem.agent_entity where user_id=%s and parent_agent_id=%s "
        "order by created_at asc limit %s",
        (uid, pid, lim))
    return {"ok": True, "parent": pid, "count": len(rows), "children": rows}


def list_agents(user_id: str, status: str = "", limit: int = 50) -> dict[str, Any]:
    uid = user_id or DEFAULT_USER
    lim = max(1, min(int(limit or 50), MAX_LIMIT))
    st = (status or "").strip()
    if st:
        rows = _rows(
            "select id,name,parent_agent_id,status,model,vendor,created_at::text,"
            "last_active::text from mem.agent_entity where user_id=%s and status=%s "
            "order by created_at desc limit %s", (uid, st, lim))
    else:
        rows = _rows(
            "select id,name,parent_agent_id,status,model,vendor,created_at::text,"
            "last_active::text from mem.agent_entity where user_id=%s "
            "order by created_at desc limit %s", (uid, lim))
    return {"ok": True, "count": len(rows), "agents": rows}


def update_status(user_id: str, agent_id: str, status: str) -> dict[str, Any]:
    uid = user_id or DEFAULT_USER
    st = (status or "").strip()
    if st not in ("active", "idle", "archived"):
        raise ValueError("status 只能是 active|idle|archived")
    cur = _exec("update mem.agent_entity set status=%s, updated_at=now() "
                "where user_id=%s and id=%s", (st, uid, (agent_id or "").strip()))
    if not cur:
        return {"ok": False, "error": "not found"}
    return {"ok": True, "id": agent_id, "status": st}


def touch_last_active(user_id: str, agent_id: str) -> None:
    uid = user_id or DEFAULT_USER
    _exec("update mem.agent_entity set last_active=now() where user_id=%s and id=%s",
          (uid, (agent_id or "").strip()))


def set_brief(user_id: str, agent_id: str, brief: str) -> dict[str, Any]:
    uid = user_id or DEFAULT_USER
    cur = _exec("update mem.agent_entity set brief=%s, updated_at=now() "
                "where user_id=%s and id=%s", ((brief or "").strip(), uid, (agent_id or "").strip()))
    return {"ok": bool(cur), "id": agent_id}


# ── 记忆分层视图 ────────────────────────────────────────────────────────────
def _layer_counts(user_id: str, agent_id: str) -> dict[str, Any]:
    """按 path 前缀统计三层记忆（含 pending 排除，与 doc_list 口径一致）。"""
    keys = scope_prefixes(agent_id)
    if keys is None:
        keys = [PUBLIC_KEY, SHARED_PREFIX, AGENT_PREFIX]  # 无 agent 时给全量概览
    stats = {}
    with_prefix = keys if keys else []
    for label, pat in (
        ("private", f"{AGENT_PREFIX}{agent_id}/%"),
        ("shared", f"{SHARED_PREFIX}%"),
        ("public", None),
    ):
        if label == "private":
            n = _one("select count(*) c from mem.doc where user_id=%s and path like %s "
                     "and path not like '%%/pending/%%'", (user_id, pat))
            rows = _rows("select path,kind,title from mem.doc where user_id=%s and path like %s "
                         "and path not like '%%/pending/%%' order by updated_at desc limit 5",
                         (user_id, pat))
        elif label == "shared":
            n = _one("select count(*) c from mem.doc where user_id=%s and path like %s "
                     "and path not like '%%/pending/%%'", (user_id, pat))
            rows = _rows("select path,kind,title from mem.doc where user_id=%s and path like %s "
                         "and path not like '%%/pending/%%' order by updated_at desc limit 5",
                         (user_id, pat))
        else:
            n = _one("select count(*) c from mem.doc where user_id=%s "
                     "and path not like %s and path not like %s "
                     "and path not like '%%/pending/%%'",
                     (user_id, f"{AGENT_PREFIX}%", f"{SHARED_PREFIX}%"))
            rows = _rows("select path,kind,title from mem.doc where user_id=%s "
                         "and path not like %s and path not like %s "
                         "and path not like '%%/pending/%%' order by updated_at desc limit 5",
                         (user_id, f"{AGENT_PREFIX}%", f"{SHARED_PREFIX}%"))
        stats[label] = {"count": int(n.get("c", 0)) if n else 0, "sample": rows}
    return {"ok": True, "agent_id": agent_id, "scope_keys": keys, "layers": stats}


def visible_docs(user_id: str, agent_id: str, limit: int = 20) -> dict[str, Any]:
    """该 agent 可见的记忆路径（按层分组，验证用）。"""
    keys = scope_prefixes(agent_id)
    uid = user_id or DEFAULT_USER
    if keys is None:
        rows = _rows("select path,kind,title from mem.doc where user_id=%s "
                     "and path not like '%%/pending/%%' order by path asc limit %s",
                     (uid, max(1, min(int(limit), MAX_LIMIT))))
        return {"ok": True, "mode": "unfiltered", "count": len(rows), "docs": rows}
    priv = f"{AGENT_PREFIX}{agent_id}/%"
    shared = f"{SHARED_PREFIX}%"
    rows = _rows(
        "select path,kind,title from mem.doc where user_id=%s "
        "and (path like %s or path like %s "
        "     or (path not like %s and path not like %s)) "
        "and path not like '%%/pending/%%' order by path asc limit %s",
        (uid, priv, shared, f"{AGENT_PREFIX}%", f"{SHARED_PREFIX}%",
         max(1, min(int(limit), MAX_LIMIT))))
    return {"ok": True, "mode": "scoped", "scope_keys": keys,
            "count": len(rows), "docs": rows}


# ── 会话（A3：会话是 agent 的执行实例，可弃）──────────────────────────────
SESSION_KINDS = ("chat", "task", "autonomous")


def new_session_id() -> str:
    return f"s-{datetime.now(timezone.utc).strftime('%Y%m%d')}-{secrets.token_hex(3)}"


def sys_prompt_digest(user_id: str, agent_id: str) -> str:
    """建会话时的『实体状态快照指纹』：agent 规则链 + 记忆 scope + 父链。

    同一 agent 在同一时刻建的任意会话 digest 必须一致（可复现）；规则/派生关系变化后
    新会话 digest 随之变化，旧会话保留旧 digest（审计用）。
    """
    uid = user_id or DEFAULT_USER
    aid = (agent_id or "").strip()
    try:
        ch = chain(uid, aid)
        chain_ids = ch.get("chain_ids") or []
        from . import rules as _rules
        rows = _rules.active(uid, agent_id=aid, chain=chain_ids)
        rule_paths = sorted(str(r.get("path") or "") for r in rows)
        rdig = rule_digest(rows)
    except Exception:  # noqa: BLE001
        chain_ids, rule_paths, rdig = [], [], ""
    # 父链进指纹：换父/换祖先后新会话 digest 必须变（旧会话保留旧值，可审计）。
    payload = {
        "agent": aid,
        "scope_keys": scope_prefixes(aid),
        "chain": chain_ids,
        "rules": rule_paths,
        "rule_digest": rdig,
    }
    blob = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


def create_session(user_id: str, agent_id: str, kind: str = "chat", model: str = "",
                   transcript_ref: str = "") -> dict[str, Any]:
    """新建执行实例：必须绑已存在的 agent（未绑不允许建 session）。"""
    uid = user_id or DEFAULT_USER
    aid = (agent_id or "").strip()
    if not aid:
        raise ValueError("agent_id 不能为空：会话必须绑定智能体")
    row = _one("select id,model from mem.agent_entity where user_id=%s and id=%s", (uid, aid))
    if not row:
        raise ValueError(f"智能体不存在：{aid}")
    kd = (kind or "chat").strip()
    if kd not in SESSION_KINDS:
        raise ValueError(f"kind 只能是 {'/'.join(SESSION_KINDS)}")
    sid = new_session_id()
    digest = sys_prompt_digest(uid, aid)
    used_model = (model or "").strip() or str(row.get("model") or "")
    _exec(
        """insert into mem.agent_session
             (id,user_id,agent_id,kind,status,model,transcript_ref,sys_prompt_digest)
           values (%s,%s,%s,%s,'open',%s,%s,%s)""",
        (sid, uid, aid, kd, used_model, (transcript_ref or "").strip(), digest))
    touch_last_active(uid, aid)
    log.info("session created id=%s agent=%s kind=%s digest=%s", sid, aid, kd, digest)
    return get_session(uid, sid)


def get_session(user_id: str, session_id: str) -> dict[str, Any]:
    uid = user_id or DEFAULT_USER
    row = _one("select * from mem.agent_session where user_id=%s and id=%s",
               (uid, (session_id or "").strip()))
    if not row:
        return {"ok": False, "error": "not found", "id": session_id}
    out = dict(row)
    ag = _one("select name from mem.agent_entity where user_id=%s and id=%s",
              (uid, out.get("agent_id")))
    out["agent_name"] = str(ag.get("name") or "") if ag else ""
    return {"ok": True, "session": out}


def list_sessions(user_id: str, agent_id: str = "", status: str = "",
                  limit: int = 50) -> dict[str, Any]:
    uid = user_id or DEFAULT_USER
    lim = max(1, min(int(limit or 50), MAX_LIMIT))
    aid = (agent_id or "").strip()
    st = (status or "").strip()
    sql = ("select s.id,s.agent_id,s.kind,s.status,s.model,s.transcript_ref,"
           "s.sys_prompt_digest,s.messages_count,s.created_at::text,s.finished_at::text,"
           "a.name as agent_name from mem.agent_session s "
           "left join mem.agent_entity a on a.user_id=s.user_id and a.id=s.agent_id "
           "where s.user_id=%s")
    args: list[Any] = [uid]
    if aid:
        sql += " and s.agent_id=%s"
        args.append(aid)
    if st:
        sql += " and s.status=%s"
        args.append(st)
    sql += " order by s.created_at desc limit %s"
    args.append(lim)
    rows = _rows(sql, tuple(args))
    return {"ok": True, "count": len(rows), "sessions": rows}


def end_session(user_id: str, session_id: str, status: str = "closed") -> dict[str, Any]:
    uid = user_id or DEFAULT_USER
    st = "closed" if status not in ("closed", "aborted") else status
    cur = _exec("update mem.agent_session set status=%s, finished_at=now(), updated_at=now() "
                "where user_id=%s and id=%s", (st, uid, (session_id or "").strip()))
    if not cur:
        return {"ok": False, "error": "not found"}
    return {"ok": True, "id": session_id, "status": st}


def delete_session(user_id: str, session_id: str) -> dict[str, Any]:
    """会话可弃：只删执行记录，不动 agent 的记忆/规则（验收 c）。"""
    uid = user_id or DEFAULT_USER
    n = _exec("delete from mem.agent_session where user_id=%s and id=%s",
              (uid, (session_id or "").strip()))
    return {"ok": bool(n), "id": session_id}


# ── 路由（/console/api/agent*，ConsoleAuthMiddleware 统一鉴权）────────────────
def register_agent_api(mcp) -> None:  # noqa: ANN001
    async def list_view(request: Any) -> JSONResponse:
        return JSONResponse(list_agents(DEFAULT_USER, request.query_params.get("status", ""),
                                        int(request.query_params.get("limit", 50) or 50)))

    async def create_view(request: Any) -> JSONResponse:
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            body = {}
        try:
            return JSONResponse(create(DEFAULT_USER, body.get("name", ""),
                                     parent_agent_id=body.get("parent_agent_id", ""),
                                     model=body.get("model", ""), vendor=body.get("vendor", ""),
                                     brief=body.get("brief", ""),
                                     memory_scope=body.get("memory_scope"),
                                     ruleset_ref=body.get("ruleset_ref", ""),
                                     created_by=body.get("created_by", "")))
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)

    async def get_view(request: Any) -> JSONResponse:
        return JSONResponse(get(DEFAULT_USER, request.query_params.get("id", "")))

    async def chain_view(request: Any) -> JSONResponse:
        return JSONResponse(chain(DEFAULT_USER, request.query_params.get("id", "")))

    async def ruleset_view_route(request: Any) -> JSONResponse:
        try:
            lim = int(request.query_params.get("limit", 200) or 200)
        except ValueError:
            lim = 200
        return JSONResponse(ruleset_view(DEFAULT_USER, request.query_params.get("id", ""), lim))

    async def children_view(request: Any) -> JSONResponse:
        return JSONResponse(children(DEFAULT_USER, request.query_params.get("parent", ""),
                                     int(request.query_params.get("limit", 50) or 50)))

    async def scopes_view(request: Any) -> JSONResponse:
        return JSONResponse(_layer_counts(DEFAULT_USER, request.query_params.get("agent", "")))

    async def visible_view(request: Any) -> JSONResponse:
        return JSONResponse(visible_docs(DEFAULT_USER, request.query_params.get("agent", ""),
                                         int(request.query_params.get("limit", 20) or 20)))

    mcp.custom_route("/console/api/agent/list", methods=["GET"])(list_view)
    mcp.custom_route("/console/api/agent/create", methods=["POST"])(create_view)
    mcp.custom_route("/console/api/agent/get", methods=["GET"])(get_view)
    mcp.custom_route("/console/api/agent/chain", methods=["GET"])(chain_view)
    mcp.custom_route("/console/api/agent/ruleset", methods=["GET"])(ruleset_view_route)
    mcp.custom_route("/console/api/agent/children", methods=["GET"])(children_view)
    async def rule_check_view(request: Any) -> JSONResponse:
        """动手前判定（A2）：deny 一票否决 > 具体 AI 白名单 > 全体白名单 > 默认 ask。"""
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            body = {}
        try:
            from . import collab as _collab
            return JSONResponse(_collab.authorize(
                str(body.get("ai_id") or ""), str(body.get("scope") or "action"),
                str(body.get("target") or ""), user_id=DEFAULT_USER))
        except Exception as exc:  # noqa: BLE001
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)

    mcp.custom_route("/console/api/agent/scopes", methods=["GET"])(scopes_view)
    mcp.custom_route("/console/api/agent/visible", methods=["GET"])(visible_view)
    mcp.custom_route("/console/api/agent/rule-check", methods=["POST"])(rule_check_view)

    async def session_create_view(request: Any) -> JSONResponse:
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            body = {}
        try:
            return JSONResponse(create_session(DEFAULT_USER, body.get("agent_id", ""),
                                              kind=body.get("kind", "chat"),
                                              model=body.get("model", ""),
                                              transcript_ref=body.get("transcript_ref", "")))
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)

    async def session_list_view(request: Any) -> JSONResponse:
        return JSONResponse(list_sessions(DEFAULT_USER, request.query_params.get("agent", ""),
                                          request.query_params.get("status", ""),
                                          int(request.query_params.get("limit", 50) or 50)))

    async def session_end_view(request: Any) -> JSONResponse:
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            body = {}
        return JSONResponse(end_session(DEFAULT_USER, body.get("id", ""),
                                       status=body.get("status", "closed")))

    async def session_get_view(request: Any) -> JSONResponse:
        return JSONResponse(get_session(DEFAULT_USER, request.query_params.get("id", "")))

    async def session_delete_view(request: Any) -> JSONResponse:
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            body = {}
        return JSONResponse(delete_session(DEFAULT_USER, body.get("id", "")))

    mcp.custom_route("/console/api/agent/session-create", methods=["POST"])(session_create_view)
    mcp.custom_route("/console/api/agent/session-list", methods=["GET"])(session_list_view)
    mcp.custom_route("/console/api/agent/session-end", methods=["POST"])(session_end_view)
    mcp.custom_route("/console/api/agent/session-get", methods=["GET"])(session_get_view)
    mcp.custom_route("/console/api/agent/session-delete", methods=["POST"])(session_delete_view)
