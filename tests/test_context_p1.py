"""上下文归一 P1 离线测试（app/context_p1.py + hooks）。"""
from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone

import pytest

from app import context_p1 as cp
from app import context_engine as ce


def _item(**kw):
    row = {
        "id": "ci-1", "user_id": "owner", "scope_kind": "post", "scope_id": "post:disk-cleanup",
        "ctx_type": "procedure", "title": "任务经验：只读体检 C 盘", "body": "先体检再清理",
        "ref_path": "", "tokens_est": 20, "stability": "semi", "ctx_source": "deterministic",
        "source_refs": [], "tags": ["c盘", "清理", "体检"], "content_hash": "sha256:x",
        "version": 1, "supersedes_id": "", "quality": 0.8, "importance": 4,
        "use_count": 0, "hit_count": 0, "last_used_at": "", "status": "active",
        "reviewed_by": "", "reviewed_at": "", "review_note": "", "expires_at": "",
        "meta": {}, "created_at": datetime.now(timezone.utc), "updated_at": datetime.now(timezone.utc),
    }
    row.update(kw)
    return row


def test_derive_tags_cjk_ascii_and_overlap():
    a = cp.derive_tags("只读体检 C盘清理任务 disk_cleanup")
    b = cp.derive_tags("帮我清理C盘 disk_cleanup")
    assert "disk_cleanup" in a and "disk_cleanup" in b
    assert "清理" in (set(a) & set(b))
    assert cp.derive_tags("", extra=["Tag1", "tag1"], limit=5) == ["tag1"]
    assert len(cp.derive_tags("清理" * 100, limit=8)) <= 8


def test_post_pack_body_projects_all_fields():
    post = {
        "id": "post:disk-cleanup", "post_key": "disk-cleanup", "name": "C盘清理岗",
        "title": "磁盘清理", "duties": "只读盘点 C 盘大文件并给清理建议",
        "description": "不删用户文件", "do_rules": "先体检后清理", "dont_rules": "不删原始数据",
        "deliverable_spec": "清单+证据", "bound_tool": "opencode",
        "context_pack": {"tone": "先结论"}, "context_pack_path": "ctx/disk.md",
        "handover_doc_path": "handover/disk.md", "rules_refs": [{"path": "rules/a.md"}],
    }
    body = cp.post_pack_body(post)
    for needle in ("post:disk-cleanup", "C盘清理岗", "只读盘点", "先体检后清理", "不删原始数据",
                   "清单+证据", "先结论", "ctx/disk.md", "handover/disk.md", "rules/a.md"):
        assert needle in body


def test_affinity_score_items_ranks_and_filters():
    items = [
        _item(id="p1", scope_kind="post", scope_id="post:disk-cleanup", status="active",
              tags=["清理", "c盘", "体检"], quality=0.9, importance=5),
        _item(id="c1", scope_kind="crew", scope_id="crew-disk1", status="candidate",
              tags=["清理", "c盘"], quality=0.6, importance=3),
        _item(id="p2", scope_kind="post", scope_id="post:other", status="active",
              tags=["旅游", "美食"], quality=1.0, importance=5),
        _item(id="p3", scope_kind="post", scope_id="post:arch", status="archived",
              tags=["c盘", "清理"], quality=1.0, importance=5),
        _item(id="p4", scope_kind="post", scope_id="post:expired", status="active",
              tags=["c盘", "清理"], expires_at=(datetime.now(timezone.utc) - timedelta(days=1)).isoformat()),
        _item(id="c2", scope_kind="crew", scope_id="crew-disk1", status="active",
              tags=["c盘", "清理"], quality=0.9, importance=4),
    ]
    out = cp._affinity_score_items(items, "帮我清理C盘并做只读体检")
    assert out and out[0]["scope_kind"] == "post" and out[0]["scope_id"] == "post:disk-cleanup"
    assert out[0]["hits"] and "清理" in out[0]["hits"]
    assert "p2" not in [i for x in out for i in x["items"]]
    assert "p3" not in [i for x in out for i in x["items"]]
    assert "p4" not in [i for x in out for i in x["items"]]
    # crew 聚合 2 条（candidate+active）也应有分数
    crew = next((x for x in out if x["scope_id"] == "crew-disk1"), None)
    assert crew and crew["score"] > 0
    assert cp._affinity_score_items([], "清理C盘") == []
    assert cp._affinity_score_items(items, "") == []


def test_affinity_suggest_and_route(monkeypatch):
    monkeypatch.setattr(cp, "_rows", lambda sql, params=(): [
        _item(id="p1", scope_kind="post", scope_id="post:disk-cleanup", status="active",
              tags=["清理", "c盘"], quality=0.9, importance=5),
    ])
    sugs = cp.affinity_suggest("owner", "清理C盘大文件")
    assert sugs and sugs[0]["scope_id"] == "post:disk-cleanup"
    sentinel = {}
    monkeypatch.setattr(cp, "affinity_suggest", lambda *a, **k: [
        {"scope_kind": "post", "scope_id": "post:disk-cleanup", "score": 1.0,
         "hits": ["清理"], "items": ["p1"]}])
    monkeypatch.setattr(cp, "_one", lambda sql, params=(): (
        {"id": "post:disk-cleanup", "name": "C盘清理岗", "bound_tool": "opencode", "enabled": True}
        if "mem.post" in sql else None))
    route = cp.affinity_route("owner", "清理C盘")
    assert route["post_id"] == "post:disk-cleanup" and route["ai_id"] == "opencode"
    # crew 路由
    monkeypatch.setattr(cp, "affinity_suggest", lambda *a, **k: [
        {"scope_kind": "crew", "scope_id": "crew-disk1", "score": 1.0, "hits": ["清理"], "items": ["c1"]}])
    monkeypatch.setattr(cp, "_one", lambda sql, params=(): (
        {"id": "crew-disk1", "post_id": "post:disk-cleanup", "ai_id": "opencode",
         "label": "C盘清理1号", "state": "idle"} if "team_crew" in sql else None))
    route2 = cp.affinity_route("owner", "清理C盘")
    assert route2["crew_id"] == "crew-disk1" and route2["post_id"] == "post:disk-cleanup"
    # 无命中 / DB 异常返回空
    monkeypatch.setattr(cp, "_rows", lambda sql, params=(): (_ for _ in ()).throw(RuntimeError("no table")))
    monkeypatch.undo()
    monkeypatch.setattr(cp, "_rows", lambda sql, params=(): (_ for _ in ()).throw(RuntimeError("no table")))
    assert cp.affinity_suggest("owner", "清理C盘") == []
    assert cp.affinity_route("owner", "清理C盘") == {}


def test_sync_post_packs_creates_and_skips(monkeypatch):
    post = {"id": "post:disk-cleanup", "post_key": "disk-cleanup", "name": "C盘清理岗",
            "title": "磁盘清理", "duties": "只读体检 C 盘", "do_rules": "先体检",
            "enabled": True, "status": "active", "preferred_order": 20}
    sql_calls = []

    def fake_rows(sql, params=()):
        sql_calls.append(sql)
        if "from mem.post" in sql:
            return [post]
        if "from mem.ctx_item" in sql:
            return []  # 无重复
        return []

    created = []
    monkeypatch.setattr(cp, "_rows", fake_rows)
    monkeypatch.setattr(cp.ce, "create_item", lambda uid, **kw: (created.append((uid, kw)) or {
        "ok": True, "item": {"id": "ci-p1"}}))
    out = cp.sync_post_packs("owner")
    assert out["ok"] and out["created"] == ["ci-p1"] and out["skipped"] == []
    uid, kw = created[0]
    assert kw["scope_kind"] == "post" and kw["scope_id"] == "post:disk-cleanup"
    assert kw["ctx_type"] == "profile" and kw["status"] == "active" and kw["stability"] == "static"
    assert "C盘清理岗" in kw["body"] and "清理" in kw["tags"]
    # 已存在同内容 → 跳过
    monkeypatch.setattr(cp, "_rows", lambda sql, params=(): (
        [post] if "from mem.post" in sql else [{"id": "ci-old"}]))
    out2 = cp.sync_post_packs("owner")
    assert out2["created_count"] == 0 and out2["skipped"] == ["post:disk-cleanup"]


def test_extract_task_experience_creates_three_layers(monkeypatch):
    task = {"id": "t-disk-1", "state": "done", "title": "只读体检 C 盘大文件",
            "requirement": "盘点 C 盘大于1GB文件并给清理建议，不删除",
            "capability": "运维", "want_post": "post:disk-cleanup", "crew_id": "crew-disk1",
            "ai_id": "opencode", "goal_id": "", "anchor": json.dumps(
                {"chars": 120, "head": "C盘体检完成", "artifact": "大文件清单：..."}, ensure_ascii=False)}
    post = {"id": "post:disk-cleanup", "name": "C盘清理岗", "duties": "只读体检 C 盘大文件"}
    crew = {"id": "crew-disk1", "label": "C盘清理1号", "post_id": "post:disk-cleanup", "ai_id": "opencode"}

    def fake_one(sql, params=()):
        if "from mem.collab_task" in sql:
            return task
        if "from mem.team_crew" in sql:
            return crew
        if "from mem.post" in sql:
            return post
        return None

    def fake_rows(sql, params=()):
        if "from mem.task_run_log" in sql:
            return [{"event": "finish", "note": "交付 C 盘大文件清单与清理建议", "anchor": "docs/a.md"}]
        if "from mem.ctx_item" in sql:
            return []  # 无重复
        return []

    created = []
    monkeypatch.setattr(cp, "_one", fake_one)
    monkeypatch.setattr(cp, "_rows", fake_rows)
    monkeypatch.setattr(cp.ce, "create_item", lambda uid, **kw: (created.append(kw) or {
        "ok": True, "item": {"id": "ci-" + str(len(created))}}))
    out = cp.extract_task_experience("t-disk-1", "owner")
    assert out["ok"] and len(out["created"]) == 3
    assert [(c["scope_kind"], c["ctx_type"], c["status"]) for c in created] == [
        ("task", "summary", "active"),
        ("post", "procedure", "candidate"),
        ("crew", "procedure", "candidate"),
    ]
    assert all("只读体检 C 盘" in c["title"] or "只读体检" in c["body"] for c in created)
    assert all(c["tags"] and "清理" in c["tags"] for c in created)
    assert created[1]["source_refs"][0] == {"kind": "task", "id": "t-disk-1"}
    assert "大文件清单" in created[1]["body"]
    # 非 done 且非 force 跳过
    task["state"] = "claimed"
    out2 = cp.extract_task_experience("t-disk-1", "owner")
    assert out2["ok"] is False and out2.get("skipped") is True
    out3 = cp.extract_task_experience("t-disk-1", "owner", force=True)
    assert out3["ok"] is True


def test_extract_task_experience_skips_auto_continue_rounds(monkeypatch):
    task = {"id": "t-auto-1", "state": "done", "title": "第 12 轮（自动续跑）：按滚动摘要推进下一项只读审计",
            "requirement": "只读审计", "want_post": "post:mem-auditor", "crew_id": "crew-b7ce0a88",
            "ai_id": "local-qwen4", "anchor": ""}
    monkeypatch.setattr(cp, "_one", lambda sql, params=(): task if "collab_task" in sql else None)
    monkeypatch.setattr(cp, "_rows", lambda sql, params=(): [])
    monkeypatch.setattr(cp.ce, "create_item", lambda *a, **k: (_ for _ in ()).throw(AssertionError("自动续跑不应抽取")))
    out = cp.extract_task_experience("t-auto-1", "owner")
    assert out["ok"] is True and out.get("skipped") is True and out.get("reason") == "auto_continue_round"
    assert out["created"] == []
    # 人工专项任务不跳过：允许正常抽取（用 monkeypatch 阻断外层依赖，只验证不被标题规则拦截）
    task2 = {"id": "t-manual-1", "state": "done", "title": "【P1验收·只读】C盘清理交接复核",
             "requirement": "人工专项", "want_post": "post:mem-auditor", "crew_id": "", "ai_id": "local-qwen4", "anchor": ""}
    monkeypatch.setattr(cp, "_one", lambda sql, params=(): task2 if "collab_task" in sql else None)
    monkeypatch.setattr(cp, "_rows", lambda sql, params=(): [])
    created = []
    monkeypatch.setattr(cp.ce, "create_item", lambda uid, **kw: (created.append(kw) or {"ok": True, "item": {"id": "ci-x"}}))
    out2 = cp.extract_task_experience("t-manual-1", "owner")
    assert out2["ok"] and len(created) == 2  # 无 crew_id：task summary + post procedure


def test_extract_task_experience_dedupes_existing(monkeypatch):
    task = {"id": "t-1", "state": "done", "title": "任务A", "requirement": "做A", "want_post": "",
            "crew_id": "", "ai_id": "", "anchor": ""}
    monkeypatch.setattr(cp, "_one", lambda sql, params=(): task if "collab_task" in sql else None)
    monkeypatch.setattr(cp, "_rows", lambda sql, params=(): (
        [{"id": "ci-existing"}] if "from mem.ctx_item" in sql else []))
    monkeypatch.setattr(cp.ce, "create_item", lambda *a, **k: (_ for _ in ()).throw(AssertionError("不应创建")))
    out = cp.extract_task_experience("t-1", "owner")
    assert out["ok"] and out["created"] == [] and out["skipped"]
    assert out["skipped"][0]["existing"] == "ci-existing"


def test_handover_builds_snapshot_and_active_post_item(monkeypatch):
    crew = {"id": "crew-disk1", "label": "C盘清理1号", "post_id": "post:disk-cleanup", "ai_id": "opencode"}
    post = {"id": "post:disk-cleanup", "post_key": "disk-cleanup", "name": "C盘清理岗",
            "duties": "只读体检 C 盘大文件", "do_rules": "先体检"}
    open_tasks = [{"id": "t-open-1", "title": "继续补 C 盘清理清单", "state": "dispatched"}]
    items = [_item(id="ci-p1", title="岗位记忆包：C盘清理岗", ctx_type="profile", status="active")]

    def fake_one(sql, params=()):
        if "from mem.team_crew" in sql:
            return crew
        if "from mem.post" in sql:
            return post
        if "from mem.ctx_item" in sql:
            return None  # 无现有 handover
        return None

    def fake_rows(sql, params=()):
        if "from mem.collab_task" in sql:
            return open_tasks
        if "from mem.ctx_item" in sql:
            return items
        return []

    snaps = []
    monkeypatch.setattr(cp, "_one", fake_one)
    monkeypatch.setattr(cp, "_rows", fake_rows)
    monkeypatch.setattr(cp, "_latest_snapshot_for", lambda *a, **k: {
        "id": "cs-1", "summary_source": "llm", "summary_text": "上次检查点：已完成第一轮体检"})
    monkeypatch.setattr(cp.ce, "record_snapshot", lambda uid, **kw: (snaps.append(kw) or {"id": "cs-h1"}))
    created = []
    monkeypatch.setattr(cp.ce, "create_item", lambda uid, **kw: (created.append(kw) or {
        "ok": True, "item": {"id": "ci-h1"}}))
    out = cp.handover("owner", crew_id="crew-disk1", note="交给下一班", to_crew_id="crew-disk2",
                      task_id="t-old", goal_id="goal-1")
    assert out["ok"] and out["snapshot_id"] == "cs-h1" and out["item_id"] == "ci-h1"
    assert out["post_id"] == "post:disk-cleanup" and out["scope_kind"] == "post"
    assert out["open_tasks"] == ["t-open-1"]
    snap = snaps[0]
    assert snap["trigger"] == "handover" and snap["surface"] == "other"
    assert snap["summary_source"] == "manual" and snap["post_id"] == "post:disk-cleanup"
    summary = snap["summary"]
    assert summary["objective"].startswith("交接工作记忆")
    assert any("交给下一班" in x for x in summary["requirements"])
    assert any("t-open-1" in x for x in summary["active"])
    assert any("cs-1" in x for x in summary["important_context"])
    assert "上次检查点" in snap["summary_text"]
    item = created[0]
    assert item["scope_kind"] == "post" and item["scope_id"] == "post:disk-cleanup"
    assert item["ctx_type"] == "handover" and item["status"] == "active"
    assert "交接" in item["title"] and item["source_refs"][0]["snapshot_id"] == "cs-h1"


def test_register_context_p1_routes(monkeypatch):
    captured = {}

    class _MCP:
        def custom_route(self, path, methods):
            method = (methods or ["GET"])[0]
            def deco(fn):
                captured[(path, method)] = fn
                return fn
            return deco

    cp.register_context_p1(_MCP())
    for key in (("/console/api/context/posts/sync", "POST"), ("/console/api/context/extract", "POST"),
                ("/console/api/context/affinity", "POST"), ("/console/api/context/handover", "POST")):
        assert key in captured

    class _Req:
        def __init__(self, body=None, user="owner"):
            self.state = type("S", (), {"user": user})()
            self._body = body or {}
        async def json(self):
            return self._body

    monkeypatch.setattr(cp, "sync_post_packs", lambda uid, **kw: {"ok": True, "created_count": 2})
    monkeypatch.setattr(cp, "extract_task_experience", lambda tid, uid, **kw: {"ok": True, "task_id": tid})
    monkeypatch.setattr(cp, "affinity_suggest", lambda uid, text, **kw: [{"scope_kind": "post", "scope_id": "post:x"}])
    monkeypatch.setattr(cp, "affinity_route", lambda uid, text: {"post_id": "post:x"})
    monkeypatch.setattr(cp, "handover", lambda uid, **kw: {"ok": True, "snapshot_id": "cs-h"})

    async def run(path, body):
        return await captured[(path, "POST")](_Req(body))

    r1 = asyncio.run(run("/console/api/context/posts/sync", {}))
    assert r1.status_code == 200 and b"created_count" in r1.body
    r2 = asyncio.run(run("/console/api/context/extract", {"task_id": "t-1"}))
    assert r2.status_code == 200 and b"t-1" in r2.body
    r3 = asyncio.run(run("/console/api/context/extract", {}))
    assert r3.status_code == 400
    r4 = asyncio.run(run("/console/api/context/affinity", {"text": "清理C盘"}))
    assert r4.status_code == 200 and b"post:x" in r4.body
    r5 = asyncio.run(run("/console/api/context/handover", {"post_id": "post:x"}))
    assert r5.status_code == 200 and b"cs-h" in r5.body
