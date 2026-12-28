"""AI 模型管理 API 离线自测（第一目标 FG1 · t-20261225-5ff1f3）。

不依赖 PG/外网：用内存 FakeStore 替掉 ai_models._exec/_one/_rows，
用 monkeypatch ai_models._probe_http 模拟供应商 /models 与 /chat/completions。
重点验证：密钥只加密入库且响应/日志只回 masked；vendor/model CRUD；
默认模型唯一；连通性测试可达/不可达；路由装配与状态码。
"""
from __future__ import annotations

import asyncio
import copy
import json
from datetime import datetime, timezone
from urllib.error import URLError

import pytest

from app import ai_models


def _now():
    return datetime(2026, 12, 25, 12, 0, 0, tzinfo=timezone.utc)


class FakeStore:
    """只覆盖 ai_models 用到的 SQL 形态（vendor/model 两张表）。"""

    def __init__(self):
        self.vendors: dict[str, dict] = {}
        self.models: dict[str, dict] = {}
        self.calls: list[tuple[str, tuple]] = []

    # ── 写 ────────────────────────────────────────────────────────────────
    def exec(self, sql, params=()):
        s = " ".join(str(sql).split()).lower()
        self.calls.append((s, tuple(params)))
        if s.startswith("alter table") or s.startswith("create "):
            return 0
        if "insert into mem.llm_vendor" in s:
            vid, uid, vendor_key, name, base_url, enc, protocol = params
            self.vendors[vid] = {
                "id": vid, "user_id": uid, "vendor_key": vendor_key, "name": name,
                "base_url": base_url, "auth_style": "bearer", "api_key": "",
                "api_key_enc": enc, "protocol": protocol, "created_at": _now(),
            }
            return 1
        if "insert into mem.llm_model" in s:
            mid, uid, vendor_id, model, label, max_tokens, is_default = params
            self.models[mid] = {
                "id": mid, "user_id": uid, "vendor_id": vendor_id, "model_id": model,
                "label": label, "max_output": max_tokens, "is_default": bool(is_default),
                "enabled": True, "created_at": _now(),
            }
            return 1
        if "update mem.llm_model set is_default=false" in s:
            uid, mid = params
            for m in self.models.values():
                if m["user_id"] == uid and m["id"] != mid:
                    m["is_default"] = False
            return 1
        if "update mem.llm_model set is_default=true" in s:
            uid, mid = params
            for m in self.models.values():
                if m["user_id"] == uid and m["id"] == mid:
                    m["is_default"] = True
                    m["enabled"] = True
            return 1
        # ── N14：编辑/删除 ──────────────────────────────────────────────
        if s.startswith("update mem.llm_vendor set name="):
            name, base_url, protocol, enc, uid, vid = params
            v = self.vendors.get(vid)
            if not v or v["user_id"] != uid:
                return 0
            v.update({"name": name, "base_url": base_url, "protocol": protocol,
                      "api_key_enc": enc, "api_key": ""})
            return 1
        if s.startswith("update mem.llm_model set label="):
            label, max_tokens, enabled, uid, mid = params
            m = self.models.get(mid)
            if not m or m["user_id"] != uid:
                return 0
            m.update({"label": label, "max_output": max_tokens, "enabled": bool(enabled)})
            return 1
        if s == "delete from mem.llm_model where user_id=%s and id=%s":
            uid, mid = params
            m = self.models.get(mid)
            if m and m["user_id"] == uid:
                del self.models[mid]
                return 1
            return 0
        if s == "delete from mem.llm_model where user_id=%s and vendor_id=%s":
            uid, vid = params
            ids = [k for k, m in self.models.items()
                   if m["user_id"] == uid and m["vendor_id"] == vid]
            for k in ids:
                del self.models[k]
            return len(ids)
        if s == "delete from mem.llm_vendor where user_id=%s and id=%s":
            uid, vid = params
            v = self.vendors.get(vid)
            if v and v["user_id"] == uid:
                del self.vendors[vid]
                return 1
            return 0
        raise AssertionError(f"unexpected exec: {s}")

    # ── 视图 ──────────────────────────────────────────────────────────────
    def _vendor_row(self, v: dict) -> dict:
        return {
            **v,
            "api_key_legacy": v.get("api_key", ""),
            "is_default": any(m["is_default"] for m in self.models.values()
                              if m["user_id"] == v["user_id"] and m["vendor_id"] == v["id"]),
        }

    def _model_row(self, m: dict) -> dict:
        return dict(m)

    # ── 读 ────────────────────────────────────────────────────────────────
    def one(self, sql, params=()):
        s = " ".join(str(sql).split()).lower()
        self.calls.append((s, tuple(params)))
        if "from mem.llm_vendor v where v.user_id=%s and v.id=%s" in s:
            uid, vid = params
            v = self.vendors.get(vid)
            if not v or v["user_id"] != uid:
                return None
            return self._vendor_row(v)
        if "select id from mem.llm_vendor where user_id=%s and id=%s" in s:
            uid, vid = params
            v = self.vendors.get(vid)
            return {"id": vid} if v and v["user_id"] == uid else None
        if "select id from mem.llm_model where user_id=%s and id=%s" in s:
            uid, mid = params
            m = self.models.get(mid)
            return {"id": mid} if m and m["user_id"] == uid else None
        if "from mem.llm_model where user_id=%s and id=%s" in s:
            uid, mid = params
            m = self.models.get(mid)
            return self._model_row(m) if m and m["user_id"] == uid else None
        if "select id from mem.llm_model where user_id=%s and vendor_id=%s and model_id=%s" in s:
            uid, vid, model = params
            for m in self.models.values():
                if m["user_id"] == uid and m["vendor_id"] == vid and m["model_id"] == model:
                    return {"id": m["id"]}
            return None
        if "and (model_id=%s or id=%s) limit 1" in s:
            uid, vid, a, b = params
            for m in self.models.values():
                if m["user_id"] == uid and m["vendor_id"] == vid and (
                        m["model_id"] == a or m["id"] == b):
                    return {"id": m["id"]}
            return None
        if "and enabled order by is_free desc" in s:
            uid, vid = params
            rows = [m for m in self.models.values()
                    if m["user_id"] == uid and m["vendor_id"] == vid and m["enabled"]]
            rows.sort(key=lambda m: m["model_id"])
            return {"id": rows[0]["id"]} if rows else None
        if "select model_id from mem.llm_model where user_id=%s and vendor_id=%s and (id=%s or model_id=%s)" in s:
            uid, vid, a, b = params
            for m in self.models.values():
                if m["user_id"] == uid and m["vendor_id"] == vid and (
                        m["id"] == a or m["model_id"] == b):
                    return {"model_id": m["model_id"]}
            return None
        raise AssertionError(f"unexpected one: {s}")

    def rows(self, sql, params=()):
        s = " ".join(str(sql).split()).lower()
        self.calls.append((s, tuple(params)))
        if "from mem.llm_vendor v where v.user_id=%s order by" in s:
            uid = params[0]
            vs = [self._vendor_row(v) for v in self.vendors.values() if v["user_id"] == uid]
            vs.sort(key=lambda v: v["id"])
            return vs
        if "select model_id from mem.llm_model where user_id=%s and vendor_id=%s" in s:
            uid, vid = params
            return [{"model_id": m["model_id"]} for m in self.models.values()
                    if m["user_id"] == uid and m["vendor_id"] == vid]
        if s.startswith("select id, is_default, enabled from mem.llm_model where user_id=%s and vendor_id=%s"):
            uid, vid = params
            return [{"id": m["id"], "is_default": m["is_default"], "enabled": m.get("enabled", True)}
                    for m in self.models.values()
                    if m["user_id"] == uid and m["vendor_id"] == vid]
        if "from mem.llm_model where user_id=%s and vendor_id=%s order by" in s:
            uid, vid = params
            ms = [self._model_row(m) for m in self.models.values()
                  if m["user_id"] == uid and m["vendor_id"] == vid]
            ms.sort(key=lambda m: (not m["is_default"], m["model_id"]))
            return ms
        if "from mem.llm_model where user_id=%s order by" in s:
            uid = params[0]
            ms = [self._model_row(m) for m in self.models.values() if m["user_id"] == uid]
            ms.sort(key=lambda m: (not m["is_default"], m["model_id"]))
            return ms
        raise AssertionError(f"unexpected rows: {s}")


@pytest.fixture
def store(monkeypatch):
    db = FakeStore()
    monkeypatch.setattr(ai_models, "_exec", db.exec)
    monkeypatch.setattr(ai_models, "_one", db.one)
    monkeypatch.setattr(ai_models, "_rows", db.rows)
    monkeypatch.setattr(ai_models, "_schema_ready", True)
    return db


# ── vendor 新增：密钥只加密入库、响应只回 masked ───────────────────────────

def test_vendor_create_encrypts_key_and_never_returns_plaintext(store, caplog):
    secret = "sk-supersecret-1234"
    with caplog.at_level("INFO"):
        res = ai_models.create_vendor("owner", {
            "name": "测试供应商", "base_url": "https://api.example.com/v1/",
            "api_key": secret, "protocol": "openai",
        })
    assert res["ok"] is True
    v = res["vendor"]
    assert v["name"] == "测试供应商"
    assert v["base_url"] == "https://api.example.com/v1"      # 末尾斜杠收敛
    assert v["has_key"] is True
    assert v["key_masked"] == "sk-****1234"
    assert v["key_masked"] != secret
    assert v["protocol"] == "openai"
    assert "api_key" not in v and "api_key_enc" not in v and "api_key_legacy" not in v
    assert secret not in json.dumps(res, ensure_ascii=False, default=str)

    row = store.vendors[v["id"]]
    assert row["api_key"] == ""                                 # 明文列恒空
    assert row["api_key_enc"].startswith("enc:v1:")
    assert secret not in row["api_key_enc"]
    from app import apikey_crypto
    assert apikey_crypto.decrypt(row["api_key_enc"]) == secret

    # 列表同样不回显明文
    listed = ai_models.list_vendors("owner")
    assert listed["ok"] and len(listed["items"]) == 1
    assert secret not in json.dumps(listed, ensure_ascii=False, default=str)
    assert listed["items"][0]["key_masked"] == "sk-****1234"
    assert secret not in (caplog.text or "")                    # 日志不落明文


# ── model CRUD + 默认模型唯一 ───────────────────────────────────────────────

def test_model_create_list_and_default_exclusive(store):
    v1 = ai_models.create_vendor("owner", {
        "name": "V1", "base_url": "https://v1.example.com", "api_key": "sk-aaaaaaaa-1111",
    })["vendor"]
    m1 = ai_models.create_model("owner", {
        "vendor_id": v1["id"], "model": "deepseek-chat", "label": "DS Chat",
        "max_tokens": 2048, "is_default": True,
    })["model"]
    assert m1["vendor_id"] == v1["id"] and m1["name"] == "DS Chat"
    assert m1["model"] == "deepseek-chat" and m1["max_tokens"] == 2048
    assert m1["is_default"] is True and m1["enabled"] is True

    m2 = ai_models.create_model("owner", {
        "vendor_id": v1["id"], "model": "deepseek-reasoner",
    })["model"]
    assert m2["label"] == "deepseek-reasoner"
    assert m2["is_default"] is False

    listed = ai_models.list_models("owner", v1["id"])
    assert listed["ok"] and len(listed["items"]) == 2
    assert next(x for x in listed["items"] if x["id"] == m1["id"])["is_default"] is True

    # 设默认：旧的默认被清掉，新的唯一
    out = ai_models.set_model_default("owner", m2["id"])
    assert out["ok"] and out["model"]["is_default"] is True
    assert store.models[m1["id"]]["is_default"] is False
    assert ai_models.list_vendors("owner")["items"][0]["is_default"] is True

    # 再建供应商，设供应商默认（省略 model → 取其启用模型）
    v2 = ai_models.create_vendor("owner", {
        "name": "V2", "base_url": "http://127.0.0.1:9000", "api_key": "",
    })["vendor"]
    assert v2["has_key"] is False and v2["key_masked"] == ""
    m3 = ai_models.create_model("owner", {
        "vendor_id": v2["id"], "model": "local-llm",
    })["model"]
    vd = ai_models.set_vendor_default("owner", v2["id"])
    assert vd["ok"] and vd["vendor"]["id"] == v2["id"] and vd["vendor"]["is_default"] is True
    assert store.models[m3["id"]]["is_default"] is True
    assert store.models[m2["id"]]["is_default"] is False
    assert store.models[m1["id"]]["is_default"] is False

    # 指定供应商 + 模型名设默认
    vd2 = ai_models.set_vendor_default("owner", v1["id"], "deepseek-chat")
    assert vd2["ok"] and store.models[m1["id"]]["is_default"] is True
    assert store.models[m3["id"]]["is_default"] is False


def test_validation_errors(store):
    with pytest.raises(ValueError, match="name 必填"):
        ai_models.create_vendor("owner", {"base_url": "https://x"})
    with pytest.raises(ValueError, match="base_url 必填"):
        ai_models.create_vendor("owner", {"name": "x"})
    with pytest.raises(ValueError, match="http"):
        ai_models.create_vendor("owner", {"name": "x", "base_url": "ftp://x"})
    with pytest.raises(ValueError, match="供应商不存在"):
        ai_models.create_model("owner", {"vendor_id": "vend-ghost", "model": "m"})
    v = ai_models.create_vendor("owner", {"name": "V", "base_url": "https://v"})["vendor"]
    with pytest.raises(ValueError, match="model 必填"):
        ai_models.create_model("owner", {"vendor_id": v["id"]})
    ai_models.create_model("owner", {"vendor_id": v["id"], "model": "m"})
    with pytest.raises(ValueError, match="已存在同名模型"):
        ai_models.create_model("owner", {"vendor_id": v["id"], "model": "m"})
    with pytest.raises(ValueError, match="模型不存在"):
        ai_models.set_model_default("owner", "mdl-ghost")
    with pytest.raises(ValueError, match="模型不存在"):
        ai_models.probe_model("owner", "mdl-ghost")


# ── 连通性测试：可达 / 不可达 & 不回显 key ─────────────────────────────────

def test_probe_vendor_and_model_reachable_and_unreachable(store, monkeypatch, caplog):
    secret = "sk-abcdefgh-9999"
    v = ai_models.create_vendor("owner", {
        "name": "ProbeV", "base_url": "https://probe.example.com/v1", "api_key": secret,
    })["vendor"]
    captured: list[dict] = []

    def fake_http(url, headers, method="GET", body=None, timeout=12.0):
        captured.append({"url": url, "headers": headers, "method": method, "body": body})
        if url.endswith("/models"):
            return {"data": [{"id": "deepseek-chat"}, {"id": "deepseek-reasoner"}]}
        return {"choices": [{"message": {"content": "pong"}}]}

    monkeypatch.setattr(ai_models, "_probe_http", fake_http)
    res = ai_models.probe_vendor("owner", v["id"])
    assert res["ok"] is True and res["reachable"] is True
    assert res["models"] == ["deepseek-chat", "deepseek-reasoner"]
    assert isinstance(res["latency_ms"], int) and res["latency_ms"] >= 0
    assert captured[0]["url"] == "https://probe.example.com/v1/models"
    assert captured[0]["headers"]["Authorization"] == f"Bearer {secret}"
    assert secret not in json.dumps(res, ensure_ascii=False)

    m = ai_models.create_model("owner", {
        "vendor_id": v["id"], "model": "deepseek-chat",
    })["model"]
    res2 = ai_models.probe_model("owner", m["id"])
    assert res2["reachable"] is True and res2["model"] == "deepseek-chat"
    assert captured[-1]["url"].endswith("/chat/completions")
    assert captured[-1]["method"] == "POST"
    assert captured[-1]["body"]["model"] == "deepseek-chat"
    assert secret not in json.dumps(res2, ensure_ascii=False)

    # 不可达：仍返回结构化结果 + 可读 error，密钥被脱敏
    def boom(url, headers, method="GET", body=None, timeout=12.0):
        raise URLError(f"connection refused key={secret}")

    monkeypatch.setattr(ai_models, "_probe_http", boom)
    with caplog.at_level("INFO"):
        bad = ai_models.probe_vendor("owner", v["id"])
    assert bad["ok"] is True and bad["reachable"] is False
    assert "error" in bad and bad["error"]
    assert secret not in json.dumps(bad, ensure_ascii=False)
    assert secret not in (caplog.text or "")
    assert "****" in bad["error"]


# ── 路由装配与状态码 ────────────────────────────────────────────────────────

class _FakeReq:
    def __init__(self, body=None, path_params=None, query_params=None, user="owner"):
        self.state = type("S", (), {"user": user})()
        self.path_params = path_params or {}
        self.query_params = query_params or {}
        self.headers = {}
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


def test_routes_registered_and_error_status(store, monkeypatch):
    mcp = _FakeMCP()
    ai_models.register_ai_models(mcp)
    registered = {p for p, _m in mcp.routes}
    for p in ("/console/api/ai/vendors", "/console/api/ai/vendors/{id}/test",
              "/console/api/ai/vendors/{id}/default", "/console/api/ai/models",
              "/console/api/ai/models/{id}/default", "/console/api/ai/models/{id}/test"):
        assert p in registered
    assert ("/console/api/ai/vendors", "GET") in mcp.routes
    assert ("/console/api/ai/vendors", "POST") in mcp.routes
    assert ("/console/api/ai/models", "GET") in mcp.routes
    assert ("/console/api/ai/models", "POST") in mcp.routes

    async def call(fn, req):
        return await fn(req)

    # 缺参 → 400 可读错误
    bad = asyncio.run(call(mcp.routes[("/console/api/ai/vendors", "POST")],
                           _FakeReq(body={"name": "x"})))
    assert bad.status_code == 400 and b'"ok":false' in bad.body

    # 列表 → 200
    ok = asyncio.run(call(mcp.routes[("/console/api/ai/vendors", "GET")],
                          _FakeReq(body={})))
    assert ok.status_code == 200 and b'"items"' in ok.body

    # 不存在 → 404
    nf = asyncio.run(call(mcp.routes[("/console/api/ai/models/{id}/default", "POST")],
                          _FakeReq(body={}, path_params={"id": "mdl-ghost"})))
    assert nf.status_code == 404 and b'"ok":false' in nf.body

    # 连通性测试路由 → 200 reachable=false 也有 error 文案
    v = ai_models.create_vendor("owner", {"name": "V", "base_url": "https://v"})["vendor"]
    monkeypatch.setattr(ai_models, "_probe_http",
                        lambda *a, **k: (_ for _ in ()).throw(OSError("down")))
    tr = asyncio.run(call(mcp.routes[("/console/api/ai/vendors/{id}/test", "POST")],
                          _FakeReq(body={}, path_params={"id": v["id"]})))
    assert tr.status_code == 200
    payload = json.loads(tr.body)
    assert payload["ok"] and payload["reachable"] is False and payload["error"]


# ── N12：供应商模型发现 POST /console/api/ai/vendors/{id}/discover ──────────

def test_n12_discover_parse_dedupe_limit_truncate_preview_no_write(store, monkeypatch, caplog):
    secret = "sk-discover-secret-7788"
    v = ai_models.create_vendor("owner", {
        "name": "DiscoverV", "base_url": "https://disc.example.com/v1/", "api_key": secret,
    })["vendor"]
    long_id = "L" * 250
    items = [{"id": long_id, "owned_by": "acme"},
             {"id": "dup-model"}, {"id": "DUP-MODEL"}, "str-model", 123, {"id": "  "}]
    items += [{"id": f"model-{i:03d}"} for i in range(260)]
    captured: list[dict] = []

    def fake_http(url, headers, method="GET", body=None, timeout=12.0):
        captured.append({"url": url, "headers": headers, "method": method,
                         "body": body, "timeout": timeout})
        return {"object": "list", "data": items}

    monkeypatch.setattr(ai_models, "_probe_http", fake_http)
    with caplog.at_level("INFO"):
        res = ai_models.discover_vendor("owner", v["id"])
    assert res["ok"] is True and res["reachable"] is True and res["apply"] is False
    assert res["count"] == len(res["models"]) == ai_models.DISCOVER_MAX_MODELS == 200
    ids = [m["id"] for m in res["models"]]
    assert len({x.lower() for x in ids}) == 200                 # 去重（不区分大小写）
    assert ids[0] == "L" * 200 and len(ids[0]) == 200           # id 截断 ≤200
    assert res["models"][0]["owned_by"] == "acme"
    assert "str-model" in ids and "123" not in ids
    assert all("dup-model" in ids for _ in [0]) and sum(
        1 for x in ids if x.lower() == "dup-model") == 1
    assert isinstance(res["latency_ms"], int) and res["latency_ms"] >= 0
    assert captured[0]["url"] == "https://disc.example.com/v1/models"
    assert captured[0]["method"] == "GET"
    assert captured[0]["headers"]["Authorization"] == f"Bearer {secret}"
    assert 0 < captured[0]["timeout"] <= 8.0
    # preview 不写库
    assert store.models == {}
    assert not any("insert into mem.llm_model" in s for s, _p in store.calls)
    assert secret not in json.dumps(res, ensure_ascii=False)
    assert secret not in (caplog.text or "")
    # 失败/预览日志均不落 key


def test_n12_discover_errors_redacted_404_and_no_key(store, monkeypatch, caplog):
    with pytest.raises(ValueError, match="供应商不存在"):
        ai_models.discover_vendor("owner", "vend-ghost")
    with pytest.raises(ValueError, match="供应商不存在"):
        ai_models.discover_vendor("someone-else", "vend-ghost")

    secret = "sk-err-secret-5566"
    v = ai_models.create_vendor("owner", {
        "name": "ErrV", "base_url": "https://err.example.com/v1", "api_key": secret,
    })["vendor"]

    def boom(url, headers, method="GET", body=None, timeout=12.0):
        raise URLError(f"connection refused key={secret} / Bearer {secret}")

    monkeypatch.setattr(ai_models, "_probe_http", boom)
    with caplog.at_level("INFO"):
        bad = ai_models.discover_vendor("owner", v["id"])
    assert bad["ok"] is True and bad["reachable"] is False
    assert isinstance(bad["latency_ms"], int) and bad["error"]
    assert secret not in json.dumps(bad, ensure_ascii=False)
    assert secret not in (caplog.text or "")
    assert "****" in bad["error"]
    assert "models" not in bad and "apply" not in bad

    # 200 但响应不是 OpenAI models 格式 → reachable=false + 可读错误
    monkeypatch.setattr(ai_models, "_probe_http",
                        lambda *a, **k: {"foo": "bar"})
    bad2 = ai_models.discover_vendor("owner", v["id"])
    assert bad2["ok"] is True and bad2["reachable"] is False
    assert "OpenAI models" in bad2["error"]
    assert secret not in json.dumps(bad2, ensure_ascii=False)

    # 兼容直接 list 响应
    monkeypatch.setattr(ai_models, "_probe_http",
                        lambda *a, **k: [{"id": "m1"}, "m2"])
    ok = ai_models.discover_vendor("owner", v["id"])
    assert ok["reachable"] is True and [m["id"] for m in ok["models"]] == ["m1", "m2"]

    # 无 key 的 vendor：不崩、不伪造 Authorization 头，错误可读
    v2 = ai_models.create_vendor("owner", {
        "name": "NoKeyV", "base_url": "http://127.0.0.1:9000/v1",
    })["vendor"]
    seen_hdr: list[dict] = []

    def boom2(url, headers, method="GET", body=None, timeout=12.0):
        seen_hdr.append(headers)
        raise URLError("authorization required")

    monkeypatch.setattr(ai_models, "_probe_http", boom2)
    bad3 = ai_models.discover_vendor("owner", v2["id"])
    assert bad3["ok"] is True and bad3["reachable"] is False and "authorization" in bad3["error"]
    assert "Authorization" not in seen_hdr[0] and "x-api-key" not in seen_hdr[0]


def test_n12_discover_apply_adds_up_to_50_case_insensitive_and_idempotent(store, monkeypatch):
    v = ai_models.create_vendor("owner", {
        "name": "ApplyV", "base_url": "https://apply.example.com/v1", "api_key": "sk-apply-1234",
    })["vendor"]
    existing_default = ai_models.create_model("owner", {
        "vendor_id": v["id"], "model": "deepseek-chat", "label": "DeepSeek 对话",
        "max_tokens": 4096, "is_default": True,
    })["model"]
    existing_other = ai_models.create_model("owner", {
        "vendor_id": v["id"], "model": "MyModel", "label": "My",
        "max_tokens": 1024, "is_default": False,
    })["model"]
    before_default = copy.deepcopy(store.models[existing_default["id"]])
    before_other = copy.deepcopy(store.models[existing_other["id"]])

    # 50 条发现：含已有（大小写变体 mymodel，按 vendor+model 去空格不区分大小写跳过）+ 48 条新
    discovered = ["deepseek-chat", "mymodel"] + [f"new-{i:03d}" for i in range(48)]
    monkeypatch.setattr(ai_models, "_probe_http",
                        lambda *a, **k: {"data": [{"id": x, "owned_by": "up"} for x in discovered]})
    res = ai_models.discover_vendor("owner", v["id"], apply=True)
    assert res["ok"] is True and res["reachable"] is True and res["apply"] is True
    assert res["discovered"] == 50 and res["added"] == 48 and res["skipped"] == 2
    assert len(res["added_models"]) == 48
    assert all(x["id"].startswith("mdl-") and x["model"].startswith("new-")
               for x in res["added_models"])
    assert len(store.models) == 50
    new_rows = [m for m in store.models.values()
                if m["id"] not in (existing_default["id"], existing_other["id"])]
    assert len(new_rows) == 48
    for m in new_rows:
        assert m["vendor_id"] == v["id"] and m["model_id"].startswith("new-")
        assert m["label"] == m["model_id"]
        assert m["is_default"] is False and m["enabled"] is True
        assert int(m["max_output"] or 0) == 0
    # 已有模型/默认模型不被改动
    assert store.models[existing_default["id"]] == before_default
    assert store.models[existing_other["id"]] == before_other
    assert store.models[existing_default["id"]]["is_default"] is True
    assert sum(1 for m in store.models.values() if m["is_default"]) == 1
    assert sum(1 for m in store.models.values()
               if str(m["model_id"]).strip().lower() == "mymodel") == 1

    # 幂等：重复 apply 不再新增
    calls_before = len(store.calls)
    res2 = ai_models.discover_vendor("owner", v["id"], apply=True)
    assert res2["added"] == 0 and res2["discovered"] == 50 and res2["skipped"] == 50
    assert res2["added_models"] == []
    assert len(store.models) == 50
    assert not any("insert into mem.llm_model" in s
                   for s, _p in store.calls[calls_before:])

    # 单次 apply 上限 50：60 条新模型 → 首次只加 50，第二次补剩余 10，第三次 0，不重复
    v2 = ai_models.create_vendor("owner", {
        "name": "CapV", "base_url": "https://cap.example.com/v1", "api_key": "sk-cap-1234",
    })["vendor"]
    monkeypatch.setattr(ai_models, "_probe_http", lambda *a, **k: {
        "data": [{"id": f"cap-{i:03d}"} for i in range(60)]})
    c1 = ai_models.discover_vendor("owner", v2["id"], apply=True)
    assert c1["discovered"] == 60 and c1["added"] == 50 and c1["skipped"] == 10
    c2 = ai_models.discover_vendor("owner", v2["id"], apply=True)
    assert c2["added"] == 10 and c2["skipped"] == 50
    c3 = ai_models.discover_vendor("owner", v2["id"], apply=True)
    assert c3["added"] == 0 and c3["skipped"] == 60
    cap_rows = [m for m in store.models.values() if m["vendor_id"] == v2["id"]]
    assert len(cap_rows) == 60 and len({m["model_id"] for m in cap_rows}) == 60


def test_n12_discover_route_registered_404_and_apply_flags(store, monkeypatch):
    mcp = _FakeMCP()
    ai_models.register_ai_models(mcp)
    assert ("/console/api/ai/vendors/{id}/discover", "POST") in mcp.routes
    fn = mcp.routes[("/console/api/ai/vendors/{id}/discover", "POST")]

    async def call(req):
        return await fn(req)

    nf = asyncio.run(call(_FakeReq(body={}, path_params={"id": "vend-ghost"})))
    assert nf.status_code == 404 and b'"ok":false' in nf.body

    v = ai_models.create_vendor("owner", {
        "name": "RouteV", "base_url": "https://route.example.com/v1", "api_key": "sk-route-9999",
    })["vendor"]
    monkeypatch.setattr(ai_models, "_probe_http",
                        lambda *a, **k: {"data": [{"id": "route-model-1"}, {"id": "route-model-2"}]})

    # 非 owner / 不存在 → 404；默认 body 空 → 预览不写库
    nf2 = asyncio.run(call(_FakeReq(body={}, path_params={"id": v["id"]},
                                    user="someone-else")))
    assert nf2.status_code == 404
    prev = asyncio.run(call(_FakeReq(body={}, path_params={"id": v["id"]})))
    assert prev.status_code == 200
    pj = json.loads(prev.body)
    assert pj["ok"] is True and pj["reachable"] is True and pj["apply"] is False
    assert pj["count"] == 2 and store.models == {}

    # query apply=true → 新增
    q = asyncio.run(call(_FakeReq(body={}, path_params={"id": v["id"]},
                                  query_params={"apply": "true"})))
    assert q.status_code == 200
    qj = json.loads(q.body)
    assert qj["added"] == 2 and len(store.models) == 2
    assert "sk-route-9999" not in q.body.decode("utf-8")

    # body apply=1 + 再 apply 幂等 0 新增
    b = asyncio.run(call(_FakeReq(body={"apply": 1}, path_params={"id": v["id"]})))
    assert b.status_code == 200 and json.loads(b.body)["added"] == 0


# ── N14：模型管理编辑/启用禁用/删除（闭环）──────────────────────────────────

def test_n14_vendor_update_keeps_key_rotates_key_and_validation(store, caplog):
    old_secret = "sk-oldsecret-1111"
    new_secret = "sk-newsecret-2222"
    v = ai_models.create_vendor("owner", {
        "name": "旧名", "base_url": "https://old.example.com/v1/", "api_key": old_secret,
        "protocol": "openai",
    })["vendor"]
    old_enc = store.vendors[v["id"]]["api_key_enc"]
    assert old_enc.startswith("enc:v1:")

    # 改 name/base_url，不传 api_key → 保留旧密文与掩码
    with caplog.at_level("INFO"):
        upd = ai_models.update_vendor("owner", v["id"], {
            "name": "新名", "base_url": "https://new.example.com/v1/",
        })
    assert upd["ok"] is True
    uv = upd["vendor"]
    assert uv["name"] == "新名" and uv["base_url"] == "https://new.example.com/v1"
    assert uv["key_masked"] == "sk-****1111" and uv["has_key"] is True
    assert store.vendors[v["id"]]["api_key_enc"] == old_enc      # 旧密文未动
    assert store.vendors[v["id"]]["api_key"] == ""
    assert old_secret not in json.dumps(upd, ensure_ascii=False, default=str)
    assert "api_key_enc" not in uv and "api_key" not in uv

    # api_key 空串/None → 仍保留旧值；protocol 可单独改
    ai_models.update_vendor("owner", v["id"], {"api_key": ""})
    ai_models.update_vendor("owner", v["id"], {"api_key": None, "protocol": "header"})
    assert store.vendors[v["id"]]["api_key_enc"] == old_enc
    assert store.vendors[v["id"]]["protocol"] == "header"

    # 传新 key → 重新加密：密文改变、可解密为新值、掩码更新、明文列清空
    with caplog.at_level("INFO"):
        rot = ai_models.update_vendor("owner", v["id"], {"api_key": new_secret})
    rv = rot["vendor"]
    new_enc = store.vendors[v["id"]]["api_key_enc"]
    assert new_enc.startswith("enc:v1:") and new_enc != old_enc
    assert new_secret not in new_enc and old_secret not in new_enc
    from app import apikey_crypto
    assert apikey_crypto.decrypt(new_enc) == new_secret
    assert apikey_crypto.decrypt(old_enc) == old_secret
    assert rv["key_masked"] == "sk-****2222" and rv["has_key"] is True
    assert store.vendors[v["id"]]["api_key"] == ""
    dumped = json.dumps(rot, ensure_ascii=False, default=str)
    assert new_secret not in dumped and old_secret not in dumped
    assert new_secret not in (caplog.text or "") and old_secret not in (caplog.text or "")
    listed = json.dumps(ai_models.list_vendors("owner"), ensure_ascii=False, default=str)
    assert new_secret not in listed and "sk-****2222" in listed

    # 校验同 create；失败不改库
    with pytest.raises(ValueError, match="name 必填"):
        ai_models.update_vendor("owner", v["id"], {"name": "   "})
    with pytest.raises(ValueError, match="base_url 必填"):
        ai_models.update_vendor("owner", v["id"], {"base_url": " "})
    with pytest.raises(ValueError, match="http"):
        ai_models.update_vendor("owner", v["id"], {"base_url": "ftp://x"})
    assert store.vendors[v["id"]]["name"] == "新名"
    # 404：不存在 / 非本用户
    with pytest.raises(ValueError, match="供应商不存在"):
        ai_models.update_vendor("owner", "vend-ghost", {"name": "x"})
    with pytest.raises(ValueError, match="供应商不存在"):
        ai_models.update_vendor("someone-else", v["id"], {"name": "x"})


def test_n14_model_update_fields_validation_and_default_guard(store):
    v = ai_models.create_vendor("owner", {"name": "V", "base_url": "https://v.example.com"})["vendor"]
    m = ai_models.create_model("owner", {
        "vendor_id": v["id"], "model": "deepseek-chat", "label": "旧标签",
        "max_tokens": 1024, "is_default": False,
    })["model"]
    upd = ai_models.update_model("owner", m["id"], {"label": "新标签", "max_tokens": 4096, "enabled": True})
    um = upd["model"]
    assert um["id"] == m["id"] and um["label"] == "新标签" and um["name"] == "新标签"
    assert um["max_tokens"] == 4096 and um["enabled"] is True
    assert store.models[m["id"]]["label"] == "新标签" and store.models[m["id"]]["max_output"] == 4096
    # 未传字段保持原值
    keep = ai_models.update_model("owner", m["id"], {"max_tokens": 2048})["model"]
    assert keep["label"] == "新标签" and keep["max_tokens"] == 2048 and keep["enabled"] is True

    # name 是 label 别名；label 优先；空 label 回落显示模型名
    ai_models.update_model("owner", m["id"], {"name": "用 name 改"})
    assert ai_models.list_models("owner")["items"][0]["label"] == "用 name 改"
    ai_models.update_model("owner", m["id"], {"label": "用 label", "name": "放弃"})
    assert store.models[m["id"]]["label"] == "用 label"
    ai_models.update_model("owner", m["id"], {"label": ""})
    view = ai_models.list_models("owner", v["id"])["items"][0]
    assert view["label"] == "" and view["name"] == "deepseek-chat"

    # max_tokens 边界：0 与 1e6 合法；越界/非整数/bool 拒绝
    assert ai_models.update_model("owner", m["id"], {"max_tokens": 0})["model"]["max_tokens"] == 0
    assert ai_models.update_model("owner", m["id"], {"max_tokens": 1000000})["model"]["max_tokens"] == 1000000
    for bad in (-1, 1000001, "abc", "12.5", None, True):
        with pytest.raises(ValueError, match="max_tokens"):
            ai_models.update_model("owner", m["id"], {"max_tokens": bad})
    assert store.models[m["id"]]["max_output"] == 1000000

    # enabled 接受 bool/0/1/"true"/"false"；非法可读 400
    assert ai_models.update_model("owner", m["id"], {"enabled": False})["model"]["enabled"] is False
    assert ai_models.update_model("owner", m["id"], {"enabled": 0})["model"]["enabled"] is False
    assert ai_models.update_model("owner", m["id"], {"enabled": "true"})["model"]["enabled"] is True
    with pytest.raises(ValueError, match="enabled 必须是布尔值"):
        ai_models.update_model("owner", m["id"], {"enabled": "maybe"})

    # 默认模型禁止禁用（update 与 disable 便利接口同样拒绝）→ 400「先切换默认模型」
    ai_models.set_model_default("owner", m["id"])
    with pytest.raises(ValueError, match="先切换默认模型"):
        ai_models.update_model("owner", m["id"], {"enabled": False})
    with pytest.raises(ValueError, match="先切换默认模型"):
        ai_models.set_model_enabled("owner", m["id"], False)
    assert store.models[m["id"]]["enabled"] is True and store.models[m["id"]]["is_default"] is True

    # 404：不存在 / 非本用户
    with pytest.raises(ValueError, match="模型不存在"):
        ai_models.update_model("owner", "mdl-ghost", {"label": "x"})
    with pytest.raises(ValueError, match="模型不存在"):
        ai_models.update_model("someone-else", m["id"], {"label": "x"})


def test_n14_model_enable_disable_and_edit_routes_status(store):
    mcp = _FakeMCP()
    ai_models.register_ai_models(mcp)
    for path, method in (
        ("/console/api/ai/vendors/{id}", "PUT"),
        ("/console/api/ai/vendors/{id}", "PATCH"),
        ("/console/api/ai/vendors/{id}", "DELETE"),
        ("/console/api/ai/models/{id}", "PUT"),
        ("/console/api/ai/models/{id}", "PATCH"),
        ("/console/api/ai/models/{id}", "DELETE"),
        ("/console/api/ai/models/{id}/enable", "POST"),
        ("/console/api/ai/models/{id}/disable", "POST"),
    ):
        assert (path, method) in mcp.routes

    async def call(fn, req):
        return await fn(req)

    v = ai_models.create_vendor("owner", {
        "name": "RV", "base_url": "https://rv.example.com", "api_key": "sk-route-1234",
    })["vendor"]
    m = ai_models.create_model("owner", {
        "vendor_id": v["id"], "model": "rv-1", "label": "RV1", "max_tokens": 100,
    })["model"]

    putv = asyncio.run(call(mcp.routes[("/console/api/ai/vendors/{id}", "PUT")],
                            _FakeReq(body={"name": "RV2"}, path_params={"id": v["id"]})))
    assert putv.status_code == 200
    pj = json.loads(putv.body)
    assert pj["ok"] is True and pj["vendor"]["name"] == "RV2"
    assert pj["vendor"]["key_masked"] == "sk-****1234"
    assert "sk-route-1234" not in putv.body.decode("utf-8")
    patchv = asyncio.run(call(mcp.routes[("/console/api/ai/vendors/{id}", "PATCH")],
                              _FakeReq(body={"base_url": "bad-url"}, path_params={"id": v["id"]})))
    assert patchv.status_code == 400 and json.loads(patchv.body)["ok"] is False
    nfv = asyncio.run(call(mcp.routes[("/console/api/ai/vendors/{id}", "PUT")],
                           _FakeReq(body={"name": "x"}, path_params={"id": "vend-ghost"})))
    assert nfv.status_code == 404

    putm = asyncio.run(call(mcp.routes[("/console/api/ai/models/{id}", "PUT")],
                            _FakeReq(body={"label": "改", "max_tokens": 2048},
                                     path_params={"id": m["id"]})))
    assert putm.status_code == 200 and json.loads(putm.body)["model"]["max_tokens"] == 2048
    assert json.loads(putm.body)["model"]["label"] == "改"
    badm = asyncio.run(call(mcp.routes[("/console/api/ai/models/{id}", "PATCH")],
                            _FakeReq(body={"max_tokens": 2000000}, path_params={"id": m["id"]})))
    assert badm.status_code == 400
    nfm = asyncio.run(call(mcp.routes[("/console/api/ai/models/{id}", "PUT")],
                           _FakeReq(body={"label": "x"}, path_params={"id": "mdl-ghost"})))
    assert nfm.status_code == 404

    # enable/disable 便利接口：普通模型可停可启且幂等
    d1 = asyncio.run(call(mcp.routes[("/console/api/ai/models/{id}/disable", "POST")],
                          _FakeReq(body={}, path_params={"id": m["id"]})))
    assert d1.status_code == 200 and json.loads(d1.body)["model"]["enabled"] is False
    d2 = asyncio.run(call(mcp.routes[("/console/api/ai/models/{id}/disable", "POST")],
                          _FakeReq(body={}, path_params={"id": m["id"]})))
    assert d2.status_code == 200 and json.loads(d2.body)["model"]["enabled"] is False
    e1 = asyncio.run(call(mcp.routes[("/console/api/ai/models/{id}/enable", "POST")],
                          _FakeReq(body={}, path_params={"id": m["id"]})))
    assert e1.status_code == 200 and json.loads(e1.body)["model"]["enabled"] is True
    dn = asyncio.run(call(mcp.routes[("/console/api/ai/models/{id}/disable", "POST")],
                          _FakeReq(body={}, path_params={"id": "mdl-ghost"})))
    assert dn.status_code == 404

    # 默认模型禁用 → 400 可读；非本用户 → 404
    ai_models.set_model_default("owner", m["id"])
    dd = asyncio.run(call(mcp.routes[("/console/api/ai/models/{id}/disable", "POST")],
                          _FakeReq(body={}, path_params={"id": m["id"]})))
    assert dd.status_code == 400 and "先切换默认模型" in json.loads(dd.body)["error"]
    other = asyncio.run(call(mcp.routes[("/console/api/ai/models/{id}", "PUT")],
                             _FakeReq(body={"label": "x"}, path_params={"id": m["id"]},
                                      user="someone-else")))
    assert other.status_code == 404


def test_n14_model_delete_default_guard_and_regular_delete(store):
    v = ai_models.create_vendor("owner", {"name": "DV", "base_url": "https://dv.example.com"})["vendor"]
    m1 = ai_models.create_model("owner", {
        "vendor_id": v["id"], "model": "dv-1", "is_default": True,
    })["model"]
    m2 = ai_models.create_model("owner", {"vendor_id": v["id"], "model": "dv-2"})["model"]
    m3 = ai_models.create_model("owner", {"vendor_id": v["id"], "model": "dv-3"})["model"]

    # 默认模型拒删，数据不动
    with pytest.raises(ValueError, match="先切换默认模型"):
        ai_models.delete_model("owner", m1["id"])
    assert m1["id"] in store.models

    # 普通模型物理删行；其它模型保留；二次删除/非本用户 404
    res = ai_models.delete_model("owner", m2["id"])
    assert res["ok"] is True and res["deleted"] is True and res["id"] == m2["id"]
    assert m2["id"] not in store.models and m1["id"] in store.models and m3["id"] in store.models
    with pytest.raises(ValueError, match="模型不存在"):
        ai_models.delete_model("owner", m2["id"])
    with pytest.raises(ValueError, match="模型不存在"):
        ai_models.delete_model("someone-else", m1["id"])
    assert m1["id"] in store.models

    # 切换默认到 m3 后可删旧默认 m1；m3 成为新默认后不可删
    ai_models.set_model_default("owner", m3["id"])
    ai_models.delete_model("owner", m1["id"])
    assert m1["id"] not in store.models
    with pytest.raises(ValueError, match="先切换默认模型"):
        ai_models.delete_model("owner", m3["id"])
    assert [x["id"] for x in ai_models.list_models("owner")["items"]] == [m3["id"]]


def test_n14_vendor_delete_conflict_force_cascade_and_default_guard(store):
    v = ai_models.create_vendor("owner", {
        "name": "FV", "base_url": "https://fv.example.com", "api_key": "sk-fv-1234",
    })["vendor"]
    m1 = ai_models.create_model("owner", {"vendor_id": v["id"], "model": "fv-1"})["model"]
    m2 = ai_models.create_model("owner", {"vendor_id": v["id"], "model": "fv-2"})["model"]

    # 有模型默认 409（ConflictError 仍是 ValueError 子类）
    with pytest.raises(ai_models.ConflictError, match="还有 2 个模型"):
        ai_models.delete_vendor("owner", v["id"])
    with pytest.raises(ValueError, match="force=true"):
        ai_models.delete_vendor("owner", v["id"], force=False)
    assert v["id"] in store.vendors and len(store.models) == 2

    # force 级联：删模型 + vendor；不触碰会话表
    calls_before = len(store.calls)
    res = ai_models.delete_vendor("owner", v["id"], force=True)
    assert res["ok"] is True and res["deleted"] is True and res["deleted_models"] == 2
    assert v["id"] not in store.vendors and store.models == {}
    touched = " ".join(s for s, _p in store.calls[calls_before:])
    assert "ai_chat_session" not in touched and "ai_chat_message" not in touched
    # 重复删除：404（无软删/非幂等 200）
    with pytest.raises(ValueError, match="供应商不存在"):
        ai_models.delete_vendor("owner", v["id"], force=True)
    with pytest.raises(ValueError, match="供应商不存在"):
        ai_models.delete_vendor("owner", v["id"])

    # 默认模型保护：含默认模型的 vendor 即使 force 也拒绝（400 口径），不删任何数据
    v2 = ai_models.create_vendor("owner", {"name": "FV2", "base_url": "https://fv2.example.com"})["vendor"]
    dm = ai_models.create_model("owner", {
        "vendor_id": v2["id"], "model": "fv2-1", "is_default": True,
    })["model"]
    nm = ai_models.create_model("owner", {"vendor_id": v2["id"], "model": "fv2-2"})["model"]
    with pytest.raises(ValueError, match="先切换默认模型"):
        ai_models.delete_vendor("owner", v2["id"], force=True)
    assert v2["id"] in store.vendors and dm["id"] in store.models and nm["id"] in store.models
    with pytest.raises(ai_models.ConflictError):
        ai_models.delete_vendor("owner", v2["id"])

    # 无模型 vendor 直接删（不需要 force）
    v3 = ai_models.create_vendor("owner", {"name": "FV3", "base_url": "https://fv3.example.com"})["vendor"]
    r3 = ai_models.delete_vendor("owner", v3["id"])
    assert r3["ok"] is True and r3["deleted_models"] == 0 and v3["id"] not in store.vendors

    # 非本用户 / 不存在 → 404
    with pytest.raises(ValueError, match="供应商不存在"):
        ai_models.delete_vendor("owner", "vend-ghost")
    with pytest.raises(ValueError, match="供应商不存在"):
        ai_models.delete_vendor("someone-else", v2["id"], force=True)


def test_n14_delete_routes_status_409_400_200_and_401(store, monkeypatch):
    from starlette.applications import Starlette
    from starlette.routing import Route
    from starlette.testclient import TestClient
    from app import console_auth
    from app.console_auth import ConsoleAuthMiddleware

    mcp = _FakeMCP()
    ai_models.register_ai_models(mcp)

    async def call(fn, req):
        return await fn(req)

    # 无模型 vendor：DELETE 200
    v0 = ai_models.create_vendor("owner", {"name": "E0", "base_url": "https://e0.example.com"})["vendor"]
    r200 = asyncio.run(call(mcp.routes[("/console/api/ai/vendors/{id}", "DELETE")],
                            _FakeReq(body=None, path_params={"id": v0["id"]})))
    assert r200.status_code == 200
    dj = json.loads(r200.body)
    assert dj["ok"] is True and dj["deleted"] is True and dj["deleted_models"] == 0

    # 有模型：默认 409；?force=true 但含默认模型 → 400；切换默认可 force → 200
    v1 = ai_models.create_vendor("owner", {"name": "E1", "base_url": "https://e1.example.com"})["vendor"]
    m1 = ai_models.create_model("owner", {
        "vendor_id": v1["id"], "model": "e1-1", "is_default": True,
    })["model"]
    m2 = ai_models.create_model("owner", {"vendor_id": v1["id"], "model": "e1-2"})["model"]

    r409 = asyncio.run(call(mcp.routes[("/console/api/ai/vendors/{id}", "DELETE")],
                            _FakeReq(body=None, path_params={"id": v1["id"]})))
    assert r409.status_code == 409
    e409 = json.loads(r409.body)
    assert e409["ok"] is False and "2 个模型" in e409["error"]
    assert v1["id"] in store.vendors

    r400 = asyncio.run(call(mcp.routes[("/console/api/ai/vendors/{id}", "DELETE")],
                            _FakeReq(body=None, path_params={"id": v1["id"]},
                                     query_params={"force": "true"})))
    assert r400.status_code == 400 and "先切换默认模型" in json.loads(r400.body)["error"]
    assert v1["id"] in store.vendors

    v_other = ai_models.create_vendor("owner", {"name": "Keep", "base_url": "https://keep.example.com"})["vendor"]
    mk = ai_models.create_model("owner", {"vendor_id": v_other["id"], "model": "keep-1"})["model"]
    ai_models.set_model_default("owner", mk["id"])
    rforce = asyncio.run(call(mcp.routes[("/console/api/ai/vendors/{id}", "DELETE")],
                              _FakeReq(body=None, path_params={"id": v1["id"]},
                                       query_params={"force": "1"})))
    assert rforce.status_code == 200
    fj = json.loads(rforce.body)
    assert fj["deleted_models"] == 2 and v1["id"] not in store.vendors
    assert m1["id"] not in store.models and m2["id"] not in store.models
    assert v_other["id"] in store.vendors and mk["id"] in store.models

    # 模型删除路由：默认 400 / 普通 200 / 二次 404
    rmd = asyncio.run(call(mcp.routes[("/console/api/ai/models/{id}", "DELETE")],
                           _FakeReq(body=None, path_params={"id": mk["id"]})))
    assert rmd.status_code == 400 and "先切换默认模型" in json.loads(rmd.body)["error"]
    m_plain = ai_models.create_model("owner", {"vendor_id": v_other["id"], "model": "keep-2"})["model"]
    rmp = asyncio.run(call(mcp.routes[("/console/api/ai/models/{id}", "DELETE")],
                           _FakeReq(body=None, path_params={"id": m_plain["id"]})))
    assert rmp.status_code == 200 and json.loads(rmp.body)["deleted"] is True
    rmn = asyncio.run(call(mcp.routes[("/console/api/ai/models/{id}", "DELETE")],
                           _FakeReq(body=None, path_params={"id": m_plain["id"]})))
    assert rmn.status_code == 404

    # 401：真实 ConsoleAuthMiddleware 无凭据拒绝，x-api-key 放行（不打印 key）
    monkeypatch.setattr(console_auth, "auth_configured", lambda: True)
    monkeypatch.setattr(console_auth, "session_from_request", lambda r: None)
    monkeypatch.setattr(console_auth, "token_ok", lambda r: False)
    monkeypatch.setattr(console_auth, "api_key_owner", lambda r: False)
    monkeypatch.setattr(console_auth, "audit", lambda **kw: None)
    v401 = ai_models.create_vendor("owner", {"name": "E401", "base_url": "https://e401.example.com"})["vendor"]
    app = Starlette(routes=[
        Route("/console/api/ai/vendors/{id}",
              mcp.routes[("/console/api/ai/vendors/{id}", "DELETE")], methods=["DELETE"]),
        Route("/console/api/ai/models/{id}",
              mcp.routes[("/console/api/ai/models/{id}", "PUT")], methods=["PUT"]),
    ])
    app.add_middleware(ConsoleAuthMiddleware)
    with TestClient(app) as c:
        denied = c.delete(f"/console/api/ai/vendors/{v401['id']}")
        assert denied.status_code == 401 and denied.json()["ok"] is False
        assert v401["id"] in store.vendors
        monkeypatch.setattr(console_auth, "api_key_owner", lambda r: True)
        allowed = c.request("DELETE", f"/console/api/ai/vendors/{v401['id']}",
                            headers={"x-api-key": "owner-key"})
        assert allowed.status_code == 200 and allowed.json()["ok"] is True
