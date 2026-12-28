"""owner_grant 授权台账离线测试（app/owner_grants.py）。"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from app import owner_grants as og


class _Req:
    def __init__(self, params=None, body=None, user="owner"):
        self.state = type("State", (), {"user": user})()
        self.query_params = params or {}
        self._body = body or {}

    async def json(self):
        return self._body


def _row(**kw):
    row = {
        "id": "grant-20261226-abc123", "user_id": "owner", "scope": "release.prod",
        "resource": "zhishu-memory", "effect": "allow",
        "constraints": {"require_backup": True}, "reason": "r", "evidence": "e",
        "status": "active", "granted_by": "owner",
        "valid_from": datetime.now(timezone.utc) - timedelta(hours=1),
        "expires_at": None, "max_uses": None, "used_count": 0, "last_used_at": None,
        "revoked_at": None, "revoked_by": "", "revoke_reason": "",
        "created_at": datetime.now(timezone.utc), "updated_at": datetime.now(timezone.utc),
    }
    row.update(kw)
    return row


def test_grant_create_rejects_hard_redlines_and_bad_scope():
    for scope in ("secrets.export", "data.delete", "db.drop", "billing.spend", "security.expose"):
        with pytest.raises(ValueError, match="硬红线"):
            og.grant_create(scope=scope)
    with pytest.raises(ValueError):
        og.grant_create(scope="")
    with pytest.raises(ValueError):
        og.grant_create(scope="UPPER SPACE")
    with pytest.raises(ValueError):
        og.grant_create(scope="release.prod", max_uses=0)
    with pytest.raises(ValueError):
        og.grant_create(scope="release.prod", expires_at="not-a-date")


def test_grant_create_inserts_expected(monkeypatch):
    calls = []
    monkeypatch.setattr(og, "_exec", lambda sql, params=(): calls.append((sql, params)) or 1)
    monkeypatch.setattr(og, "_one", lambda sql, params=(): _row(**{}))
    out = og.grant_create(scope="release.prod", resource="zhishu-memory",
                          constraints={"require_backup": True}, reason="prod 授权",
                          evidence="user: 可以继续做，prod 授权做", max_uses=5)
    assert out["ok"] and out["grant"]["id"].startswith("grant-")
    sql, params = calls[0]
    assert "insert into mem.owner_grant" in sql
    assert params[2] == "release.prod" and params[3] == "zhishu-memory"
    assert '"require_backup": true' in params[4]
    assert params[9] == 5


def test_grant_check_hard_redline_denied():
    out = og.grant_check("secrets.export")
    assert out["allowed"] is False and "硬红线" in out["reason"]
    out2 = og.grant_check("prod.bypass_backup")
    assert out2["allowed"] is False


def test_grant_check_allowed_and_none(monkeypatch):
    monkeypatch.setattr(og, "_rows", lambda sql, params=(): [_row()])
    out = og.grant_check("release.prod", "zhishu-memory")
    assert out["allowed"] is True and out["grant"]["constraints"]["require_backup"] is True
    monkeypatch.setattr(og, "_rows", lambda sql, params=(): [])
    out2 = og.grant_check("release.prod", "zhishu-memory")
    assert out2["allowed"] is False and "无有效授权" in out2["reason"]


def test_grant_row_expired_and_consumed(monkeypatch):
    past = datetime.now(timezone.utc) - timedelta(minutes=1)
    r = _row(expires_at=past)
    assert og._row_to_grant(r)["status"] == "expired"
    # consume：active 且未达 max_uses
    monkeypatch.setattr(og, "_one", lambda sql, params=(): _row())
    monkeypatch.setattr(og, "_exec", lambda sql, params=(): 1)
    out = og.grant_consume("grant-20261226-abc123", note="deploy")
    assert out["ok"] and out["grant"]["scope"] == "release.prod"
    monkeypatch.setattr(og, "_exec", lambda sql, params=(): 0)
    with pytest.raises(ValueError):
        og.grant_consume("grant-20261226-abc123")


def test_grant_revoke(monkeypatch):
    calls = []
    monkeypatch.setattr(og, "_one", lambda sql, params=(): _row(status="revoked"))
    monkeypatch.setattr(og, "_exec", lambda sql, params=(): calls.append((sql, params)) or 1)
    out = og.grant_revoke("grant-20261226-abc123", reason="不再允许")
    assert out["ok"] and out["grant"]["status"] == "revoked"
    assert "status='revoked'" in calls[0][0]


def test_register_grants_routes(monkeypatch):
    captured = {}

    class _MCP:
        def custom_route(self, path, methods):
            def deco(fn):
                captured[path] = fn
                return fn
            return deco

    og.register_grants(_MCP())
    for p in ("/console/api/grants", "/console/api/grants/check",
              "/console/api/grants/create", "/console/api/grants/revoke",
              "/console/api/grants/consume"):
        assert p in captured
    monkeypatch.setattr(og, "grant_check",
                        lambda **kw: {"ok": True, "allowed": True, "grant": {"id": "g1"}})
    r = captured["/console/api/grants/check"](_Req({"scope": "release.prod"}, user="owner"))
    assert r.status_code == 200 and b"g1" in r.body

    async def _create():
        return await captured["/console/api/grants/create"](
            _Req(body={"scope": "release.prod"}, user="owner"))

    monkeypatch.setattr(og, "grant_create", lambda **kw: {"ok": True, "grant": {"id": "g2"}})
    r2 = asyncio.run(_create())
    assert r2.status_code == 200 and b"g2" in r2.body
