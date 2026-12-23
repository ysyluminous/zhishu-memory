"""winTool 长任务交互面（W3 / t-20261218-fc1d47）：``/api/wintool/v1/*`` 扩展。

W2 只开了 ``run/*``（给 kernel 消费）。W3 把同一批能力暴露给人：列智能体/会话、
下发、看进度、答问卡、人工接管。仍只做 **key 鉴权 + 转发**，不重造状态机
（复用 app/agent_entity.py、app/agent_run.py、app/asks.py）；面板读同一份库，
不新增第二实现。

契约（winTool 的 AgentRuns 页消费）：
* GET  /agents?status=&limit=                     列智能体
* GET  /sessions?agent_id=&status=&limit=          列会话（各附 last_run 摘要）
* POST /sessions {agent_id,kind?,model?,transcript_ref?}
* GET  /session?id=                               单会话
* GET  /runs?session_id=&status=&limit=            列 run
* GET  /asks?state=pending|answered&limit=         请示（pending / 已拍板）
* POST /ask-answer {id|ask_key, answer_key, note}  作答并立即 auto_unblock 续跑
* POST /takeover {id, note}                        人工接管=冻结自动执行（paused+[takeover] 标记）

红线同 wintool_run_api：无有效 key 一律 401；不存消息正文；审计只记 id/action。
"""
from __future__ import annotations

import logging
from typing import Any

from starlette.requests import Request

from . import agent_entity as ae
from . import agent_run as ar
from . import asks as ak
from .json_out import SafeJSONResponse as JSONResponse
from .task_board import _rows
from .wintool_run_api import _bad, _body, _uid

log = logging.getLogger("dsh-zhishu-memory.wintool-console")

ASK_STATE = {
    "pending": ("pending", "deferred"),
    "answered": ("answered", "acked"),
}


def _asks_sql(state: str, limit: int) -> tuple[str, tuple[Any, ...]]:
    st = ASK_STATE.get(state)
    if not st:
        return "", ()
    sql = (
        "select id, ask_key, title, body, options, recommend, priority, status, "
        "source, anchor, due_at::text as due_at, created_at::text as created_at, "
        "answered_by, answer_key, answer_note, answered_at::text as answered_at, "
        "card_id, result "
        "from mem.ask where user_id=%s and status in (" + ",".join(["%s"] * len(st)) + ") "
        "order by priority desc, created_at limit %s"
    )
    return sql, tuple(st) + (limit,)


def register_wintool_console(mcp) -> None:  # noqa: ANN001
    def _q(request: Request, key: str, default: str = "") -> str:
        return (request.query_params.get(key) or default).strip()

    async def agents(request: Request) -> JSONResponse:
        uid, err = await _uid(request)
        if err:
            return err
        try:
            lim = max(1, min(int(_q(request, "limit", "50")), 100))
        except ValueError:
            lim = 50
        return JSONResponse(ae.list_agents(uid, _q(request, "status"), lim))

    async def sessions(request: Request) -> JSONResponse:
        uid, err = await _uid(request)
        if err:
            return err
        try:
            lim = max(1, min(int(_q(request, "limit", "50")), 100))
        except ValueError:
            lim = 50
        aid = _q(request, "agent_id")
        st = _q(request, "status")
        sql = (
            "select s.id,s.agent_id,s.kind,s.status,s.model,s.transcript_ref,"
            "s.sys_prompt_digest,s.messages_count,s.created_at::text as created_at,"
            "s.finished_at::text as finished_at,a.name as agent_name "
            "from mem.agent_session s left join mem.agent_entity a "
            "on a.user_id=s.user_id and a.id=s.agent_id where s.user_id=%s"
        )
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
        # 每个会话的「最近 run」摘要（一条 distinct-on 查询，避免 N+1）。
        ids = [str(r["id"]) for r in rows]
        if ids:
            ph = ",".join(["%s"] * len(ids))
            last = _rows(
                "select distinct on (session_id) session_id, id, title, status, "
                "step_cursor, total_steps, error, updated_at::text as updated_at "
                f"from mem.agent_run where user_id=%s and session_id in ({ph}) "
                "order by session_id, created_at desc",
                (uid, *ids),
            )
            lut = {str(x["session_id"]): x for x in last}
            for r in rows:
                r["last_run"] = lut.get(str(r["id"]))
        return JSONResponse({"ok": True, "count": len(rows), "sessions": rows})

    async def session_create(request: Request) -> JSONResponse:
        uid, err = await _uid(request)
        if err:
            return err
        b = await _body(request)
        try:
            row = ae.create_session(
                uid, str(b.get("agent_id") or ""), str(b.get("kind") or "chat"),
                str(b.get("model") or ""), str(b.get("transcript_ref") or ""))
        except ValueError as exc:
            return _bad(str(exc), 400)
        log.info("wintool session-create agent=%s id=%s", b.get("agent_id"), row.get("id"))
        # ae.create_session 已返回 {ok,session}；此处平铺，避免 {session:{session:{...}}} 双层包装。
        inner = row.get("session") if isinstance(row, dict) and "session" in row else row
        return JSONResponse({"ok": True, "session": inner})

    async def session_get(request: Request) -> JSONResponse:
        uid, err = await _uid(request)
        if err:
            return err
        return JSONResponse(ae.get_session(uid, _q(request, "id")))

    async def runs(request: Request) -> JSONResponse:
        uid, err = await _uid(request)
        if err:
            return err
        try:
            lim = max(1, min(int(_q(request, "limit", "50")), 100))
        except ValueError:
            lim = 50
        return JSONResponse(ar.list_runs(uid, _q(request, "session_id"),
                                        _q(request, "status"), lim))

    async def asks_view(request: Request) -> JSONResponse:
        uid, err = await _uid(request)
        if err:
            return err
        state = _q(request, "state", "pending")
        sql, params = _asks_sql(state, 50)
        if not sql:
            return _bad("state 只能是 pending/answered")
        rows = _rows(sql, (uid, *params))
        return JSONResponse({"ok": True, "state": state, "count": len(rows), "asks": rows})

    async def ask_answer(request: Request) -> JSONResponse:
        uid, err = await _uid(request)
        if err:
            return err
        b = await _body(request)
        ident = str(b.get("id") or b.get("ask_key") or "").strip()
        if not ident:
            return _bad("id 或 ask_key 必填")
        res = ak.answer_ask(uid, ident, str(b.get("answer_key") or ""),
                            str(b.get("note") or ""), actor="wintool")
        unblocked: list[dict[str, Any]] = []
        if res.get("ok"):
            # 答完立即解阻塞（不等 tick），让底座内「回答→续跑」当即可见。
            unblocked = ar._auto_unblock(uid)
        out = dict(res)
        out["unblocked"] = unblocked
        log.info("wintool ask-answer ident=%s ok=%s unblocked=%d",
                 ident, res.get("ok"), len(unblocked))
        return JSONResponse(out)

    async def takeover(request: Request) -> JSONResponse:
        uid, err = await _uid(request)
        if err:
            return err
        b = await _body(request)
        res = ar.takeover(uid, str(b.get("id") or ""), str(b.get("note") or ""))
        log.info("wintool takeover run=%s ok=%s", b.get("id"), res.get("ok"))
        return JSONResponse(res)

    # ── 实体面（t-20261218-58c198）：winTool 开工前先选实体，规则/记忆由实体链决定 ──
    async def entity_list(request: Request) -> JSONResponse:
        uid, err = await _uid(request)
        if err:
            return err
        try:
            lim = max(1, min(int(_q(request, "limit", "50")), 100))
        except ValueError:
            lim = 50
        return JSONResponse(ae.list_agents(uid, _q(request, "status"), lim))

    async def entity_get(request: Request) -> JSONResponse:
        uid, err = await _uid(request)
        if err:
            return err
        aid = _q(request, "id")
        got = ae.get(uid, aid)
        if not got.get("ok"):
            return JSONResponse(got)
        ch = ae.chain(uid, aid)
        got["chain"] = ch.get("chain") or []
        got["chain_ids"] = ch.get("chain_ids") or []
        return JSONResponse(got)

    async def entity_rules(request: Request) -> JSONResponse:
        uid, err = await _uid(request)
        if err:
            return err
        try:
            lim = max(1, min(int(_q(request, "limit", "200")), 500))
        except ValueError:
            lim = 200
        return JSONResponse(ae.ruleset_view(uid, _q(request, "id"), lim))

    async def entity_scope(request: Request) -> JSONResponse:
        uid, err = await _uid(request)
        if err:
            return err
        return JSONResponse(ae._layer_counts(uid, _q(request, "id")))

    mcp.custom_route("/api/wintool/v1/entity/list", methods=["GET"])(entity_list)
    mcp.custom_route("/api/wintool/v1/entity/get", methods=["GET"])(entity_get)
    mcp.custom_route("/api/wintool/v1/entity/rules", methods=["GET"])(entity_rules)
    mcp.custom_route("/api/wintool/v1/entity/scope", methods=["GET"])(entity_scope)

    mcp.custom_route("/api/wintool/v1/agents", methods=["GET"])(agents)
    mcp.custom_route("/api/wintool/v1/sessions", methods=["GET"])(sessions)
    mcp.custom_route("/api/wintool/v1/session/create", methods=["POST"])(session_create)
    mcp.custom_route("/api/wintool/v1/session", methods=["GET"])(session_get)
    mcp.custom_route("/api/wintool/v1/runs", methods=["GET"])(runs)
    mcp.custom_route("/api/wintool/v1/asks", methods=["GET"])(asks_view)
    mcp.custom_route("/api/wintool/v1/ask-answer", methods=["POST"])(ask_answer)
    mcp.custom_route("/api/wintool/v1/takeover", methods=["POST"])(takeover)
