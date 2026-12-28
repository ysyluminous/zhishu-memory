"""上下文归一 P2 离线测试（app/context_p2.py）。"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from app import context_p2 as cp2


def _it(**kw):
    row = {
        "id": "ci-1", "user_id": "owner", "scope_kind": "post", "scope_id": "post:disk-cleanup",
        "ctx_type": "procedure", "title": "经验", "body": "b", "tokens_est": 20,
        "status": "candidate", "quality": 0.65, "importance": 4, "source_refs": [{"kind": "task", "id": "t1"}],
        "content_hash": "h1", "expires_at": "", "supersedes_id": "",
        "updated_at": datetime.now(timezone.utc), "created_at": datetime.now(timezone.utc),
    }
    row.update(kw)
    return row


def test_inventory_counts_and_duplicates():
    now = datetime(2026, 12, 26, 12, 0, tzinfo=timezone.utc)
    items = [
        _it(id="a", status="candidate", tokens_est=30, quality=0.6),
        _it(id="b", status="active", tokens_est=50, quality=0.9, content_hash="h2"),
        _it(id="c", status="pinned", tokens_est=10, quality=0.8, scope_kind="crew", scope_id="crew-1",
            ctx_type="profile", content_hash="h3", source_refs=[]),
        _it(id="d", status="archived", tokens_est=0, quality=0.1, content_hash="h1"),
        _it(id="e", status="stale", tokens_est=5, quality=0.4, expires_at=(now - timedelta(days=1)).isoformat(),
            source_refs=[]),
        _it(id="f", status="candidate", tokens_est=25, quality=0.5, content_hash="h1"),  # 与 a 重复
    ]
    inv = cp2.inventory(items, now=now)
    assert inv["total"] == 6 and inv["candidate"] == 2
    assert inv["by_status"] == {"active": 1, "archived": 1, "candidate": 2, "pinned": 1, "stale": 1}
    assert inv["by_scope_kind"]["post"] == 5 and inv["by_scope_kind"]["crew"] == 1
    assert inv["by_ctx_type"]["procedure"] == 5 and inv["by_ctx_type"]["profile"] == 1
    assert inv["tokens_total"] == 120 and inv["tokens_by_scope"]["post"] == 110
    assert inv["no_source_refs_count"] == 2
    assert inv["expired_count"] == 1
    assert inv["duplicate_groups"] == 1
    assert inv["low_quality_count"] == 2
    assert inv["avg_quality"] == round((0.6 + 0.9 + 0.8 + 0.1 + 0.4 + 0.5) / 6, 4)


def test_plan_actions_promote_duplicate_expire_reject():
    now = datetime(2026, 12, 26, 12, 0, tzinfo=timezone.utc)
    items = [
        _it(id="good", status="candidate", quality=0.65, importance=4, content_hash="hgood"),
        _it(id="low", status="candidate", quality=0.2, importance=3, source_refs=[], content_hash="hlow"),
        _it(id="act", status="active", quality=0.9, importance=5, content_hash="h1"),
        _it(id="dup-cand", status="candidate", quality=0.8, importance=4, content_hash="h1"),
        _it(id="dup-cand2", status="candidate", quality=0.5, importance=3, content_hash="h1"),
        _it(id="exp", status="active", quality=0.9, importance=5, content_hash="hexp",
            expires_at=(now - timedelta(hours=1)).isoformat()),
        _it(id="arch", status="archived", quality=1.0, importance=5, content_hash="harch"),
        _it(id="weak-src", status="candidate", quality=0.65, importance=4, source_refs=[], content_hash="hweak"),
        _it(id="low-imp", status="candidate", quality=0.9, importance=2, content_hash="himp"),
    ]
    acts = cp2.plan_actions(items, now=now)
    by_id = {a["id"]: a for a in acts}
    assert by_id["good"]["action"] == "promote" and by_id["good"]["to_status"] == "active"
    assert by_id["low"]["action"] == "reject" and by_id["low"]["to_status"] == "rejected"
    assert by_id["exp"]["action"] == "stale" and by_id["exp"]["to_status"] == "stale"
    assert by_id["dup-cand"]["action"] == "archive" and by_id["dup-cand"]["to_status"] == "archived"
    assert by_id["dup-cand"]["reason"] == "duplicate_of:act"
    assert by_id["dup-cand2"]["action"] == "archive" and by_id["dup-cand2"]["reason"] == "duplicate_of:act"
    assert "arch" not in by_id
    assert "weak-src" not in by_id  # 有质量但无来源不升级不拒绝
    assert "low-imp" not in by_id
    # 所有动作都是软状态迁移，绝不出现 delete
    assert all(a["action"] in ("promote", "archive", "stale", "reject") for a in acts)


def test_audit_queries_and_counts(monkeypatch):
    rows = [_it(id="a", status="candidate"), _it(id="b", status="archived", quality=0.2)]
    calls = []

    def fake_rows(sql, params=()):
        calls.append((sql, params))
        return rows

    monkeypatch.setattr(cp2, "_rows", fake_rows)
    out = cp2.audit("owner", scope_kind="post", scope_id="post:disk-cleanup")
    assert out["ok"] and out["inventory"]["total"] == 2
    assert out["planned_actions"] == 1 and out["action_counts"] == {"promote": 1}
    assert "scope_kind=%s" in calls[0][0] and "scope_id=%s" in calls[0][0]


def test_defrag_scan_apply_calls_review_soft_only(monkeypatch):
    rows = [
        _it(id="good", status="candidate", quality=0.65, importance=4, content_hash="hgood"),
        _it(id="dup", status="candidate", quality=0.4, importance=3, content_hash="hgood"),
        _it(id="exp", status="active", quality=0.9, importance=5, content_hash="hexp",
            expires_at=(datetime.now(timezone.utc) - timedelta(days=1)).isoformat()),
    ]
    monkeypatch.setattr(cp2, "_rows", lambda sql, params=(): rows)
    reviews = []

    def fake_review(uid, item_id, **kw):
        reviews.append((uid, item_id, kw))
        return {"ok": True, "item": {"id": item_id, "status": kw.get("status")}}

    monkeypatch.setattr(cp2.ce, "review_item", fake_review)
    # scan only：不调用 review
    scan = cp2.defrag_scan("owner", apply=False)
    assert scan["ok"] and scan["applied"] is False and scan["applied_count"] == 0
    assert scan["actions_total"] == 3 and reviews == []
    # apply：软状态迁移 + reviewer/note 留痕
    res = cp2.defrag_scan("owner", apply=True, reviewer="post:mem-auditor")
    assert res["applied"] is True and res["applied_count"] == 3 and not res["errors"]
    assert {r[1] for r in reviews} == {"dup", "good", "exp"}
    for uid, item_id, kw in reviews:
        assert uid == "owner" and kw["status"] in ("archived", "active", "stale")
        assert kw["reviewed_by"] == "post:mem-auditor" and "P2 defrag" in kw["review_note"]
        assert "delete" not in str(kw).lower()
    # 非法 reviewer / 空 reviewer 拒绝
    with pytest.raises(ValueError):
        cp2.defrag_scan("owner", apply=True, reviewer="")
    with pytest.raises(ValueError):
        cp2.defrag_scan("owner", apply=True, reviewer="random")
    # 截断
    rows_reset = [dict(x) for x in rows]
    monkeypatch.setattr(cp2, "_rows", lambda sql, params=(): rows_reset)
    small = cp2.defrag_scan("owner", apply=False, limit=1)
    assert len(small["actions"]) == 1 and small["truncated"] is True


def test_register_context_p2_routes(monkeypatch):
    captured = {}

    class _MCP:
        def custom_route(self, path, methods):
            method = (methods or ["GET"])[0]
            def deco(fn):
                captured[(path, method)] = fn
                return fn
            return deco

    cp2.register_context_p2(_MCP())
    for key in (("/console/api/context/audit", "GET"), ("/console/api/context/defrag/scan", "POST"),
                ("/console/api/context/defrag/apply", "POST")):
        assert key in captured

    class _Req:
        def __init__(self, params=None, body=None, user="owner"):
            self.state = type("S", (), {"user": user})()
            self.query_params = params or {}
            self._body = body or {}
        async def json(self):
            return self._body

    monkeypatch.setattr(cp2, "audit", lambda *a, **k: {"ok": True, "inventory": {"total": 3}})
    r = captured[("/console/api/context/audit", "GET")](_Req({"scope_kind": "post"}))
    assert r.status_code == 200 and b'"total":3' in r.body

    monkeypatch.setattr(cp2, "defrag_scan", lambda *a, **k: {"ok": True, "applied": k.get("apply", False)})
    async def run(path, body):
        return await captured[(path, "POST")](_Req(body=body))

    r2 = asyncio.run(run("/console/api/context/defrag/scan", {"scope_kind": "post"}))
    assert r2.status_code == 200 and b'"applied":false' in r2.body.lower()
    r3 = asyncio.run(run("/console/api/context/defrag/apply", {"reviewer": "post:mem-auditor"}))
    assert r3.status_code == 200 and b'"applied":true' in r3.body.lower()
