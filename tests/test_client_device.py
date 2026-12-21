"""客户端设备注册表测试（app/client_device.py，卡 t-20261220-49b8a3）。

全部离线：DB 访问用假 `_conn`/`_one`/`_rows` 替掉，验证
- upsert 的幂等冲突子句与「已停用再登记=复活」语义；
- 在线态按 last_seen_at + revoked_at 计算；
- revoke 找不到报错、重复停用幂等；
- 路由装配与缺参 400。

注：迁移的真实重放需要可达 PG（本地 docker 栈已停），本轮只做静态护栏检查
（见 test_migration_guards），真实建表标「待授权」。
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from app import client_device as cd

TZ = timezone(timedelta(hours=8))


# ── 替身 ────────────────────────────────────────────────────────────────────

class _FakeCur:
    def __init__(self, returning=None):
        self.sql = ""
        self.params: tuple = ()
        self._returning = returning

    def execute(self, sql, params=()):
        self.sql = str(sql)
        self.params = tuple(params or ())

    def fetchone(self):
        return self._returning

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class _FakeConn:
    """够 cd._conn 用的最小连接替身：记录最后一条 SQL 与参数。"""

    def __init__(self, returning=None):
        self.cur = _FakeCur(returning)

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def cursor(self):
        return self.cur


def _patch_write(monkeypatch, returning=("dev-abc",)):
    """把写路径的假连接装上去，返回记录器。"""
    rec = {}

    def fake_conn(dsn):
        rec["dsn"] = dsn
        rec["conn"] = _FakeConn(returning)
        return rec["conn"]

    monkeypatch.setattr(cd, "_conn", fake_conn)
    return rec


class _FakeReq:
    """够路由用的最小请求替身（headers/state/query_params + async json）。"""

    def __init__(self, params=None, body=None, headers=None, user=None):
        self.state = type("State", (), {"user": user})()
        self.query_params = params or {}
        self.headers = headers or {}
        self._body = body

    async def json(self):
        if isinstance(self._body, Exception):
            raise self._body
        return self._body


def _row(**kw):
    base = {"id": "dev-abc", "user_id": "owner", "name": "手机", "platform": "android",
            "api_key_name": "phone-key", "device_uuid": "uuid-1", "paired_at": None,
            "last_seen_at": datetime.now(TZ), "revoked_at": None, "note": "",
            "create_time": None, "update_time": None}
    base.update(kw)
    return base


# ── upsert ─────────────────────────────────────────────────────────────────

def test_upsert_idempotent_conflict_and_repair(monkeypatch):
    rec = _patch_write(monkeypatch)
    # 第一次：无旧行 → created=True；末尾回读拿到完整行
    monkeypatch.setattr(cd, "_one", lambda sql, params=(): None
                        if "select id, revoked_at from mem.client_device" in sql
                        else _row())
    out = cd.upsert_device("owner", "uuid-1", "手机", "android", api_key_name="phone-key")
    assert out["ok"] and out["id"] == "dev-abc" and out["created"] is True
    sql = rec["conn"].cur.sql
    assert "on conflict (user_id, device_uuid) do update" in sql
    assert rec["conn"].cur.params[3] == "android"         # platform 收敛后落位
    assert rec["conn"].cur.params[5] == "uuid-1"          # device_uuid 落位

    # 第二次：同一 uuid 已有旧行且曾停用 → created=False 且 re_paired=True
    prev = {"id": "dev-abc", "revoked_at": datetime.now(TZ)}
    monkeypatch.setattr(cd, "_one", lambda sql, params=(): prev
                        if "select id, revoked_at from mem.client_device" in sql
                        else _row(revoked_at=None))
    out2 = cd.upsert_device("owner", "uuid-1", "手机", "android")
    assert out2["created"] is False and out2["re_paired"] is True
    assert "revoked_at=null" in rec["conn"].cur.sql       # 重新配对即复活


def test_upsert_requires_uuid():
    with pytest.raises(ValueError):
        cd.upsert_device("owner", "  ")


def test_norm_platform_whitelist():
    assert cd._norm_platform("Android") == "android"
    assert cd._norm_platform("harmony") == "other"
    assert cd._norm_platform("") == ""


# ── 列表与在线态 ───────────────────────────────────────────────────────────

def test_list_online_rule_and_active_filter(monkeypatch):
    now = datetime.now(TZ)
    rows = [
        _row(id="dev-new", last_seen_at=now - timedelta(minutes=1)),                # 在线
        _row(id="dev-old", last_seen_at=now - timedelta(minutes=30)),               # 离线
        _row(id="dev-rev", last_seen_at=now - timedelta(minutes=1),
             revoked_at=now),                                                       # 停用
    ]
    captured: list[str] = []

    def fake_rows(sql, params=()):
        captured.append(str(sql))
        return list(rows)

    monkeypatch.setattr(cd, "_rows", fake_rows)
    res = cd.list_devices("owner")
    by_id = {d["id"]: d for d in res["devices"]}
    assert res["count"] == 3
    assert by_id["dev-new"]["online"] is True
    assert by_id["dev-old"]["online"] is False
    assert by_id["dev-rev"]["online"] is False          # 停用优先于最近心跳

    cd.list_devices("owner", active_only=True)
    assert "revoked_at is null" in captured[-1]


# ── revoke ─────────────────────────────────────────────────────────────────

def test_revoke_missing_raises(monkeypatch):
    monkeypatch.setattr(cd, "_one", lambda *a, **k: None)
    with pytest.raises(ValueError):
        cd.revoke_device("owner", "ghost")


def test_revoke_sets_timestamp_once(monkeypatch):
    calls: list[tuple] = []
    monkeypatch.setattr(cd, "_exec_revoked",
                        lambda uid, did, note: calls.append((uid, did, note)))
    monkeypatch.setattr(cd, "_one", lambda sql, params=(): _row(note="原备注"))
    out = cd.revoke_device("owner", "uuid-1", note="丢失")
    assert out["ok"] and out["already_revoked"] is False
    assert calls == [("owner", "dev-abc", "原备注｜停用：丢失")]

    # 已停用：不再写库，如实回 already_revoked
    monkeypatch.setattr(cd, "_one",
                        lambda sql, params=(): _row(revoked_at=datetime.now(TZ)))
    out2 = cd.revoke_device("owner", "uuid-1")
    assert out2["already_revoked"] is True and len(calls) == 1


# ── touch 心跳 ─────────────────────────────────────────────────────────────

def test_touch_refreshes_last_seen_and_stays_active(monkeypatch):
    """未停用设备：last_seen 前进，SQL 限定 revoked_at is null，回包 online。"""
    rec = _patch_write(monkeypatch)
    old = _row(last_seen_at=datetime.now(TZ) - timedelta(minutes=9))
    fresh = _row(last_seen_at=datetime.now(TZ))

    seen = {"n": 0}

    def fake_one(sql, params=()):
        # 同一条 select：先取旧行，回读时给刷新后的行
        if "select * from mem.client_device where user_id=%s and device_uuid=%s" in sql:
            seen["n"] += 1
            return old if seen["n"] == 1 else fresh
        return fresh

    monkeypatch.setattr(cd, "_one", fake_one)
    out = cd.touch_device("owner", "uuid-1", name="新名字", platform="Android")
    assert out["ok"] and out["touched"] is True and out["revoked"] is False
    sql = rec["conn"].cur.sql
    assert "update mem.client_device set" in sql
    assert "revoked_at is null" in sql                 # 心跳不得复活已停用
    assert "last_seen_at=now()" in sql
    assert rec["conn"].cur.params[-2:] == ("owner", "uuid-1")
    assert "新名字" in rec["conn"].cur.params          # name 非空才顺带更新
    assert "android" in rec["conn"].cur.params        # platform 收敛后落位
    assert out["device"]["online"] is True
    # 幂等：再打一次不会报错、touched 仍为 True
    out2 = cd.touch_device("owner", "uuid-1")
    assert out2["touched"] is True


def test_touch_revoked_is_ignored_not_resurrected(monkeypatch):
    """已停用：不写库、不刷新 last_seen，如实回 revoked=True。"""
    def _boom(dsn):  # noqa: ANN001, ANN202
        raise AssertionError("已停用设备不得发生写库")

    monkeypatch.setattr(cd, "_conn", _boom)
    revoked = datetime.now(TZ)
    def fake_one(sql, params=()):
        if "select * from mem.client_device" in sql:
            return _row(revoked_at=revoked, last_seen_at=datetime.now(TZ))
        return None

    monkeypatch.setattr(cd, "_one", fake_one)
    out = cd.touch_device("owner", "uuid-1")
    assert out["ok"] is False and out["touched"] is False and out["revoked"] is True
    assert out["device"]["revoked_at"]                     # 视图仍带原停用时间
    assert out["device"]["online"] is False


def test_touch_missing_device_raises(monkeypatch):
    monkeypatch.setattr(cd, "_one", lambda *a, **k: None)
    with pytest.raises(ValueError):
        cd.touch_device("owner", "ghost")
    with pytest.raises(ValueError):
        cd.touch_device("owner", "   ")                    # 空 uuid 也拒


# ── 路由装配 ───────────────────────────────────────────────────────────────

def test_routes_registered_and_param_validation(monkeypatch):
    captured: dict = {}

    class _MCP:
        def custom_route(self, path, methods):
            def deco(fn):
                captured[path] = fn
                return fn
            return deco

    cd.register_client_device(_MCP())
    for p in ("/console/api/client/devices", "/console/api/client/upsert",
              "/console/api/client/revoke", "/console/api/client/touch"):
        assert p in captured

    # 列表：走假取数，验证 online 字段进了响应
    monkeypatch.setattr(cd, "list_devices",
                        lambda uid, active=False: {"ok": True, "count": 0, "devices": []})
    resp = captured["/console/api/client/devices"](_FakeReq({}))
    assert resp.status_code == 200 and b'"count":0' in resp.body

    # upsert 缺 device_uuid → 400；带全 → 200
    async def _run(handler, req):
        return await handler(req)

    bad = asyncio.run(_run(captured["/console/api/client/upsert"], _FakeReq(body={"name": "手机"})))
    assert bad.status_code == 400
    monkeypatch.setattr(cd, "upsert_device",
                        lambda *a, **k: {"ok": True, "id": "dev-abc"})
    ok = asyncio.run(_run(captured["/console/api/client/upsert"],
                          _FakeReq(body={"device_uuid": "uuid-1"})))
    assert ok.status_code == 200 and b"dev-abc" in ok.body

    # revoke 缺参 → 400；找不到 → 404
    miss = asyncio.run(_run(captured["/console/api/client/revoke"], _FakeReq(body={})))
    assert miss.status_code == 400

    def _boom(uid, ref, note=""):
        raise ValueError(f"设备不存在：{ref}")

    monkeypatch.setattr(cd, "revoke_device", _boom)
    nf = asyncio.run(_run(captured["/console/api/client/revoke"],
                          _FakeReq(body={"device_uuid": "ghost"})))
    assert nf.status_code == 404 and b"ghost" in nf.body

    # touch 缺 device_uuid → 404（找不到）；命中 → 200
    def _touch_boom(uid, uuid, name="", platform=""):
        raise ValueError(f"设备不存在：{uuid}")

    monkeypatch.setattr(cd, "touch_device", _touch_boom)
    tnf = asyncio.run(_run(captured["/console/api/client/touch"],
                           _FakeReq(body={"device_uuid": "ghost"})))
    assert tnf.status_code == 404 and b"ghost" in tnf.body

    monkeypatch.setattr(cd, "touch_device",
                        lambda uid, uuid, name="", platform="": {"ok": True, "id": "dev-abc"})
    tok = asyncio.run(_run(captured["/console/api/client/touch"],
                           _FakeReq(body={"device_uuid": "uuid-1"})))
    assert tok.status_code == 200 and b"dev-abc" in tok.body


def test_owner_falls_back_when_no_api_key():
    req = _FakeReq({}, headers={}, user=None)
    uid, key_name = cd._owner(req)
    assert uid == cd.DEFAULT_USER and key_name == ""


# ── 迁移静态护栏（真实重放待授权）──────────────────────────────────────────

def test_migration_guards():
    """静态检查：迁移必须可重复执行（全部 if not exists / drop ... if exists）。

    这不是真建表验证——真实重放需要可达 PG，本轮标「待授权」；
    这里只确保护栏没漏，避免上线时重复执行报错。
    """
    root = Path(__file__).resolve().parents[1]
    mig = (root / "migrations" / "2026-12-20-client-device.sql").read_text(encoding="utf-8")
    rb = (root / "migrations" / "2026-12-20-client-device-rollback.sql").read_text(encoding="utf-8")
    assert "create table if not exists mem.client_device" in mig
    assert "drop constraint if exists client_device_platform_ck" in mig
    assert mig.count("create unique index if not exists") == 1
    assert mig.count("create index if not exists") == 1
    assert "drop table if exists mem.client_device" in rb
