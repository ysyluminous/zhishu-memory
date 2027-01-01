"""团队房间 WebSocket（t-20261221-aa2079）离线自测。

口径：不依赖 PG/LLM。ws handler 自验凭据（console_auth 对 websocket 透传），
故这里 patch console_auth 三个判定函数；重点验证：无凭据拒绝、header 通道、
ticket 一次性、多连接广播、ping/pong。真 app/ingress 行为见集成联调记录。
"""
from __future__ import annotations

import pytest
from starlette.applications import Starlette
from starlette.routing import WebSocketRoute
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app import console_auth, team_ws
from app.config import DEFAULT_USER
from app.task_board import _exec


def _app() -> Starlette:
    return Starlette(routes=[WebSocketRoute(team_ws.WS_PATH, team_ws._handler)])


def _deny_all(monkeypatch) -> None:
    monkeypatch.setattr(console_auth, "token_ok", lambda r: False)
    monkeypatch.setattr(console_auth, "session_from_request", lambda r: None)
    monkeypatch.setattr(console_auth, "api_key_owner", lambda r: False)


def _allow_key(monkeypatch) -> None:
    monkeypatch.setattr(console_auth, "token_ok", lambda r: False)
    monkeypatch.setattr(console_auth, "session_from_request", lambda r: None)
    monkeypatch.setattr(console_auth, "api_key_owner", lambda r: True)


def test_no_credentials_rejected(monkeypatch) -> None:
    _deny_all(monkeypatch)
    c = TestClient(_app())
    with pytest.raises(WebSocketDisconnect) as exc:
        with c.websocket_connect(team_ws.WS_PATH + "?room=team-default"):
            pass
    assert exc.value.code == 4401


def test_api_key_channel_broadcast_and_ping(monkeypatch) -> None:
    _allow_key(monkeypatch)
    c = TestClient(_app())
    with c.websocket_connect(team_ws.WS_PATH + "?room=team-default") as ws:
        hello = ws.receive_json()
        assert hello["type"] == "hello" and hello["room"] == "team-default"

        n = team_ws.broadcast_message("team-default", {
            "id": 7, "sender": "我", "kind": "human",
            "body": "第一件事", "task_id": "", "ts": ""})
        assert n == 1
        frame = ws.receive_json()
        assert frame["type"] == "team.message"
        assert frame["msg"]["id"] == 7 and frame["msg"]["body"] == "第一件事"

        ws.send_json({"type": "ping"})
        assert ws.receive_json()["type"] == "pong"


def test_two_clients_same_room_receive(monkeypatch) -> None:
    """验收：两个客户端订阅同一 room，任一端写入另一端立即可见。"""
    _allow_key(monkeypatch)
    c = TestClient(_app())
    with c.websocket_connect(team_ws.WS_PATH + "?room=team-default") as a, \
         c.websocket_connect(team_ws.WS_PATH + "?room=team-default") as b:
        assert a.receive_json()["type"] == "hello"
        assert b.receive_json()["type"] == "hello"
        assert team_ws.broadcast_message("team-default", {
            "id": 8, "sender": "阿统", "kind": "ai",
            "body": "完成", "task_id": "t-x", "ts": ""}) == 2
        fa, fb = a.receive_json(), b.receive_json()
        assert fa["msg"]["id"] == 8 and fb["msg"]["id"] == 8


def test_ticket_is_one_shot(monkeypatch) -> None:
    _deny_all(monkeypatch)
    c = TestClient(_app())
    tok = team_ws.issue_ticket()
    url = f"{team_ws.WS_PATH}?room=team-default&ticket={tok}"
    with c.websocket_connect(url) as ws:
        assert ws.receive_json()["type"] == "hello"
    # 同一张票重放必须被拒（ticket 已在首次握手时销毁）
    with pytest.raises(WebSocketDisconnect) as exc:
        with c.websocket_connect(url):
            pass
    assert exc.value.code == 4401


def test_ticket_expiry_sweep() -> None:
    """验收：过期票被清理，未过期票不受影响（票存 PG，双副本共享）。"""
    tok = team_ws.issue_ticket()
    assert tok, "ticket 发放失败（库不可用？）"
    keep = team_ws.issue_ticket()
    _exec("update mem.team_ws_ticket set expires_at = now() - interval '1 second' "
          "where ticket = %s", (tok,))            # 直接把票置为过期
    assert team_ws.sweep_tickets() >= 1
    assert team_ws._take_ticket(tok) == ""        # 已清理，不可再用
    assert team_ws._take_ticket(keep) == DEFAULT_USER  # 未过期的票不受影响


def test_notify_now_connect_timeout_degrades(monkeypatch) -> None:
    """PG 不可达时广播通知必须带超时快速降级，不能阻塞 WS 广播。"""
    import psycopg

    seen: dict = {}

    def boom(*args, **kwargs):
        seen["args"] = args
        seen["kwargs"] = kwargs
        raise TimeoutError("db down")

    monkeypatch.setattr(team_ws.config, "MEM_DSN", "postgresql://u:p@127.0.0.1:41023/mem")
    monkeypatch.setattr(team_ws, "_notify_conn", None)
    monkeypatch.setattr(psycopg, "connect", boom)
    assert team_ws._notify_now({"room": "team-default", "msg": {"id": 1}}) == 0
    assert seen["args"][0].startswith("postgresql://")
    assert seen["kwargs"].get("autocommit") is True
    assert 0 < seen["kwargs"].get("connect_timeout", 0) <= 5
    assert team_ws._notify_conn is None
