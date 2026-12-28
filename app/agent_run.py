"""长任务模型 API（W1 / t-20261218-821d56）。

要解决的问题：现状「任务」= 单轮无状态 agent_job——每次执行 plan() 现造 system+user、无历史，
外部脚本每 10~30 分钟拉起一次独立会话。本模块把「长任务」定义为【某 agent_session 内的
一串可调度 step】：

    run ──1:N──> step*（seq 从 1 连续；step_cursor=最后连续完成 seq）
     │
     └─ session_id 必绑 mem.agent_session（会话是智能体的执行实例，不是白板）

能力（对应验收）：
    · enqueue  建 run + steps；idem_key 同 (user_id,idem_key) 只产生一个 run（并发去重）
    · pause/resume/cancel/retry  运营动作，全部写 mem.collab_event 留痕
    · block/resolve  需要拍板时阻塞并建五段式问卡（复用 asks.clean_ask/create_ask）；
               问卡已答后 resolve 置 queued，从 step_cursor 续跑（tick 也会自动解 blocked）
    · step-append/step-finish  断点续跑的最小推进单位；顺序错乱直接拒（防 cursor 跳变）
    · recover  心跳超时（默认 600s）的 running 重置 queued，可安全续跑
    · tick     可插拔执行器（内置 local_dryrun 直接把 pending step 置 done，供验收与联调；
               W2 会换成真实 LLM/tool 执行器）；每跳只推进一步，返回 advanced
    · context_pack  复现包：session 快照 + run + 已完成/待做 step，给 W2/W3 用

边界：不存消息正文；不改 agent_job 状态机；正文仍在 conv/conv_message 或客户端。
路由：/console/api/run/*（ConsoleAuthMiddleware 统一鉴权）。库：仅本机 docker（db=mem）。
"""
from __future__ import annotations

import json
import logging
import secrets
import time
from typing import Any, Callable

from starlette.requests import Request

from .asks import clean_ask, create_ask
from .config import DEFAULT_USER, MEM_DSN
from .json_out import SafeJSONResponse as JSONResponse
from .service import _conn
from .task_board import _exec, _one, _rows

log = logging.getLogger("zhishu-memory.agent_run")

RUN_STATUSES = ("queued", "running", "paused", "blocked", "done", "failed", "cancelled")
ACTIVE_STATUSES = ("queued", "running", "paused", "blocked")
PAUSABLE = ("queued", "running", "blocked")
STEP_KINDS = ("plan", "tool", "ask", "review", "emit", "custom")
STEP_STATUSES = ("pending", "running", "done", "failed", "skipped")
SOURCES = ("console", "wintool", "api", "test", "ai-chat")
MAX_LIMIT = 200
MAX_STEPS_PER_RUN = 500

# 执行器注册表：name -> fn(ctx) -> {"ok": bool, "result": dict, "error": str}
# ctx = {"run": <run row>, "step": <step row>, "user_id": str}
EXECUTORS: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = {}


def register_executor(name: str, fn: Callable[[dict[str, Any]], dict[str, Any]]) -> None:
    """W2 换真实执行器时用：register_executor("wintool", fn) 即可被 tick 选中。"""
    EXECUTORS[name] = fn


def _exec_local_dryrun(ctx: dict[str, Any]) -> dict[str, Any]:
    """验收用执行器：不碰 LLM，直接把该 step 标记为已完成（回显 kind/label）。"""
    step = ctx.get("step") or {}
    return {"ok": True, "result": {
        "dryrun": True,
        "kind": step.get("kind"),
        "label": step.get("label"),
        "note": "local_dryrun：未接真实执行器（W2 替换）",
    }}


EXECUTORS["local_dryrun"] = _exec_local_dryrun


# ── 小工具 ────────────────────────────────────────────────────────────────
def new_run_id() -> str:
    return f"run-{time.strftime('%Y%m%d')}-{secrets.token_hex(3)}"


def _tx(stmts: list[tuple[str, tuple[Any, ...]]]) -> None:
    """同一连接内顺序执行 + 单次 commit（比多次 _exec 更能保证 run/step 一致）。"""
    with _conn(MEM_DSN) as c:
        with c.cursor() as cur:
            for sql, params in stmts:
                cur.execute(sql, params)
        c.commit()


def _j(obj: Any) -> str:
    return json.dumps(obj if isinstance(obj, dict) else {}, ensure_ascii=False)


def _audit(run_id: str, uid: str, action: str, extra: dict | None = None) -> None:
    try:
        _exec(
            """insert into mem.collab_event (user_id,type,from_ai,task_id,payload)
               values (%s,'note','agent-run',%s,%s::jsonb)""",
            (uid, run_id, _j({"action": action, **(extra or {})})),
        )
    except Exception:  # noqa: BLE001
        log.exception("run audit failed id=%s action=%s", run_id, action)


def _view(row: dict[str, Any]) -> dict[str, Any]:
    out = dict(row)
    cur = int(out.get("step_cursor") or 0)
    total = int(out.get("total_steps") or 0)
    status = str(out.get("status") or "")
    out["progress"] = {
        "cursor": cur,
        "total": total,
        "next_seq": cur + 1 if status in ACTIVE_STATUSES and cur < total else None,
        "all_done": total > 0 and cur >= total,
    }
    return out


def get_run(user_id: str, run_id: str) -> dict[str, Any]:
    uid = user_id or DEFAULT_USER
    rid = (run_id or "").strip()
    row = _one("select * from mem.agent_run where user_id=%s and id=%s", (uid, rid))
    if not row:
        return {"ok": False, "error": "run 不存在", "id": rid}
    return {"ok": True, "run": _view(row)}


# ── 建任务 ────────────────────────────────────────────────────────────────
def enqueue(user_id: str, body: dict[str, Any], actor: str = "console") -> dict[str, Any]:
    """建 run + steps。幂等键重复投递返回既有 run（deduped=true），不产生第二条。"""
    uid = user_id or DEFAULT_USER
    b = body if isinstance(body, dict) else {}
    sid = str(b.get("session_id") or "").strip()
    if not sid:
        return {"ok": False, "error": "session_id 必填：长任务必须挂在某个会话下"}
    sess = _one(
        "select id,agent_id,kind,status,model,sys_prompt_digest from mem.agent_session "
        "where user_id=%s and id=%s", (uid, sid))
    if not sess:
        return {"ok": False, "error": f"会话不存在或不属于当前用户：{sid}"}
    if str(sess["status"]) != "open":
        return {"ok": False, "error": f"会话已是 {sess['status']}，不能再挂新任务"}
    sess_agent = str(sess.get("agent_id") or "")
    if not sess_agent:
        # 58c198：不允许白板会话下长任务——规则/记忆 scope 由实体链决定，没实体就没口径。
        return {"ok": False, "error": "会话未绑定智能体（白板会话不允许下发长任务）"}

    raw = b.get("steps")
    if not isinstance(raw, list) or not raw:
        return {"ok": False, "error": "steps 至少 1 条（kind/label/payload）"}
    steps: list[tuple[str, str, dict]] = []
    for i, item in enumerate(raw[:MAX_STEPS_PER_RUN]):
        item = item if isinstance(item, dict) else {"label": str(item)}
        kind = str(item.get("kind") or "plan").strip()
        if kind not in STEP_KINDS:
            return {"ok": False, "error": f"steps[{i}].kind 只能是 {'/'.join(STEP_KINDS)}"}
        label = str(item.get("label") or f"step {i + 1}").strip()[:200]
        payload = item.get("payload") if isinstance(item.get("payload"), dict) else {}
        steps.append((kind, label, payload))
    if len(raw) > MAX_STEPS_PER_RUN:
        return {"ok": False, "error": f"单 run 最多 {MAX_STEPS_PER_RUN} 步"}

    title = str(b.get("title") or steps[0][1]).strip()[:200]
    source = str(b.get("source") or "console").strip()
    if source not in SOURCES:
        source = "console"
    collab_ref = str(b.get("collab_task_ref") or "").strip()[:200]
    idem = str(b.get("idem_key") or "").strip()[:200]
    try:
        priority = max(-100, min(int(b.get("priority") or 0), 100))
    except (TypeError, ValueError):
        priority = 0
    payload = b.get("payload") if isinstance(b.get("payload"), dict) else {}
    # 58c198：开工前注入的实体上下文（agent_id/rule_digest/rule_paths），随 run 存档可复现。
    ctx = b.get("context") if isinstance(b.get("context"), dict) else {}
    ctx_agent = str(ctx.get("agent_id") or "").strip()
    if ctx_agent and ctx_agent != sess_agent:
        return {"ok": False,
                "error": f"context.agent_id 与会话绑定不一致：{ctx_agent} != {sess_agent}"}
    if ctx:
        payload = {**payload, "context": ctx}

    if idem:
        existing = _one("select * from mem.agent_run where user_id=%s and idem_key=%s",
                        (uid, idem))
        if existing:
            return {"ok": True, "deduped": True, "run": _view(existing)}

    rid = new_run_id()
    stmts: list[tuple[str, tuple[Any, ...]]] = [(
        """insert into mem.agent_run
             (id,user_id,session_id,agent_id,title,source,collab_task_ref,status,
              priority,idem_key,total_steps,payload)
           values (%s,%s,%s,%s,%s,%s,%s,'queued',%s,%s,%s,%s::jsonb)""",
        (rid, uid, sid, sess_agent, title, source, collab_ref,
         priority, idem, len(steps), _j(payload)),
    )]
    for i, (kind, label, pl) in enumerate(steps, start=1):
        stmts.append((
            """insert into mem.agent_run_step (run_id,seq,kind,label,status,payload)
               values (%s,%s,%s,%s,'pending',%s::jsonb)""",
            (rid, i, kind, label, _j(pl)),
        ))
    try:
        _tx(stmts)
    except Exception as exc:  # noqa: BLE001
        if idem and "duplicate key" in str(exc).lower():
            existing = _one("select * from mem.agent_run where user_id=%s and idem_key=%s",
                            (uid, idem))
            if existing:
                return {"ok": True, "deduped": True, "run": _view(existing)}
        raise

    _audit(rid, uid, "enqueue", {"session_id": sid, "steps": len(steps)})
    log.info("run enqueued id=%s session=%s agent=%s steps=%s", rid, sid, sess_agent, len(steps))
    res = get_run(uid, rid)
    res["session"] = {"id": sid, "agent_id": sess_agent, "kind": sess["kind"]}
    return res


def list_runs(user_id: str, session_id: str = "", status: str = "",
              limit: int = 100) -> dict[str, Any]:
    uid = user_id or DEFAULT_USER
    sql = "select * from mem.agent_run where user_id=%s"
    args: list[Any] = [uid]
    sid = (session_id or "").strip()
    st = (status or "").strip()
    if sid:
        sql += " and session_id=%s"
        args.append(sid)
    if st:
        if st not in RUN_STATUSES:
            return {"ok": False, "error": f"status 只能是 {'/'.join(RUN_STATUSES)}"}
        sql += " and status=%s"
        args.append(st)
    sql += " order by created_at desc limit %s"
    args.append(max(1, min(int(limit or 100), MAX_LIMIT)))
    rows = _rows(sql, tuple(args))
    return {"ok": True, "count": len(rows), "runs": [_view(r) for r in rows]}


# ── 运营动作：暂停/恢复/取消/重试 ──────────────────────────────────────────
def _load(user_id: str, run_id: str) -> dict[str, Any] | None:
    return _one("select * from mem.agent_run where user_id=%s and id=%s",
                (user_id or DEFAULT_USER, (run_id or "").strip()))


def pause(user_id: str, run_id: str) -> dict[str, Any]:
    uid = user_id or DEFAULT_USER
    row = _load(uid, run_id)
    if not row:
        return {"ok": False, "error": "run 不存在"}
    if row["status"] not in PAUSABLE:
        return {"ok": False, "error": f"当前状态 {row['status']} 不可暂停"}
    n = _exec("update mem.agent_run set status='paused',updated_at=now() "
              "where id=%s and user_id=%s and status=%s", (row["id"], uid, row["status"]))
    if not n:
        return {"ok": False, "error": "状态已被其他操作改变，请刷新重试"}
    _audit(row["id"], uid, "pause", {"from": row["status"]})
    return {"ok": True, **get_run(uid, row["id"])}


def resume(user_id: str, run_id: str) -> dict[str, Any]:
    uid = user_id or DEFAULT_USER
    row = _load(uid, run_id)
    if not row:
        return {"ok": False, "error": "run 不存在"}
    if row["status"] != "paused":
        return {"ok": False, "error": f"只有 paused 可 resume（当前 {row['status']}）"}
    _exec("update mem.agent_run set status='queued',updated_at=now() "
          "where id=%s and user_id=%s and status='paused'", (row["id"], uid))
    _audit(row["id"], uid, "resume", {})
    return {"ok": True, **get_run(uid, row["id"])}


def cancel(user_id: str, run_id: str, note: str = "") -> dict[str, Any]:
    uid = user_id or DEFAULT_USER
    row = _load(uid, run_id)
    if not row:
        return {"ok": False, "error": "run 不存在"}
    if row["status"] in ("done", "cancelled"):
        return {"ok": False, "error": f"已 {row['status']}，无需取消"}
    _exec("update mem.agent_run set status='cancelled',finished_at=now(),updated_at=now(),"
          "error=%s where id=%s and user_id=%s and status not in ('done','cancelled')",
          ((note or "").strip()[:500] or "人工取消", row["id"], uid))
    _audit(row["id"], uid, "cancel", {"from": row["status"], "note": note})
    return {"ok": True, **get_run(uid, row["id"])}


def takeover(user_id: str, run_id: str, note: str = "") -> dict[str, Any]:
    """人工接管（W3）：冻结自动执行——置 paused 并打 `[takeover]` 标记，现场保留、留痕。

    与 pause 的区别：pause 是纯运营动作；takeover 表示「人已接手」，界面按 error 前缀
    高亮、审计记 action=takeover。冻结期间 kernel 侧 lease/resume 语义不变：
    人主动 resume 才会继续自动跑（避免误放行）。
    """
    uid = user_id or DEFAULT_USER
    row = _load(uid, run_id)
    if not row:
        return {"ok": False, "error": "run 不存在"}
    if row["status"] in ("done", "failed", "cancelled"):
        return {"ok": False, "error": f"已 {row['status']}，无需接管"}
    if str(row.get("error") or "").startswith("[takeover]"):
        return {"ok": True, "deduped": True, **get_run(uid, row["id"])}
    note_txt = (note or "").strip()[:300] or "人工接管，自动执行已冻结"
    n = _exec(
        "update mem.agent_run set status='paused',error=%s,updated_at=now() "
        "where id=%s and user_id=%s and status not in ('done','failed','cancelled')",
        (f"[takeover] {note_txt}", row["id"], uid))
    if not n:
        return {"ok": False, "error": "状态已被其他操作改变，请刷新重试"}
    _audit(row["id"], uid, "takeover", {"from": row["status"], "note": note_txt})
    return {"ok": True, **get_run(uid, row["id"])}


def retry(user_id: str, run_id: str, reset: bool = False) -> dict[str, Any]:
    """失败/取消后可重试：默认从 step_cursor 续跑（断点续跑）；reset=true 从头再来。"""
    uid = user_id or DEFAULT_USER
    row = _load(uid, run_id)
    if not row:
        return {"ok": False, "error": "run 不存在"}
    if row["status"] not in ("failed", "cancelled"):
        return {"ok": False, "error": f"只有 failed/cancelled 可 retry（当前 {row['status']}）"}
    stmts: list[tuple[str, tuple[Any, ...]]] = []
    if reset:
        stmts.append((
            "update mem.agent_run_step set status='pending',result='{}'::jsonb,error='',"
            "started_at=null,ended_at=null where run_id=%s and status<>'skipped'",
            (row["id"],)))
        stmts.append((
            "update mem.agent_run set status='queued',step_cursor=0,error='',finished_at=null,"
            "updated_at=now() where id=%s and user_id=%s",
            (row["id"], uid)))
    else:
        stmts.append((
            "update mem.agent_run set status='queued',error='',finished_at=null,updated_at=now() "
            "where id=%s and user_id=%s", (row["id"], uid)))
    _tx(stmts)
    _audit(row["id"], uid, "retry", {"reset": bool(reset), "from": row["status"]})
    return {"ok": True, **get_run(uid, row["id"])}


# ── 问卡阻塞 / 解除 ───────────────────────────────────────────────────────
def block(user_id: str, run_id: str, body: dict[str, Any],
          actor: str = "wintool") -> dict[str, Any]:
    """需要拍板：建五段式问卡并把 run 置 blocked。复用 asks，不另起一套请示机制。"""
    uid = user_id or DEFAULT_USER
    row = _load(uid, run_id)
    if not row:
        return {"ok": False, "error": "run 不存在"}
    if row["status"] == "blocked" and row["ask_id"]:
        return {"ok": True, "deduped": True, "ask_id": row["ask_id"], **get_run(uid, row["id"])}
    if row["status"] in ("done", "failed", "cancelled"):
        return {"ok": False, "error": f"已 {row['status']}，不可再阻塞"}
    b = body if isinstance(body, dict) else {}
    cleaned, err = clean_ask({
        **b,
        "source": str(b.get("source") or f"run:{row['id']}"),
        "anchor": str(b.get("anchor") or row["id"]),
    })
    if err:
        return {"ok": False, "error": f"问卡不合法：{err}"}
    # ask_key 不在 clean_ask 白名单里：决策门要求每轮拍板一个独立 key，
    # 丢掉会回落 md5(title)，第二次 require 撞「已存在」而静默不建卡。
    ask_key = str(b.get("ask_key") or "").strip()
    res = create_ask(uid, ({**cleaned, "ask_key": ask_key} if ask_key else cleaned), actor)
    if not res.get("ok"):
        return res
    ask_id = str(res["row"]["id"])
    _exec("update mem.agent_run set status='blocked',ask_id=%s,error='',updated_at=now() "
          "where id=%s and user_id=%s and status<>'blocked'", (ask_id, row["id"], uid))
    _audit(row["id"], uid, "block", {"ask_id": ask_id})
    return {"ok": True, "ask_id": ask_id, **get_run(uid, row["id"])}


def resolve(user_id: str, run_id: str, force: bool = False,
            note: str = "") -> dict[str, Any]:
    """问卡拍板后解除阻塞，从 step_cursor 续跑。

    默认要求问卡已 answered/acked；force=true 允许强制解除（面板应急通道，留痕）。
    """
    uid = user_id or DEFAULT_USER
    row = _load(uid, run_id)
    if not row:
        return {"ok": False, "error": "run 不存在"}
    if row["status"] != "blocked":
        return {"ok": False, "error": f"只有 blocked 可 resolve（当前 {row['status']}）"}
    ask_info: dict[str, Any] = {}
    aid = str(row["ask_id"] or "")
    if aid:
        ask = _one("select id,status,answer_key,answer_note from mem.ask "
                   "where user_id=%s and id::text=%s", (uid, aid))
        if ask:
            ask_info = {"ask_id": aid, "ask_status": ask["status"],
                        "answer_key": ask["answer_key"], "answer_note": ask["answer_note"]}
            if ask["status"] not in ("answered", "acked") and not force:
                return {"ok": False, "error": "问卡尚未拍板（或加 force=true 强制解除）",
                        **ask_info}
    _exec("update mem.agent_run set status='queued',error='',updated_at=now() "
          "where id=%s and user_id=%s and status='blocked'", (row["id"], uid))
    _audit(row["id"], uid, "resolve", {**ask_info, "force": bool(force), "note": note})
    return {"ok": True, **ask_info, **get_run(uid, row["id"])}


def _auto_unblock(uid: str) -> list[dict[str, Any]]:
    """tick 前置：问卡已 answered 的 blocked run 自动回到 queued（全自动模式的关键一跳）。

    R4（t-20261217-6e77aa）：wintool-approve 建的问卡只在 answer_key='A'（放行）时续跑；
    答 B（拦下）保持 blocked 等人工，避免「拦下」仍被自动执行的死循环。
    """
    rows = _rows(
        """select r.id, r.ask_id, a.answer_key, a.answer_note
             from mem.agent_run r join mem.ask a on a.user_id=r.user_id and a.id::text=r.ask_id
            where r.user_id=%s and r.status='blocked' and a.status in ('answered','acked')
              and (a.source <> 'wintool-approve' or a.answer_key = 'A')
            order by r.updated_at asc limit 20""", (uid,))
    out: list[dict[str, Any]] = []
    for r in rows:
        n = _exec("update mem.agent_run set status='queued',error='',updated_at=now() "
                  "where id=%s and user_id=%s and status='blocked'", (r["id"], uid))
        if n:
            _audit(r["id"], uid, "auto_resolve", {"ask_id": r["ask_id"],
                                                  "answer_key": r["answer_key"]})
            # 01d6b2：仅「放行」的问卡产生一次性凭据；拦下（B）不产生，杜绝自动执行。
            try:
                _exec("update mem.run_approve_grant set status='granted',answer_key=%s "
                      "where run_id=%s and ask_id=%s and status='pending'",
                      (r["answer_key"], r["id"], r["ask_id"]))
            except Exception:  # noqa: BLE001
                log.exception("run_approve_grant 置 granted 失败 run=%s", r["id"])
            out.append({"run_id": r["id"], "ask_id": r["ask_id"],
                        "answer_key": r["answer_key"]})
    return out


# ── 统一决策门（t-20261218-01d6b2）：kernel 与 approval 的合并入口 ─────────────
def _step_tool(run_row: dict[str, Any], payload: dict[str, Any]) -> str:
    """从 step payload 推断工具名；winTool 自定义命令步抽象为低危 wintool_cmd。"""
    tool = str(payload.get("tool") or payload.get("name") or "")
    if not tool and str(run_row.get("source") or "") == "wintool":
        return "wintool_cmd"
    return tool


def _approve_ask_body(rid: str, seq: int, tool: str, action: str,
                      reason: str, version: str) -> dict[str, Any]:
    """五段式问卡正文（require 时建卡）：判定依据 + 动作摘要 + 策略版本，供人工拍板。"""
    return {
        "title": f"执行前需拍板：{tool or 'step'}（{action[:50]}）",
        "body": (f"长任务 {rid} 第 {seq} 步触发决策门，未执行。\n"
                 f"工具：{tool or '未登记'}\n判定：{reason}\n"
                 f"动作摘要：{action}\n策略版本：{version}。\n"
                 "请拍板是否放行本次执行。"),
        "options": [
            {"label": "放行本次这一步", "pros": "推进任务",
             "cons": "若越界需事后回滚"},
            {"label": "拦下不放行", "pros": "维持红线",
             "cons": "任务停在阻塞态待处理"},
        ],
        "recommend": "先核对该动作是否真的必要，再决定放行或拦下。",
        "priority": 80,
        "source": "wintool-approve",
        "anchor": rid,
        # 每轮拍板都是独立请示：同 title 复用默认 ask_key(md5(title)) 会让
        # force resolve 后的再次 require 撞 "ask_key 已存在" 而静默不建卡。
        "ask_key": f"wintool-approve-{rid}-{seq}-{int(time.time() * 1000)}",
    }


def approve_step(user_id: str, run_id: str, seq: int) -> dict[str, Any]:
    """统一决策门（R4 → runtime 统一）：**每个 step 执行前的唯一裁定入口**。

    判定、状态迁移、审计、事件全部集中在此一处（不再散在 kernel 与两个 API 层）：
      · allow    → 不动 run/step 状态，仅写一条 approve 事件；执行方随后 step-start/execute/finish；
      · deny     → 该 step 置 failed(error='[approval:deny] …')、run 置 failed，绝不执行；
      · require  → 建五段式问卡并置 run blocked（step 保持 pending，不启动）；
                    答 A 续跑（_auto_unblock）、答 B 保持 blocked 等人工。
    幂等：step 已因本门失败（error 以 '[approval:' 开头）→ 回放原 verdict，不重复审计；
          run 已 blocked 且有 ask_id → 回放最近一次 require 判定与 ask_id（不重建卡）。
    返回 {ok, verdict, reason, policy_version, tool, audit_id, ask_id}。
    """
    uid = user_id or DEFAULT_USER
    rid = (run_id or "").strip()
    row = _load(uid, rid)
    if not row:
        return {"ok": False, "error": "run 不存在"}
    try:
        seq_i = int(seq)
    except (TypeError, ValueError):
        return {"ok": False, "error": "seq 必填（整数）"}
    st = _one("select * from mem.agent_run_step where run_id=%s and seq=%s", (rid, seq_i))
    if not st:
        return {"ok": False, "error": f"step 不存在：{seq_i}"}
    if st["status"] == "done":
        return {"ok": False, "error": f"step {seq_i} 已完成"}

    # 幂等①：本步已被决策门判死过 → 回放，不重复审计/事件。
    err_now = str(st.get("error") or "")
    if st["status"] == "failed" and err_now.startswith("[approval:"):
        verdict = "deny" if "[approval:deny]" in err_now else "require_approval"
        return {"ok": False, "verdict": verdict, "reason": err_now[:300],
                "policy_version": "", "tool": "", "audit_id": "", "deduped": True}

    # 幂等②：run 已阻塞在问卡上 → 回放最近一次 require 判定，不重建卡。
    if row["status"] == "blocked" and str(row.get("ask_id") or ""):
        last = _one(
            "select verdict, reason, policy_version, id from mem.approval_audit "
            "where run_id=%s and seq=%s order by id desc limit 1", (rid, seq_i))
        if last:
            return {"ok": False, "verdict": str(last["verdict"]),
                    "reason": str(last.get("reason") or ""),
                    "policy_version": str(last.get("policy_version") or ""),
                    "tool": "", "audit_id": str(last["id"]),
                    "ask_id": str(row.get("ask_id") or ""), "deduped": True}

    # 放行凭据（01d6b2）：require 问卡答 A 后，本步获得一次性放行；消费即失效，绝不重放。
    # 放在 blocked 回放之后：仍处 blocked 时优先回放原判定，不会被凭据绕过人工拍板。
    grant = _one(
        "select id, ask_id, answer_key from mem.run_approve_grant "
        "where run_id=%s and seq=%s and status='granted' order by id desc limit 1", (rid, seq_i))
    if grant:
        _exec("delete from mem.run_approve_grant where id=%s", (grant["id"],))
        _audit(rid, uid, "approve", {"seq": seq_i, "verdict": "allow",
                                     "granted_by": str(grant.get("ask_id") or "")})
        log.info("approve_step grant consumed run=%s seq=%s ask=%s",
                 rid, seq_i, grant.get("ask_id"))
        return {"ok": True, "verdict": "allow", "reason": "问卡已放行本次执行",
                "policy_version": "", "tool": _step_tool(row, st.get("payload") or {}),
                "audit_id": "", "ask_id": str(grant.get("ask_id") or ""),
                "granted": True}

    payload = st.get("payload") or {}
    tool = _step_tool(row, payload)
    params = payload.get("params") if isinstance(payload.get("params"), dict) else payload
    action = json.dumps(params, ensure_ascii=False)[:300]
    from . import approval as ap  # 延迟导入：approval 只依赖 service/task_board，无循环

    res = ap.enforce(uid, "wintool", tool=tool,
                     params=params if isinstance(params, dict) else {},
                     action=action, run_id=rid, seq=seq_i)
    verdict = str(res.get("verdict") or "")
    reason = str(res.get("reason") or "")
    audit_id = str(res.get("audit_id") or "")
    ask_id = ""
    if verdict == ap.REQUIRE:
        blocked = block(uid, rid, _approve_ask_body(rid, seq_i, tool, action, reason,
                                                    str(res.get("policy_version") or "")),
                        actor="wintool")
        if not blocked.get("ok"):
            return {"ok": False, "verdict": verdict, "reason": reason,
                    "policy_version": res.get("policy_version"), "tool": tool,
                    "audit_id": audit_id, "error": blocked.get("error")}
        ask_id = str(blocked.get("ask_id") or "")
        # 一次性放行凭据（01d6b2）：答 A 时由 _auto_unblock 置 granted，approve_step 消费后放行本步。
        try:
            _exec("delete from mem.run_approve_grant where run_id=%s and seq=%s "
                  "and status='pending'", (rid, seq_i))
            _exec("insert into mem.run_approve_grant (run_id,seq,ask_id) values (%s,%s,%s)",
                  (rid, seq_i, ask_id))
        except Exception:  # noqa: BLE001
            log.exception("run_approve_grant 写入失败（不阻塞建卡）")
        _audit(rid, uid, "approval_require",
               {"seq": seq_i, "tool": tool, "ask_id": ask_id, "audit_id": audit_id})
    elif verdict == ap.DENY:
        _tx([
            ("update mem.agent_run_step set status='failed',error=%s,ended_at=now() "
             "where run_id=%s and seq=%s and status in ('pending','running')",
             (f"[approval:deny] {reason}"[:500], rid, seq_i)),
            ("update mem.agent_run set status='failed',error=%s,finished_at=now(),updated_at=now() "
             "where id=%s and user_id=%s",
             (f"step {seq_i} 命中决策门 deny：{reason}"[:500], rid, uid)),
        ])
        _audit(rid, uid, "approval_deny", {"seq": seq_i, "tool": tool, "audit_id": audit_id})
    else:
        _audit(rid, uid, "approve", {"seq": seq_i, "tool": tool, "verdict": verdict})
    log.info("approve_step run=%s seq=%s tool=%s verdict=%s ok=%s ask=%s audit=%s",
             rid, seq_i, tool, verdict, res.get("ok"), ask_id, audit_id)
    return {"ok": res.get("ok"), "verdict": verdict, "reason": reason,
            "policy_version": res.get("policy_version"), "tool": tool,
            "audit_id": audit_id, "ask_id": ask_id}


# ── step：追加 / 完成 / 查询 ───────────────────────────────────────────────
def step_start(user_id: str, run_id: str, seq: int) -> dict[str, Any]:
    """执行方开跑某步：pending/running → running 并记 started_at（幂等；已 done 拒绝）。"""
    uid = user_id or DEFAULT_USER
    rid = (run_id or "").strip()
    row = _load(uid, rid)
    if not row:
        return {"ok": False, "error": "run 不存在"}
    if row["status"] in ("done", "failed", "cancelled"):
        return {"ok": False, "error": f"run 已 {row['status']}"}
    if row["status"] in ("blocked", "paused"):
        # 决策门统一（01d6b2）：未放行不得执行——blocked 等拍板、paused 等恢复，
        # 防止绕过 /run/approve 直接 step-start/finish 把 run 推过去。
        hint = "run 阻塞在问卡，需先拍板" if row["status"] == "blocked" else "run 已暂停，需先 resume"
        return {"ok": False, "error": hint}
    try:
        seq_i = int(seq)
    except (TypeError, ValueError):
        return {"ok": False, "error": "seq 必填（整数）"}
    st = _one("select * from mem.agent_run_step where run_id=%s and seq=%s", (rid, seq_i))
    if not st:
        return {"ok": False, "error": f"step 不存在：{seq_i}"}
    if st["status"] == "done":
        return {"ok": False, "error": f"step {seq_i} 已完成"}
    n = _exec("update mem.agent_run_step set status='running',started_at=now() "
              "where run_id=%s and seq=%s and status in ('pending','running')", (rid, seq_i))
    if not n:
        return {"ok": False, "error": f"step {seq_i} 状态已变（{st['status']}）"}
    _exec("update mem.agent_run set heartbeat_at=now(),updated_at=now() where id=%s and user_id=%s",
          (rid, uid))
    return {"ok": True, "run_id": rid, "seq": seq_i}


def lease(user_id: str, run_id: str) -> dict[str, Any]:
    """执行方领取 run（W2）：仅 queued 可领，条件更新防并发双领；同时写心跳。

    领取后 run=running；paused/blocked 拒绝（分别需 resume / resolve 先回到 queued）。
    """
    uid = user_id or DEFAULT_USER
    rid = (run_id or "").strip()
    row = _one("select id,status,ask_id,step_cursor,total_steps from mem.agent_run "
               "where user_id=%s and id=%s", (uid, rid))
    if not row:
        return {"ok": False, "error": "run 不存在"}
    st = str(row["status"])
    if st != "queued":
        hint = {"paused": "run 已暂停，需先 resume", "blocked": "run 阻塞在问卡，需先 resolve",
                "done": "run 已完成", "failed": "run 已失败，需 retry",
                "cancelled": "run 已取消"}.get(st, f"run 状态为 {st}，不可领取")
        return {"ok": False, "error": hint, "status": st}
    n = _exec("update mem.agent_run set status='running',heartbeat_at=now(),updated_at=now() "
              "where id=%s and user_id=%s and status='queued'", (rid, uid))
    if not n:
        return {"ok": False, "error": "lease 冲突：已被其它执行方领取或状态已变"}
    cur = int(row["step_cursor"] or 0)
    total = int(row["total_steps"] or 0)
    return {"ok": True, "run_id": rid, "next_seq": cur + 1, "cursor": cur,
            "total": total, "finished": total > 0 and cur >= total}


def heartbeat(user_id: str, run_id: str) -> dict[str, Any]:
    """执行方心跳（W2）：仅 running 生效；给 recover 判定失联用。"""
    uid = user_id or DEFAULT_USER
    n = _exec("update mem.agent_run set heartbeat_at=now(),updated_at=now() "
              "where user_id=%s and id=%s and status='running'",
              (uid, (run_id or "").strip()))
    return {"ok": bool(n), "run_id": (run_id or "").strip()}


def step_append(user_id: str, run_id: str, body: dict[str, Any]) -> dict[str, Any]:
    uid = user_id or DEFAULT_USER
    row = _load(uid, run_id)
    if not row:
        return {"ok": False, "error": "run 不存在"}
    if row["status"] not in ("queued", "paused"):
        return {"ok": False, "error": f"只有 queued/paused 可追加 step（当前 {row['status']}）"}
    b = body if isinstance(body, dict) else {}
    kind = str(b.get("kind") or "custom").strip()
    if kind not in STEP_KINDS:
        return {"ok": False, "error": f"kind 只能是 {'/'.join(STEP_KINDS)}"}
    label = str(b.get("label") or "").strip()[:200]
    if not label:
        return {"ok": False, "error": "label 必填"}
    payload = b.get("payload") if isinstance(b.get("payload"), dict) else {}
    seq = int(row["total_steps"] or 0) + 1
    _tx([
        ("insert into mem.agent_run_step (run_id,seq,kind,label,status,payload) "
         "values (%s,%s,%s,%s,'pending',%s::jsonb)",
         (row["id"], seq, kind, label, _j(payload))),
        ("update mem.agent_run set total_steps=total_steps+1,updated_at=now() "
         "where id=%s and user_id=%s", (row["id"], uid)),
    ])
    _audit(row["id"], uid, "step_append", {"seq": seq, "kind": kind})
    return {"ok": True, "seq": seq, **get_run(uid, row["id"])}


def _complete_step(uid: str, rid: str, seq: int, ok: bool, result: Any,
                   error: str = "", idem_key: str = "") -> dict[str, Any]:
    """step 完成的核心：严格按 seq==cursor+1 推进；成功且全部完成则 run 收尾。"""
    row = _one("select * from mem.agent_run where user_id=%s and id=%s", (uid, rid))
    if not row:
        return {"ok": False, "error": "run 不存在"}
    if row["status"] in ("done", "failed", "cancelled"):
        return {"ok": False, "error": f"run 已 {row['status']}"}
    cur = int(row["step_cursor"] or 0)
    total = int(row["total_steps"] or 0)
    if seq != cur + 1:
        return {"ok": False, "error": f"顺序错乱：期望 step {cur + 1}，收到 {seq}",
                "expect_seq": cur + 1}
    st = _one("select * from mem.agent_run_step where run_id=%s and seq=%s", (rid, seq))
    if not st:
        return {"ok": False, "error": f"step 不存在：{seq}"}
    if st["status"] == "done":
        if idem_key and str(st.get("idem_key") or "") == idem_key:
            return {"ok": True, "deduped": True, "seq": seq, "cursor": cur}
        return {"ok": False, "error": f"step {seq} 已完成，不能重复回写"}

    res_json = _j(result if isinstance(result, dict) else {"value": result})
    if ok:
        new_cur = cur + 1
        stmts: list[tuple[str, tuple[Any, ...]]] = [
            ("update mem.agent_run_step set status='done',result=%s::jsonb,error='',"
             "ended_at=now(),idem_key=%s where run_id=%s and seq=%s",
             (res_json, idem_key, rid, seq)),
            ("update mem.agent_run set step_cursor=%s,updated_at=now(),heartbeat_at=now() "
             "where id=%s and user_id=%s", (new_cur, rid, uid)),
        ]
        finished = bool(total) and new_cur >= total
        if finished:
            stmts.append(
                ("update mem.agent_run set status='done',finished_at=now(),updated_at=now() "
                 "where id=%s and user_id=%s", (rid, uid)))
        _tx(stmts)
        if finished:
            _audit(rid, uid, "run_done", {"steps": total})
        return {"ok": True, "seq": seq, "cursor": new_cur,
                "run_status": "done" if finished else str(row["status"])}
    err_txt = (error or "step 执行失败")[:500]
    _tx([
        ("update mem.agent_run_step set status='failed',error=%s,result=%s::jsonb,"
         "ended_at=now(),idem_key=%s where run_id=%s and seq=%s",
         (err_txt, res_json, idem_key, rid, seq)),
        ("update mem.agent_run set status='failed',error=%s,finished_at=now(),updated_at=now() "
         "where id=%s and user_id=%s", (err_txt, rid, uid)),
    ])
    _audit(rid, uid, "run_failed", {"seq": seq, "error": err_txt})
    return {"ok": False, "error": err_txt, "seq": seq, "run_status": "failed"}


def step_finish(user_id: str, run_id: str, body: dict[str, Any]) -> dict[str, Any]:
    uid = user_id or DEFAULT_USER
    b = body if isinstance(body, dict) else {}
    try:
        seq = int(b.get("seq"))
    except (TypeError, ValueError):
        return {"ok": False, "error": "seq 必填（整数）"}
    ok = bool(b.get("ok"))
    result = b.get("result") if isinstance(b.get("result"), dict) else {"value": b.get("result")}
    return _complete_step(uid, (run_id or "").strip(), seq, ok, result,
                          str(b.get("error") or ""), str(b.get("idem_key") or ""))


def list_steps(user_id: str, run_id: str) -> dict[str, Any]:
    uid = user_id or DEFAULT_USER
    rid = (run_id or "").strip()
    row = _load(uid, rid)
    if not row:
        return {"ok": False, "error": "run 不存在"}
    steps = _rows(
        "select seq,kind,status,label,payload,result,error,idem_key,started_at,ended_at "
        "from mem.agent_run_step where run_id=%s order by seq", (rid,))
    return {"ok": True, "run": _view(row), "steps": steps}


def get_step(user_id: str, run_id: str, seq: int) -> dict[str, Any]:
    """R4 决策门用：按 (user, run, seq) 取单步（含 payload），找不到返回 ok=False。"""
    uid = user_id or DEFAULT_USER
    rid = (run_id or "").strip()
    if not _load(uid, rid):
        return {"ok": False, "error": "run 不存在"}
    row = _one("select seq,kind,status,label,payload,error from mem.agent_run_step "
               "where run_id=%s and seq=%s", (rid, int(seq)))
    if not row:
        return {"ok": False, "error": f"step 不存在：{seq}"}
    return {"ok": True, "step": row}


def context_pack(user_id: str, run_id: str) -> dict[str, Any]:
    """复现包（W2/W3 用）：会话快照 + run + 已完成/待做 step。"""
    uid = user_id or DEFAULT_USER
    rid = (run_id or "").strip()
    row = _load(uid, rid)
    if not row:
        return {"ok": False, "error": "run 不存在"}
    sess = _one(
        """select s.id,s.agent_id,s.kind,s.status,s.model,s.transcript_ref,
                  s.sys_prompt_digest,s.messages_count,a.name as agent_name
             from mem.agent_session s
             left join mem.agent_entity a on a.user_id=s.user_id and a.id=s.agent_id
            where s.user_id=%s and s.id=%s""", (uid, str(row["session_id"] or "")))
    steps = _rows(
        "select seq,kind,status,label,payload,result,error,started_at,ended_at "
        "from mem.agent_run_step where run_id=%s order by seq", (rid,))
    done = [s for s in steps if s["status"] in ("done", "failed")]
    todo = [s for s in steps if s["status"] in ("pending", "running")]
    return {"ok": True, "run": _view(row), "session": sess,
            "steps_done": done, "steps_todo": todo,
            "resume_from": int(row["step_cursor"] or 0) + 1 if todo else None}


def _ts(v: Any) -> str:
    """时间戳转 ISO 字符串（JSON 友好）；None/异常返回 ''。"""
    if v is None:
        return ""
    try:
        return v.isoformat(timespec="seconds") if hasattr(v, "isoformat") else str(v)
    except Exception:  # noqa: BLE001
        return ""


def _epoch(v: Any) -> float | None:
    if v is None:
        return None
    try:
        return float(v.timestamp()) if hasattr(v, "timestamp") else None
    except Exception:  # noqa: BLE001
        return None


def run_timeline(user_id: str, run_id: str) -> dict[str, Any]:
    """运行时间线（t-20261218-01d6b2）：把一次 run 的全过程按时间串起来。

    数据源同一份库，只读聚合、不改状态：
      · step 里程碑（pending→running→done/failed）
      · approval_audit（决策门判定，01d6b2 起带 run_id/seq）
      · collab_event（运营留痕：enqueue/pause/resume/cancel/retry/approve/approval_*…）
      · ask（blocked 时的五段式问卡与作答）
    输出 items 已按时间升序，供 winTool 运行详情直接渲染。
    """
    uid = user_id or DEFAULT_USER
    rid = (run_id or "").strip()
    row = _load(uid, rid)
    if not row:
        return {"ok": False, "error": "run 不存在"}
    steps = _rows(
        "select seq,kind,status,label,error,started_at,ended_at "
        "from mem.agent_run_step where run_id=%s order by seq", (rid,))
    audits = _rows(
        "select id,ts,tool,action,verdict,reason,policy_version from mem.approval_audit "
        "where run_id=%s order by id", (rid,))
    events = _rows(
        "select id,ts,type,from_ai,payload from mem.collab_event "
        "where task_id=%s order by id limit 200", (rid,))
    ask = None
    aid = str(row.get("ask_id") or "")
    if aid:
        ask = _one("select id,ask_key,title,status,answer_key,answered_at,created_at "
                   "from mem.ask where user_id=%s and id::text=%s", (uid, aid))

    items: list[dict[str, Any]] = []
    for s in steps:
        items.append({
            "kind": "step", "sort": _epoch(s.get("started_at")) or _epoch(s.get("ended_at")),
            "ts": _ts(s.get("started_at")) or _ts(s.get("ended_at")),
            "title": f"#{s['seq']} {s['label'] or s['kind']}",
            "detail": {"seq": s["seq"], "status": s["status"], "step_kind": s["kind"],
                       "error": s.get("error") or "",
                       "started_at": _ts(s.get("started_at")),
                       "ended_at": _ts(s.get("ended_at"))},
        })
    for a in audits:
        items.append({
            "kind": "audit", "sort": _epoch(a.get("ts")), "ts": _ts(a.get("ts")),
            "title": f"决策门 {a['verdict']}",
            "detail": {"id": a["id"], "tool": a.get("tool") or "",
                       "action": a.get("action") or "",
                       "reason": a.get("reason") or "",
                       "policy_version": a.get("policy_version") or ""},
        })
    for e in events:
        pl = e.get("payload") or {}
        act = str(pl.get("action") or e.get("type") or "")
        items.append({
            "kind": "event", "sort": _epoch(e.get("ts")), "ts": _ts(e.get("ts")),
            "title": act or str(e.get("type") or ""),
            "detail": pl if isinstance(pl, dict) else {"raw": str(pl)[:200]},
        })
    if ask:
        items.append({
            "kind": "ask", "sort": _epoch(ask.get("created_at")), "ts": _ts(ask.get("created_at")),
            "title": f"问卡 {ask['title'] or ask['ask_key']}",
            "detail": {"id": str(ask["id"]), "status": ask["status"],
                       "answer_key": ask.get("answer_key") or "",
                       "answered_at": _ts(ask.get("answered_at"))},
        })
    items.sort(key=lambda it: (it["sort"] is None, it["sort"] or 0.0))
    return {"ok": True, "run": _view(row), "items": items,
            "counts": {"steps": len(steps), "audits": len(audits),
                       "events": len(events), "ask": bool(ask)}}


# ── 恢复扫描 + 调度一跳 ───────────────────────────────────────────────────
def recover(user_id: str, stale_seconds: int = 600, limit: int = 50) -> dict[str, Any]:
    """把心跳超时的 running 重置 queued（进程重启后的续跑前提）。"""
    uid = user_id or DEFAULT_USER
    secs = max(30, int(stale_seconds or 600))
    lim = max(1, min(int(limit or 50), MAX_LIMIT))
    rows = _rows(
        """select id from mem.agent_run
            where user_id=%s and status='running'
              and (heartbeat_at is null or heartbeat_at < now() - (%s || ' seconds')::interval)
            order by updated_at asc limit %s""", (uid, str(secs), lim))
    out: list[str] = []
    for r in rows:
        n = _exec("update mem.agent_run set status='queued',error=%s,updated_at=now() "
                  "where id=%s and user_id=%s and status='running'",
                  (f"recover: 心跳超时（>{secs}s）", r["id"], uid))
        if n:
            _audit(r["id"], uid, "recover", {"stale_seconds": secs})
            out.append(str(r["id"]))
    return {"ok": True, "recovered": out, "count": len(out),
            "defs": {"stale_seconds": "超过该秒数没有心跳即判定 running 失联"}}


def tick(user_id: str, executor: str = "local_dryrun",
         max_steps: int = 1) -> dict[str, Any]:
    """调度一跳：先自动解 blocked（问卡已答），再取最高优先 queued run 推进一步。

    执行器可插拔（EXECUTORS）；未注册的名字直接报错，绝不静默用别的执行器。
    """
    uid = user_id or DEFAULT_USER
    fn = EXECUTORS.get(executor)
    if fn is None:
        return {"ok": False, "error": f"未知执行器：{executor}（已注册：{list(EXECUTORS)}）"}
    unblocked = _auto_unblock(uid)
    n_steps = max(1, min(int(max_steps or 1), 50))
    advanced: list[dict[str, Any]] = []
    current: str | None = None      # 正在连续推进的 run：完成前一直推进它，避免状态转 running 后被漏掉
    for _ in range(n_steps):
        if current:
            row = _one("select * from mem.agent_run where user_id=%s and id=%s "
                       "and status in ('running','queued')", (uid, current))
            if not row or int(row["step_cursor"] or 0) >= int(row["total_steps"] or 0):
                current = None
        if not current:
            row = _one("select * from mem.agent_run where user_id=%s and status='queued' "
                       "order by priority desc, created_at asc limit 1", (uid,))
            current = str(row["id"]) if row else None
        if not current:
            break
        rid = current
        seq = int(row["step_cursor"] or 0) + 1
        st = _one("select * from mem.agent_run_step where run_id=%s and seq=%s", (rid, seq))
        if not st:
            _exec("update mem.agent_run set status='done',finished_at=now(),updated_at=now() "
                  "where id=%s and user_id=%s and status='queued'", (rid, uid))
            _audit(rid, uid, "run_done", {"steps": int(row["total_steps"] or 0),
                                          "note": "无剩余 step，收尾"})
            advanced.append({"run_id": rid, "seq": None, "ok": True})
            continue
        _exec("update mem.agent_run_step set status='running',started_at=now() "
              "where run_id=%s and seq=%s and status='pending'", (rid, seq))
        _exec("update mem.agent_run set status='running',heartbeat_at=now(),updated_at=now() "
              "where id=%s and user_id=%s and status='queued'", (rid, uid))
        try:
            out = fn({"run": row, "step": st, "user_id": uid})
        except Exception as exc:  # noqa: BLE001
            out = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        done = _complete_step(uid, rid, seq, bool(out.get("ok")),
                              out.get("result"), str(out.get("error") or ""),
                              str(st.get("idem_key") or ""))
        advanced.append({"run_id": rid, "seq": seq, "ok": bool(done.get("ok")),
                         "run_status": done.get("run_status")})
        if not done.get("ok") and done.get("run_status") == "failed":
            break
    return {"ok": True, "unblocked": unblocked, "advanced": advanced}


# ── 路由（/console/api/run/*，ConsoleAuthMiddleware 统一鉴权）────────────────
def _uid_of(request: Request) -> str:
    return str(getattr(request.state, "user", None)
               or request.query_params.get("user") or DEFAULT_USER)


async def _body(request: Request) -> dict[str, Any]:
    try:
        got = await request.json()
    except Exception:  # noqa: BLE001
        return {}
    return got if isinstance(got, dict) else {}


def register_run_api(mcp) -> None:  # noqa: ANN001
    async def list_view(request: Request) -> JSONResponse:
        try:
            lim = int(request.query_params.get("limit", "100"))
        except ValueError:
            lim = 100
        return JSONResponse(list_runs(_uid_of(request),
                                      request.query_params.get("session_id", ""),
                                      request.query_params.get("status", ""), lim))

    async def get_view(request: Request) -> JSONResponse:
        return JSONResponse(get_run(_uid_of(request), request.query_params.get("id", "")))

    async def steps_view(request: Request) -> JSONResponse:
        return JSONResponse(list_steps(_uid_of(request), request.query_params.get("run_id", "")))

    async def context_view(request: Request) -> JSONResponse:
        return JSONResponse(context_pack(_uid_of(request), request.query_params.get("run_id", "")))

    async def enqueue_view(request: Request) -> JSONResponse:
        return JSONResponse(enqueue(_uid_of(request), await _body(request)))

    async def _post(fn):
        async def _h(request: Request) -> JSONResponse:
            return JSONResponse(fn(_uid_of(request), await _body(request)))
        return _h

    mcp.custom_route("/console/api/run/list", methods=["GET"])(list_view)
    mcp.custom_route("/console/api/run/get", methods=["GET"])(get_view)
    mcp.custom_route("/console/api/run/steps", methods=["GET"])(steps_view)
    mcp.custom_route("/console/api/run/context", methods=["GET"])(context_view)
    mcp.custom_route("/console/api/run/enqueue", methods=["POST"])(enqueue_view)

    async def pause_v(request: Request) -> JSONResponse:
        b = await _body(request)
        return JSONResponse(pause(_uid_of(request), str(b.get("id") or "")))

    async def resume_v(request: Request) -> JSONResponse:
        b = await _body(request)
        return JSONResponse(resume(_uid_of(request), str(b.get("id") or "")))

    async def cancel_v(request: Request) -> JSONResponse:
        b = await _body(request)
        return JSONResponse(cancel(_uid_of(request), str(b.get("id") or ""), str(b.get("note") or "")))

    async def retry_v(request: Request) -> JSONResponse:
        b = await _body(request)
        return JSONResponse(retry(_uid_of(request), str(b.get("id") or ""), bool(b.get("reset"))))

    async def block_v(request: Request) -> JSONResponse:
        b = await _body(request)
        return JSONResponse(block(_uid_of(request), str(b.get("id") or ""), b.get("ask") or b))

    async def resolve_v(request: Request) -> JSONResponse:
        b = await _body(request)
        return JSONResponse(resolve(_uid_of(request), str(b.get("id") or ""),
                                   bool(b.get("force")), str(b.get("note") or "")))

    async def step_append_v(request: Request) -> JSONResponse:
        b = await _body(request)
        return JSONResponse(step_append(_uid_of(request), str(b.get("id") or ""),
                                        {k: v for k, v in b.items() if k != "id"}))

    async def step_finish_v(request: Request) -> JSONResponse:
        return JSONResponse(step_finish(_uid_of(request), await _body(request)))

    async def recover_v(request: Request) -> JSONResponse:
        b = await _body(request)
        try:
            secs = int(b.get("stale_seconds", 600))
        except (TypeError, ValueError):
            secs = 600
        try:
            lim = int(b.get("limit", 50))
        except (TypeError, ValueError):
            lim = 50
        return JSONResponse(recover(_uid_of(request), secs, lim))

    async def tick_v(request: Request) -> JSONResponse:
        b = await _body(request)
        try:
            mx = int(b.get("max_steps", 1))
        except (TypeError, ValueError):
            mx = 1
        return JSONResponse(tick(_uid_of(request), str(b.get("executor") or "local_dryrun"), mx))

    mcp.custom_route("/console/api/run/pause", methods=["POST"])(pause_v)
    mcp.custom_route("/console/api/run/resume", methods=["POST"])(resume_v)
    mcp.custom_route("/console/api/run/cancel", methods=["POST"])(cancel_v)
    mcp.custom_route("/console/api/run/retry", methods=["POST"])(retry_v)
    mcp.custom_route("/console/api/run/block", methods=["POST"])(block_v)
    mcp.custom_route("/console/api/run/resolve", methods=["POST"])(resolve_v)
    mcp.custom_route("/console/api/run/step-append", methods=["POST"])(step_append_v)
    mcp.custom_route("/console/api/run/step-finish", methods=["POST"])(step_finish_v)
    mcp.custom_route("/console/api/run/recover", methods=["POST"])(recover_v)
    mcp.custom_route("/console/api/run/tick", methods=["POST"])(tick_v)
