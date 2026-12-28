"""任务卡工作日志子表离线测试（app/work_log.py + 迁移静态检查）。"""
from __future__ import annotations

import asyncio
import json
import pathlib
from datetime import datetime, timezone

import pytest

from app import work_log as wl


class _Req:
    def __init__(self, params=None, body=None, user="owner"):
        self.state = type("S", (), {"user": user})()
        self.query_params = params or {}
        self._body = body or {}

    async def json(self):
        return self._body


def _row(**kw):
    now = datetime.now(timezone.utc)
    row = {
        "id": 101, "user_id": "owner", "task_id": "t-1", "seq": 3, "ai_id": "local-qwen4",
        "post_id": "post:mem-auditor", "model": "qwen4-35b-a3b-gsq-rco-iq3_xxs", "vendor": "local",
        "phase": "model_output", "event": "log", "level": "info", "title": "模型输出",
        "note": "输出 2296 字，耗时 15.4s", "detail": {"chars": 2296, "elapsed_s": 15.4,
        "usage": {"total_tokens": 4769}},
        "anchor": "docs/software-reports/audit/t-1.md", "duration_ms": 15400,
        "started_at": now, "ended_at": now, "created_at": now,
        "task_title": "第 12 轮", "task_state": "done", "post_name": "会话与数据审计岗",
        "ai_name": "本地 Qwen4 审计员",
    }
    row.update(kw)
    return row


def test_clean_detail_caps_and_view_jsonb():
    assert wl._clean_detail({"a": 1}) == {"a": 1}
    d = wl._clean_detail("x")
    assert d == {"value": "x"}
    huge = wl._clean_detail({"x": "a" * 10000})
    assert huge["truncated"] is True and len(huge["preview"]) == 4000
    v = wl._view(_row(detail=json.dumps({"chars": 5}, ensure_ascii=False)))
    assert v["detail"] == {"chars": 5} and v["id"] == 101 and v["seq"] == 3
    assert v["task_title"] == "第 12 轮" and v["ai_name"] == "本地 Qwen4 审计员"
    assert v["started_at"].startswith("20")


def test_add_log_validates_and_inserts(monkeypatch):
    task = {"id": "t-1", "title": "第 12 轮", "state": "done",
            "want_post": "post:mem-auditor", "ai_id": "local-qwen4"}
    calls = []

    def fake_one(sql, params=()):
        calls.append((sql, params))
        if "from mem.collab_task" in sql:
            return task
        if "insert into mem.task_work_log" in sql:
            # insert params order: user,task, uid,task, aid,pid,model,vendor,phase,event,level,title,note,detail,anchor,dur,started,ended
            p = params
            return _row(task_id=p[1], ai_id=p[4], post_id=p[5], model=p[6], vendor=p[7],
                        phase=p[8], event=p[9], level=p[10], title=p[11], note=p[12],
                        detail=p[13], anchor=p[14], duration_ms=p[15], seq=1)
        return None

    monkeypatch.setattr(wl, "_one", fake_one)
    out = wl.add_log("owner", task_id="t-1", phase="model_output", title="模型输出",
                     note="输出 N 字", detail={"chars": 100}, duration_ms=1200,
                     model="qwen4-35b-a3b-gsq-rco-iq3_xxs", vendor="local")
    assert out["ok"] and out["id"] == 101 and out["log"]["task_title"] == "第 12 轮"
    ins = [c for c in calls if "insert into mem.task_work_log" in c[0]][0]
    assert ins[1][4] == "local-qwen4" and ins[1][5] == "post:mem-auditor"  # 任务默认值补齐
    assert ins[1][8] == "model_output" and ins[1][12] == "输出 N 字"
    assert '"chars": 100' in ins[1][13] and ins[1][15] == 1200
    # 校验失败
    with pytest.raises(ValueError):
        wl.add_log("owner", task_id="")
    with pytest.raises(ValueError):
        wl.add_log("owner", task_id="t-1", level="fatal")
    with pytest.raises(ValueError):
        wl.add_log("owner", task_id="t-1", duration_ms="abc")
    monkeypatch.setattr(wl, "_one", lambda sql, params=(): None)
    with pytest.raises(ValueError):
        wl.add_log("owner", task_id="t-missing")


def test_list_logs_filters_sql_and_view(monkeypatch):
    calls = []

    def fake_rows(sql, params=()):
        calls.append((sql, params))
        return [_row()]

    monkeypatch.setattr(wl, "_rows", fake_rows)
    out = wl.list_logs("owner", task_id="t-1", ai_id="local-qwen4", post_id="post:mem-auditor",
                       model="qwen4-35b", phase="model_output", level="info", q="50%_a",
                       since_id=5, limit=20, offset=10, order="asc")
    assert out["ok"] and out["count"] == 1 and out["logs"][0]["task_id"] == "t-1"
    sql, params = calls[0]
    for frag in ("task_id=%s", "ai_id=%s", "post_id=%s", "model=%s", "phase=%s", "level=%s",
                 "id > %s", "order by w.id asc", "limit %s offset %s", "left join mem.collab_task",
                 "left join mem.post", "left join mem.ai_roster"):
        assert frag in sql, frag
    assert "50\\%\\_a" in params[-5]  # LIKE 转义
    assert params[-2:] == (20, 10) and params[0] == "owner" and params[-3] == 5
    # 默认 desc / limit clamp；非法 order 不会注入
    calls.clear()
    out2 = wl.list_logs("owner", limit=9999, order="asc; drop table")
    sql2, params2 = calls[0]
    assert "order by w.id desc" in sql2 and params2[-2] == 500 and out2["order"] == "desc"
    # 单任务时间线 asc
    calls.clear()
    wl.list_logs("owner", task_id="t-1", order="asc")
    assert "order by w.id asc" in calls[0][0]


def test_facets_groups_and_graceful_failure(monkeypatch):
    def fake_rows(sql, params=()):
        if "from mem.task_work_log w" in sql and "ai_id" in sql and "join mem.ai_roster" in sql:
            return [{"id": "local-qwen4", "name": "本地 Qwen4 审计员", "n": 266, "last_at": datetime.now(timezone.utc)}]
        if "from mem.task_work_log w" in sql and "join mem.post" in sql:
            return [{"id": "post:mem-auditor", "name": "会话与数据审计岗", "n": 266, "last_at": datetime.now(timezone.utc)}]
        if "from mem.task_work_log w" in sql and "w.model" in sql:
            return [{"id": "qwen4-35b", "name": "", "n": 266, "last_at": datetime.now(timezone.utc)}]
        if "select phase" in sql:
            return [{"phase": "model_output", "n": 266}]
        if "select level" in sql:
            return [{"level": "info", "n": 266}]
        return []

    monkeypatch.setattr(wl, "_rows", fake_rows)
    out = wl.facets("owner")
    assert out["ok"]
    assert out["ai"][0]["id"] == "local-qwen4" and out["ai"][0]["name"] == "本地 Qwen4 审计员"
    assert out["posts"][0]["id"] == "post:mem-auditor" and out["posts"][0]["count"] == 266
    assert out["models"][0]["id"] == "qwen4-35b"
    assert out["phases"][0]["id"] == "model_output" and out["levels"][0]["id"] == "info"
    monkeypatch.setattr(wl, "_rows", lambda sql, params=(): (_ for _ in ()).throw(RuntimeError("no table")))
    bad = wl.facets("owner")
    assert bad["ok"] is False and "失败" in bad["error"]


def test_register_work_log_routes(monkeypatch):
    captured = {}

    class _MCP:
        def custom_route(self, path, methods):
            method = (methods or ["GET"])[0]
            def deco(fn):
                captured[(path, method)] = fn
                return fn
            return deco

    wl.register_work_log(_MCP())
    for key in (("/console/api/collab/task/work-log", "POST"),
                ("/console/api/collab/work-logs", "GET"),
                ("/console/api/collab/work-logs/facets", "GET")):
        assert key in captured

    monkeypatch.setattr(wl, "add_log", lambda uid, **kw: {"ok": True, "id": 9, "seq": 1, "log": {"phase": kw.get("phase")}})
    r = asyncio.run(captured[("/console/api/collab/task/work-log", "POST")](
        _Req(body={"task_id": "t-1", "phase": "prompt", "note": "ok"})))
    assert r.status_code == 200 and b'"id":9' in r.body
    r_bad = asyncio.run(captured[("/console/api/collab/task/work-log", "POST")](_Req(body=["x"])))
    assert r_bad.status_code == 400

    monkeypatch.setattr(wl, "list_logs", lambda uid, **kw: {"ok": True, "logs": [], "filters": kw})
    r2 = captured[("/console/api/collab/work-logs", "GET")](
        _Req({"task_id": "t-1", "ai_id": "local-qwen4", "limit": "20", "order": "asc"}))
    assert r2.status_code == 200 and b'"ok":true' in r2.body.lower()

    monkeypatch.setattr(wl, "facets", lambda uid: {"ok": True, "ai": [], "posts": [], "models": []})
    r3 = captured[("/console/api/collab/work-logs/facets", "GET")](_Req())
    assert r3.status_code == 200 and b'"ai":[]' in r3.body


def test_work_log_migration_files_and_readme():
    root = pathlib.Path(__file__).resolve().parent.parent
    mig = root / "migrations" / "2026-12-27-task-work-log.sql"
    rb = root / "migrations" / "2026-12-27-task-work-log-rollback.sql"
    assert mig.exists() and rb.exists()
    sql = mig.read_text(encoding="utf-8").lower()
    rb_sql = rb.read_text(encoding="utf-8").lower()
    assert "create table if not exists mem.task_work_log" in sql
    for col in ("task_id", "seq", "ai_id", "post_id", "model", "vendor", "phase", "event",
                "level", "title", "note", "detail", "anchor", "duration_ms", "started_at",
                "ended_at", "created_at"):
        assert col in sql
    for idx in ("idx_task_work_log_task", "idx_task_work_log_ai", "idx_task_work_log_post",
                "idx_task_work_log_model", "idx_task_work_log_created"):
        assert idx in sql
    assert "drop table if exists mem.task_work_log" in rb_sql
    assert "_bak_task_work_log_20261227" in rb_sql
    readme = (root / "migrations" / "README.md").read_text(encoding="utf-8")
    assert "2026-12-27-task-work-log.sql" in readme
