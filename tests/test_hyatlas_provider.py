"""HyAtlas REST provider 适配器单测（标准库 http.server 本地 mock，不连真 HyAtlas/真 key/真 DB）。

运行：python -m pytest tests/test_hyatlas_provider.py -q
"""
from __future__ import annotations

import json
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.memory_contract import (  # noqa: E402
    MemoryItem,
    SearchQuery,
    available_providers,
    get_provider,
    reset_provider_cache,
)
from app.memory_contract.providers.hyatlas_provider import (  # noqa: E402
    DEFAULT_URL,
    HyAtlasError,
    HyAtlasProvider,
)


class _State:
    def __init__(self) -> None:
        self.requests: list[dict] = []
        self.routes: dict[tuple[str, str], tuple[int, dict]] = {}
        self.delay = 0.0


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):  # noqa: ANN002, D401 —— 静默，避免测试输出噪音
        return

    def _serve(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        body = None
        if raw:
            try:
                body = json.loads(raw.decode("utf-8"))
            except Exception:
                body = raw.decode("utf-8", "replace")
        state: _State = self.server.state  # type: ignore[attr-defined]
        state.requests.append({"method": self.command, "path": self.path, "body": body})
        if state.delay:
            time.sleep(state.delay)
        status, payload = state.routes.get(
            (self.command, self.path), (404, {"ok": False, "error": "not found"})
        )
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        try:
            self.wfile.write(data)
        except Exception:
            pass

    do_GET = _serve
    do_POST = _serve


@pytest.fixture()
def mock_server():
    state = _State()
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    server.daemon_threads = True
    server.state = state  # type: ignore[attr-defined]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address[:2]
    url = f"http://127.0.0.1:{port}"
    try:
        yield state, url
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


# ---------------------------------------------------------------------------
# 配置与能力
# ---------------------------------------------------------------------------
def test_base_url_default_and_env(monkeypatch):
    monkeypatch.delenv("HYATLAS_URL", raising=False)
    assert HyAtlasProvider().base_url == DEFAULT_URL == "http://127.0.0.1:19528"
    monkeypatch.setenv("HYATLAS_URL", "http://127.0.0.1:19599/")
    assert HyAtlasProvider().base_url == "http://127.0.0.1:19599"
    assert HyAtlasProvider("http://127.0.0.1:19600/").base_url == "http://127.0.0.1:19600"


def test_capabilities_declaration():
    caps = HyAtlasProvider().capabilities()
    assert caps.name == "hyatlas"
    assert caps.graph is True
    assert caps.rules is False
    assert caps.reversible is True
    assert caps.pending is False
    assert caps.multi_tenant is False
    assert caps.as_dict() == {
        "name": "hyatlas", "rules": False, "graph": True,
        "reversible": True, "pending": False, "multi_tenant": False,
    }


def test_registry_selects_hyatlas_by_env(monkeypatch):
    monkeypatch.delenv("HYATLAS_URL", raising=False)
    monkeypatch.setenv("MEMORY_PROVIDER", "hyatlas")
    reset_provider_cache()
    try:
        p = get_provider()
        assert isinstance(p, HyAtlasProvider)
        assert get_provider() is p
        assert "hyatlas" in available_providers()
    finally:
        reset_provider_cache()


# ---------------------------------------------------------------------------
# remember -> POST /api/v1/add
# ---------------------------------------------------------------------------
def test_remember_posts_add(mock_server):
    state, url = mock_server
    state.routes[("POST", "/api/v1/add")] = (
        200, {"success": True, "memory_id": "m-1", "extraction_status": "done"},
    )
    p = HyAtlasProvider(url)
    res = p.remember(MemoryItem(
        text="用户偏好简洁回复", kind="decision", title="偏好", topics=["偏好"],
        source="session", anchor="a:1", user_id="u1",
        metadata={"agent_id": "agent-a", "session_id": "sess-1"},
    ))
    assert res["ok"] is True and res["id"] == "m-1" and res["extraction_status"] == "done"
    req = state.requests[0]
    assert req["method"] == "POST" and req["path"] == "/api/v1/add"
    body = req["body"]
    assert body["text"] == "用户偏好简洁回复"
    assert body["user_id"] == "u1" and body["agent_id"] == "agent-a" and body["session_id"] == "sess-1"
    assert body["metadata"]["kind"] == "decision" and body["metadata"]["title"] == "偏好"
    assert body["metadata"]["topics"] == ["偏好"] and body["metadata"]["anchor"] == "a:1"


def test_remember_http_error_raises(mock_server):
    state, url = mock_server
    state.routes[("POST", "/api/v1/add")] = (500, {"error": "boom"})
    p = HyAtlasProvider(url)
    with pytest.raises(HyAtlasError) as ei:
        p.remember(MemoryItem(text="x", user_id="u1"))
    assert ei.value.status == 500
    assert "500" in str(ei.value)


# ---------------------------------------------------------------------------
# search -> POST /api/v1/search
# ---------------------------------------------------------------------------
def test_search_flattens_channels_in_order(mock_server):
    state, url = mock_server
    state.routes[("POST", "/api/v1/search")] = (200, {
        "order": ["now", "profile", "normal"],
        "now": {"text": "当前在做拆分", "updated": "2026-12-22T00:00:00Z"},
        "memories": {
            "normal": [{"memory_id": "m2", "content": "普通记忆", "score": 0.5,
                        "layer": "l3_fact", "gmt_created": 1}],
            "profile": [{"memory_id": "m1", "content": "画像记忆", "score": 0.9,
                         "layer": "l1_profile", "gmt_created": 2}],
            "pages": [],
        },
    })
    p = HyAtlasProvider(url)
    hits = p.search(SearchQuery(
        query="记忆拆分", user_id="u1", limit=5, kind="l3_fact",
        metadata={"layer": "l3_fact", "session_id": "s1", "min_score": 0.1},
    ))
    assert [h.id for h in hits] == ["now", "m1", "m2"]
    assert hits[0].kind == "now" and hits[0].snippet == "当前在做拆分"
    assert hits[1].source == "hyatlas" and hits[1].score == 0.9
    assert hits[1].metadata["channel"] == "profile" and hits[2].metadata["layer"] == "l3_fact"
    body = state.requests[0]["body"]
    assert body == {
        "query": "记忆拆分", "limit": 5, "user_id": "u1", "user_ids": ["u1"],
        "agent_id": "default", "agent_ids": ["default"],
        "layer": "l3_fact", "session_id": "s1", "min_score": 0.1,
    }


def test_search_public_scope_returns_empty_no_request(mock_server):
    state, url = mock_server
    p = HyAtlasProvider(url)
    assert p.search(SearchQuery(query="q", scope="public", user_id="u1")) == []
    assert state.requests == []


def test_search_respects_limit(mock_server):
    state, url = mock_server
    state.routes[("POST", "/api/v1/search")] = (200, {
        "memories": {"normal": [
            {"memory_id": f"m{i}", "content": f"c{i}", "score": 1.0 - i / 10, "layer": "l3_fact"}
            for i in range(5)
        ]},
    })
    p = HyAtlasProvider(url)
    hits = p.search(SearchQuery(query="q", user_id="u1", limit=2))
    assert [h.id for h in hits] == ["m0", "m1"]


def test_recall_delegates_to_search(mock_server):
    state, url = mock_server
    state.routes[("POST", "/api/v1/search")] = (200, {
        "memories": {"normal": [{"memory_id": "m1", "content": "c", "score": 0.7, "layer": "l3_fact"}]},
    })
    p = HyAtlasProvider(url)
    q = SearchQuery(query="q", user_id="u1", limit=3)
    assert [h.id for h in p.recall(q)] == ["m1"]
    assert len(state.requests) == 1 and state.requests[0]["path"] == "/api/v1/search"


# ---------------------------------------------------------------------------
# list -> POST /api/v1/list
# ---------------------------------------------------------------------------
def test_list_maps_memories(mock_server):
    state, url = mock_server
    state.routes[("POST", "/api/v1/list")] = (200, {
        "total": 2, "offset": 0, "limit": 5,
        "memories": [
            {"memory_id": "m2", "content": "f2", "layer": "l3_fact", "user_id": "u1",
             "agent_id": "default", "gmt_created": 11},
            {"memory_id": "m1", "content": "f1", "layer": "l3_fact", "user_id": "u1",
             "agent_id": "default", "gmt_created": 10},
        ],
    })
    p = HyAtlasProvider(url)
    items = p.list(user_id="u1", kind="l3_fact", limit=5)
    assert [i.path for i in items] == ["m2", "m1"]
    assert items[0].text == "f2" and items[0].kind == "l3_fact"
    assert items[0].metadata["id"] == "m2" and items[0].metadata["gmt_created"] == 11
    body = state.requests[0]["body"]
    assert body == {"limit": 5, "offset": 0, "user_id": "u1", "layer": "l3_fact"}


# ---------------------------------------------------------------------------
# forget -> POST /api/v1/forget
# ---------------------------------------------------------------------------
def test_forget_posts_text_and_maps_counts(mock_server):
    state, url = mock_server
    state.routes[("POST", "/api/v1/forget")] = (
        200, {"forgotten": 2, "derived": 1, "pages": 1, "edges": 0},
    )
    p = HyAtlasProvider(url)
    res = p.forget("旧条正文", user_id="u1", reason="过期")
    assert res["ok"] is True and res["forgotten"] == 2 and res["derived"] == 1
    body = state.requests[0]["body"]
    assert body == {"text": "旧条正文", "user_id": "u1", "agent_id": "default", "reason": "过期"}


# ---------------------------------------------------------------------------
# health -> GET /healthz
# ---------------------------------------------------------------------------
def test_health_ok(mock_server):
    state, url = mock_server
    state.routes[("GET", "/healthz")] = (200, {"status": "ok"})
    res = HyAtlasProvider(url).health()
    assert res["ok"] is True and res["provider"] == "hyatlas" and res["status"] == 200
    assert res["detail"] == {"status": "ok"}


def test_health_http_failure_is_structured(mock_server):
    _state, url = mock_server
    res = HyAtlasProvider(url).health()  # 未配置路由 -> 404
    assert res["ok"] is False and res["status"] == 404
    assert "error" in res and res["provider"] == "hyatlas"


def test_timeout_raises_and_health_reports_not_ok(mock_server):
    state, url = mock_server
    state.delay = 0.6
    state.routes[("POST", "/api/v1/search")] = (200, {"memories": {}})
    state.routes[("GET", "/healthz")] = (200, {"status": "ok"})
    p = HyAtlasProvider(url, timeout=0.1)
    with pytest.raises(HyAtlasError) as ei:
        p.search(SearchQuery(query="q", user_id="u1"))
    msg = str(ei.value).lower()
    assert "timeout" in msg or "timed out" in msg
    h = p.health()
    assert h["ok"] is False and ("timeout" in h["error"].lower() or "timed out" in h["error"].lower())
