"""模型路由 / 自然语言模型选择 / 失败降级 离线测试（app/model_router.py）。"""
from __future__ import annotations

import io
import json
import urllib.error

import pytest

from app import model_router as mr
from app.llm_config import Endpoint


def _row(pk, model, vendor_key="qiniu", vendor_name="七牛 AI", label="",
         is_default=False, is_free=False, priority=100, vendor_id="vend-qiniu", base="http://vendor.test/v1"):
    return {
        "model_pk": pk, "model_id": model, "label": label or model,
        "is_default": is_default, "is_free": is_free, "priority_order": priority,
        "vendor_id": vendor_id, "vendor_key": vendor_key, "vendor_name": vendor_name,
        "base_url": base, "auth_style": "bearer", "api_key_enc": "enc", "meta": {},
    }


ROWS = [
    _row("mdl-ds", "deepseek/deepseek-v4.1-flash", is_default=True, label="deepseek/deepseek-v4.1-flash"),
    _row("mdl-free", "qiniu/conatus-free", is_free=True, priority=1, label="qiniu/conatus-free"),
    _row("mdl-xing", "xing4.1-preview", vendor_key="teleai", vendor_name="星辰MaaS（天翼AI）",
         vendor_id="vend-teleai", base="http://teleai.test/v1", label="xing4.1-preview"),
    _row("mdl-lc", "LongCat-2.5", vendor_key="longcat", vendor_name="LongCat API（.com 入口）",
         vendor_id="vend-lc", base="http://lc.test/openai", label="LongCat-2.5"),
]


@pytest.fixture()
def fake_models(monkeypatch):
    monkeypatch.setattr(mr.llm_panel_source, "list_enabled_models", lambda uid="": list(ROWS))
    monkeypatch.setattr(mr.llm_panel_source, "endpoint_for_row",
                        lambda row: Endpoint(base=row["base_url"], model=row["model_id"], key="sk-test",
                                             max_tokens=1000, source="test",
                                             extra={"model_pk": row["model_pk"],
                                                    "vendor_id": row["vendor_id"],
                                                    "auth_style": row["auth_style"]}))
    monkeypatch.setattr(mr, "_roster_aliases",
                        lambda uid: [{"vendor": "opencode-go", "model": "opencode-go/deepseek-v4.1-flash"},
                                     {"vendor": "qiniu", "model": "qiniu/conatus-free"},
                                     {"vendor": "teleai", "model": "teleai/xing4.1-preview"}])
    return ROWS


class _Resp:
    def __init__(self, status, payload):
        self.status = status
        self._body = payload if isinstance(payload, (str, bytes)) else json.dumps(payload, ensure_ascii=False)
        if isinstance(self._body, str):
            self._body = self._body.encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self):
        return self._body

    def close(self):
        pass


def _ok(content="ok", usage=None):
    return {"choices": [{"message": {"content": content}, "finish_reason": "stop"}],
            "usage": usage or {"total_tokens": 12}}


# ── 解析/别名 ────────────────────────────────────────────────────────────────
def test_match_model_ref_forms(fake_models):
    assert mr.match_model_ref("owner", "mdl-ds")["model_pk"] == "mdl-ds"
    assert mr.match_model_ref("owner", "deepseek/deepseek-v4.1-flash")["model_pk"] == "mdl-ds"
    assert mr.match_model_ref("owner", "qiniu/conatus-free")["model_pk"] == "mdl-free"
    assert mr.match_model_ref("owner", "xing4.1-preview")["model_pk"] == "mdl-xing"
    assert mr.match_model_ref("owner", "longcat 2.5")["model_pk"] == "mdl-lc"
    assert mr.match_model_ref("owner", "deepseek-v4.1-flash")["model_pk"] == "mdl-ds"
    assert mr.match_model_ref("owner", "不存在的模型") is None


def test_parse_model_intent_configured(fake_models):
    r = mr.parse_model_intent("owner", "请让七牛 deepseek 4.1 flash 去做一个长期任务")
    assert r["ok"] is True and r["model"] and r["model"]["model_pk"] == "mdl-ds"
    r2 = mr.parse_model_intent("owner", "用星辰的 xing4.1-preview 做审计")
    assert r2["ok"] is True and r2["model"]["model_pk"] == "mdl-xing"
    r3 = mr.parse_model_intent("owner", "用七牛 longcat 2.5 整理文档")
    assert r3["ok"] is True and r3["model"]["model_pk"] == "mdl-lc"
    r4 = mr.parse_model_intent("owner", "让 mdl-free 去做整理")
    assert r4["ok"] is True and r4["model"]["model_pk"] == "mdl-free"


def test_parse_model_intent_unknown_vendor_not_silently_replaced(fake_models):
    r = mr.parse_model_intent("owner", "让 opencode-go 的 deepseek 4.1 flash 去做长任务")
    assert r["requested"] and r["ok"] is False and r["model"] is None
    assert "opencode-go" in r["error"]
    assert any(x["model_pk"] == "mdl-ds" for x in r["suggestions"])


def test_parse_model_intent_vendor_mismatch(fake_models):
    r = mr.parse_model_intent("owner", "用星辰 deepseek 4.1 flash 做任务")
    assert r["ok"] is False and "teleai" in r["error"]
    assert r["model"] is None


def test_parse_model_intent_no_model(fake_models):
    r = mr.parse_model_intent("owner", "帮我整理本周任务卡并回帖")
    assert r["requested"] == "" and r["ok"] is True and r["model"] is None


# ── 路由链 ───────────────────────────────────────────────────────────────────
def test_resolve_chain_task_want_and_fallbacks(fake_models, monkeypatch):
    monkeypatch.setattr(mr, "_goal_policy", lambda uid, gid: {
        "primary": "mdl-xing", "fallbacks": ["mdl-free", "mdl-not-exist"]})
    monkeypatch.setattr(mr, "_roster_order", lambda uid, aid: ["mdl-lc"])
    task = {"want_model": "mdl-ds", "want_ai": "opencode", "goal_id": "g1",
            "brief": {"model_policy": {"fallbacks": ["mdl-not-exist", "mdl-free"]}}}
    res = mr.resolve_chain("owner", task=task)
    assert res["ok"] is True
    assert res["primary"]["model_pk"] == "mdl-ds"
    ids = [c["model_pk"] for c in res["chain"]]
    assert ids[0] == "mdl-ds" and "mdl-free" in ids and "mdl-lc" in ids and "mdl-not-exist" not in ids
    assert len(ids) == len(set(ids))


def test_resolve_chain_default_and_invalid_primary(fake_models):
    res = mr.resolve_chain("owner", task={})
    assert res["ok"] is True and res["primary"]["model_pk"] == "mdl-ds"
    bad = mr.resolve_chain("owner", task={"want_model": "mdl-ghost"})
    assert bad["ok"] is False and "mdl-ghost" in bad["error"]
    no_models = mr.resolve_chain("owner", task={}, cands=[])
    assert no_models["ok"] is False


def test_resolve_chain_goal_policy(fake_models, monkeypatch):
    monkeypatch.setattr(mr, "_goal_policy", lambda uid, gid: {
        "primary": "mdl-lc", "fallbacks": ["mdl-free"]})
    res = mr.resolve_chain("owner", task={"goal_id": "goal-x"})
    assert res["ok"] is True
    assert [c["model_pk"] for c in res["chain"]] == ["mdl-lc", "mdl-free", "mdl-ds"]


# ── 调用/降级 ────────────────────────────────────────────────────────────────
def _chain(pks=("mdl-ds", "mdl-free", "mdl-xing")):
    return [c for pk in pks for c in [mr.match_model_ref("owner", pk)] if c]


def test_complete_chain_falls_back_on_401(fake_models, monkeypatch):
    calls: list[tuple[str, dict]] = []

    def fake_urlopen(req, timeout=0):
        body = json.loads(req.data.decode("utf-8"))
        calls.append((req.full_url, body))
        if len(calls) == 1:
            raise urllib.error.HTTPError(req.full_url, 401, "Unauthorized",
                                         hdrs=None, fp=io.BytesIO(b'{"error":"bad key"}'))
        return _Resp(200, _ok("来自备选模型"))

    monkeypatch.setattr(mr, "urlopen", fake_urlopen)
    res = mr.complete_chain(_chain(("mdl-ds", "mdl-free")), "sys", "hi", max_tokens=1000)
    assert res["content"] == "来自备选模型"
    assert res["model_pk"] == "mdl-free"
    assert res["fallback_from"]["model_pk"] == "mdl-ds"
    assert calls[0][1]["model"] == "deepseek/deepseek-v4.1-flash"
    assert calls[1][1]["model"] == "qiniu/conatus-free"
    assert calls[0][1]["reasoning_effort"] == "low"


def test_complete_chain_400_does_not_fallback(fake_models, monkeypatch):
    calls = []

    def fake_urlopen(req, timeout=0):
        calls.append(req.full_url)
        raise urllib.error.HTTPError(req.full_url, 400, "Bad Request", hdrs=None,
                                     fp=io.BytesIO(b'{"error":"invalid input"}'))

    monkeypatch.setattr(mr, "urlopen", fake_urlopen)
    with pytest.raises(RuntimeError, match="不降级"):
        mr.complete_chain(_chain(("mdl-ds", "mdl-free")), "sys", "hi", max_tokens=1000)
    assert len(calls) == 1


def test_complete_chain_reasoning_effort_400_retries_same_without_field(fake_models, monkeypatch):
    seen: list[dict] = []

    def fake_urlopen(req, timeout=0):
        body = json.loads(req.data.decode("utf-8"))
        seen.append(body)
        if "reasoning_effort" in body:
            raise urllib.error.HTTPError(req.full_url, 400, "Bad Request", hdrs=None,
                                         fp=io.BytesIO(b'{"error":"unknown field reasoning_effort"}'))
        return _Resp(200, _ok("ok-without-field"))

    monkeypatch.setattr(mr, "urlopen", fake_urlopen)
    res = mr.complete_chain(_chain(("mdl-ds",)), "sys", "hi", max_tokens=1000)
    assert res["content"] == "ok-without-field"
    assert len(seen) == 2 and "reasoning_effort" in seen[0] and "reasoning_effort" not in seen[1]


def test_complete_chain_empty_retries_budget_then_falls_back(fake_models, monkeypatch):
    seen: list[tuple[str, int]] = []

    def fake_urlopen(req, timeout=0):
        body = json.loads(req.data.decode("utf-8"))
        seen.append((body["model"], body["max_tokens"]))
        if body["model"] == "deepseek/deepseek-v4.1-flash":
            return _Resp(200, _ok(""))
        return _Resp(200, _ok("fallback-ok"))

    monkeypatch.setattr(mr, "urlopen", fake_urlopen)
    res = mr.complete_chain(_chain(("mdl-ds", "mdl-free")), "sys", "hi", max_tokens=1000)
    assert res["content"] == "fallback-ok" and res["model_pk"] == "mdl-free"
    assert seen[:2] == [("deepseek/deepseek-v4.1-flash", 1000),
                        ("deepseek/deepseek-v4.1-flash", 2000)]


def test_team_engine_chat_uses_chain_and_returns_meta(monkeypatch):
    from app import team_engine as te

    seen = {}

    def fake_complete(chain, system, user, max_tokens=2400, timeout=180.0):
        seen.update(chain=chain, system=system, user=user, max_tokens=max_tokens)
        return {"content": "hi", "model": "m", "model_pk": "mdl-1",
                "vendor_key": "qiniu", "fallback_from": None}

    monkeypatch.setattr(te.model_router, "complete_chain", fake_complete)
    chain = [{"model_pk": "mdl-1"}]
    out = te._chat("s", "u", max_tokens=123, model_chain=chain, return_meta=True)
    assert out[1]["model_pk"] == "mdl-1" and seen["max_tokens"] == 123
    assert te._chat("s", "u", model_chain=chain) == "hi"
