"""岗位 → 员工实例池 + 接待流程队列（2026-12-21 P1：多老大并行接待）。

背景：原群聊实现一条消息内联同步跑 judge/brief/plan，且只有一个后台 worker
串行执行子卡——一条没跑完后面全堵，用户「打断不了、只能暂停第一个」。

本模块提供两层原语（表结构见 migrations/2026-12-21-team-crew.sql）：
  1) mem.team_crew  岗位（mem.post）的可复用员工实例：总裁1号/总裁2号…；
     同一岗位可有多名员工，按 last_used_at 复用，不够就按需新建（有上限）。
  2) mem.team_flow  消息级接待流程：人发一句话 → 立刻入队回执 →
     后台线程池并发行接待（每条流程绑一个 boss 员工），支持取消。

只依赖 console._conn/_one/_rows 与 task_board._exec，不引入新框架。
"""
from __future__ import annotations

import json
import logging
import os
import secrets
import threading
import time
from datetime import datetime
from typing import Any

from .config import DEFAULT_USER, MEM_DSN
from .console import _conn, _one, _rows
from .task_board import _exec

log = logging.getLogger("zhishu-memory.team_crew")

# 环境口径：
#   TEAM_BOSS_POST   指定 boss 岗位（post id / post_key / 名字片段），留空自动识别
#   TEAM_BOSS_MAX    同一账号最多自动新建多少名 boss 员工（默认 8）
#   TEAM_CREW_MAX    同一岗位最多自动新建多少名员工（默认 32）
#   TEAM_CREW_CTX_LIMIT  每名员工自带上下文保留条数（默认 20）
BOSS_POST_ENV = os.getenv("TEAM_BOSS_POST", "").strip()
BOSS_MAX = max(1, int(os.getenv("TEAM_BOSS_MAX") or "8"))
CREW_MAX_PER_POST = max(1, int(os.getenv("TEAM_CREW_MAX") or "32"))
CREW_CTX_LIMIT = max(1, int(os.getenv("TEAM_CREW_CTX_LIMIT") or "20"))

ROLE_BOSS = "boss"
ROLE_WORKER = "worker"

# 进程内串行化「找空闲 + 按需新建」：并行流程同时进场时，
# 既不会抢同一名员工，也不会同时算出同一个「总裁1号」。
# （跨进程靠 team_crew(user_id,post_id,label) 唯一索引兜底。）
_pool_lock = threading.RLock()


# ── 岗位解析 ────────────────────────────────────────────────────────────────

def _resolve_post(user_id: str, ref: str) -> dict[str, Any] | None:
    """按 id / post_key / 名字解析岗位（enabled 优先）。ref 为空返回 None。"""
    ref = (ref or "").strip()
    if not ref:
        return None
    rows = _rows(
        "select * from mem.post where user_id=%s and enabled "
        "and (id=%s or post_key=%s or name=%s or title=%s) "
        "order by case when id=%s then 0 else 1 end limit 1",
        (user_id, ref, ref, ref, ref, ref),
    )
    return rows[0] if rows else None


def boss_post(user_id: str = "") -> dict[str, Any] | None:
    """boss 岗位：env 指定 > post:president/总裁/负责人 > 首个启用岗位。"""
    uid = user_id or DEFAULT_USER
    if BOSS_POST_ENV:
        p = _resolve_post(uid, BOSS_POST_ENV)
        if p:
            return p
        log.warning("TEAM_BOSS_POST=%r 未命中，回退自动识别", BOSS_POST_ENV)
    p = _resolve_post(uid, "post:president") or _resolve_post(uid, "president")
    if p:
        return p
    rows = _rows(
        "select * from mem.post where user_id=%s and enabled "
        "and (name like '%%总裁%%' or title like '%%总裁%%' "
        "     or name like '%%负责人%%' or title like '%%负责人%%') "
        "order by preferred_order limit 1",
        (uid,),
    )
    if rows:
        return rows[0]
    rows = _rows("select * from mem.post where user_id=%s and enabled "
                 "order by preferred_order limit 1", (uid,))
    return rows[0] if rows else None


# ── 员工池 ──────────────────────────────────────────────────────────────────

def _next_label(user_id: str, post: dict[str, Any]) -> str:
    """岗位名下编号：总裁 → 总裁1号、总裁2号…（跳过已占用编号）。

    取名字优先：prod 总裁岗 name=「总裁」而 title=「总监（总裁）」，
    用 title 会编出「总监（总裁）1号」，不是用户要的「总裁N号」。
    """
    base = str(post.get("name") or post.get("title") or "员工").strip() or "员工"
    if base.endswith("岗"):
        base = base[:-1]
    rows = _rows("select label from mem.team_crew where user_id=%s and post_id=%s",
                 (user_id, str(post.get("id") or "")))
    used = {str(r.get("label") or "") for r in rows}
    n = 1
    while f"{base}{n}号" in used:
        n += 1
    return f"{base}{n}号"


def crew_list(user_id: str = "", post_id: str = "", role: str = "") -> list[dict[str, Any]]:
    uid = user_id or DEFAULT_USER
    sql = "select * from mem.team_crew where user_id=%s"
    args: list[Any] = [uid]
    if post_id.strip():
        sql += " and post_id=%s"
        args.append(post_id.strip())
    if role.strip():
        sql += " and role=%s"
        args.append(role.strip())
    sql += " order by role, post_id, created_at"
    return _rows(sql, tuple(args))


def crew_get(crew_id: str, user_id: str = "") -> dict[str, Any] | None:
    uid = user_id or DEFAULT_USER
    if not crew_id:
        return None
    return _one("select * from mem.team_crew where user_id=%s and id=%s", (uid, crew_id))


def create_crew(user_id: str, post_id: str, role: str = ROLE_WORKER,
                label: str = "", ai_id: str = "", state: str = "idle",
                flow_id: str = "") -> dict[str, Any] | None:
    """新建一名员工实例（岗位名下自动编号）。post_id 必须已存在。

    state/flow_id 供 acquire 直接建成 busy：新建即占用，避免「刚建好还是 idle
    被下一个流程抢走」的窗口。
    """
    uid = user_id or DEFAULT_USER
    post = _one("select * from mem.post where user_id=%s and id=%s", (uid, post_id))
    if not post:
        raise ValueError(f"岗位不存在: {post_id}")
    lbl = label.strip() or _next_label(uid, post)
    cid = "crew-" + secrets.token_hex(4)
    channel = ai_id.strip() or str(post.get("bound_tool") or "")
    _exec(
        """insert into mem.team_crew (id, user_id, post_id, role, label, ai_id,
                                     state, flow_id)
           values (%s,%s,%s,%s,%s,%s,%s,%s)""",
        (cid, uid, post_id, role, lbl[:60], channel[:60], state,
         (flow_id or "")[:60]),
    )
    row = crew_get(cid, uid)
    log.info("crew created %s label=%s post=%s role=%s state=%s",
             cid, lbl, post_id, role, state)
    return row


def _pick_idle_atomic(user_id: str, post_id: str, role: str, flow_id: str) -> dict[str, Any] | None:
    """同事务内 select ... for update skip locked + 置忙，避免两个流程抢同一名员工。"""
    try:
        with _conn(MEM_DSN) as c:
            with c.cursor() as cur:
                cur.execute(
                    """select id from mem.team_crew
                        where user_id=%s and post_id=%s and role=%s and state='idle'
                        order by last_used_at asc nulls first, created_at asc
                        limit 1 for update skip locked""",
                    (user_id, post_id, role),
                )
                got = cur.fetchone()
                if not got:
                    return None
                cid = str(got[0])
                cur.execute(
                    """update mem.team_crew set state='busy', flow_id=%s, updated_at=now()
                        where id=%s""",
                    (flow_id, cid),
                )
                cur.execute("select * from mem.team_crew where id=%s", (cid,))
                cols = [d.name for d in cur.description]
                row = cur.fetchone()
                return dict(zip(cols, row)) if row else None
    except Exception:  # noqa: BLE001
        log.exception("acquire idle failed post=%s role=%s", post_id, role)
        return None


def acquire(user_id: str, post_ref: str, role: str = ROLE_WORKER,
            flow_id: str = "", allow_create: bool = True) -> dict[str, Any] | None:
    """取一名该岗位的空闲员工（last_used 最久优先）；没有则按需新建。

    post_ref 可为 post id / post_key / 名字；role=boss 时用 boss_post() 兜底。
    返回员工行；无可用的岗位或超过上限时返回 None（调用方把流程留在 queued）。
    """
    uid = user_id or DEFAULT_USER
    with _pool_lock:
        post = _resolve_post(uid, post_ref)
        if post is None and role == ROLE_BOSS:
            post = boss_post(uid)
        if post is None:
            log.warning("acquire: 岗位解析失败 ref=%r role=%s", post_ref, role)
            return None
        pid = str(post.get("id") or "")
        crew = _pick_idle_atomic(uid, pid, role, flow_id)
        if crew:
            log.info("crew reuse %s (%s) for %s",
                     crew["id"], crew.get("label"), flow_id or "-")
            return crew
        if not allow_create:
            return None
        cap = BOSS_MAX if role == ROLE_BOSS else CREW_MAX_PER_POST
        n = int((_one("select count(*) as n from mem.team_crew "
                      "where user_id=%s and post_id=%s", (uid, pid)) or {}).get("n") or 0)
        if n >= cap:
            log.warning("crew pool full post=%s role=%s cap=%s", pid, role, cap)
            return None
        # 新建即占用：返回的行是 busy+flow_id，调用方不用再补一次状态更新。
        return create_crew(uid, pid, role, state="busy", flow_id=flow_id)


def release(crew_id: str, main_card: str = "", user_id: str = "") -> None:
    """释放员工（回到 idle）。流程结束/取消时调用。"""
    uid = user_id or DEFAULT_USER
    if not crew_id:
        return
    _exec(
        """update mem.team_crew set state='idle', flow_id='', main_card=%s,
            last_used_at=now(), updated_at=now()
            where user_id=%s and id=%s""",
        (main_card[:60], uid, crew_id),
    )


def retire(crew_id: str, user_id: str = "") -> None:
    uid = user_id or DEFAULT_USER
    _exec("update mem.team_crew set state='retired', updated_at=now() "
          "where user_id=%s and id=%s", (uid, crew_id))


# ── 员工自带上下文（并行 boss 各记各的，互不串味）────────────────────────────

def ctx_append(crew_id: str, text: str, user_id: str = "", limit: int = 0) -> None:
    """给员工记一条自己的上下文（截断保留）。失败不影响主流程。"""
    uid = user_id or DEFAULT_USER
    lim = limit or CREW_CTX_LIMIT
    try:
        row = crew_get(crew_id, uid)
        if not row:
            return
        meta = row.get("meta") if isinstance(row.get("meta"), dict) else {}
        hist = [str(x)[:2000] for x in (meta.get("history") or []) if str(x or "").strip()]
        hist.append(str(text or "")[:2000])
        hist = hist[-lim:]
        _exec("update mem.team_crew set meta=%s, updated_at=now() where user_id=%s and id=%s",
              (json.dumps({"history": hist}, ensure_ascii=False), uid, crew_id))
    except Exception:  # noqa: BLE001
        log.exception("ctx_append failed crew=%s", crew_id)


def ctx_block(crew_id: str, user_id: str = "", limit: int = 6) -> str:
    """把员工自己的近期上下文拼成提示词块（无内容返回空串）。"""
    row = crew_get(crew_id, user_id)
    if not row:
        return ""
    meta = row.get("meta") if isinstance(row.get("meta"), dict) else {}
    hist = [str(x) for x in (meta.get("history") or []) if str(x or "").strip()]
    if not hist:
        return ""
    return "\n【你自己的历史工作记录（仅供你参考，别当用户原话）】\n" + \
           "\n".join(hist[-limit:])


# ── 接待流程队列 ────────────────────────────────────────────────────────────

def flow_create(user_id: str, room_id: str, msg_id: int = 0) -> dict[str, Any] | None:
    uid = user_id or DEFAULT_USER
    fid = "flow-" + datetime.now().strftime("%Y%m%d") + "-" + secrets.token_hex(3)
    try:
        _exec(
            """insert into mem.team_flow (id, user_id, room_id, msg_id, state, intent)
               values (%s,%s,%s,%s,'queued','pending')""",
            (fid, uid, (room_id or "team-default")[:60], int(msg_id or 0)),
        )
    except Exception:  # noqa: BLE001
        log.exception("flow_create failed")
        return None
    return flow_get(fid, uid)


def flow_get(flow_id: str, user_id: str = "") -> dict[str, Any] | None:
    uid = user_id or DEFAULT_USER
    if not flow_id:
        return None
    return _one("select * from mem.team_flow where user_id=%s and id=%s", (uid, flow_id))


def flow_list(user_id: str = "", state: str = "", limit: int = 50) -> list[dict[str, Any]]:
    uid = user_id or DEFAULT_USER
    sql = "select * from mem.team_flow where user_id=%s"
    args: list[Any] = [uid]
    if state.strip():
        sql += " and state=%s"
        args.append(state.strip())
    sql += " order by created_at desc limit %s"
    args.append(max(1, min(int(limit or 50), 200)))
    return _rows(sql, tuple(args))


def flow_start(flow_id: str, crew_id: str, user_id: str = "") -> bool:
    uid = user_id or DEFAULT_USER
    n = _exec(
        """update mem.team_flow set state='running', crew_id=%s, started_at=now()
            where user_id=%s and id=%s and state='queued'""",
        (crew_id, uid, flow_id),
    )
    return int(n or 0) == 1


def flow_finish(flow_id: str, intent: str = "", title: str = "", main_card: str = "",
                state: str = "done", error: str = "", goal_id: str = "",
                user_id: str = "") -> bool:
    uid = user_id or DEFAULT_USER
    n = _exec(
        """update mem.team_flow set state=%s, intent=%s, title=%s, main_card=%s,
            error=%s, goal_id=%s, finished_at=now() where user_id=%s and id=%s""",
        (state, intent, title[:200], main_card[:60], error[:500],
         (goal_id or "")[:60], uid, flow_id),
    )
    return int(n or 0) == 1


def flow_cancel(flow_id: str, user_id: str = "") -> dict[str, Any]:
    """取消流程：仅 queued/running 可取消；返回 {ok, state, crew_id}。"""
    uid = user_id or DEFAULT_USER
    row = flow_get(flow_id, uid)
    if not row:
        return {"ok": False, "error": "流程不存在"}
    cur = str(row.get("state") or "")
    if cur in ("done", "failed", "cancelled"):
        return {"ok": True, "state": cur, "crew_id": str(row.get("crew_id") or ""),
                "already": True}
    n = _exec(
        """update mem.team_flow set state='cancelled', finished_at=now(), error='用户取消'
            where user_id=%s and id=%s and state in ('queued','running')""",
        (uid, flow_id),
    )
    if int(n or 0) == 1:
        release(str(row.get("crew_id") or ""), user_id=uid)
        return {"ok": True, "state": "cancelled", "crew_id": str(row.get("crew_id") or "")}
    return {"ok": False, "state": cur, "error": "取消冲突（可能刚结束）"}


def queued_ids(user_id: str = "", limit: int = 20) -> list[str]:
    uid = user_id or DEFAULT_USER
    rows = _rows("select id from mem.team_flow where user_id=%s and state='queued' "
                 "order by created_at limit %s", (uid, max(1, min(int(limit), 100))))
    return [str(r["id"]) for r in rows]
