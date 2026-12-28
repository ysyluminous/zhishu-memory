"""长期目标（Goal）实体 —— 对齐妙手 GoalMode + zhishu-mem 任务卡。

设计来源（2026-12-26 调研 D:\\ai\\妙手\\resources\\app.asar）：
  * conversationGoalSchema = { goalId, objective, status, turnsUsed, maxGoalTurns,
    tokensUsed, timeUsedMs, createdAt, updatedAt }；
  * 状态机 active / paused / complete / blocked / usage_limited / turn_limited；
  * 工具 create_goal(objective) / update_goal / get_goal 挂在 plan 工具组；
  * 宿主事件 goal_state_update / goal-state-update → goal-state-changed；
  * 控制面 POST /v2/conversation/{id}/goal（返回 shouldQuery / runStarted）。

落到 zhishu-mem 的差异（复用现有能力，不重造任务执行）：
  * 目标是「跨多轮持续推进的长期意图」，本身不执行；执行仍由 mem.collab_task 完成；
  * 目标 1──N 任务卡：mem.collab_task.goal_id 关联（整棵子树继承同一 goal_id）；
  * 进度不落静态百分比，按关联任务卡状态实时聚合（done / 活跃 / 待办 / 失败）；
  * 目标来源可以是团队群聊（/team/message/send 识别 goal 意图），也可以直接
    /console/api/goals/create 创建；群聊流程记录 mem.team_flow.goal_id。

接口（均归 ConsoleAuthMiddleware 鉴权，路径前缀 /console/api/goals）：
  GET  /goals?status=&limit=          列表（含关联任务计数与进度）
  GET  /goals/detail?id=              详情（含关联任务卡）
  POST /goals/create                  创建
  POST /goals/update                  更新标题/描述/状态/优先级/最大轮次
  POST /goals/link-task               把已有任务卡挂到目标
  GET  /goals/query?q=&limit=         关键词查目标（供群聊确定性查询）

数据表：mem.goal + mem.collab_task.goal_id + mem.team_flow.goal_id
迁移：migrations/2026-12-26-mem-goal.sql / -rollback.sql
"""

from __future__ import annotations

import json
import logging
import re
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any

from starlette.requests import Request

from .config import DEFAULT_USER
from .console import _one, _rows
from .json_out import SafeJSONResponse as JSONResponse
from .task_board import _exec

log = logging.getLogger("zhishu-memory.goals")

TZ = timezone(timedelta(hours=8))

GOAL_STATUSES = ("active", "paused", "complete", "blocked", "usage_limited", "turn_limited")
_TERMINAL = ("complete",)
_DEFAULT_MAX_TURNS = 20
_MAX_TURNS_CAP = 200

# 确定性兜底：LLM 判定不可用或把「明确长期目标」判成普通 task 时使用。
_GOAL_HINT = re.compile(
    r"(长期目标|跨多轮|持续推进|持续跟踪|长期推进|长期跟踪|立一个?目标|设定.{0,6}目标|"
    r"目标[:：]|作为(?:一个)?长期|goal)",
    re.I,
)


def looks_like_goal(text: str) -> bool:
    """词面判断消息是否明确在立长期目标（只作兜底/提升，不替代 LLM 判定）。"""
    return bool(_GOAL_HINT.search(text or ""))


def _now() -> datetime:
    return datetime.now(TZ)


def _fmt_ts(v: Any) -> str:
    if not v:
        return ""
    if hasattr(v, "isoformat"):
        return v.isoformat()
    return str(v)


def _new_id() -> str:
    return "goal-" + datetime.now(TZ).strftime("%Y%m%d") + "-" + secrets.token_hex(3)


def _norm_status(status: str | None, default: str = "active") -> str:
    s = (status or "").strip().lower()
    if not s:
        return default
    if s not in GOAL_STATUSES:
        raise ValueError(f"status 只能是 {'/'.join(GOAL_STATUSES)}")
    return s


def _clamp_int(v: Any, lo: int, hi: int, default: int) -> int:
    try:
        n = int(v)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, n))


def _as_dict(v: Any) -> dict[str, Any]:
    if isinstance(v, dict):
        return v
    if isinstance(v, str) and v.strip():
        try:
            got = json.loads(v)
            return got if isinstance(got, dict) else {}
        except (TypeError, ValueError):
            return {}
    return {}


def compute_stats(tasks: list[dict[str, Any]]) -> dict[str, Any]:
    """纯函数：由关联任务卡状态计算目标进度（不存静态百分比）。"""
    total = len(tasks)
    buckets = {"done": 0, "active": 0, "pending": 0, "failed": 0, "cancelled": 0}
    for t in tasks:
        st = str(t.get("state") or "").strip().lower()
        if st == "done":
            buckets["done"] += 1
        elif st in ("claimed", "running", "dispatched"):
            buckets["active"] += 1
        elif st in ("failed", "blocked", "escalated"):
            buckets["failed"] += 1
        elif st == "cancelled":
            buckets["cancelled"] += 1
        else:
            buckets["pending"] += 1
    pct = int(round(100.0 * buckets["done"] / total)) if total else 0
    return {"total": total, **buckets, "progress": pct}


def _goal_from_row(row: dict[str, Any], stats: dict[str, Any] | None = None) -> dict[str, Any]:
    st = stats or {"total": 0, "done": 0, "active": 0, "pending": 0,
                   "failed": 0, "cancelled": 0, "progress": 0}
    status = str(row.get("status") or "active")
    if status == "complete" and not st.get("total"):
        st = {**st, "progress": 100}
    return {
        "id": str(row.get("id") or ""),
        "title": str(row.get("title") or ""),
        "objective": str(row.get("objective") or ""),
        "description": str(row.get("description") or ""),
        "status": status,
        "priority": int(row.get("priority") or 50),
        "owner_post": str(row.get("owner_post") or ""),
        "room_id": str(row.get("room_id") or ""),
        "main_card": str(row.get("main_card") or ""),
        "turns_used": int(row.get("turns_used") or 0),
        "max_goal_turns": int(row.get("max_goal_turns") or _DEFAULT_MAX_TURNS),
        "tokens_used": int(row.get("tokens_used") or 0),
        "time_used_ms": int(row.get("time_used_ms") or 0),
        "due_at": _fmt_ts(row.get("due_at")),
        "meta": _as_dict(row.get("meta")),
        "created_at": _fmt_ts(row.get("created_at")),
        "updated_at": _fmt_ts(row.get("updated_at")),
        "completed_at": _fmt_ts(row.get("completed_at")),
        "stats": st,
        "progress": int(st.get("progress") or 0),
        "task_count": int(st.get("total") or 0),
        "done_count": int(st.get("done") or 0),
    }


def _task_row(r: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": str(r.get("id") or ""),
        "title": str(r.get("title") or ""),
        "state": str(r.get("state") or "pending"),
        "ai_id": str(r.get("ai_id") or ""),
        "want_post": str(r.get("want_post") or ""),
        "parent_card": str(r.get("parent_card") or ""),
        "goal_id": str(r.get("goal_id") or ""),
        "importance": int(r.get("importance") or 0),
        "urgency": int(r.get("urgency") or 0),
        "roi_score": r.get("roi_score"),
        "created_at": _fmt_ts(r.get("created_at")),
        "updated_at": _fmt_ts(r.get("updated_at")),
        "finished_at": _fmt_ts(r.get("finished_at")),
        "anchor": str(r.get("anchor") or ""),
    }


def goal_tasks(goal_id: str, user_id: str | None = None) -> list[dict[str, Any]]:
    uid = user_id or DEFAULT_USER
    gid = (goal_id or "").strip()
    if not gid:
        return []
    rows = _rows(
        """select id, title, state, ai_id, want_post, parent_card, goal_id,
                  importance, urgency, roi_score, created_at, updated_at,
                  finished_at, anchor
             from mem.collab_task
            where user_id=%s and goal_id=%s
            order by case when parent_card='' then 0 else 1 end,
                     created_at asc, id asc""",
        (uid, gid),
    )
    return [_task_row(r) for r in rows]


def _stats_map(user_id: str) -> dict[str, dict[str, Any]]:
    """一次 group by 取各目标的任务状态计数（列表用，避免 N+1 拉全任务）。"""
    rows = _rows(
        """select goal_id,
                  count(*)::int as total,
                  count(*) filter (where state='done')::int as done,
                  count(*) filter (where state in ('claimed','running','dispatched'))::int as active,
                  count(*) filter (where state in ('failed','blocked','escalated'))::int as failed,
                  count(*) filter (where state='cancelled')::int as cancelled
             from mem.collab_task
            where user_id=%s and goal_id <> ''
            group by goal_id""",
        (user_id,),
    )
    out: dict[str, dict[str, Any]] = {}
    for r in rows:
        total = int(r.get("total") or 0)
        done = int(r.get("done") or 0)
        out[str(r["goal_id"])] = {
            "total": total,
            "done": done,
            "active": int(r.get("active") or 0),
            "failed": int(r.get("failed") or 0),
            "cancelled": int(r.get("cancelled") or 0),
            "pending": max(0, total - done - int(r.get("active") or 0)
                           - int(r.get("failed") or 0) - int(r.get("cancelled") or 0)),
            "progress": int(round(100.0 * done / total)) if total else 0,
        }
    return out


def _auto_complete(gid: str, uid: str, stats: dict[str, Any], status: str) -> str:
    """所有关联任务都 done 时自动把 active 目标置 complete（仅读时轻量校正）。"""
    if status != "active" or int(stats.get("total") or 0) <= 0:
        return status
    if int(stats.get("done") or 0) >= int(stats.get("total") or 0):
        try:
            n = _exec(
                """update mem.goal set status='complete', completed_at=now(), updated_at=now()
                    where user_id=%s and id=%s and status='active'""",
                (uid, gid),
            )
            if n:
                return "complete"
        except Exception:  # noqa: BLE001 —— 校正失败不影响读取
            log.exception("goal auto complete failed id=%s", gid)
    return status


def goal_list(user_id: str | None = None, status: str = "",
              limit: int = 50) -> dict[str, Any]:
    uid = user_id or DEFAULT_USER
    lim = max(1, min(int(limit or 50), 200))
    sql = "select * from mem.goal where user_id=%s"
    args: list[Any] = [uid]
    st = (status or "").strip().lower()
    if st:
        if st not in GOAL_STATUSES:
            raise ValueError(f"status 只能是 {'/'.join(GOAL_STATUSES)}")
        sql += " and status=%s"
        args.append(st)
    sql += " order by case status when 'active' then 0 when 'paused' then 1 else 2 end, priority desc, updated_at desc limit %s"
    args.append(lim)
    rows = _rows(sql, tuple(args))
    smap = _stats_map(uid)
    goals: list[dict[str, Any]] = []
    for r in rows:
        gid = str(r.get("id") or "")
        stats = smap.get(gid) or {"total": 0, "done": 0, "active": 0, "pending": 0,
                                  "failed": 0, "cancelled": 0, "progress": 0}
        old_status = str(r.get("status") or "active")
        new_status = _auto_complete(gid, uid, stats, old_status)
        rr = dict(r)
        if new_status != old_status:
            rr["status"] = new_status
        goals.append(_goal_from_row(rr, stats))
    return {"ok": True, "count": len(goals), "goals": goals}


def goal_get(goal_id: str, user_id: str | None = None) -> dict[str, Any]:
    uid = user_id or DEFAULT_USER
    gid = (goal_id or "").strip()
    if not gid:
        raise ValueError("id 必填")
    row = _one("select * from mem.goal where user_id=%s and id=%s", (uid, gid))
    if not row:
        raise ValueError(f"目标 {gid} 不存在")
    tasks = goal_tasks(gid, uid)
    stats = compute_stats(tasks)
    old_status = str(row.get("status") or "active")
    new_status = _auto_complete(gid, uid, stats, old_status)
    rr = dict(row)
    if new_status != old_status:
        rr["status"] = new_status
    return {"ok": True, "goal": _goal_from_row(rr, stats), "tasks": tasks}


def goal_create(title: str = "", objective: str = "", description: str = "",
                status: str = "active", priority: Any = 50,
                owner_post: str = "", room_id: str = "", main_card: str = "",
                max_goal_turns: Any = _DEFAULT_MAX_TURNS, due_at: Any = None,
                meta: Any = None, user_id: str | None = None) -> dict[str, Any]:
    uid = user_id or DEFAULT_USER
    obj = (objective or "").strip()
    ttl = (title or "").strip()
    if not obj and not ttl:
        raise ValueError("objective/title 至少填一个")
    if not obj:
        obj = ttl
    if not ttl:
        ttl = obj[:80]
    st = _norm_status(status, "active")
    prio = _clamp_int(priority, 0, 100, 50)
    mt = _clamp_int(max_goal_turns, 1, _MAX_TURNS_CAP, _DEFAULT_MAX_TURNS)
    gid = _new_id()
    _exec(
        """insert into mem.goal
             (id, user_id, title, objective, description, status, priority,
              owner_post, room_id, main_card, max_goal_turns, due_at, meta,
              completed_at)
           values (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb,
                   case when %s::text='complete' then now() else null end)""",
        (gid, uid, ttl[:200], obj[:8000], (description or "")[:8000], st, prio,
         (owner_post or "")[:80], (room_id or "")[:60], (main_card or "")[:60],
         mt, due_at or None,
         json.dumps(meta if isinstance(meta, dict) else {}, ensure_ascii=False), st),
    )
    log.info("goal created id=%s status=%s priority=%s", gid, st, prio)
    return goal_get(gid, uid)


def goal_update(goal_id: str, title: str | None = None, objective: str | None = None,
                description: str | None = None, status: str | None = None,
                priority: Any = None, max_goal_turns: Any = None,
                owner_post: str | None = None, main_card: str | None = None,
                meta: Any = None, user_id: str | None = None) -> dict[str, Any]:
    uid = user_id or DEFAULT_USER
    gid = (goal_id or "").strip()
    if not gid:
        raise ValueError("id 必填")
    row = _one("select * from mem.goal where user_id=%s and id=%s", (uid, gid))
    if not row:
        raise ValueError(f"目标 {gid} 不存在")
    cur_status = str(row.get("status") or "active")
    new_status = _norm_status(status, cur_status) if status is not None else cur_status
    new_title = (title if title is not None else str(row.get("title") or "")).strip()
    new_obj = (objective if objective is not None else str(row.get("objective") or "")).strip()
    if not new_title and not new_obj:
        raise ValueError("title/objective 不能同时为空")
    if not new_title:
        new_title = new_obj[:80]
    if not new_obj:
        new_obj = new_title
    new_desc = (description if description is not None
                else str(row.get("description") or ""))[:8000]
    new_prio = (_clamp_int(priority, 0, 100, int(row.get("priority") or 50))
                if priority is not None else int(row.get("priority") or 50))
    new_mt = (_clamp_int(max_goal_turns, 1, _MAX_TURNS_CAP,
                         int(row.get("max_goal_turns") or _DEFAULT_MAX_TURNS))
              if max_goal_turns is not None
              else int(row.get("max_goal_turns") or _DEFAULT_MAX_TURNS))
    new_op = (owner_post if owner_post is not None
              else str(row.get("owner_post") or ""))[:80]
    new_mc = (main_card if main_card is not None
              else str(row.get("main_card") or ""))[:60]
    new_meta = meta if meta is not None else _as_dict(row.get("meta"))
    if not isinstance(new_meta, dict):
        new_meta = {}
    _exec(
        """update mem.goal set
              title=%s, objective=%s, description=%s, status=%s, priority=%s,
              max_goal_turns=%s, owner_post=%s, main_card=%s, meta=%s::jsonb,
              completed_at=case when %s::text='complete' then coalesce(completed_at, now())
                                when %s::text='active' then null else completed_at end,
              updated_at=now()
            where user_id=%s and id=%s""",
        (new_title[:200], new_obj[:8000], new_desc, new_status, new_prio,
         new_mt, new_op, new_mc,
         json.dumps(new_meta, ensure_ascii=False), new_status, new_status, uid, gid),
    )
    log.info("goal updated id=%s status=%s -> %s", gid, cur_status, new_status)
    return goal_get(gid, uid)


def goal_set_status(goal_id: str, status: str,
                    user_id: str | None = None) -> dict[str, Any]:
    return goal_update(goal_id, status=status, user_id=user_id)


def goal_link_task(goal_id: str, task_id: str,
                   user_id: str | None = None) -> dict[str, Any]:
    uid = user_id or DEFAULT_USER
    gid = (goal_id or "").strip()
    tid = (task_id or "").strip()
    if not gid or not tid:
        raise ValueError("goal_id 与 task_id 必填")
    g = _one("select id from mem.goal where user_id=%s and id=%s", (uid, gid))
    if not g:
        raise ValueError(f"目标 {gid} 不存在")
    t = _one("select id, title, parent_card from mem.collab_task where user_id=%s and id=%s",
             (uid, tid))
    if not t:
        raise ValueError(f"任务卡 {tid} 不存在")
    _exec("update mem.collab_task set goal_id=%s, updated_at=now() where user_id=%s and id=%s",
          (gid, uid, tid))
    # 若该卡是主卡，兼作目标 main_card
    if not str(t.get("parent_card") or ""):
        _exec("update mem.goal set main_card=%s, updated_at=now() where user_id=%s and id=%s",
              (tid, uid, gid))
    log.info("goal link task goal=%s task=%s", gid, tid)
    out = goal_get(gid, uid)
    out["linked_task"] = tid
    return out


def goal_record_turn(goal_id: str, tokens: int = 0, time_ms: int = 0,
                     user_id: str | None = None) -> dict[str, Any] | None:
    """推进一轮目标：轮次 +1、累加 token/耗时；达到 max_goal_turns 转 turn_limited。"""
    uid = user_id or DEFAULT_USER
    gid = (goal_id or "").strip()
    if not gid:
        return None
    try:
        _exec(
            """update mem.goal set
                  turns_used = turns_used + 1,
                  tokens_used = tokens_used + %s,
                  time_used_ms = time_used_ms + %s,
                  status = case when status='active' and turns_used + 1 >= max_goal_turns
                                then 'turn_limited' else status end,
                  updated_at = now()
                where user_id=%s and id=%s""",
            (max(0, int(tokens or 0)), max(0, int(time_ms or 0)), uid, gid),
        )
        row = _one("select * from mem.goal where user_id=%s and id=%s", (uid, gid))
        return _goal_from_row(row) if row else None
    except Exception:  # noqa: BLE001 —— 统计失败不影响建卡主流程
        log.exception("goal record turn failed id=%s", gid)
        return None


def goal_query(user_id: str | None, q: str, limit: int = 20) -> dict[str, Any]:
    """群聊确定性查询用：按目标标题/objective/描述关键词查。"""
    uid = user_id or DEFAULT_USER
    kw = (q or "").strip()[:80]
    lim = max(1, min(int(limit or 20), 50))
    if not kw:
        return {"ok": True, "goals": [], "count": 0}
    pat = f"%{kw}%"
    rows = _rows(
        """select * from mem.goal
            where user_id=%s and (title ilike %s or objective ilike %s or description ilike %s)
            order by updated_at desc limit %s""",
        (uid, pat, pat, pat, lim),
    )
    smap = _stats_map(uid)
    goals = []
    for r in rows:
        gid = str(r.get("id") or "")
        stats = smap.get(gid) or {"total": 0, "done": 0, "active": 0, "pending": 0,
                                  "failed": 0, "cancelled": 0, "progress": 0}
        goals.append(_goal_from_row(r, stats))
    return {"ok": True, "goals": goals, "count": len(goals)}


# ── 路由 ────────────────────────────────────────────────────────────────────

def _uid(request: Request) -> str:
    u = getattr(request.state, "user", None) or request.query_params.get("user") or DEFAULT_USER
    return str(u)


def register_goals(mcp) -> None:  # noqa: ANN001
    """挂长期目标路由（由 app/mcp_server.py 调用，模式同 register_team）。"""

    def goals_list(request: Request) -> JSONResponse:
        try:
            return JSONResponse(goal_list(
                status=request.query_params.get("status", ""),
                limit=int(request.query_params.get("limit", "50") or 50),
                user_id=_uid(request)))
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        except Exception as exc:  # noqa: BLE001
            log.exception("goals list failed")
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)

    def goals_detail(request: Request) -> JSONResponse:
        try:
            return JSONResponse(goal_get(request.query_params.get("id", ""),
                                         user_id=_uid(request)))
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=404)
        except Exception as exc:  # noqa: BLE001
            log.exception("goals detail failed")
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)

    async def goals_create(request: Request) -> JSONResponse:
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            body = {}
        try:
            return JSONResponse(goal_create(
                title=str(body.get("title") or ""),
                objective=str(body.get("objective") or ""),
                description=str(body.get("description") or ""),
                status=str(body.get("status") or "active"),
                priority=body.get("priority", 50),
                owner_post=str(body.get("owner_post") or ""),
                room_id=str(body.get("room_id") or ""),
                main_card=str(body.get("main_card") or ""),
                max_goal_turns=body.get("max_goal_turns", _DEFAULT_MAX_TURNS),
                due_at=body.get("due_at"),
                meta=body.get("meta"),
                user_id=_uid(request)))
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        except Exception as exc:  # noqa: BLE001
            log.exception("goals create failed")
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)

    async def goals_update(request: Request) -> JSONResponse:
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            body = {}
        try:
            return JSONResponse(goal_update(
                goal_id=str(body.get("id") or ""),
                title=body.get("title") if "title" in body else None,
                objective=body.get("objective") if "objective" in body else None,
                description=body.get("description") if "description" in body else None,
                status=body.get("status") if "status" in body else None,
                priority=body.get("priority") if "priority" in body else None,
                max_goal_turns=body.get("max_goal_turns") if "max_goal_turns" in body else None,
                owner_post=body.get("owner_post") if "owner_post" in body else None,
                main_card=body.get("main_card") if "main_card" in body else None,
                meta=body.get("meta") if "meta" in body else None,
                user_id=_uid(request)))
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        except Exception as exc:  # noqa: BLE001
            log.exception("goals update failed")
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)

    async def goals_link_task(request: Request) -> JSONResponse:
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            body = {}
        try:
            return JSONResponse(goal_link_task(
                goal_id=str(body.get("goal_id") or body.get("id") or ""),
                task_id=str(body.get("task_id") or ""),
                user_id=_uid(request)))
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        except Exception as exc:  # noqa: BLE001
            log.exception("goals link task failed")
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)

    def goals_query_api(request: Request) -> JSONResponse:
        try:
            return JSONResponse(goal_query(
                _uid(request), request.query_params.get("q", ""),
                limit=int(request.query_params.get("limit", "20") or 20)))
        except Exception as exc:  # noqa: BLE001
            log.exception("goals query failed")
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)

    mcp.custom_route("/console/api/goals", methods=["GET"])(goals_list)
    mcp.custom_route("/console/api/goals/detail", methods=["GET"])(goals_detail)
    mcp.custom_route("/console/api/goals/create", methods=["POST"])(goals_create)
    mcp.custom_route("/console/api/goals/update", methods=["POST"])(goals_update)
    mcp.custom_route("/console/api/goals/link-task", methods=["POST"])(goals_link_task)
    mcp.custom_route("/console/api/goals/query", methods=["GET"])(goals_query_api)
