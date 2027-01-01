"""内部类型化记忆接口契约自测（/internal/memory/*，方案 C 控制面）。

不连库：把 service.* 四个底层函数替换为假实现（monkeypatch），用 Starlette
TestClient 打真实的路由与鉴权。覆盖：
- fail-closed：未配置令牌 503；无/错令牌 401；
- 分权：read 令牌不能写、write 令牌可读（owner 全通）；
- remember：kind 白名单（event 拒绝）、topics/anchor/project 至少一项、
  project/idempotency_key 透传、trace_id 回显；
- search/assemble：event 与 tool/* dump 不进检索池；
- doc_get：hash/version/doc_key 随结果返回。

运行：python -m pytest tests/test_memory_internal_contract.py -q
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest
from starlette.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import memory_internal, service  # noqa: E402

OWNER = "tok-owner"
READ = "tok-read"
WRITE = "tok-write"


def _make_client(monkeypatch, calls: dict | None = None) -> TestClient:
    """构建只带 internal 路由的最小 app；service.* 全部换成记录型假实现。"""
    if calls is None:
        calls = {}
    from fastmcp import FastMCP

    def fake_gate(query, user_id, source="", limit=5, mode="fast"):  # noqa: ANN001, ANN201
        calls.setdefault("gate", []).append({"query": query, "limit": limit, "mode": mode})
        return {
            "context": "上下文文本",
            "rules": [{"id": "cloud/u/rule.md", "title": "规则A", "snippet": "s"}],
            "results": [
                {"id": "cloud/u/decision.md", "kind": "decision", "title": "决策", "snippet": "d"},
                {"id": "tool/dump-1.md", "kind": "note", "title": "工具dump", "snippet": "t"},
                {"id": "cloud/u/event.md", "kind": "event", "title": "流水", "snippet": "e"},
            ],
            "latency_ms": 1,
        }

    def fake_search(query, user_id, limit=10, scope="auto", kind=""):  # noqa: ANN001, ANN201
        calls.setdefault("search", []).append({"query": query, "limit": limit, "scope": scope})
        return {
            "ok": True, "count": 3,
            "results": [
                {"id": "cloud/u/decision.md", "kind": "decision", "title": "决策"},
                {"id": "tool/dump-2.md", "kind": "note", "title": "工具dump"},
                {"id": "cloud/u/event.md", "kind": "event", "title": "流水"},
            ],
            "rules": [],
        }

    def fake_doc_get(user_id, doc_id, max_chars=20000):  # noqa: ANN001, ANN201
        calls.setdefault("doc_get", []).append(doc_id)
        return {"ok": True, "id": doc_id, "kind": "decision", "title": "决策",
                "body": "正文", "hash": "abc123", "version": 2, "doc_key": "dk-1"}

    def fake_remember(user_id, text, kind="event", title="", topics="", source="",  # noqa: ANN001
                      anchor="", idem_key="", project="", auto_review=False, **kw):  # noqa: ANN001, ANN202
        calls.setdefault("remember", []).append({
            "text": text, "kind": kind, "title": title, "topics": topics,
            "source": source, "anchor": anchor, "idem_key": idem_key, "project": project,
            "auto_review": auto_review,
        })
        return {"ok": True, "id": "cloud/u/x.md", "idem": "new",
                "auto_approved": False, "review": None}

    monkeypatch.setattr(service, "gate", fake_gate)
    monkeypatch.setattr(service, "search", fake_search)
    monkeypatch.setattr(service, "doc_get", fake_doc_get)
    monkeypatch.setattr(service, "remember", fake_remember)
    mcp = FastMCP("test-internal")
    memory_internal.register_memory_internal(mcp)
    return TestClient(mcp.http_app())


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def test_fail_closed_and_unauthorized(monkeypatch):
    monkeypatch.delenv("MEM_AGENT_SERVICE_TOKEN", raising=False)
    monkeypatch.delenv("MEM_AGENT_SERVICE_TOKEN_READ", raising=False)
    monkeypatch.delenv("MEM_AGENT_SERVICE_TOKEN_WRITE", raising=False)
    client = _make_client(monkeypatch)
    assert client.get("/internal/memory/ping").status_code == 503

    monkeypatch.setenv("MEM_AGENT_SERVICE_TOKEN", OWNER)
    client = _make_client(monkeypatch)
    assert client.get("/internal/memory/ping").status_code == 401
    assert client.get("/internal/memory/ping", headers=_auth("wrong")).status_code == 401
    assert client.get("/internal/memory/ping", headers=_auth(OWNER)).status_code == 200


def test_scoped_token_separates_read_write(monkeypatch):
    monkeypatch.delenv("MEM_AGENT_SERVICE_TOKEN", raising=False)
    monkeypatch.setenv("MEM_AGENT_SERVICE_TOKEN_READ", READ)
    monkeypatch.setenv("MEM_AGENT_SERVICE_TOKEN_WRITE", WRITE)
    client = _make_client(monkeypatch)
    body = {"text": "决定：采用双通道", "kind": "decision", "anchor": "task:t-1"}
    # read 令牌可读
    assert client.get("/internal/memory/ping", headers=_auth(READ)).status_code == 200
    # read 令牌不可写
    assert client.post("/internal/memory/remember", json=body, headers=_auth(READ)).status_code == 401
    # write 令牌可写（写者可读回）
    r = client.post("/internal/memory/remember", json=body, headers=_auth(WRITE))
    assert r.status_code == 200 and r.json()["ok"] is True


def test_remember_kind_whitelist_and_field_validation(monkeypatch):
    monkeypatch.setenv("MEM_AGENT_SERVICE_TOKEN", OWNER)
    calls: dict = {}
    client = _make_client(monkeypatch, calls)

    r = client.post("/internal/memory/remember",
                    json={"text": "公告：任务完成", "kind": "event"},
                    headers=_auth(OWNER))
    assert r.status_code == 400
    assert "白名单" in r.json()["error"]
    assert calls.get("remember") is None  # 被拒就不许落库

    r = client.post("/internal/memory/remember",
                    json={"text": "没带归位字段", "kind": "note"}, headers=_auth(OWNER))
    assert r.status_code == 400
    assert "topics / anchor / project" in r.json()["error"]

    r = client.post("/internal/memory/remember",
                    json={"text": "引用: task:t-7 file:a.md@ab12\n标题: 交付物",
                          "kind": "artifact", "title": "交付物", "topics": "智能模式,交付物",
                          "anchor": "task:t-7 file:a.md@ab12", "project": "zhishu-agent",
                          "idempotency_key": "t-7:a.md:ab12"},
                    headers=_auth(OWNER))
    assert r.status_code == 200
    assert r.json()["trace_id"]
    sent = calls["remember"][0]
    assert sent["kind"] == "artifact"
    assert sent["project"] == "zhishu-agent"
    assert sent["idem_key"] == "t-7:a.md:ab12"
    assert sent["anchor"].startswith("task:t-7")


def test_remember_auto_review_default_on_and_can_be_disabled(monkeypatch):
    """agent 通道默认开自动审核（pending 治理），显式 false 可关。"""
    monkeypatch.setenv("MEM_AGENT_SERVICE_TOKEN", OWNER)
    calls: dict = {}
    client = _make_client(monkeypatch, calls)
    body = {"text": "引用: task:t-8 file:b.md@cd34\n标题: 交付物",
            "kind": "artifact", "title": "交付物", "topics": "智能模式",
            "anchor": "task:t-8 file:b.md@cd34", "project": "zhishu-agent"}
    r = client.post("/internal/memory/remember", json=body, headers=_auth(OWNER))
    assert r.status_code == 200
    assert calls["remember"][0]["auto_review"] is True

    body2 = dict(body, text="引用: task:t-9 file:c.md@ef56\n标题: 另一条",
                 auto_review=False)
    r = client.post("/internal/memory/remember", json=body2, headers=_auth(OWNER))
    assert r.status_code == 200
    assert calls["remember"][1]["auto_review"] is False


def test_search_drops_event_and_tool_dump(monkeypatch):
    monkeypatch.setenv("MEM_AGENT_SERVICE_TOKEN", OWNER)
    client = _make_client(monkeypatch)
    r = client.post("/internal/memory/search",
                    json={"query": "决策"}, headers=_auth(OWNER))
    assert r.status_code == 200
    res = r.json()["result"]
    ids = [x["id"] for x in res["results"]]
    assert ids == ["cloud/u/decision.md"]
    assert res["count"] == 1


def test_assemble_drops_noise_items(monkeypatch):
    monkeypatch.setenv("MEM_AGENT_SERVICE_TOKEN", OWNER)
    client = _make_client(monkeypatch)
    r = client.post("/internal/memory/context/assemble",
                    json={"query": "决策", "budget_tokens": 800}, headers=_auth(OWNER))
    assert r.status_code == 200
    docs = r.json()["result"]["docs"]
    ids = [d["id"] for d in docs]
    assert ids == ["cloud/u/decision.md"]
    assert [c["doc_id"] for c in r.json()["result"]["citations"]] == ids


def test_doc_get_returns_hash_version(monkeypatch):
    monkeypatch.setenv("MEM_AGENT_SERVICE_TOKEN", OWNER)
    client = _make_client(monkeypatch)
    r = client.get("/internal/memory/doc/cloud%2Fu%2Fdecision.md", headers=_auth(OWNER))
    assert r.status_code == 200
    res = r.json()["result"]
    assert res["hash"] == "abc123" and res["version"] == 2 and res["doc_key"] == "dk-1"
