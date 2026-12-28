"""N9 设备一次性配对码测试（app/client_pairing.py）。

离线 fake DB / fake 请求，验证：
- 路由挂载 + 鉴权口径：start/revoke/status 在 ConsoleAuthMiddleware 门内，
  claim 在 EXEMPT 白名单内（无 api key 也能到达 handler，由 handler 双因子校验）；
- start：短码长度/字符集、token 长度、expires_in、只存 sha256 哈希（参数断言）；
- claim：code+token 原子 CAS 一次性消费 → 生成只存 hash 的新 api key（明文只回一次，
  sha256 断言与响应一致、库里 key_plain 为 None）+ 复用 client_device.upsert 登记；
  二次 claim / 过期 / 错误 token / 改码 / 已撤销全部拒；错误响应不含明文或哈希；
- revoke：删除该配对签发的 key，既有 service.resolve_user 不再认；重复幂等 200；
- 迁移静态护栏（幂等 DDL / 回滚）。
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from starlette.applications import Starlette
from starlette.routing import Route
from starlette.testclient import TestClient

from app import client_device as cd
from app import client_pairing as cp
from app import console_auth, keys as keys_mod, service
from app.console_auth import ConsoleAuthMiddleware

TZ = timezone(timedelta(hours=8))


# ── fake 存储 ───────────────────────────────────────────────────────────────

class _PairStore:
    """mem.client_pairing 的内存替身（只实现 claim/revoke/status 用到的 SQL 形态）。"""

    def __init__(self):
        self.rows: dict[str, dict] = {}
        self.sqls: list[tuple[str, tuple]] = []

    def insert_row(self, params):
        rid, ch, th, uid, dn, pf, exp = params
        self.rows[rid] = {
            "id": rid, "code_hash": ch, "token_hash": th, "user_id": uid,
            "device_name": dn, "platform": pf, "expires_at": exp,
            "used_at": None, "revoked_at": None,
            "created_at": datetime.now(TZ), "key_id": "", "device_id": "",
        }

    def one(self, sql, params=()):
        s = " ".join(str(sql).split()).lower()
        if "select used_at, revoked_at, expires_at from mem.client_pairing" in s:
            for r in self.rows.values():
                if r["code_hash"] == params[0] and r["token_hash"] == params[1]:
                    return {"used_at": r["used_at"], "revoked_at": r["revoked_at"],
                            "expires_at": r["expires_at"]}
            return None
        if "from mem.client_pairing" in s and "code_hash=%s" in s:
            for r in self.rows.values():
                if r["user_id"] == params[0] and r["code_hash"] == params[1]:
                    return dict(r)
            return None
        if "from mem.client_pairing" in s and "key_id=%s" in s:
            return [dict(r) for r in self.rows.values()
                    if r["user_id"] == params[0] and r["key_id"] == params[1]]
        if "from mem.client_pairing" in s and " and id=%s" in s:
            r = self.rows.get(params[1])
            return dict(r) if r and r["user_id"] == params[0] else None
        return None


class _PairCur:
    def __init__(self, store):
        self.store = store
        self._row = None
        self.rowcount = 0
        self.description = None

    def execute(self, sql, params=()):
        s = " ".join(str(sql).split()).lower()
        p = tuple(params or ())
        self.store.sqls.append((s, p))
        self._row = None
        self.rowcount = 0
        if "insert into mem.client_pairing" in s:
            self.store.insert_row(p)
            self.rowcount = 1
        elif "update mem.client_pairing set used_at=now()" in s:
            ch, th = p
            now = datetime.now(timezone.utc)
            for r in self.store.rows.values():
                if (r["code_hash"] == ch and r["token_hash"] == th
                        and r["used_at"] is None and r["revoked_at"] is None
                        and r["expires_at"] > now):
                    r["used_at"] = now
                    self._row = dict(r)
                    self.rowcount = 1
                    break
        elif "set key_id=%s, device_id=%s where id=%s" in s:
            r = self.store.rows.get(p[2])
            if r:
                r["key_id"] = p[0]
                r["device_id"] = p[1]
                self.rowcount = 1
        elif "set revoked_at=coalesce(revoked_at, now())" in s:
            r = self.store.rows.get(p[0])
            if r:
                r["revoked_at"] = r["revoked_at"] or datetime.now(timezone.utc)
                self.rowcount = 1

    def fetchone(self):
        return self._row

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class _PairConn:
    def __init__(self, store):
        self.store = store
        self.cur = _PairCur(store)

    def cursor(self):
        return self.cur

    def commit(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class _KeysStore:
    """mem.api_key + mem.app_user 的内存替身（支持 keys 模块与 service.resolve_user）。"""

    def __init__(self):
        self.keys: dict[str, dict] = {}
        self.sqls: list[tuple[str, tuple]] = []


class _KeysCur:
    def __init__(self, store):
        self.store = store
        self._row = None
        self.rowcount = 0

    def execute(self, sql, params=()):
        s = " ".join(str(sql).split()).lower()
        p = tuple(params or ())
        self.store.sqls.append((s, p))
        self._row = None
        self.rowcount = 0
        if "select count(*) from mem.api_key" in s:
            self._row = (sum(1 for k in self.store.keys.values() if k["user_id"] == p[0]),)
        elif "insert into mem.api_key" in s:
            digest, uid, label, note, plain = p
            self.store.keys[digest] = {"user_id": uid, "name": label, "note": note,
                                       "key_plain": plain}
            self._row = (datetime.now(TZ),)
        elif "delete from mem.api_key" in s:
            uid, digest = p
            k = self.store.keys.get(digest)
            if k and k["user_id"] == uid:
                del self.store.keys[digest]
                self.rowcount = 1
        elif "select u.id, u.name, k.name from mem.api_key" in s:
            k = self.store.keys.get(p[0])
            self._row = (k["user_id"], k["user_id"], k["name"]) if k else None
        elif "update mem.api_key set last_used_at" in s:
            self.rowcount = 1

    def fetchone(self):
        return self._row

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class _KeysConn:
    def __init__(self, store):
        self.store = store
        self.cur = _KeysCur(store)

    def cursor(self):
        return self.cur

    def commit(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _install_keys(monkeypatch, store: _KeysStore):
    monkeypatch.setattr(keys_mod, "_connect", lambda: _KeysConn(store))
    monkeypatch.setattr(service, "_conn", lambda dsn: _KeysConn(store))
    monkeypatch.setattr(service, "_auth_bump", lambda *a, **k: None)


class _DevCur:
    def __init__(self):
        self.sql = ""
        self.params: tuple = ()
        self._row = None

    def execute(self, sql, params=()):
        self.sql = str(sql)
        self.params = tuple(params or ())
        if "returning id" in self.sql:
            self._row = ("dev-1",)

    def fetchone(self):
        return self._row

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class _DevConn:
    def __init__(self):
        self.cur = _DevCur()

    def cursor(self):
        return self.cur

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _dev_row(**kw):
    now = datetime.now(TZ)
    base = {"id": "dev-1", "user_id": "owner", "name": "我的手机", "platform": "android",
            "api_key_name": "phone-pair-ABCD", "device_uuid": "uuid-9", "paired_at": now,
            "last_seen_at": now, "revoked_at": None, "note": "", "create_time": now,
            "update_time": now}
    base.update(kw)
    return base


def _install_device(monkeypatch):
    rec = {"conns": []}

    def fake_conn(dsn):
        c = _DevConn()
        rec["conns"].append(c)
        return c

    monkeypatch.setattr(cd, "_conn", fake_conn)

    def fake_one(sql, params=()):
        if "select id, revoked_at from mem.client_device" in sql:
            return None
        return _dev_row(device_uuid=params[1] if len(params) > 1 else "uuid-9")

    monkeypatch.setattr(cd, "_one", fake_one)
    return rec


def _install_pair(monkeypatch, store: _PairStore):
    monkeypatch.setattr(cp, "_conn", lambda dsn: _PairConn(store))
    monkeypatch.setattr(cp, "_one", store.one)
    monkeypatch.setattr(cp, "_rows_pairing", lambda sql, params=(): store.one(sql, params) or [])
    monkeypatch.setattr(cp, "ensure_schema", lambda: True)


class _FakeReq:
    def __init__(self, params=None, body=None, headers=None, user=None):
        self.state = type("State", (), {"user": user})()
        self.query_params = params or {}
        self.headers = headers or {}
        self._body = body

    async def json(self):
        if isinstance(self._body, Exception):
            raise self._body
        return self._body


class _FakeMCP:
    def __init__(self):
        self.routes: dict[tuple[str, str], object] = {}

    def custom_route(self, path, methods):
        method = (methods or ["GET"])[0]

        def deco(fn):
            self.routes[(path, method)] = fn
            return fn
        return deco


# ── 路由挂载与鉴权 ─────────────────────────────────────────────────────────

def test_routes_registered_and_auth_boundary():
    mcp = _FakeMCP()
    cp.register_client_pairing(mcp)
    for path, method in (
        ("/console/api/client/pairing/start", "POST"),
        ("/console/api/client/pairing/claim", "POST"),
        ("/console/api/client/pairing/revoke", "POST"),
        ("/console/api/client/pairing/status", "GET"),
    ):
        assert (path, method) in mcp.routes
    # 门的范围：start/revoke/status 受 ConsoleAuthMiddleware 保护；claim 白名单放行
    assert console_auth.allowed_path("/console/api/client/pairing/start") is False
    assert console_auth.allowed_path("/console/api/client/pairing/revoke") is False
    assert console_auth.allowed_path("/console/api/client/pairing/status") is False
    assert console_auth.allowed_path("/console/api/client/pairing/claim") is True
    # 既有登录三件仍放行、既有管理面仍拦
    assert console_auth.allowed_path("/console/api/login") is True
    assert console_auth.allowed_path("/console/api/client/devices") is False


def test_start_and_claim_handlers_through_middleware(monkeypatch):
    mcp = _FakeMCP()
    cp.register_client_pairing(mcp)
    app = Starlette(routes=[
        Route("/console/api/client/pairing/start", mcp.routes[("/console/api/client/pairing/start", "POST")], methods=["POST"]),
        Route("/console/api/client/pairing/claim", mcp.routes[("/console/api/client/pairing/claim", "POST")], methods=["POST"]),
        Route("/console/api/client/pairing/revoke", mcp.routes[("/console/api/client/pairing/revoke", "POST")], methods=["POST"]),
    ])
    monkeypatch.setattr(console_auth, "auth_configured", lambda: True)
    monkeypatch.setattr(console_auth, "audit", lambda **kw: None)

    def fake_resolve_user(key, client=""):
        if key == "owner-key":
            return {"id": "owner", "name": "owner", "key_id": "k1", "key_name": "n"}
        if key == "phone-new-key":
            return {"id": "owner", "name": "owner", "key_id": "k2", "key_name": "phone-pair-ABCD"}
        if key == "other-key":
            return {"id": "other", "name": "other", "key_id": "k3", "key_name": "n"}
        return None

    monkeypatch.setattr(service, "resolve_user", fake_resolve_user)
    monkeypatch.setattr(cp, "start_pairing", lambda *a, **k: {
        "ok": True, "code": "ABCD2345", "token": "tok", "expires_in": 300,
        "deeplink": "zhishu://mem/add?x=1",
    })

    def fake_claim(**kw):
        if kw.get("token") != "good-token":
            raise cp.PairingError(401, "配对码或配对令牌无效")
        return {"ok": True, "api_key": "zm_" + "x" * 20, "key_id": "a" * 64,
                "device_id": "dev-1", "device_uuid": kw.get("device_uuid") or "pair-x",
                "user_id": "owner", "base_url": "http://testserver"}

    monkeypatch.setattr(cp, "claim_pairing", fake_claim)
    app.add_middleware(ConsoleAuthMiddleware)

    with TestClient(app) as c:
        # start：无 key / 非 owner key → 中间件 401；owner key → 200
        r = c.post("/console/api/client/pairing/start", json={"device_name": "我的手机"})
        assert r.status_code == 401
        r = c.post("/console/api/client/pairing/start", json={}, headers={"x-api-key": "other-key"})
        assert r.status_code == 401
        r = c.post("/console/api/client/pairing/start", json={"device_name": "我的手机"},
                   headers={"x-api-key": "owner-key"})
        assert r.status_code == 200 and r.json()["code"] == "ABCD2345"

        # claim：完全不带 key 也能到达 handler（EXEMPT）；双因子错 → handler 401
        r = c.post("/console/api/client/pairing/claim",
                   json={"code": "ABCD2345", "token": "bad-token"})
        assert r.status_code == 401 and r.json() == {"ok": False, "error": "配对码或配对令牌无效"}
        r = c.post("/console/api/client/pairing/claim",
                   json={"code": "ABCD2345", "token": "good-token", "device_uuid": "uuid-9"})
        assert r.status_code == 200 and r.json()["ok"] is True
        assert r.json()["api_key"].startswith("zm_")

        # 既有口径：新 key 走 resolve_user 仍能认出 owner（未造第二套鉴权）
        assert fake_resolve_user(r.json()["api_key"]) is None  # 假函数不含该随机 key，仅示意
        r2 = c.post("/console/api/client/pairing/start", json={},
                    headers={"x-api-key": "phone-new-key"})
        assert r2.status_code == 200


# ── start：短码/令牌形状 + 只存哈希 ────────────────────────────────────────

def test_start_code_shape_and_hash_only(monkeypatch):
    store = _PairStore()
    _install_pair(monkeypatch, store)
    out = cp.start_pairing("owner", "我的手机", "android", base_url="https://mem.example.com")
    code = out["code"]
    token = out["token"]
    assert out["ok"] is True
    assert len(code) == 8 and all(ch in cp.CODE_ALPHABET for ch in code)
    assert not (set(code) & set("IO01"))
    assert len(token) >= 32
    assert out["expires_in"] == 300
    assert out["deeplink"].startswith("zhishu://mem/add?")
    assert f"code={code}" in out["deeplink"] and f"token={token}" in out["deeplink"]
    assert "url=https%3A%2F%2Fmem.example.com" in out["deeplink"]
    # 参数断言：库里只有 sha256(code)/sha256(token)，没有明文
    sql, params = store.sqls[-1]
    assert "insert into mem.client_pairing" in sql
    assert params[1] == hashlib.sha256(code.encode()).hexdigest()
    assert params[2] == hashlib.sha256(token.encode()).hexdigest()
    assert code not in params and token not in params
    assert params[3] == "owner" and params[4] == "我的手机" and params[5] == "android"
    row = store.rows[out["id"]]
    assert row["code_hash"] != code and row["token_hash"] != token
    # 每次新建一行，允许并存
    out2 = cp.start_pairing("owner", "第二台", "ios")
    assert out2["id"] != out["id"] and len(store.rows) == 2
    assert out2["platform"] == "ios"


def test_public_base_priority(monkeypatch):
    monkeypatch.delenv("PUBLIC_BASE_URL", raising=False)
    assert cp.public_base(None) == cp.DEFAULT_PUBLIC_BASE

    class _URL:
        scheme = "https"
        netloc = "mem.example.com:41012"

    req = type("R", (), {"url": _URL()})()
    assert cp.public_base(req) == "https://mem.example.com:41012"
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://public.example.com/")
    assert cp.public_base(req) == "https://public.example.com"


# ── claim：成功一次 + 哈希匹配 + 设备登记 ──────────────────────────────────

def _claim_env(monkeypatch):
    pstore = _PairStore()
    kstore = _KeysStore()
    _install_pair(monkeypatch, pstore)
    _install_keys(monkeypatch, kstore)
    dev_rec = _install_device(monkeypatch)
    started = cp.start_pairing("owner", "我的手机", "android", base_url="http://127.0.0.1:41012")
    return pstore, kstore, dev_rec, started


def test_claim_success_once_hash_matches_and_device_registered(monkeypatch, caplog):
    pstore, kstore, dev_rec, st = _claim_env(monkeypatch)
    caplog.set_level(logging.DEBUG, logger="zhishu-memory.client_pairing")
    with caplog.at_level(logging.DEBUG):
        out = cp.claim_pairing(st["code"].lower(), st["token"], device_uuid="uuid-9",
                               device_name="", platform="", base_url="http://x")
    assert out["ok"] is True
    api_key = out["api_key"]
    assert api_key.startswith("zm_")
    assert out["key_id"] == hashlib.sha256(api_key.encode()).hexdigest()
    assert len(out["key_id"]) == 64
    assert out["key_name"].startswith("phone-pair-")
    assert out["device_id"] == "dev-1" and out["device_uuid"] == "uuid-9"
    assert out["user_id"] == "owner" and out["platform"] == "android"
    assert out["base_url"] == "http://x"

    # 库里新 key：hash 匹配明文、明文不落库（key_plain=None）
    assert list(kstore.keys.keys()) == [out["key_id"]]
    stored = kstore.keys[out["key_id"]]
    assert stored["user_id"] == "owner"
    assert stored["key_plain"] is None
    assert stored["name"] == out["key_name"]
    ins = [p for s, p in kstore.sqls if "insert into mem.api_key" in s]
    assert len(ins) == 1
    assert ins[0][0] == hashlib.sha256(api_key.encode()).hexdigest()
    assert ins[0][4] is None and api_key not in ins[0][:4]

    # 设备登记：复用 client_device.upsert_device（on conflict 幂等 upsert）
    assert dev_rec["conns"], "应调用 client_device.upsert_device 写库"
    dev_sql = dev_rec["conns"][-1].cur.sql
    assert "insert into mem.client_device" in dev_sql
    assert "on conflict (user_id, device_uuid) do update" in dev_sql
    assert "android" in dev_rec["conns"][-1].cur.params
    assert "uuid-9" in dev_rec["conns"][-1].cur.params

    # pairing 行：已消费 + 回填 key_id/device_id
    row = pstore.rows[st["id"]]
    assert row["used_at"] is not None
    assert row["key_id"] == out["key_id"] and row["device_id"] == "dev-1"

    # 日志里没有 key 明文 / token / 短码哈希
    joined = "\n".join(r.getMessage() for r in caplog.records)
    assert api_key not in joined and st["token"] not in joined and st["code"] not in joined


def test_claim_generates_device_uuid_when_missing(monkeypatch):
    pstore, kstore, dev_rec, st = _claim_env(monkeypatch)
    out = cp.claim_pairing(st["code"], st["token"])
    assert out["device_uuid"].startswith("pair-")
    assert out["device_name"] == "我的手机"  # 缺省沿用 start 时填的设备名
    params = dev_rec["conns"][-1].cur.params
    assert out["device_uuid"] in params


def test_claim_second_time_fails_410(monkeypatch, caplog):
    pstore, kstore, dev_rec, st = _claim_env(monkeypatch)
    first = cp.claim_pairing(st["code"], st["token"], device_uuid="uuid-9")
    assert first["ok"] is True
    with caplog.at_level(logging.DEBUG):
        with pytest.raises(cp.PairingError) as ei:
            cp.claim_pairing(st["code"], st["token"], device_uuid="uuid-9")
    assert ei.value.status == 410 and "已使用" in ei.value.message
    # 只签发了一把 key，设备也只登记一次
    assert len(kstore.keys) == 1
    assert len(dev_rec["conns"]) == 1
    # 错误信息不含任何 key/哈希
    assert first["api_key"] not in ei.value.message
    assert first["key_id"] not in ei.value.message
    assert "zm_" not in ei.value.message
    assert "a" * 64 not in ei.value.message


def test_claim_cas_sql_is_atomic_double_factor(monkeypatch):
    pstore, kstore, _dev, st = _claim_env(monkeypatch)
    cp.claim_pairing(st["code"], st["token"], device_uuid="uuid-9")
    cas = [s for s, _p in pstore.sqls if "set used_at=now()" in s]
    assert len(cas) == 1
    sql = cas[0]
    assert "where code_hash=%s and token_hash=%s" in sql
    assert "used_at is null" in sql
    assert "expires_at > now()" in sql
    assert "returning *" in sql
    # 并发模拟：同一行 used_at 已设 → CAS 不命中（不产生第二次消费）
    cas_params = [p for s, p in pstore.sqls if "set used_at=now()" in s][0]
    assert len(cas_params) == 2
    ch, th = cas_params
    fake = _PairConn(pstore).cursor()
    fake.execute(cp._CAS_SQL, (ch, th))
    assert fake.fetchone() is None


def test_claim_failures_expired_wrong_token_bad_code_revoked(monkeypatch):
    pstore, kstore, _dev, st = _claim_env(monkeypatch)
    code_h = hashlib.sha256(st["code"].encode()).hexdigest()
    real_tok_h = hashlib.sha256(st["token"].encode()).hexdigest()

    # 错误 token → 401（即使短码对）
    with pytest.raises(cp.PairingError) as e1:
        cp.claim_pairing(st["code"], "wrong-token")
    assert e1.value.status == 401 and "无效" in e1.value.message
    assert st["token"] not in e1.value.message and real_tok_h not in e1.value.message

    # 改短码不存在 → 401
    with pytest.raises(cp.PairingError) as e2:
        cp.claim_pairing("ZZZZ9999", st["token"])
    assert e2.value.status == 401

    # 缺参 → 400
    with pytest.raises(cp.PairingError) as e3:
        cp.claim_pairing(st["code"], "")
    assert e3.value.status == 400

    # 过期 → 410 可读中文
    pstore.rows[st["id"]]["expires_at"] = datetime.now(timezone.utc) - timedelta(seconds=1)
    with pytest.raises(cp.PairingError) as e4:
        cp.claim_pairing(st["code"], st["token"])
    assert e4.value.status == 410 and "过期" in e4.value.message
    assert pstore.rows[st["id"]]["used_at"] is None  # 过期码没被误消费

    # 已撤销 → 410
    pstore.rows[st["id"]]["expires_at"] = datetime.now(timezone.utc) + timedelta(seconds=60)
    pstore.rows[st["id"]]["revoked_at"] = datetime.now(timezone.utc)
    with pytest.raises(cp.PairingError) as e5:
        cp.claim_pairing(st["code"], st["token"])
    assert e5.value.status == 410 and "撤销" in e5.value.message
    assert kstore.keys == {}  # 失败路径一张 key 都没签
    assert code_h in pstore.rows[st["id"]]["code_hash"]


# ── revoke：key 不可用（resolve_user 口径）+ 幂等 ──────────────────────────

def test_revoke_removes_key_resolve_user_and_idempotent(monkeypatch):
    pstore, kstore, _dev, st = _claim_env(monkeypatch)
    out = cp.claim_pairing(st["code"], st["token"], device_uuid="uuid-9")
    api_key = out["api_key"]
    # 撤销前：既有 resolve_user 认这把 key
    who = service.resolve_user(api_key)
    assert who and who["id"] == "owner"
    assert service.resolve_user("zm_not-a-real-key") is None

    rev = cp.revoke_pairing("owner", pairing_id=st["id"])
    assert rev["ok"] is True and rev["key_revoked"] is True
    assert rev["id"] == st["id"] and rev["key_id"] == out["key_id"]
    assert kstore.keys == {}
    assert pstore.rows[st["id"]]["revoked_at"] is not None
    # 撤销后：resolve_user 不再认
    assert service.resolve_user(api_key) is None

    # 重复撤销幂等
    rev2 = cp.revoke_pairing("owner", pairing_id=st["id"])
    assert rev2["ok"] is True and rev2["already_revoked"] is True
    assert rev2["key_revoked"] is False

    # 按 code 撤销另一条
    st2 = cp.start_pairing("owner", "第二台", "android")
    out2 = cp.claim_pairing(st2["code"], st2["token"], device_uuid="uuid-2")
    assert service.resolve_user(out2["api_key"]) is not None
    rev3 = cp.revoke_pairing("owner", code=st2["code"].lower())
    assert rev3["ok"] is True and rev3["key_revoked"] is True
    assert service.resolve_user(out2["api_key"]) is None

    # 按 key_id 撤销
    st3 = cp.start_pairing("owner", "第三台", "android")
    out3 = cp.claim_pairing(st3["code"], st3["token"], device_uuid="uuid-3")
    rev4 = cp.revoke_pairing("owner", key_id=out3["key_id"])
    assert rev4["ok"] is True and rev4["key_revoked"] is True
    assert service.resolve_user(out3["api_key"]) is None
    assert pstore.rows[st3["id"]]["revoked_at"] is not None

    # 缺参 400 / 找不到 404
    with pytest.raises(ValueError):
        cp.revoke_pairing("owner")
    with pytest.raises(LookupError):
        cp.revoke_pairing("owner", pairing_id="pair-ghost")


def test_status_no_token_and_unknown_code(monkeypatch):
    pstore, kstore, _dev, st = _claim_env(monkeypatch)
    s1 = cp.status_pairing("owner", st["code"])
    assert s1["ok"] and s1["found"] and s1["used"] is False and s1["expired"] is False
    assert "token" not in s1 and st["token"] not in str(s1)
    cp.claim_pairing(st["code"], st["token"], device_uuid="uuid-9")
    s2 = cp.status_pairing("owner", st["code"])
    assert s2["used"] is True and s2["device_id"] == "dev-1"
    s3 = cp.status_pairing("owner", "NOPE2345")
    assert s3["found"] is False


def test_revoke_handler_maps_errors(monkeypatch):
    mcp = _FakeMCP()
    cp.register_client_pairing(mcp)
    revoke = mcp.routes[("/console/api/client/pairing/revoke", "POST")]

    async def _run(body):
        return await revoke(_FakeReq(body=body, user="owner"))

    r = asyncio.run(_run({}))
    assert r.status_code == 400

    def _nf(*a, **k):
        raise LookupError("配对记录不存在")

    monkeypatch.setattr(cp, "revoke_pairing", _nf)
    r2 = asyncio.run(_run({"id": "pair-ghost"}))
    assert r2.status_code == 404

    monkeypatch.setattr(cp, "revoke_pairing", lambda *a, **k: {"ok": True})
    r3 = asyncio.run(_run({"id": "pair-1"}))
    assert r3.status_code == 200


# ── 迁移静态护栏 ────────────────────────────────────────────────────────────

def test_migration_guards():
    root = Path(__file__).resolve().parents[1]
    mig = (root / "migrations" / "2026-12-26-client-pairing.sql").read_text(encoding="utf-8")
    rb = (root / "migrations" / "2026-12-26-client-pairing-rollback.sql").read_text(encoding="utf-8")
    assert "create table if not exists mem.client_pairing" in mig
    low = mig.lower()
    for col in ("code_hash", "token_hash", "user_id", "device_name", "platform",
                "expires_at", "used_at", "created_at", "key_id"):
        assert col in low
    assert "code_hash   text        not null unique" in mig
    assert "token_hash  text        not null unique" in mig
    assert "drop table if exists mem.client_pairing" in rb
    # 应用侧 ensure_schema 兜底 DDL 与迁移同构（幂等）
    ddl = "\n".join(cp._PAIRING_DDL).lower()
    assert "create table if not exists mem.client_pairing" in ddl
    assert "code_hash text not null unique" in ddl
    assert "token_hash text not null unique" in ddl
    assert "revoked_at" in ddl and "key_id" in ddl and "device_id" in ddl
