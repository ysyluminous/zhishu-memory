"""团队房间 WebSocket（P2 · t-20261221-aa2079）。

目标：群聊消息写入即广播到房间订阅者；断线用既有 HTTP after=<id> 补偿对账，
保证不漏不重。广播收口在 `team_engine.message_insert` 一处（human/AI/system 全覆盖）。

三个必须知道的坑（2026-12-21 侦察实测）：
1. `ConsoleAuthMiddleware` 是 `BaseHTTPMiddleware`，Starlette 对 websocket scope
   直接透传，**不执行 dispatch** —— `/console/api/team/ws` 会绕过登录门，
   所以 handler 内部必须自验凭据（复用 console_auth 同口径：owner x-api-key /
   登录 cookie / x-review-token）。
2. `mcp.custom_route` 只支持 HTTP Route（FastMCP transport 层限制）；WS 路由挂在
   `run.py` 的 `app.router.routes.append(WebSocketRoute(...))`。
3. `message_insert` 会被 boss/worker 线程池并发调用，连接表与事件循环之间必须
   走「进程内锁 + run_coroutine_threadsafe」，不能跨线程直接 await。

浏览器（wintool WebView）无法自定义 header，故另有一次性 ticket 通道：
Rust 用 x-api-key 调 `/console/api/team/ws/ticket` 换票，前端拿 url 直连。
ticket 一次性、10 分钟过期，**落 PG 表 mem.team_ws_ticket**（2026-12-22 起）：
prod 双副本共享，Traefik 把连接分到哪个副本都能校验/消费（此前存进程内存，
跨副本必 403）。DDL 见 migrations/2026-12-22-team-ws-ticket.sql。
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import secrets
import threading
import time
import uuid
from collections import defaultdict

from starlette.routing import WebSocketRoute
from starlette.websockets import WebSocket, WebSocketDisconnect

from . import console_auth, config
from .config import DEFAULT_USER
from .console import _one
from .task_board import _exec


class _HeaderView:
    """websocket scope 的 Request 视图：让 console_auth 的既有校验函数照常用。

    原因：`starlette.requests.Request(scope)` 断言 `scope["type"] == "http"`，
    websocket 连接不能构造它。这里只补上校验真正用到的 `headers`/`cookies`
    （键已小写，与 Starlette Headers.get 的大小写不敏感语义一致）。
    """

    def __init__(self, scope: dict) -> None:
        self.headers: dict[str, str] = {
            k.decode("latin-1").lower(): v.decode("latin-1")
            for k, v in (scope.get("headers") or [])
        }
        cookie = self.headers.get("cookie") or ""
        self.cookies: dict[str, str] = {}
        for part in cookie.split(";"):
            if "=" in part:
                name, _, val = part.partition("=")
                self.cookies[name.strip()] = val.strip()

log = logging.getLogger("zhishu-memory.team_ws")

WS_PATH = "/console/api/team/ws"
TICKET_TTL_SEC = 600
DEFAULT_ROOM = "team-default"

_lock = threading.RLock()
_conns: dict[str, set[WebSocket]] = defaultdict(set)
_loop: asyncio.AbstractEventLoop | None = None

# ── ticket 表（与 migrations/2026-12-22-team-ws-ticket.sql 同口径；应用侧幂等自建）──
# 生产以迁移文件为准；这里 if not exists 只为容器首启/本地跑测不依赖人工执行顺序。
_TICKET_DDL = (
    "create table if not exists mem.team_ws_ticket ("
    "ticket text primary key, user_id text not null, "
    "expires_at timestamptz not null)",
    "create index if not exists team_ws_ticket_expires_idx "
    "on mem.team_ws_ticket (expires_at)",
)
_ticket_schema_ready = False

# ── 跨副本中继（prod 双副本：A 副本写入的消息要送到连在 B 副本的浏览器）──────
# 每进程唯一来源标记：自己也 LISTEN 同一 channel，收到自己发的通知要跳过，
# 否则本副本消息会被「本地 publish + 自我中继」播两次。
_CHANNEL = "team_message"
_SRC = f"{os.getpid()}-{uuid.uuid4().hex[:8]}"
_notify_conn = None
_listener_started = False


# ── ticket（浏览器无自定义 header 的替代通道）────────────────────────────────

def ensure_ticket_schema() -> bool:
    """确保 ticket 表就绪（幂等；失败只告警，ticket 通道退化为不可用）。"""
    global _ticket_schema_ready
    if _ticket_schema_ready:
        return True
    try:
        for sql in _TICKET_DDL:
            _exec(sql)
        _ticket_schema_ready = True
    except Exception as exc:  # noqa: BLE001
        log.warning("team ws ticket 表未就绪（%s），ticket 通道不可用", exc)
    return _ticket_schema_ready


def issue_ticket(user_id: str = DEFAULT_USER) -> str:
    """发一张一次性连接票（供 wintool Rust 转发给 WebView）；写库失败回空串。"""
    tok = "tkt-" + secrets.token_urlsafe(24)
    if not ensure_ticket_schema():
        return ""
    try:
        _exec(
            "insert into mem.team_ws_ticket (ticket, user_id, expires_at) "
            "values (%s, %s, now() + make_interval(secs => %s))",
            (tok, user_id, TICKET_TTL_SEC),
        )
    except Exception:  # noqa: BLE001 —— 票发不出不许拖垮调用方
        log.exception("issue ticket failed")
        return ""
    return tok


def _take_ticket(tok: str) -> str:
    """验证并原子销毁（一次性，防重放，任意副本可用）。返回 user_id 或空串。"""
    if not tok:
        return ""
    if not ensure_ticket_schema():
        return ""
    try:
        row = _one(
            "delete from mem.team_ws_ticket "
            "where ticket = %s and expires_at > now() returning user_id",
            (tok,),
        )
    except Exception:  # noqa: BLE001
        log.exception("take ticket failed")
        return ""
    return str((row or {}).get("user_id") or "")


def sweep_tickets() -> int:
    """清掉过期票；返回清理条数。"""
    if not ensure_ticket_schema():
        return 0
    try:
        return _exec("delete from mem.team_ws_ticket where expires_at <= now()")
    except Exception:  # noqa: BLE001
        log.exception("sweep tickets failed")
        return 0


# ── 帧与鉴权 ────────────────────────────────────────────────────────────────

def _query(scope: dict) -> dict[str, str]:
    raw = (scope.get("query_string") or b"").decode("utf-8", "replace")
    out: dict[str, str] = {}
    for part in raw.split("&"):
        if "=" in part:
            k, v = part.split("=", 1)
            out[k] = v
    return out


def _authenticate(scope: dict, uid_by_ticket: str) -> bool:
    """复用 console_auth 同口径；ticket 只是没有 header 时的等价物。"""
    req = _HeaderView(scope)
    try:
        if console_auth.token_ok(req) or console_auth.session_from_request(req):
            return True
    except Exception:  # noqa: BLE001 —— 校验异常按拒绝处理
        log.exception("ws header auth error")
    try:
        if console_auth.api_key_owner(req):
            return True
    except Exception:  # noqa: BLE001
        log.exception("ws api_key_owner error")
    return bool(uid_by_ticket)


async def _send(ws: WebSocket, payload: dict) -> None:
    try:
        await ws.send_json(payload)
    except Exception:  # noqa: BLE001 —— 发送失败即视为断开，由 finally 清理
        pass


# ── 广播（线程安全，供 message_insert 调用）─────────────────────────────────

def publish(room_id: str, payload: dict) -> int:
    """把一帧广播给该房间所有连接；返回目标数（0=没人在听，属正常）。"""
    with _lock:
        targets = list(_conns.get(room_id, ()))
        loop = _loop
    if not targets or loop is None:
        return 0
    for ws in targets:
        try:
            asyncio.run_coroutine_threadsafe(_send(ws, payload), loop)
        except Exception:  # noqa: BLE001
            log.exception("ws publish schedule failed room=%s", room_id)
    return len(targets)


def broadcast_message(room_id: str, msg: dict) -> int:
    """对外统一入口：所有 team_message 行写入后调用。

    本进程先本地广播，再 `pg_notify` 让**其它副本**的中继线程补播给它自己的连接；
    中继回调只走 `publish`，不会再次 notify，无回环。
    """
    n = publish(room_id, {"type": "team.message", "msg": msg})
    _notify_now({"src": _SRC, "room": room_id, "msg": msg})
    return n


def _notify_now(payload: dict) -> int:
    """把帧丢上 PG channel；失败只记日志（HTTP 轮询仍会兜底）。"""
    global _notify_conn
    dsn = getattr(config, "MEM_DSN", "")
    if not dsn:
        return 0
    try:
        if _notify_conn is None:
            import psycopg

            _notify_conn = psycopg.connect(dsn, autocommit=True, connect_timeout=2)
        with _notify_conn.cursor() as cur:
            cur.execute("select pg_notify(%s, %s)",
                        (_CHANNEL, json.dumps(payload, ensure_ascii=False)))
        return 1
    except Exception:  # noqa: BLE001 —— 中继失败不许拖垮消息落库
        log.exception("team ws notify failed")
        try:
            if _notify_conn is not None:
                _notify_conn.close()
        except Exception:  # noqa: BLE001
            pass
        _notify_conn = None
        return 0


def _relay(payload: str) -> None:
    """处理其它副本发来的通知：只本地补播，不再 notify。"""
    try:
        data = json.loads(payload or "{}")
        if data.get("src") == _SRC:
            return  # 本进程刚发过，本地 publish 已覆盖，别再中继
        room = str(data.get("room") or "")
        msg = data.get("msg")
        if room and isinstance(msg, dict):
            publish(room, {"type": "team.message", "msg": msg})
    except Exception:  # noqa: BLE001
        log.exception("team ws relay bad payload")


def _listen_loop() -> None:
    import time as _time

    import psycopg

    dsn = getattr(config, "MEM_DSN", "")
    if not dsn:
        log.warning("team ws relay disabled: MEM_DSN 为空")
        return
    while True:
        conn = None
        try:
            conn = psycopg.connect(dsn, autocommit=True)
            with conn.cursor() as cur:
                cur.execute(f"LISTEN {_CHANNEL}")
            log.info("team ws relay listener up")
            while True:
                for note in conn.notifies(timeout=30):
                    _relay(note.payload)
        except Exception:  # noqa: BLE001 —— 断线重连，不能拖垮服务
            log.exception("team ws relay listener down; retry in 10s")
            _time.sleep(10)
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:  # noqa: BLE001
                    pass


def start_listener() -> bool:
    """启动跨副本中继线程（每进程一次）。"""
    global _listener_started
    if _listener_started:
        return False
    _listener_started = True
    threading.Thread(target=_listen_loop, name="team-ws-relay", daemon=True).start()
    return True


def conn_stats() -> dict[str, int]:
    with _lock:
        return {room: len(s) for room, s in _conns.items()}


# ── handler ─────────────────────────────────────────────────────────────────

async def _handler(ws: WebSocket) -> None:
    scope = ws.scope
    q = _query(scope)
    uid = _take_ticket(str(q.get("ticket") or ""))
    if not _authenticate(scope, uid):
        log.info("ws rejected: no credentials room_query=%s",
                 str(q.get("room") or ""))
        await ws.close(code=4401, reason="unauthorized")
        return
    room = (q.get("room") or DEFAULT_ROOM).strip()[:60] or DEFAULT_ROOM
    await ws.accept()
    global _loop
    _loop = asyncio.get_running_loop()
    with _lock:
        _conns[room].add(ws)
    await ws.send_json({"type": "hello", "room": room,
                        "server_time": int(time.time()),
                        "heartbeat_sec": 30})
    log.info("ws connected room=%s conns=%d", room, len(_conns[room]))
    try:
        while True:
            raw = await ws.receive_text()
            frame = json.loads(raw) if raw else {}
            typ = str(frame.get("type") or "")
            if typ == "ping":
                await ws.send_json({"type": "pong"})
            elif typ == "after":
                # 对账由客户端走 HTTP GET /team/messages?after=<id>；这里只回执。
                await ws.send_json({"type": "acked", "after": frame.get("id")})
            # 其它帧忽略（不发错误帧，避免客户端解析分支膨胀）
    except WebSocketDisconnect:
        pass
    except Exception:  # noqa: BLE001
        log.exception("ws handler error room=%s", room)
    finally:
        with _lock:
            _conns[room].discard(ws)
        log.info("ws closed room=%s conns=%d", room, len(_conns.get(room, ())))


def register(app) -> None:  # noqa: ANN001
    """挂 WS 路由（在 run.py 建好 mcp.http_app() 之后调用）。"""
    app.router.routes.append(WebSocketRoute(WS_PATH, _handler))
