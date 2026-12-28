"""任务卡工作日志子表（mem.task_work_log）—— 替代本地 runner.log 作为工作日志真源。

口径（2026-12-27 账号主定，卡 t-20261227-347616 / t-20261227-35eb65）：
  * 每张任务卡（mem.collab_task.id）对应多行工作日志，按阶段 phase 记录：
    claim / prompt / model_output / artifact / compact / checkpoint / state / finish / error / note…
  * 字段支持按 员工(ai_id) / 岗位(post_id) / 模型(model) / 任务卡(task_id) 关联查询；
    列表接口 join collab_task/post/ai_roster 返回任务标题/岗位名/员工名。
  * 与 mem.task_run_log（状态机事件 claim/heartbeat/finish 等）互补：
    task_run_log 仍负责状态机写回校验；task_work_log 存过程日志，不改旧表。
  * detail 只存计数/耗时/usage/路径/ID 等结构化元数据，禁止写密钥。
接口（/console/api/collab*，ConsoleAuthMiddleware 鉴权）：
  POST /collab/task/work-log      {task_id, phase?, event?, level?, title?, note?, detail?, ...}
  GET  /collab/work-logs          ?task_id=&ai_id=&post_id=&model=&vendor=&phase=&level=&q=&since_id=&limit=&offset=&order=
  GET  /collab/work-logs/facets   多维筛选的计数选项（员工/岗位/模型/阶段）
"""
from __future__ import annotations

import json
import logging
import re
from typing import Any

from starlette.requests import Request

from .config import DEFAULT_USER
from .console import _one, _rows
from .json_out import SafeJSONResponse as JSONResponse
from .task_board import _exec

log = logging.getLogger("zhishu-memory.work_log")
LEVELS = ("debug", "info", "warn", "error")
_LEVEL_ALIAS = {"warning": "warn", "err": "error"}


def _iso(v: Any) -> str:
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


def _like_escape(s: str) -> str:
    return str(s or "").replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _clean_detail(detail: Any) -> dict[str, Any]:
    if detail is None:
        return {}
    if not isinstance(detail, dict):
        detail = {"value": detail}
    try:
        raw = json.dumps(detail, ensure_ascii=False, default=str)
    except Exception:  # noqa: BLE001
        return {"value": str(detail)[:2000]}
    if len(raw) <= 8000:
        return detail
    return {"truncated": True, "preview": raw[:4000]}


def _view(r: dict[str, Any]) -> dict[str, Any]:
    row = {
        "id": int(r.get("id") or 0),
        "user_id": str(r.get("user_id") or ""),
        "task_id": str(r.get("task_id") or ""),
        "seq": int(r.get("seq") or 0),
        "ai_id": str(r.get("ai_id") or ""),
        "post_id": str(r.get("post_id") or ""),
        "model": str(r.get("model") or ""),
        "vendor": str(r.get("vendor") or ""),
        "phase": str(r.get("phase") or ""),
        "event": str(r.get("event") or "log"),
        "level": str(r.get("level") or "info"),
        "title": str(r.get("title") or ""),
        "note": str(r.get("note") or ""),
        "detail": _as_dict(r.get("detail")),
        "anchor": str(r.get("anchor") or ""),
        "duration_ms": int(r.get("duration_ms") or 0),
        "started_at": _iso(r.get("started_at")),
        "ended_at": _iso(r.get("ended_at")),
        "created_at": _iso(r.get("created_at")),
    }
    if "task_title" in r:
        row["task_title"] = str(r.get("task_title") or "")
    if "task_state" in r:
        row["task_state"] = str(r.get("task_state") or "")
    if "ai_name" in r:
        row["ai_name"] = str(r.get("ai_name") or "")
    if "post_name" in r:
        row["post_name"] = str(r.get("post_name") or "")
    return row


def add_log(user_id: str | None = None, *, task_id: str, ai_id: str = "", post_id: str = "",
            model: str = "", vendor: str = "", phase: str = "step", event: str = "log",
            level: str = "info", title: str = "", note: str = "", detail: Any = None,
            anchor: str = "", duration_ms: int = 0, started_at: Any = None,
            ended_at: Any = None) -> dict[str, Any]:
    uid = user_id or DEFAULT_USER
    tid = str(task_id or "").strip()
    if not tid:
        raise ValueError("task_id 必填")
    task = _one("select id, title, state, want_post, ai_id from mem.collab_task "
                "where user_id=%s and id=%s", (uid, tid))
    if not task:
        raise ValueError("任务不存在: " + tid)
    lv = str(level or "info").strip().lower()
    lv = _LEVEL_ALIAS.get(lv, lv)
    if lv not in LEVELS:
        raise ValueError("level 只能是 " + "/".join(LEVELS))
    ph = str(phase or "step").strip().lower()[:40] or "step"
    ev = str(event or "log").strip().lower()[:40] or "log"
    try:
        dur = max(0, int(duration_ms or 0))
    except (TypeError, ValueError) as exc:
        raise ValueError("duration_ms 必须是整数") from exc
    aid = str(ai_id or task.get("ai_id") or "").strip()[:100]
    pid = str(post_id or task.get("want_post") or "").strip()[:100]
    det = _clean_detail(detail)
    row = _one(
        """insert into mem.task_work_log
             (user_id, task_id, seq, ai_id, post_id, model, vendor, phase, event, level,
              title, note, detail, anchor, duration_ms, started_at, ended_at)
           values (%s,%s,
             (select coalesce(max(seq),0)+1 from mem.task_work_log where user_id=%s and task_id=%s),
             %s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s,%s,coalesce(%s, now()),%s)
           returning id, user_id, task_id, seq, ai_id, post_id, model, vendor, phase, event,
                     level, title, note, detail, anchor, duration_ms, started_at, ended_at, created_at""",
        (uid, tid, uid, tid, aid, pid, str(model or "")[:160], str(vendor or "")[:100],
         ph, ev, lv, str(title or "")[:200], str(note or "")[:2000],
         json.dumps(det, ensure_ascii=False, default=str), str(anchor or "")[:500],
         dur, started_at, ended_at),
    )
    if not row:
        raise RuntimeError("work log insert returned no row")
    out = _view(row)
    out.update(task_title=str(task.get("title") or ""), task_state=str(task.get("state") or ""))
    return {"ok": True, "id": out["id"], "seq": out["seq"], "log": out}


def list_logs(user_id: str | None = None, *, task_id: str = "", ai_id: str = "",
              post_id: str = "", model: str = "", vendor: str = "", phase: str = "",
              level: str = "", q: str = "", since_id: int = 0, limit: int = 100,
              offset: int = 0, order: str = "desc") -> dict[str, Any]:
    uid = user_id or DEFAULT_USER
    where = ["w.user_id=%s"]
    args: list[Any] = [uid]
    for col, val in (("task_id", task_id), ("ai_id", ai_id), ("post_id", post_id),
                     ("model", model), ("vendor", vendor), ("phase", phase), ("level", level)):
        v = str(val or "").strip()
        if v:
            where.append(f"w.{col}=%s")
            args.append(v.lower() if col in ("phase", "level") else v)
    if str(q or "").strip():
        pat = "%" + _like_escape(str(q).strip()) + "%"
        where.append("(w.title ilike %s escape '\\' or w.note ilike %s escape '\\' or w.phase ilike %s escape '\\')")
        args.extend([pat, pat, pat])
    try:
        since = int(since_id or 0)
    except (TypeError, ValueError):
        since = 0
    if since > 0:
        where.append("w.id > %s")
        args.append(since)
    try:
        lim = max(1, min(int(limit or 100), 500))
    except (TypeError, ValueError):
        lim = 100
    try:
        off = max(0, int(offset or 0))
    except (TypeError, ValueError):
        off = 0
    direction = "asc" if str(order or "").lower() == "asc" else "desc"
    rows = _rows(
        """select w.*, coalesce(t.title, '') as task_title, coalesce(t.state, '') as task_state,
                  coalesce(p.name, '') as post_name, coalesce(r.name, '') as ai_name
             from mem.task_work_log w
             left join mem.collab_task t on t.user_id=w.user_id and t.id=w.task_id
             left join mem.post p on p.user_id=w.user_id and p.id=w.post_id
             left join mem.ai_roster r on r.user_id=w.user_id and r.id=w.ai_id
            where """ + " and ".join(where) +
        f" order by w.id {direction} limit %s offset %s",
        (*args, lim, off),
    )
    logs = [_view(r) for r in rows]
    return {"ok": True, "count": len(logs), "limit": lim, "offset": off,
            "order": direction, "logs": logs, "has_more": len(logs) >= lim}


def facets(user_id: str | None = None) -> dict[str, Any]:
    uid = user_id or DEFAULT_USER

    def _grp(col: str, joins: str, name_expr: str, extra: str = "") -> list[dict[str, Any]]:
        sql = (f"select w.{col} as id, coalesce(max({name_expr}), '') as name, count(*)::int as n, "
               f"max(w.created_at) as last_at from mem.task_work_log w {joins} "
               f"where w.user_id=%s and w.{col} <> '' {extra} group by w.{col} "
               f"order by n desc, id limit 100")
        out = []
        for r in _rows(sql, (uid,)):
            out.append({"id": str(r.get("id") or ""), "name": str(r.get("name") or ""),
                        "count": int(r.get("n") or 0), "last_at": _iso(r.get("last_at"))})
        return out

    try:
        ai = _grp("ai_id", "left join mem.ai_roster r on r.user_id=w.user_id and r.id=w.ai_id",
                  "r.name", "and w.ai_id <> ''")
        posts = _grp("post_id", "left join mem.post p on p.user_id=w.user_id and p.id=w.post_id",
                     "p.name", "and w.post_id <> ''")
        models = _grp("model", "", "''", "and w.model <> ''")
        phases = [{"id": str(r.get("phase") or ""), "count": int(r.get("n") or 0)}
                  for r in _rows("select phase, count(*)::int as n from mem.task_work_log "
                                 "where user_id=%s group by phase order by n desc", (uid,))]
        levels = [{"id": str(r.get("level") or ""), "count": int(r.get("n") or 0)}
                  for r in _rows("select level, count(*)::int as n from mem.task_work_log "
                                 "where user_id=%s group by level order by n desc", (uid,))]
    except Exception as exc:  # noqa: BLE001
        log.warning("work log facets failed: %s", type(exc).__name__)
        return {"ok": False, "error": "工作日志筛选维度查询失败（请确认已执行 task_work_log 迁移）"}
    return {"ok": True, "ai": ai, "posts": posts, "models": models,
            "phases": phases, "levels": levels}


def register_work_log(mcp) -> None:
    def _uid(request: Request) -> str:
        state = getattr(request, "state", None)
        user = getattr(state, "user", None) if state is not None else None
        if isinstance(user, dict):
            user = user.get("user_id") or user.get("id")
        return str(user or DEFAULT_USER)

    async def work_log_create(request: Request) -> JSONResponse:
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            return JSONResponse({"ok": False, "error": "请求体必须是 JSON 对象"}, status_code=400)
        if not isinstance(body, dict):
            return JSONResponse({"ok": False, "error": "请求体必须是 JSON 对象"}, status_code=400)
        try:
            out = add_log(
                _uid(request), task_id=str(body.get("task_id", "")),
                ai_id=str(body.get("ai_id", "")), post_id=str(body.get("post_id", "")),
                model=str(body.get("model", "")), vendor=str(body.get("vendor", "")),
                phase=str(body.get("phase", "step")), event=str(body.get("event", "log")),
                level=str(body.get("level", "info")), title=str(body.get("title", "")),
                note=str(body.get("note", "")), detail=body.get("detail"),
                anchor=str(body.get("anchor", "")),
                duration_ms=body.get("duration_ms") or 0,
                started_at=body.get("started_at") or None,
                ended_at=body.get("ended_at") or None,
            )
            return JSONResponse(out)
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        except Exception as exc:  # noqa: BLE001
            log.warning("work log create failed: %s", type(exc).__name__)
            return JSONResponse({"ok": False, "error": "写入工作日志失败（请确认已执行 task_work_log 迁移）"}, status_code=503)

    def work_logs_list(request: Request) -> JSONResponse:
        qp = request.query_params
        try:
            lim = int(qp.get("limit", "100"))
            off = int(qp.get("offset", "0"))
            since = int(qp.get("since_id", "0"))
        except ValueError:
            lim, off, since = 100, 0, 0
        try:
            return JSONResponse(list_logs(
                _uid(request), task_id=str(qp.get("task_id", "")),
                ai_id=str(qp.get("ai_id", "")), post_id=str(qp.get("post_id", "")),
                model=str(qp.get("model", "")), vendor=str(qp.get("vendor", "")),
                phase=str(qp.get("phase", "")), level=str(qp.get("level", "")),
                q=str(qp.get("q", "")), since_id=since, limit=lim, offset=off,
                order=str(qp.get("order", "desc")),
            ))
        except Exception as exc:  # noqa: BLE001
            log.warning("work logs list failed: %s", type(exc).__name__)
            return JSONResponse({"ok": False, "error": "查询工作日志失败（请确认已执行 task_work_log 迁移）"}, status_code=503)

    def work_logs_facets(request: Request) -> JSONResponse:
        return JSONResponse(facets(_uid(request)))

    mcp.custom_route("/console/api/collab/task/work-log", methods=["POST"])(work_log_create)
    mcp.custom_route("/console/api/collab/work-logs", methods=["GET"])(work_logs_list)
    mcp.custom_route("/console/api/collab/work-logs/facets", methods=["GET"])(work_logs_facets)
