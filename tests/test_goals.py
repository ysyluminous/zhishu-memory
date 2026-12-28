"""长期目标 Goal 实体测试（app/goals.py）。

离线用例：状态校验 / 进度聚合 / 轮次记账 SQL / 路由挂载与参数校验；
不依赖本地 PG（本地 41023 不可用时也能跑）。
"""
from __future__ import annotations

import asyncio
import json

import pytest

from app import goals
from app import team_engine as te


# ── 纯函数 ──────────────────────────────────────────────────────────────────

def test_compute_stats_buckets_and_progress():
    tasks = [
        {"state": "done"}, {"state": "done"},
        {"state": "running"}, {"state": "dispatched"}, {"state": "claimed"},
        {"state": "pending"}, {"state": "failed"}, {"state": "escalated"},
        {"state": "cancelled"},
    ]
    s = goals.compute_stats(tasks)
    assert s["total"] == 9 and s["done"] == 2
    assert s["active"] == 3 and s["pending"] == 1
    assert s["failed"] == 2 and s["cancelled"] == 1
    assert s["progress"] == 22
    assert goals.compute_stats([])["progress"] == 0


def test_looks_like_goal_matches_long_term_only():
    assert goals.looks_like_goal("立一个长期目标：每周整理 mem 并复盘")
    assert goals.looks_like_goal("目标：三个月内把交付周期缩短一半")
    assert goals.looks_like_goal("帮我跨多轮持续跟踪这个项目")
    assert not goals.looks_like_goal("帮我整理本周任务卡并回帖")
    assert not goals.looks_like_goal("")


def test_goal_create_validation_without_db():
    with pytest.raises(ValueError):
        goals.goal_create(title="", objective="")
    with pytest.raises(ValueError):
        goals.goal_create(title="x", objective="y", status="weird")
    with pytest.raises(ValueError):
        goals._norm_status("bogus")


# ── 假 DB：只验证调用参数与状态机 ───────────────────────────────────────────

def _goal_row(**kw):
    row = {
        "id": "goal-20261226-abc123", "user_id": "owner", "title": "T",
        "objective": "O", "description": "", "status": "active", "priority": 50,
        "owner_post": "", "room_id": "team-default", "main_card": "",
        "turns_used": 0, "max_goal_turns": 20, "tokens_used": 0,
        "time_used_ms": 0, "due_at": None, "meta": {}, "created_at": None,
        "updated_at": None, "completed_at": None,
    }
    row.update(kw)
    return row


def test_goal_create_writes_expected_row(monkeypatch):
    calls: list[tuple] = []
    monkeypatch.setattr(goals, "_exec", lambda sql, params=(): calls.append((sql, params)) or 1)
    monkeypatch.setattr(goals, "goal_get",
                        lambda gid, uid=None: {"ok": True, "goal": {"id": gid, "title": "T"}})
    out = goals.goal_create(title="整理 mem", objective="每周整理 mem 并复盘",
                            priority=88, max_goal_turns=12, room_id="team-default")
    assert out["ok"] and out["goal"]["id"].startswith("goal-")
    sql, params = calls[0]
    assert "insert into mem.goal" in sql
    assert params[1] == "owner"
    assert params[2] == "整理 mem" and params[3] == "每周整理 mem 并复盘"
    assert params[4] == "" and params[5] == "active" and params[6] == 88
    assert params[10] == 12


def test_goal_update_status_complete_sets_completed_at(monkeypatch):
    row = _goal_row()
    calls: list[tuple] = []
    monkeypatch.setattr(goals, "_one", lambda sql, params=(): row)
    monkeypatch.setattr(goals, "_exec", lambda sql, params=(): calls.append((sql, params)) or 1)
    monkeypatch.setattr(goals, "goal_get",
                        lambda gid, uid=None: {"ok": True, "goal": {"id": gid, "status": "complete"}})
    out = goals.goal_update(row["id"], status="complete")
    assert out["goal"]["status"] == "complete"
    sql, params = calls[0]
    assert "completed_at=case when %s::text='complete'" in sql
    assert params[3] == "complete"
    assert params[-2:] == ("owner", row["id"])


def test_goal_update_rejects_unknown_status(monkeypatch):
    monkeypatch.setattr(goals, "_one", lambda sql, params=(): _goal_row())
    with pytest.raises(ValueError):
        goals.goal_update("goal-x", status="running")


def test_goal_record_turn_increments_and_limits(monkeypatch):
    calls: list[tuple] = []
    monkeypatch.setattr(goals, "_exec", lambda sql, params=(): calls.append((sql, params)) or 1)
    monkeypatch.setattr(goals, "_one", lambda sql, params=(): _goal_row(
        turns_used=20, max_goal_turns=20, status="turn_limited"))
    out = goals.goal_record_turn("goal-20261226-abc123", tokens=123, time_ms=456)
    assert out["turns_used"] == 20 and out["status"] == "turn_limited"
    sql, params = calls[0]
    assert "turns_used = turns_used + 1" in sql
    assert "turn_limited" in sql
    assert params == (123, 456, "owner", "goal-20261226-abc123")


def test_goal_list_auto_completes_when_all_tasks_done(monkeypatch):
    rows = [_goal_row(id="g1", status="active"), _goal_row(id="g2", status="paused")]
    upd: list[tuple] = []
    monkeypatch.setattr(goals, "_rows", lambda sql, params=(): rows if "from mem.goal" in sql else [])
    monkeypatch.setattr(goals, "_stats_map", lambda uid: {
        "g1": {"total": 3, "done": 3, "active": 0, "pending": 0,
               "failed": 0, "cancelled": 0, "progress": 100},
    })
    monkeypatch.setattr(goals, "_exec", lambda sql, params=(): upd.append((sql, params)) or 1)
    out = goals.goal_list("owner")
    g1 = [g for g in out["goals"] if g["id"] == "g1"][0]
    g2 = [g for g in out["goals"] if g["id"] == "g2"][0]
    assert g1["status"] == "complete" and g1["progress"] == 100
    assert g2["status"] == "paused"
    assert len(upd) == 1 and "status='complete'" in upd[0][0]


def test_goal_link_task_rejects_missing_goal(monkeypatch):
    monkeypatch.setattr(goals, "_one", lambda sql, params=(): None)
    with pytest.raises(ValueError):
        goals.goal_link_task("goal-x", "t-20261226-abc123")


# ── 路由挂载与鉴权外参数校验 ─────────────────────────────────────────────────

class _FakeReq:
    def __init__(self, params=None, body=None, user=None):
        self.state = type("State", (), {"user": user})()
        self.query_params = params or {}
        self._body = body or {}

    async def json(self):
        return self._body


def test_register_goals_routes_and_errors(monkeypatch):
    captured: dict = {}

    class _MCP:
        def custom_route(self, path, methods):
            def deco(fn):
                captured[path] = fn
                return fn
            return deco

    goals.register_goals(_MCP())
    for p in ("/console/api/goals", "/console/api/goals/detail",
              "/console/api/goals/create", "/console/api/goals/update",
              "/console/api/goals/link-task", "/console/api/goals/query"):
        assert p in captured

    monkeypatch.setattr(goals, "goal_list",
                        lambda **kw: {"ok": True, "goals": [{"id": "g1"}],
                                      "echo": kw.get("status")})
    r = captured["/console/api/goals"](_FakeReq({"status": "active", "limit": "10"}, user="owner"))
    assert r.status_code == 200 and b"g1" in r.body

    r = captured["/console/api/goals/detail"](_FakeReq({}, user="owner"))
    assert r.status_code == 404  # 空 id → ValueError → 404

    async def _create():
        return await captured["/console/api/goals/create"](
            _FakeReq(body={"objective": "x"}, user="owner"))

    monkeypatch.setattr(goals, "goal_create", lambda **kw: {"ok": True, "goal": {"id": "g2"}})
    r2 = asyncio.run(_create())
    assert r2.status_code == 200 and b"g2" in r2.body

    async def _update():
        return await captured["/console/api/goals/update"](
            _FakeReq(body={"id": "g2", "status": "paused"}, user="owner"))

    monkeypatch.setattr(goals, "goal_update",
                        lambda **kw: {"ok": True, "goal": {"id": kw["goal_id"], "status": kw["status"]}})
    r3 = asyncio.run(_update())
    assert r3.status_code == 200 and b"paused" in r3.body

    async def _bad_update():
        return await captured["/console/api/goals/update"](
            _FakeReq(body={"id": "g2", "status": "bad"}, user="owner"))

    def _raise_bad(**kw):
        raise ValueError("status 非法")

    monkeypatch.setattr(goals, "goal_update", _raise_bad)
    r4 = asyncio.run(_bad_update())
    assert r4.status_code == 400


# ── team_engine 目标意图与确定性查询 ─────────────────────────────────────────

def test_parse_intent_accepts_goal():
    intent, reply, title = te._parse_intent(
        '{"intent":"goal","reply":"收到，立目标","title":"持续整理 mem"}')
    assert intent == "goal" and title == "持续整理 mem"


def test_parse_query_intent_goals():
    assert te.parse_query_intent("查一下目标进度") == "goals"
    assert te.parse_query_intent("有哪些长期目标") == "goals"
    assert te.parse_query_intent("查看目标并执行整理") == ""   # 含执行动词 → 走任务/目标通道


def test_team_query_goals_renders(monkeypatch):
    monkeypatch.setattr(te, "parse_query_intent", lambda q: "goals")
    monkeypatch.setattr(goals, "goal_query",
                        lambda uid, kw, lim: {"ok": True, "goals": [
                            {"id": "goal-1", "title": "持续整理 mem", "status": "active",
                             "progress": 40, "task_count": 5, "done_count": 2,
                             "main_card": "t-1", "updated_at": ""}]})
    res = te.team_query("owner", "查一下 整理 mem 目标进度")
    assert res["target"] == "goals" and res["count"] == 1
    text = te.render_query_reply(res)
    assert "goal-1" in text and "40%" in text and "2/5" in text


def test_start_goal_flow_links_goal_and_records_turn(monkeypatch):
    seen: dict = {}
    monkeypatch.setattr(goals, "goal_create", lambda **kw: (
        seen.update(create=kw) or {"ok": True, "goal": {"id": "goal-1"}}))
    def _fake_spawn(room, uid, text, title, sender="", ctx="", goal_id="", model_policy=None):
        seen["spawn"] = {"goal_id": goal_id, "title": title, "model_policy": model_policy}
        return {"ok": True, "created": "t-abc", "nodes": [], "dispatched": []}

    monkeypatch.setattr(te, "spawn_task_flow", _fake_spawn)
    monkeypatch.setattr(goals, "goal_record_turn",
                        lambda gid, tokens=0, time_ms=0, user_id=None:
                        seen.update(turn={"gid": gid, "time_ms": time_ms}))
    monkeypatch.setattr(goals, "goal_update",
                        lambda gid, **kw: seen.update(update=kw) or {"ok": True})
    out = te._start_goal_flow("team-default", "owner", "长期目标：持续整理 mem",
                              "持续整理 mem", "总裁1号", "", "post:boss")
    assert out["goal_id"] == "goal-1" and out["created"] == "t-abc"
    assert seen["spawn"]["goal_id"] == "goal-1"
    assert seen["turn"]["gid"] == "goal-1" and seen["turn"]["time_ms"] >= 0
    assert seen["update"]["main_card"] == "t-abc"
