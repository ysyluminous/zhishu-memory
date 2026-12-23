"""常驻调度内核（R1 / t-20261217-968570）。

目标：把「循环」从外部 PowerShell 定时脚本收编进 mem 服务进程内——tick + 事件双驱动、
单槽串行、可暂停/恢复/查状态；默认关闭（配置 loop.config 的 enabled=false），
由面板或 /console/api/loop/config 显式开启。

边界（分层，2026-12-17 实施时定）：
- **服务端 job**（本文件执行）：记忆管线消费（agent_pipeline.claim_jobs/run_job）、健康体检。
- **本机 job**（需 Pi/高权限，属 winTool 侧，待 R3 长连接派发）：接盘拍板、AI 待办、
  拆思路、复盘、归档对账等 nightly 六步中的宿主步骤。R3 未就绪时这些步骤只计数不执行，
  由既有的 scripts/agent_loop.ps1 / nightly_loop.ps1 兜底，不重复跑。
- 单槽：内核单线程顺序执行；同一时刻只有一条 job 在跑（并发由本线程天然保证）。
- 事件唤醒：wake() 供 R2 trigger 总线调用，打断 tick 睡眠立即执行一轮。

复用：配置落 mem.prompt_template（key=loop.config，与 pipeline_api 同表同模式）；
状态为进程内内存 + status 端点，不落库（重启丢失可接受，下次 tick 自愈）。
"""
from __future__ import annotations

import json
import logging
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any

from .json_out import SafeJSONResponse as JSONResponse  # 统一出口
from .task_board import _exec, _one  # 与 pipeline_api 同一套 PG 访问

log = logging.getLogger("dsh-zhishu-memory.loop")

TZ = timezone(timedelta(hours=8))
CFG_KEY = "loop.config"
CFG_TTL = 30.0          # 配置缓存秒数
TICK_DEFAULT = 600      # 默认 tick 间隔（秒）
TICK_MIN = 30
WAIT_OFF = 30           # 关闭状态下轮询间隔

# ── 运行时状态 ────────────────────────────────────────────────────────────
STATE: dict[str, Any] = {
    "running": False,
    "paused": False,
    "started_at": None,
    "ticks": 0,
    "skipped_disabled": 0,
    "skipped_host": 0,
    "last_tick": None,
    "last_ok": None,
    "last_result": None,
    "fail_streak": 0,
    "last_error": "",
    "next_tick": None,
}
_pause_lock = threading.Lock()
_thread: threading.Thread | None = None
_wake = threading.Event()

# 本机侧 job（待 R3 派发）：仅登记与计数，绝不在此执行
HOST_JOBS = ("host:接盘拍板", "host:AI待办", "host:拆思路", "host:复盘",
             "host:每日归档", "host:每日对账", "host:早报")


def _now_iso() -> str:
    return datetime.now(TZ).isoformat(timespec="seconds")


# ── 配置（mem.prompt_template，key=loop.config，template 存 JSON）─────────
_CFG_CACHE: dict[str, Any] = {"at": 0.0, "enabled": False, "tick": TICK_DEFAULT}


def _cfg_row() -> dict[str, Any] | None:
    return _one(
        "select * from mem.prompt_template where key=%s order by version desc limit 1",
        (CFG_KEY,))


def ensure_default_cfg() -> dict[str, Any]:
    """幂等建默认配置行（enabled=false）。"""
    row = _cfg_row()
    if row is None:
        payload = json.dumps({"enabled": False, "tick": TICK_DEFAULT}, ensure_ascii=False)
        _exec(
            """insert into mem.prompt_template
                 (key,version,source_type,title,description,template,output_schema,
                  model,temperature,enabled,output_target,batch_size,concurrency)
               values (%s,1,'loop',%s,%s,%s,%s::jsonb,'',0,false,'',1,1)
               on conflict (key,version) do nothing""",
            (CFG_KEY, "调度内核配置", "常驻循环的开关与间隔（R1）",
             payload, json.dumps({}, ensure_ascii=False)))
    return read_cfg(force=True)


def read_cfg(force: bool = False) -> dict[str, Any]:
    now = time.time()
    if not force and now - _CFG_CACHE["at"] < CFG_TTL:
        return {"enabled": _CFG_CACHE["enabled"], "tick": _CFG_CACHE["tick"]}
    row = _cfg_row()
    enabled, tick = False, TICK_DEFAULT
    if row is not None:
        try:
            obj = json.loads(str(row.get("template") or "{}"))
        except Exception:  # noqa: BLE001
            obj = {}
        enabled = bool(obj.get("enabled"))
        try:
            tick = max(TICK_MIN, int(obj.get("tick") or TICK_DEFAULT))
        except (TypeError, ValueError):
            tick = TICK_DEFAULT
    _CFG_CACHE.update(at=now, enabled=enabled, tick=tick)
    return {"enabled": enabled, "tick": tick}


def put_cfg(body: dict[str, Any]) -> dict[str, Any]:
    cur = ensure_default_cfg()
    enabled = cur["enabled"]
    tick = cur["tick"]
    if "enabled" in body:
        enabled = bool(body.get("enabled"))
    if "tick" in body:
        try:
            tick = max(TICK_MIN, int(body.get("tick")))
        except (TypeError, ValueError):
            raise ValueError("tick 必须是 >=%d 的整数" % TICK_MIN)
    payload = json.dumps({"enabled": enabled, "tick": tick}, ensure_ascii=False)
    _exec(
        "update mem.prompt_template set template=%s, enabled=%s, version=version+1 "
        "where key=%s and version=(select max(version) from mem.prompt_template where key=%s)",
        (payload, enabled, CFG_KEY, CFG_KEY))
    read_cfg(force=True)
    log.info("loop config updated enabled=%s tick=%s", enabled, tick)
    return {"ok": True, "config": {"enabled": enabled, "tick": tick}}


# ── 服务端 job ────────────────────────────────────────────────────────────
def _job_consume_pipeline() -> dict[str, Any]:
    """消费 A2 记忆管线队列（claim_jobs → run_job，进程内直调，不用 subprocess）。"""
    from . import agent_pipeline

    jobs = agent_pipeline.claim_jobs(limit=5)
    done = failed = 0
    for j in jobs:
        try:
            agent_pipeline.run_job(str(j["id"]))
            done += 1
        except Exception:  # noqa: BLE001 —— 单条 job 失败不影响其他
            log.exception("loop job run failed id=%s", j.get("id"))
            failed += 1
    return {"claimed": len(jobs), "done": done, "failed": failed}


def _job_writeback_sweep() -> dict[str, Any]:
    """B2 异步回写整理：缺口扫描 → 分类 → 提议 → 日报（v1 只提议不挂载）。

    自带开关（mem.prompt_template key=writeback_sweep.config）；关闭时跳过，不影响其他 job。
    """
    from . import writeback_sweep

    writeback_sweep.ensure_default_cfg()
    cfg = writeback_sweep.read_cfg(force=True)
    if not cfg.get("enabled"):
        return {"skipped": "disabled"}
    res = writeback_sweep.run_sweep()
    return {"ok": bool(res.get("ok")), "missing": (res.get("missing") or {}).get("total", 0),
            "leads": len(res.get("leads") or []),
            "created": len(res.get("suggestions_created") or []),
            "doc_path": res.get("doc_path", "")}


def _job_health() -> dict[str, Any]:
    """体检：PG 可达 + 配置可读。失败即视为不健康（供 R7 熔断计数）。"""
    row = _one("select 1 as ok", ())
    if not row or row.get("ok") != 1:
        raise RuntimeError("PG 探针失败")
    read_cfg(force=True)
    return {"pg": "ok"}


SERVER_JOBS = {"consume_pipeline": _job_consume_pipeline,
                  "writeback_sweep": _job_writeback_sweep,
                  "health": _job_health}


# ── 单轮执行 ──────────────────────────────────────────────────────────────
def run_tick(manual: bool = False) -> dict[str, Any]:
    """跑一轮：按注册顺序单槽执行所有 server job，host job 只计数。"""
    t0 = time.time()
    STATE["last_tick"] = _now_iso()
    results = []
    for name, fn in SERVER_JOBS.items():
        jt0 = time.time()
        try:
            detail = fn() or {}
            results.append({"job": name, "ok": True, "detail": detail,
                            "sec": round(time.time() - jt0, 1)})
        except Exception as exc:  # noqa: BLE001 —— 单个 job 失败不拖垮整轮
            log.exception("loop job error name=%s", name)
            results.append({"job": name, "ok": False,
                            "error": f"{type(exc).__name__}: {exc}"[:200],
                            "sec": round(time.time() - jt0, 1)})
    host_n = len(HOST_JOBS)
    STATE["skipped_host"] += host_n
    ok = all(r["ok"] for r in results)
    STATE["ticks"] = int(STATE.get("ticks", 0)) + 1
    if ok:
        STATE["fail_streak"] = 0
        STATE["last_ok"] = _now_iso()
        STATE["last_error"] = ""
    else:
        STATE["fail_streak"] = int(STATE.get("fail_streak", 0)) + 1
        bad = [r for r in results if not r["ok"]]
        STATE["last_error"] = ";".join(f'{r["job"]}:{r.get("error")}' for r in bad)[:300]
    summary = {
        "ok": ok,
        "manual": manual,
        "sec": round(time.time() - t0, 1),
        "results": results,
        "host_skipped": host_n,
        "state": status(),
    }
    STATE["last_result"] = summary
    log.info("loop tick ok=%s sec=%.1f results=%s", ok, summary["sec"],
             [(r["job"], r["ok"]) for r in results])
    return summary


# ── 内核线程 ──────────────────────────────────────────────────────────────
def start_loop_loop() -> threading.Thread | None:
    """启动常驻内核（daemon 线程）。线程总是起来，跑不跑由配置 enabled 决定。"""
    global _thread
    if _thread is not None and _thread.is_alive():
        return _thread
    with _pause_lock:
        STATE.update(running=True, paused=False, started_at=_now_iso(), last_error="")
    _wake.clear()

    def loop() -> None:
        while True:
            try:
                cfg = read_cfg()
                if not cfg["enabled"]:
                    with _pause_lock:
                        STATE["skipped_disabled"] = int(STATE.get("skipped_disabled", 0)) + 1
                        STATE["next_tick"] = None
                    _wake.wait(WAIT_OFF)
                    _wake.clear()
                    continue
                if STATE.get("paused"):
                    _wake.wait(10)
                    _wake.clear()
                    continue
                nxt = time.time() + cfg["tick"]
                with _pause_lock:
                    STATE["next_tick"] = datetime.fromtimestamp(nxt, TZ).isoformat(timespec="seconds")
                _wake.wait(cfg["tick"])
                _wake.clear()
                if not read_cfg()["enabled"] or STATE.get("paused"):
                    continue
                run_tick()
            except Exception:  # noqa: BLE001 —— 内核自身异常只记日志，不下线
                log.exception("loop kernel round failed")
                STATE["last_error"] = "kernel round exception"
                _wake.wait(10)
                _wake.clear()

    _thread = threading.Thread(target=loop, name="loop-kernel", daemon=True)
    _thread.start()
    log.info("loop kernel thread started (default disabled; enable via config)")
    return _thread


def wake() -> dict[str, Any]:
    """R2 事件入口：唤醒内核立即执行一轮（若处于开启且未暂停）。"""
    _wake.set()
    return {"ok": True, "queued": True, "state": status()}


def pause() -> dict[str, Any]:
    with _pause_lock:
        STATE["paused"] = True
        STATE["next_tick"] = None
    return {"ok": True, "paused": True}


def resume() -> dict[str, Any]:
    with _pause_lock:
        STATE["paused"] = False
    return {"ok": True, "paused": False}


def status() -> dict[str, Any]:
    cfg = read_cfg()
    return {
        "ok": True,
        "running": bool(STATE.get("running")),
        "paused": bool(STATE.get("paused")),
        "enabled": cfg["enabled"],
        "tick": cfg["tick"],
        "started_at": STATE.get("started_at"),
        "ticks": STATE.get("ticks"),
        "skipped_disabled": STATE.get("skipped_disabled"),
        "skipped_host": STATE.get("skipped_host"),
        "last_tick": STATE.get("last_tick"),
        "last_ok": STATE.get("last_ok"),
        "next_tick": STATE.get("next_tick"),
        "fail_streak": STATE.get("fail_streak"),
        "last_error": STATE.get("last_error"),
        "server_jobs": list(SERVER_JOBS.keys()),
        "host_jobs_pending_r3": list(HOST_JOBS),
    }


# ── 路由（/console/api/loop*，ConsoleAuthMiddleware 统一鉴权）────────────────
def register_loop(mcp) -> None:  # noqa: ANN001
    async def status_view(_: Any) -> JSONResponse:
        return JSONResponse(status())

    async def config_view(request: Any) -> JSONResponse:
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            body = {}
        try:
            return JSONResponse(put_cfg(body or {}))
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)

    async def pause_view(_: Any) -> JSONResponse:
        return JSONResponse(pause())

    async def resume_view(_: Any) -> JSONResponse:
        return JSONResponse(resume())

    async def tick_view(_: Any) -> JSONResponse:
        return JSONResponse(run_tick(manual=True))

    mcp.custom_route("/console/api/loop/status", methods=["GET"])(status_view)
    mcp.custom_route("/console/api/loop/config", methods=["PUT"])(config_view)
    mcp.custom_route("/console/api/loop/pause", methods=["POST"])(pause_view)
    mcp.custom_route("/console/api/loop/resume", methods=["POST"])(resume_view)
    mcp.custom_route("/console/api/loop/tick", methods=["POST"])(tick_view)
