"""winTool 长任务运行面（W2 / t-20261218-88d4ef；runtime 统一 t-20261218-01d6b2）。

由来：W1 的 run 模型在 ``/console/api/run/*``，被 ConsoleAuthMiddleware（面板登录门）
保护，本机工具不该、也不能依赖面板登录态。与 ingest 同口径（2026-12-11 用户拍板）：
本机工具只拿 ``url + api key``，由记忆服务开窄接口。本模块只做**转发 + key 鉴权**，
状态机/幂等/断点续跑全部复用 app/agent_run.py，不新造第二套。

契约（winTool kernel.rs 消费）：
* GET  /run/list?status=&limit=          列 run（默认 queued/running 之类由调用方传）
* GET  /run/get?id=                      单 run + progress
* GET  /run/steps?run_id=                step 列表（含 payload/result）
* GET  /run/timeline?run_id=             运行时间线（step+audit+event+ask 按时间串联，01d6b2）
* GET  /run/context?run_id=              复现包（session 快照 + 已完成/待做 step）
* POST /run/pull {limit?}                拉可领取的 queued run（附 next_seq）
* POST /run/lease {id}                   领取：queued→running + 心跳（条件更新防双领）
* POST /run/heartbeat {id}               执行方心跳（仅 running 生效）
* POST /run/step-start {id,seq}          开跑某步：running + started_at（幂等）
* POST /run/enqueue {…}                  下发（W3 的底座入口；winTool 侧离线可落盘补发）
* POST /run/step-finish {id,seq,ok,…}    逐步回写（顺序错乱由 agent_run 拒）
* POST /run/pause|resume|cancel|retry|block|resolve {id,…}
* POST /run/recover {stale_seconds?,limit?}

红线：无有效 key 一律 401（require_key 关闭时按默认用户）；只转发不存正文；
审计只记 run_id/action/耗时，不记 step 内容。

runtime 统一（01d6b2）：``POST /run/approve`` 是 kernel 与 approval 的合并入口——判定、
状态迁移（deny→step/run failed；require→blocked+五段式问卡）、审计（approval_audit 带
run_id/seq）、留痕（collab_event）全在 agent_run.approve_step 一处；每个 step 执行前必过此门。
"""
from __future__ import annotations

import logging
import time
from typing import Any

from starlette.requests import Request

from . import agent_run as ar
from . import service
from .json_out import SafeJSONResponse as JSONResponse

log = logging.getLogger("dsh-zhishu-memory.wintool-run")


def _bad(error: str, status: int = 400, **extra: Any) -> JSONResponse:
    return JSONResponse({"ok": False, "error": error, **extra}, status_code=status)


async def _body(request: Request) -> dict[str, Any]:
    try:
        got = await request.json()
    except Exception:  # noqa: BLE001
        return {}
    return got if isinstance(got, dict) else {}


async def _uid(request: Request) -> tuple[str | None, JSONResponse | None]:
    """key → user_id；无效 key 返回 401 响应。"""
    client = str(request.headers.get("x-client") or "")[:80]
    user = service.resolve_user(request.headers.get("x-api-key"), client=client)
    if not user:
        return None, _bad("无效或缺少 API key", 401)
    return user["id"], None


def register_wintool_run(mcp) -> None:  # noqa: ANN001
    def _q(request: Request, key: str, default: str = "") -> str:
        return (request.query_params.get(key) or default).strip()

    async def run_list(request: Request) -> JSONResponse:
        uid, err = await _uid(request)
        if err:
            return err
        try:
            lim = int(_q(request, "limit", "50"))
        except ValueError:
            lim = 50
        return JSONResponse(ar.list_runs(uid, _q(request, "session_id"), _q(request, "status"), lim))

    async def run_get(request: Request) -> JSONResponse:
        uid, err = await _uid(request)
        if err:
            return err
        return JSONResponse(ar.get_run(uid, _q(request, "id")))

    async def run_steps(request: Request) -> JSONResponse:
        uid, err = await _uid(request)
        if err:
            return err
        return JSONResponse(ar.list_steps(uid, _q(request, "run_id")))

    async def run_context(request: Request) -> JSONResponse:
        uid, err = await _uid(request)
        if err:
            return err
        return JSONResponse(ar.context_pack(uid, _q(request, "run_id")))

    async def run_pull(request: Request) -> JSONResponse:
        uid, err = await _uid(request)
        if err:
            return err
        b = await _body(request)
        try:
            lim = max(1, min(int(b.get("limit") or 5), 20))
        except (TypeError, ValueError):
            lim = 5
        res = ar.list_runs(uid, "", "queued", lim)
        runs = []
        for r in res.get("runs", []):
            cur = int(r.get("step_cursor") or 0)
            total = int(r.get("total_steps") or 0)
            runs.append({**r, "next_seq": cur + 1, "finished": total > 0 and cur >= total})
        return JSONResponse({"ok": True, "count": len(runs), "runs": runs})

    async def lease(request: Request) -> JSONResponse:
        uid, err = await _uid(request)
        if err:
            return err
        b = await _body(request)
        return JSONResponse(ar.lease(uid, str(b.get("id") or "")))

    async def heartbeat(request: Request) -> JSONResponse:
        uid, err = await _uid(request)
        if err:
            return err
        b = await _body(request)
        return JSONResponse(ar.heartbeat(uid, str(b.get("id") or "")))

    async def enqueue(request: Request) -> JSONResponse:
        uid, err = await _uid(request)
        if err:
            return err
        started = time.time()
        res = ar.enqueue(uid, await _body(request))
        log.info("wintool enqueue ok=%s run=%s took_ms=%s", res.get("ok"),
                 (res.get("run") or {}).get("id"), int((time.time() - started) * 1000))
        return JSONResponse(res)

    async def step_finish(request: Request) -> JSONResponse:
        uid, err = await _uid(request)
        if err:
            return err
        b = await _body(request)
        rid = str(b.get("id") or "")
        try:
            seq = int(b.get("seq"))
        except (TypeError, ValueError):
            return _bad("seq 必填（整数）")
        res = ar._complete_step(uid, rid, seq, bool(b.get("ok")),
                                b.get("result") if isinstance(b.get("result"), dict) else {},
                                str(b.get("error") or ""), str(b.get("idem_key") or ""))
        log.info("wintool step-finish run=%s seq=%s ok=%s", rid, seq, res.get("ok"))
        return JSONResponse(res)

    async def pause(request: Request) -> JSONResponse:
        uid, err = await _uid(request)
        if err:
            return err
        b = await _body(request)
        return JSONResponse(ar.pause(uid, str(b.get("id") or "")))

    async def resume(request: Request) -> JSONResponse:
        uid, err = await _uid(request)
        if err:
            return err
        b = await _body(request)
        return JSONResponse(ar.resume(uid, str(b.get("id") or "")))

    async def cancel(request: Request) -> JSONResponse:
        uid, err = await _uid(request)
        if err:
            return err
        b = await _body(request)
        return JSONResponse(ar.cancel(uid, str(b.get("id") or ""), str(b.get("note") or "")))

    async def retry(request: Request) -> JSONResponse:
        uid, err = await _uid(request)
        if err:
            return err
        b = await _body(request)
        return JSONResponse(ar.retry(uid, str(b.get("id") or ""), bool(b.get("reset"))))

    async def block(request: Request) -> JSONResponse:
        uid, err = await _uid(request)
        if err:
            return err
        b = await _body(request)
        return JSONResponse(ar.block(uid, str(b.get("id") or ""), b.get("ask") or b,
                                  actor="wintool"))

    async def approve(request: Request) -> JSONResponse:
        """统一决策门（t-20261218-01d6b2）：step 执行前的唯一裁定入口。

        body {id, seq}。判定/状态迁移/审计/事件全部集中在 agent_run.approve_step：
          · allow → ok=true，执行方随后 step-start/execute/finish；
          · deny → ok=false，服务端已把该 step/run 置 failed（执行方不再执行、清 active）；
          · require_approval → 服务端已建五段式问卡并置 run blocked，返回 ask_id；
                                执行方不得启动本步（step 保持 pending），答 A 续跑、答 B 保持 blocked。
        幂等：重复调用回放原判定，不重复建卡/审计。
        """
        uid, err = await _uid(request)
        if err:
            return err
        b = await _body(request)
        rid = str(b.get("id") or "")
        try:
            seq = int(b.get("seq"))
        except (TypeError, ValueError):
            return _bad("seq 必填（整数）")
        res = ar.approve_step(uid, rid, seq)
        log.info("wintool approve run=%s seq=%s verdict=%s ok=%s",
                 rid, seq, res.get("verdict"), res.get("ok"))
        return JSONResponse(res)

    async def timeline(request: Request) -> JSONResponse:
        """运行时间线（t-20261218-01d6b2）：一次 run 的全过程按时间串联。

        聚合 step 里程碑 + approval_audit（决策门）+ collab_event（留痕）+ ask（问卡），
        只读、不改状态；供 winTool 运行详情渲染与验收 c（可按时间线追到 audit/event）。
        """
        uid, err = await _uid(request)
        if err:
            return err
        return JSONResponse(ar.run_timeline(uid, _q(request, "run_id")))

    async def resolve(request: Request) -> JSONResponse:
        uid, err = await _uid(request)
        if err:
            return err
        b = await _body(request)
        return JSONResponse(ar.resolve(uid, str(b.get("id") or ""), bool(b.get("force")),
                                      str(b.get("note") or "")))

    async def recover(request: Request) -> JSONResponse:
        uid, err = await _uid(request)
        if err:
            return err
        b = await _body(request)
        try:
            secs = int(b.get("stale_seconds") or 600)
        except (TypeError, ValueError):
            secs = 600
        try:
            lim = int(b.get("limit") or 50)
        except (TypeError, ValueError):
            lim = 50
        return JSONResponse(ar.recover(uid, secs, lim))

    mcp.custom_route("/api/wintool/v1/run/list", methods=["GET"])(run_list)
    mcp.custom_route("/api/wintool/v1/run/get", methods=["GET"])(run_get)
    mcp.custom_route("/api/wintool/v1/run/steps", methods=["GET"])(run_steps)
    mcp.custom_route("/api/wintool/v1/run/context", methods=["GET"])(run_context)
    mcp.custom_route("/api/wintool/v1/run/pull", methods=["POST"])(run_pull)
    mcp.custom_route("/api/wintool/v1/run/lease", methods=["POST"])(lease)
    mcp.custom_route("/api/wintool/v1/run/heartbeat", methods=["POST"])(heartbeat)
    mcp.custom_route("/api/wintool/v1/run/enqueue", methods=["POST"])(enqueue)
    async def step_start(request: Request) -> JSONResponse:
        uid, err = await _uid(request)
        if err:
            return err
        b = await _body(request)
        rid = str(b.get("id") or "")
        try:
            seq = int(b.get("seq"))
        except (TypeError, ValueError):
            return _bad("seq 必填（整数）")
        return JSONResponse(ar.step_start(uid, rid, seq))

    mcp.custom_route("/api/wintool/v1/run/step-start", methods=["POST"])(step_start)
    mcp.custom_route("/api/wintool/v1/run/step-finish", methods=["POST"])(step_finish)
    mcp.custom_route("/api/wintool/v1/run/pause", methods=["POST"])(pause)
    mcp.custom_route("/api/wintool/v1/run/resume", methods=["POST"])(resume)
    mcp.custom_route("/api/wintool/v1/run/cancel", methods=["POST"])(cancel)
    mcp.custom_route("/api/wintool/v1/run/retry", methods=["POST"])(retry)
    mcp.custom_route("/api/wintool/v1/run/block", methods=["POST"])(block)
    mcp.custom_route("/api/wintool/v1/run/approve", methods=["POST"])(approve)
    mcp.custom_route("/api/wintool/v1/run/timeline", methods=["GET"])(timeline)
    mcp.custom_route("/api/wintool/v1/run/resolve", methods=["POST"])(resolve)
    mcp.custom_route("/api/wintool/v1/run/recover", methods=["POST"])(recover)
