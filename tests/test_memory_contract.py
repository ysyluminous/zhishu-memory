"""Memory Provider SPI 单测（mock，不连库不连网络）。

覆盖：契约数据结构、registry 选择/注册/重复/覆盖、self provider 参数转发与结果映射、
health 成功/失败与可配置 URL。

运行：python -m pytest tests/test_memory_contract.py -q
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.memory_contract import (  # noqa: E402
    MemoryItem,
    MemoryProvider,
    ProviderCapabilities,
    SearchHit,
    SearchQuery,
    available_providers,
    get_provider,
    register_provider,
    reset_provider_cache,
)
from app.memory_contract import registry as _registry  # noqa: E402
from app.memory_contract.providers.self_provider import SelfProvider  # noqa: E402


class _FakeProvider(MemoryProvider):
    name = "fake"

    def __init__(self) -> None:
        self.calls: list[tuple] = []

    def remember(self, item: MemoryItem):  # noqa: ANN201
        self.calls.append(("remember", item))
        return {"ok": True, "id": "fake/1.md"}

    def search(self, query: SearchQuery):  # noqa: ANN201
        self.calls.append(("search", query))
        return [SearchHit(id="h1", title="hit")]

    def recall(self, query: SearchQuery):  # noqa: ANN201
        self.calls.append(("recall", query))
        return []

    def forget(self, item_id: str, *, user_id: str = "", reason: str = "", actor: str = ""):  # noqa: ANN201
        self.calls.append(("forget", item_id, user_id, reason, actor))
        return {"ok": True}

    def list(self, **kwargs):  # noqa: ANN003, ANN201
        self.calls.append(("list", kwargs))
        return []

    def health(self):  # noqa: ANN201
        return {"ok": True, "provider": self.name}

    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(name=self.name)


@pytest.fixture(autouse=True)
def _clean_registry(monkeypatch):
    monkeypatch.delenv("MEMORY_PROVIDER", raising=False)
    reset_provider_cache()
    before = set(_registry._FACTORIES)
    yield
    for name in set(_registry._FACTORIES) - before:
        _registry._FACTORIES.pop(name, None)
    reset_provider_cache()


# ---------------------------------------------------------------------------
# 契约数据结构
# ---------------------------------------------------------------------------
def test_contract_symbols_exposed():
    for obj in (MemoryItem, SearchQuery, SearchHit, ProviderCapabilities, MemoryProvider):
        assert obj is not None
    assert callable(get_provider) and callable(register_provider)
    assert "self" in available_providers()


def test_memory_item_normalizes_topics_and_roundtrip():
    item = MemoryItem(text="结论", kind="decision", topics="a, b ,,c", priority=100,
                      metadata={"idem_key": "k"})
    assert item.topics == ["a", "b", "c"]
    again = MemoryItem.from_dict(item.to_dict())
    assert again == item
    assert again.to_dict()["metadata"] == {"idem_key": "k"}


def test_search_hit_from_service_row():
    row = {
        "id": "cloud/u/a.md", "path": "cloud/u/a.md", "title": "标题",
        "snippet": "摘要", "kind": "decision", "score": "12.5", "extra_field": 1,
    }
    hit = SearchHit.from_dict(row, source="search")
    assert hit.id == "cloud/u/a.md" and hit.path == "cloud/u/a.md"
    assert hit.title == "标题" and hit.snippet == "摘要"
    assert hit.kind == "decision" and hit.score == 12.5 and hit.source == "search"
    assert hit.metadata["extra_field"] == 1


def test_capabilities_to_dict_has_all_flags():
    caps = ProviderCapabilities(name="self", rules=True, graph=True, reversible=True,
                                pending=True, multi_tenant=True)
    d = caps.as_dict()
    assert d == {"name": "self", "rules": True, "graph": True, "reversible": True,
                 "pending": True, "multi_tenant": True}


# ---------------------------------------------------------------------------
# registry
# ---------------------------------------------------------------------------
def test_registry_default_is_self(monkeypatch):
    monkeypatch.delenv("MEMORY_PROVIDER", raising=False)
    p = get_provider()
    assert isinstance(p, SelfProvider)
    assert get_provider() is p  # 单例
    caps = p.capabilities()
    assert caps.name == "self"
    assert (caps.rules, caps.graph, caps.reversible, caps.pending, caps.multi_tenant) == (
        True, True, True, True, True)


def test_registry_env_selects_registered_provider(monkeypatch):
    created: list[_FakeProvider] = []

    def factory():
        p = _FakeProvider()
        created.append(p)
        return p

    register_provider("unit_dummy", factory)
    monkeypatch.setenv("MEMORY_PROVIDER", "unit_dummy")
    p = get_provider()
    assert isinstance(p, _FakeProvider)
    assert get_provider() is p and len(created) == 1
    # 显式 name 优先于环境变量
    assert isinstance(get_provider("self"), SelfProvider)


def test_registry_unknown_provider_raises():
    monkeypatch_name = "no_such_provider_xyz"
    with pytest.raises(ValueError, match="未知 Memory Provider"):
        get_provider(monkeypatch_name)


def test_registry_duplicate_rejected_unless_overwrite():
    register_provider("dup_case", lambda: _FakeProvider())
    with pytest.raises(ValueError, match="已注册"):
        register_provider("dup_case", lambda: _FakeProvider())
    replaced: list[str] = []

    def factory2():
        replaced.append("new")
        return _FakeProvider()

    register_provider("dup_case", factory2, overwrite=True)
    reset_provider_cache()
    assert isinstance(get_provider("dup_case"), _FakeProvider)
    assert replaced == ["new"]


def test_registry_rejects_bad_factory():
    with pytest.raises(ValueError):
        register_provider("  ", lambda: _FakeProvider())
    with pytest.raises(TypeError):
        register_provider("bad_factory", "not-callable")  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# self provider：参数转发与映射（fake service，不连库）
# ---------------------------------------------------------------------------
class _FakeService:
    def __init__(self) -> None:
        self.remember_calls: list[tuple] = []
        self.search_calls: list[tuple] = []
        self.gate_calls: list[tuple] = []
        self.doc_list_calls: list[tuple] = []

    def remember(self, user_id, text, **kwargs):  # noqa: ANN001, ANN003, ANN201
        self.remember_calls.append((user_id, text, kwargs))
        return {"ok": True, "id": "cloud/owner/x.md"}

    def search(self, query, user_id, **kwargs):  # noqa: ANN001, ANN003, ANN201
        self.search_calls.append((query, user_id, kwargs))
        return {"ok": True, "results": [
            {"id": "cloud/o/a.md", "path": "cloud/o/a.md", "title": "A", "snippet": "sa",
             "kind": "decision", "score": 9},
        ]}

    def gate(self, query, user_id, **kwargs):  # noqa: ANN001, ANN003, ANN201
        self.gate_calls.append((query, user_id, kwargs))
        return {"ok": True,
                "rules": [{"id": "cloud/o/r.md", "title": "R", "snippet": "rule"}],
                "results": [{"id": "cloud/o/d.md", "title": "D", "snippet": "doc"}]}

    def doc_list(self, user_id, **kwargs):  # noqa: ANN001, ANN003, ANN201
        self.doc_list_calls.append((user_id, kwargs))
        return {"ok": True, "docs": [
            {"path": "cloud/o/a.md", "kind": "decision", "title": "A", "snippet": "sa",
             "updated_at": "2026-12-22T00:00:00+00:00"},
        ]}


class _FakeTrash:
    def __init__(self) -> None:
        self.soft_calls: list[tuple] = []

    def soft_delete(self, subject_type, subject_id, reason, actor="", user_id=""):  # noqa: ANN001, ANN201
        self.soft_calls.append((subject_type, subject_id, reason, actor, user_id))
        return {"ok": True, "restorable": True, "action": "supersede"}


def test_self_provider_remember_forwards_fields():
    svc = _FakeService()
    p = SelfProvider(service_module=svc)
    res = p.remember(MemoryItem(
        text="结论正文", kind="decision", title="标题", topics=["a", "b"],
        source="session", anchor="file.py:1", path="cloud/owner/x.md",
        user_id="alice", supersedes="cloud/owner/old.md", priority=90, pin=True,
        project="proj", mandatory=True, review_on="2027-01-01",
        metadata={"force_new": True, "idem_key": "ik", "conversation_id": "conv1"},
    ))
    assert res["ok"] is True
    assert len(svc.remember_calls) == 1
    user_id, text, kw = svc.remember_calls[0]
    assert user_id == "alice" and text == "结论正文"
    assert kw["kind"] == "decision" and kw["title"] == "标题"
    assert kw["topics"] == "a,b" and kw["source"] == "session"
    assert kw["anchor"] == "file.py:1" and kw["supersedes"] == "cloud/owner/old.md"
    assert kw["force_new"] is True and kw["idem_key"] == "ik"
    assert kw["conversation_id"] == "conv1" and kw["priority"] == 90
    assert kw["pin"] is True and kw["project"] == "proj"
    assert kw["mandatory"] is True and kw["review_on"] == "2027-01-01"


def test_self_provider_search_maps_hits_and_forwards_query():
    svc = _FakeService()
    p = SelfProvider(service_module=svc)
    hits = p.search(SearchQuery(query="问", user_id="bob", scope="personal", limit=7,
                                kind="decision", include_pending=True,
                                include_conversations=False, include_history=True))
    assert len(hits) == 1 and isinstance(hits[0], SearchHit)
    assert hits[0].id == "cloud/o/a.md" and hits[0].score == 9.0
    assert hits[0].source == "search"
    q, uid, kw = svc.search_calls[0]
    assert (q, uid) == ("问", "bob")
    assert kw == {"limit": 7, "scope": "personal", "include_pending": True,
                  "include_conversations": False, "include_history": True, "kind": "decision"}


def test_self_provider_recall_combines_rules_and_results():
    svc = _FakeService()
    p = SelfProvider(service_module=svc)
    hits = p.recall(SearchQuery(query="问", user_id="bob", limit=5))
    assert [h.source for h in hits] == ["rule", "recall"]
    assert hits[0].id == "cloud/o/r.md" and hits[1].id == "cloud/o/d.md"
    q, uid, kw = svc.gate_calls[0]
    assert (q, uid) == ("问", "bob")
    assert kw["limit"] == 5 and kw["mode"] == "fast"
    # 可显式指定慢车道
    p.recall(SearchQuery(query="问", user_id="bob", metadata={"mode": "full"}))
    assert svc.gate_calls[1][2]["mode"] == "full"


def test_self_provider_list_maps_docs():
    svc = _FakeService()
    p = SelfProvider(service_module=svc)
    items = p.list(user_id="bob", kind="decision", path_prefix="cloud/", limit=3,
                   include_pending=True)
    assert len(items) == 1 and isinstance(items[0], MemoryItem)
    assert items[0].path == "cloud/o/a.md" and items[0].title == "A"
    assert items[0].kind == "decision" and items[0].text == ""
    assert items[0].metadata["snippet"] == "sa"
    assert svc.doc_list_calls[0] == ("bob", {"kind": "decision", "path_prefix": "cloud/",
                                             "limit": 3, "include_pending": True})


def test_self_provider_forget_uses_soft_delete():
    trash = _FakeTrash()
    p = SelfProvider(service_module=_FakeService(), trash_module=trash)
    res = p.forget("cloud/o/a.md", user_id="bob", reason="过期", actor="worker")
    assert res["ok"] is True and res["restorable"] is True
    assert trash.soft_calls == [("doc", "cloud/o/a.md", "过期", "worker", "bob")]


class _Resp:
    def __init__(self, payload: dict, status: int = 200) -> None:
        self.status = status
        self._raw = json.dumps(payload).encode("utf-8")

    def read(self) -> bytes:
        return self._raw

    def getcode(self) -> int:
        return self.status

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def test_self_provider_health_ok_and_configurable(monkeypatch):
    seen: list[tuple] = []

    def opener(url, timeout=None):
        seen.append((url, timeout))
        return _Resp({"ok": True, "service": "dsh-zhishu-memory"})

    monkeypatch.setenv("MEM_SELF_HEALTH_URL", "http://127.0.0.1:49999/health")
    monkeypatch.setenv("MEM_SELF_HEALTH_TIMEOUT", "0.5")
    p = SelfProvider(service_module=_FakeService(), opener=opener)
    res = p.health()
    assert res["ok"] is True and res["provider"] == "self" and res["status"] == 200
    assert res["detail"]["service"] == "dsh-zhishu-memory"
    assert seen == [("http://127.0.0.1:49999/health", 0.5)]


def test_self_provider_health_default_url_and_failure(monkeypatch):
    monkeypatch.delenv("MEM_SELF_HEALTH_URL", raising=False)
    monkeypatch.delenv("MEM_SELF_HEALTH_TIMEOUT", raising=False)
    urls: list[str] = []

    def boom(url, timeout=None):
        urls.append(url)
        raise TimeoutError("timed out")

    p = SelfProvider(service_module=_FakeService(), opener=boom)
    res = p.health()
    assert res["ok"] is False and res["provider"] == "self"
    assert "TimeoutError" in res["error"]
    assert urls == ["http://127.0.0.1:41012/health"]


def test_fake_provider_is_registrable_and_contract_complete():
    p = _FakeProvider()
    assert p.remember(MemoryItem(text="x"))["ok"] is True
    assert p.search(SearchQuery(query="x"))[0].title == "hit"
    assert p.recall(SearchQuery(query="x")) == []
    assert p.forget("id", user_id="u", reason="r")["ok"] is True
    assert p.list() == []
    assert p.health()["ok"] is True
    assert p.capabilities().rules is False
