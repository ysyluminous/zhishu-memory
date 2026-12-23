"""团队群聊引擎测试（app/team_engine.py）。

离线部分（默认可跑）：JSON 抽取 / 意图解析 / _chat 的推理预算加倍重试。
集成部分（需要本地 MEM_DSN，见 docker/compose.yml 的 pg16 41023）：
    建卡拆 DAG → 派单 → 带岗位记忆执行 → 消息流落库。
本机无 Docker 时集成用例显式 SKIP 并打印原因（不静默）。
"""
from __future__ import annotations

import io
import json

import pytest

from app import team_engine as te


# ── 离线：JSON 与意图 ───────────────────────────────────────────────────────

def test_pick_json_accepts_fenced_and_rejects_garbage():
    assert te._pick_json('```json\n{"intent":"task","title":"T"}\n```')["title"] == "T"
    assert te._pick_json('好的 {"intent":"chat"} 以上')["intent"] == "chat"
    assert te._pick_json("没有 json") is None
    assert te._pick_json("[1,2]") is None          # 数组不是对象
    assert te._pick_json("{坏 json") is None


def test_parse_intent_normalizes():
    assert te._parse_intent('{"intent":"task","reply":"收到","title":"梳理MEM"}')[0] == "task"
    assert te._parse_intent('{"intent":"weird","reply":"嗯"}')[0] == "chat"   # 非法归 chat
    assert te._parse_intent("完全垃圾")[0] == "chat"


def test_pick_array_accepts_fenced_and_bare():
    arr = te._pick_array('```json\n[{"title":"a","deps":[]}]\n```')
    assert arr == [{"title": "a", "deps": []}]
    # 前后有废话时正则抓最大 [ ... ] 块
    arr2 = te._pick_array('好的，计划如下：[{"title":"x","deps":[0]}, {"title":"y","deps":[0]}] 以上')
    assert [x["title"] for x in arr2] == ["x", "y"]
    assert te._pick_array("没有数组") is None
    assert te._pick_array("{'a':1}") is None        # 对象不是数组
    assert te._pick_array("[坏 json") is None


# ── 离线：LLM 预算加倍重试 ──────────────────────────────────────────────────

class _FakeResp:
    def __init__(self, payload: dict):
        self._data = json.dumps(payload).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self):
        return self._data


def _fake_endpoint(monkeypatch, base="http://llm.test/v1", model="test-model",
                   key="k"):
    ep = te.llm_config.Endpoint(base=base, model=model, key=key, source="test")
    monkeypatch.setattr(te, "_endpoint", lambda: ep)


def test_chat_retries_with_double_budget_on_empty_content(monkeypatch):
    calls: list[dict] = []

    def fake_urlopen(req, timeout=0):
        body = json.loads(req.data.decode("utf-8"))
        calls.append(body)
        if len(calls) == 1:
            return _FakeResp({"choices": [{"message": {"content": ""},
                                           "finish_reason": "length"}],
                              "usage": {"completion_tokens": 900}})
        return _FakeResp({"choices": [{"message": {"content": "好了"},
                                       "finish_reason": "stop"}]})

    _fake_endpoint(monkeypatch)
    monkeypatch.setattr(te, "urlopen", fake_urlopen)
    out = te._chat("s", "u", max_tokens=1000)
    assert out == "好了"
    assert [c["max_tokens"] for c in calls] == [1000, 2000]   # 加倍重试
    assert all(c["reasoning_effort"] == "low" for c in calls)


def test_chat_raises_after_both_budgets_empty(monkeypatch):
    def fake_urlopen(req, timeout=0):
        return _FakeResp({"choices": [{"message": {"content": ""},
                                       "finish_reason": "length"}]})

    _fake_endpoint(monkeypatch)
    monkeypatch.setattr(te, "urlopen", fake_urlopen)
    with pytest.raises(RuntimeError):
        te._chat("s", "u", max_tokens=1000)


def test_chat_without_endpoint_raises(monkeypatch):
    monkeypatch.setattr(te, "_endpoint", lambda: None)
    with pytest.raises(RuntimeError):
        te._chat("s", "u")


# ── 集成（需本地库 41023；无库显式跳过）─────────────────────────────────────

def _db_up() -> bool:
    try:
        import psycopg
        from app.config import MEM_DSN
        with psycopg.connect(MEM_DSN, connect_timeout=5):
            return True
    except Exception:  # noqa: BLE001
        return False


needs_db = pytest.mark.skipif(not _db_up(),
                               reason="本地 MEM_DSN(41023/mem) 不可达；"
                                      "docker compose up -d 后重跑集成用例")


@pytest.fixture()
def qa_uid():
    return "qa-teamengine"


@pytest.fixture()
def qa_db(qa_uid):
    """集成用例专用：无本地库直接 skip（不静默、打印原因），有库则跑完自清。

    播种一条在线 roster（health_status=ok + last_seen_at 在派单窗口内），
    否则 dispatch 走「无可用 AI」把卡置 escalated——那是数据前提不满足，
    不是引擎路径。岗位记忆经 meta.migrated_to 绑 post:qa（不存在也容忍）。
    """
    if not _db_up():
        pytest.skip("本地 MEM_DSN(41023/mem) 不可达；docker compose up -d 后重跑")
    from app.console import _conn
    from app.config import MEM_DSN
    with _conn(MEM_DSN) as c:
        with c.cursor() as cur:
            cur.execute(
                """insert into mem.ai_roster (id, user_id, name, enabled, role,
                                            health_status, last_seen_at, meta)
                   values ('qa-ai', %s, '探子', true, 'worker', 'ok', now(),
                           '{"migrated_to":"post:qa"}')
                   on conflict (id) do update set enabled=true, health_status='ok',
                                last_seen_at=now(), user_id=excluded.user_id""",
                (qa_uid,))
    yield qa_uid
    with _conn(MEM_DSN) as c:
        with c.cursor() as cur:
            cur.execute("delete from mem.team_message where user_id=%s", (qa_uid,))
            cur.execute("delete from mem.team_member where user_id=%s", (qa_uid,))
            cur.execute("delete from mem.team_room where user_id=%s", (qa_uid,))
            cur.execute("delete from mem.edge where user_id=%s and relation='depends-on'", (qa_uid,))
            cur.execute("delete from mem.collab_event where user_id=%s", (qa_uid,))
            cur.execute("delete from mem.task_run_log where user_id=%s", (qa_uid,))
            cur.execute("delete from mem.collab_task where user_id=%s", (qa_uid,))
            cur.execute("delete from mem.ai_roster where user_id=%s and id='qa-ai'", (qa_uid,))


@needs_db
def test_spawn_and_run_with_fake_llm(monkeypatch, qa_db):
    """假 LLM 走完整链路：一句话 → 建主任务 → 拆 2 节点 → 派单 → 带记忆执行首节点。"""
    replies = {
        "judge": '{"intent":"task","reply":"收到","title":"测试任务"}',
        "brief": json.dumps({"background": "bg", "goal": "g",
                             "constraints": ["先调研"], "acceptance": ["可核验"],
                             "deliverables": ["报告"]}, ensure_ascii=False),
        "plan": json.dumps([{"title": "步骤一", "assignee": "", "deps": []},
                            {"title": "步骤二", "assignee": "", "deps": [0]}],
                           ensure_ascii=False),
        "run": "交付内容正文\n【证据】qa 固定锚点",
    }

    def fake_chat(system: str, user: str, max_tokens: int = 2400, timeout: float = 180.0):
        # 按各自 prompt 的独占特征串匹配（_PLAN_SYSTEM 也含「阿统」「JSON」，
        # 不能用宽泛词，否则计划会被误判成意图判定）。
        if "正在群里和成员对话" in system:
            return replies["judge"]
        if "任务卡交底" in system:
            return replies["brief"]
        if "工作节点" in system:
            return replies["plan"]
        return replies["run"]

    uid = qa_db
    monkeypatch.setattr(te, "_chat", fake_chat)
    te.room_get(uid, "qa-room")
    flow = te.spawn_task_flow("qa-room", uid, "帮我做测试任务", "测试任务")
    assert flow["ok"] and flow["created"].startswith("t-")
    assert len(flow["nodes"]) == 2
    first = flow["nodes"][0]["id"]
    out = te.run_node(first, uid)
    assert out["ok"], out
    row = te._one("select state, anchor from mem.collab_task where user_id=%s and id=%s",
                  (uid, first))
    assert row["state"] == "done"
    msgs = te.message_list("qa-room", uid)["messages"]
    assert any(m["kind"] == "ai" and m["task_id"] == flow["created"] for m in msgs)


@needs_db
def test_worker_tick_auto_runs_dispatched_nodes(monkeypatch, qa_db):
    """异步执行器：spawn 后不打 run_node，worker_tick 应自动跑完首节点、
    把交付与「已解锁并派发」写回群聊消息流，并把后继推到 dispatched。"""
    replies = {
        "judge": '{"intent":"task","reply":"收到","title":"测试任务"}',
        "brief": json.dumps({"background": "bg", "goal": "g",
                             "constraints": [], "acceptance": ["可核验"],
                             "deliverables": ["报告"]}, ensure_ascii=False),
        "plan": json.dumps([{"title": "步骤一", "assignee": "", "deps": []},
                            {"title": "步骤二", "assignee": "", "deps": [0]}],
                           ensure_ascii=False),
        "run": "交付内容正文\n【证据】qa 固定锚点",
    }

    def fake_chat(system: str, user: str, max_tokens: int = 2400, timeout: float = 180.0):
        if "正在群里和成员对话" in system:
            return replies["judge"]
        if "任务卡交底" in system:
            return replies["brief"]
        if "工作节点" in system:
            return replies["plan"]
        return replies["run"]

    uid = qa_db
    monkeypatch.setattr(te, "_chat", fake_chat)
    te.room_get(uid, "qa-room")
    flow = te.spawn_task_flow("qa-room", uid, "帮我做测试任务", "测试任务")
    out = te.worker_tick(uid)
    assert out["ok"] and flow["nodes"][0]["id"] in out["ran"], out
    row = te._one("select state from mem.collab_task where user_id=%s and id=%s",
                  (uid, flow["nodes"][0]["id"]))
    assert row["state"] == "done"
    second = te._one("select state from mem.collab_task where user_id=%s and id=%s",
                     (uid, flow["nodes"][1]["id"]))
    assert second["state"] == "dispatched"      # 后继被解锁派发
    bodies = [m["body"] for m in te.message_list("qa-room", uid)["messages"]]
    assert any("完成" in b for b in bodies), bodies
    assert any("已解锁并派发" in b for b in bodies), bodies


def test_roster_name_falls_back_to_id(monkeypatch):
    monkeypatch.setattr(te, "_one", lambda *a, **k: None)
    assert te._roster_name("") == te.MANAGER_NAME
    assert te._roster_name("ai-x") == "ai-x"


def test_task_room_falls_back(monkeypatch):
    monkeypatch.setattr(te, "_one", lambda *a, **k: None)
    assert te._task_room("t-1") == te.DEFAULT_ROOM


@needs_db
def test_chat_message_stays_chat(monkeypatch, qa_db):
    uid = qa_db
    monkeypatch.setattr(te, "_chat",
                        lambda s, u, max_tokens=2400, timeout=180.0:
                        '{"intent":"chat","reply":"你好，我在。"}')
    te.room_get(uid, "qa-room")
    # 直接复用路由内部逻辑太啰嗦，这里测 _judge + 消息落库口径
    intent, reply, _ = te._judge(["我: 在吗"], "在吗")
    assert intent == "chat" and reply == "你好，我在。"
    te.message_insert("qa-room", uid, "阿统", "ai", reply)
    assert te.message_list("qa-room", uid)["messages"][-1]["body"] == reply


# ── 离线：群聊查询意图 / 取数 / 渲染（t-20261221-46c5a7）─────────────────────

def test_parse_query_intent_targets():
    assert te.parse_query_intent("你能查询到现在的 mem 任务卡吗") == "cards"
    assert te.parse_query_intent("查一下任务卡进度") == "cards"
    assert te.parse_query_intent("查询一下岗位") == "post"
    assert te.parse_query_intent("列出成员名单") == "member"
    assert te.parse_query_intent("有哪些员工在岗") == "member"
    assert te.parse_query_intent("查一下") == "cards"                 # 没说对象默认任务卡
    assert te.parse_query_intent("帮我清理 C 盘") == ""               # 干活不是查询
    assert te.parse_query_intent("帮我看下这份文档") == ""             # 文档检索不在本分支
    assert te.parse_query_intent("查询并修复构建脚本") == ""           # 含执行动词 → 走 task
    assert te.parse_query_intent("在吗") == ""


def test_render_query_reply_cards_and_empty():
    res = {"target": "cards", "items": [
        {"id": "t-20261221-000001", "title": "测试卡", "state": "done", "owner": "妙手"},
        {"id": "t-20261221-000002", "title": "进行中卡", "state": "running", "owner": ""},
    ]}
    out = te.render_query_reply(res)
    assert "2 条任务卡" in out
    assert "t-20261221-000001" in out and "[done]" in out and "测试卡" in out
    assert "未派" in out                                    # owner 为空如实显示
    empty = te.render_query_reply({"target": "cards", "items": []})
    assert empty == "查过了：当前没有任务卡记录。"


def test_render_query_reply_post_and_member():
    p = te.render_query_reply({"target": "post", "items": [
        {"id": "post:java-backend", "name": "后端工程师", "role": "worker",
         "bound_tool": "workbuddy", "members": ["WorkBuddy"], "rules_refs": [{}]}]})
    assert "post:java-backend" in p and "成员：WorkBuddy" in p and "规则 1 条" in p
    m = te.render_query_reply({"target": "member", "items": [
        {"id": "catpaw", "name": "妙手", "vendor": "美团", "model": "LongCat",
         "health_status": "unknown", "post_name": "总裁"}]})
    assert "catpaw" in m and "岗位：总裁" in m


def test_team_query_cards_uses_sql_rows(monkeypatch):
    """team_query 必须吃真实查询行：这里用假 _rows 验证字段映射与如实渲染。"""
    captured: list[str] = []

    def fake_rows(sql, params=None):
        captured.append(str(sql))
        if "mem.ai_roster" in sql:
            return [{"id": "catpaw", "name": "妙手"}]
        if "mem.post" in sql:
            return [{"id": "post:frontend", "name": "前端"}]
        return [{"id": "t-20261221-abc123", "title": "真卡", "kind": "task",
                 "state": "pending", "want_ai": "catpaw", "want_post": "",
                 "parent_card": "", "deadline": None,
                 "created_at": None, "updated_at": None}]

    monkeypatch.setattr(te, "_rows", fake_rows)
    res = te.team_query("u1", "查询 mem 任务卡")
    assert res["target"] == "cards" and res["count"] == 1
    item = res["items"][0]
    assert item["id"] == "t-20261221-abc123" and item["owner"] == "妙手"
    assert any("mem.collab_task" in s for s in captured)      # 确实查了卡表
    assert any("mem.ai_roster" in s for s in captured)        # 花名册映射也查了
    reply = te.render_query_reply(res)
    assert "t-20261221-abc123" in reply and "真卡" in reply


# ── 离线：岗位详情聚合（t-20261221-2331ae）──────────────────────────────────

def _post_row(pid="post:frontend", name="前端", org_source="", **kw):
    """mem.post 一行（含 2026-12-21 方案 A 并入的组织层列）。"""
    row = {"id": pid, "name": name, "role": "worker", "enabled": True,
           "duties": "做页面", "rules_refs": [{"note": "边界", "path": "cloud/x.md"}],
           "context_pack_path": "ctx/front.md", "handover_doc_path": "ho/front.md",
           "bound_tool": "catpaw", "migrated_from": "", "updated_at": None,
           "post_key": str(pid).split(":", 1)[-1], "title": "前端执行",
           "description": "desc", "do_rules": "按 brief 做", "dont_rules": "不绕过验收",
           "plan_refs": [{"note": "计划", "path": "cloud/p.md"}],
           "context_pack": {"背景": "b"}, "deliverable_spec": "可构建页面",
           "status": "active", "org_source_id": org_source, "merged_at": None}
    row.update(kw)
    return row


def _fake_detail_db(post_rows, members=None, holders=None):
    """按 SQL 特征分发假行；返回 (fake_one, fake_rows)。"""
    members = members if members is not None else []
    holders = holders if holders is not None else []

    def fake_one(sql, params=None):
        if "from mem.post where" not in sql:
            return None
        if "lower(name)" in sql:
            key = str((params or ("", ""))[1]).lower()
            for r in post_rows:
                if str(r.get("name") or "").lower() == key:
                    return r
            return None
        ref = str((params or ("", ""))[1])
        for r in post_rows:
            if str(r.get("id") or "") == ref:
                return r
        if not ref.startswith("post:"):
            for r in post_rows:
                if str(r.get("id") or "") == "post:" + ref:
                    return r
        return None

    def fake_rows(sql, params=None):
        if "from mem.post_holder" in sql:
            # 真实 SQL 按 (user_id, post_id, ended_at is null) 过滤，假行同口径
            pid = str((params or ("", ""))[1])
            return [h for h in holders if str(h.get("post_id") or "") in ("", pid)]
        if "from mem.ai_roster" in sql:
            return list(members)
        return []

    return fake_one, fake_rows


def _holder(roster_id="catpaw", roster_name="妙手", **kw):
    row = {"roster_id": roster_id, "provider_desc": "Strata:18500",
           "started_at": None, "switch_reason": "", "roster_name": roster_name}
    row.update(kw)
    return row


def test_post_detail_returns_merged_fields_and_holders(monkeypatch):
    """方案 A 后：数据全部来自 mem.post + mem.post_holder，不再读 org_post。"""
    members = [{"id": "catpaw", "name": "妙手", "vendor": "美团", "model": "LongCat",
                "role": "worker", "enabled": True, "health_status": "ok"}]
    holders = [_holder(roster_id="paseo-pi", roster_name="Paseo + pi",
                       started_at=None, post_id="post:frontend"),
               _holder(post_id="post:frontend")]
    one, rows = _fake_detail_db([_post_row(org_source="post-frontend")], members, holders)
    monkeypatch.setattr(te, "_one", one)
    monkeypatch.setattr(te, "_rows", rows)

    res = te.post_detail("owner", "post:frontend")
    assert res["ok"] and res["post"]["id"] == "post:frontend"
    assert res["post"]["duties"] == "做页面" and res["post"]["bound_tool"] == "catpaw"
    assert res["post"]["rules_refs"][0]["note"] == "边界"
    # 新字段直出（老客户端忽略、新客户端可用）
    assert res["post"]["post_key"] == "frontend"
    assert res["post"]["title"] == "前端执行"
    assert res["post"]["context_pack"] == {"背景": "b"}
    assert res["post"]["org_source_id"] == "post-frontend"
    # org 段由 mem.post 新列填充（旧结构不变），且一人多职全量保留
    assert res["org"]["title"] == "前端执行" and res["org"]["status"] == "active"
    # org 段保持老客户端口径：规则引用是纯文本，不把 {note,path} 对象直接丢给端上
    assert res["org"]["rule_refs"] == ["边界"]
    assert res["post"]["rules_refs"] == [{"note": "边界", "path": "cloud/x.md"}]
    assert res["org"]["current_holder"]["roster_name"] == "Paseo + pi"
    assert [h["roster_id"] for h in res["org"]["holders"]] == ["paseo-pi", "catpaw"]
    assert [m["id"] for m in res["members"]] == ["catpaw"]


def test_post_detail_org_left_blank_without_org_source(monkeypatch):
    """未并过 org 的职能岗（如 java-backend）：org 如实留空，不拿职能层字段冒充。"""
    one, rows = _fake_detail_db([_post_row("post:java-backend", "Java·后端")])
    monkeypatch.setattr(te, "_one", one)
    monkeypatch.setattr(te, "_rows", rows)
    res = te.post_detail("owner", "java-backend")
    assert res["post"]["name"] == "Java·后端"
    assert res["post"]["org_source_id"] == ""
    assert res["org"] is None
    assert res["members"] == []


def test_post_detail_holders_empty_when_no_holder(monkeypatch):
    one, rows = _fake_detail_db([_post_row(org_source="post-frontend")])
    monkeypatch.setattr(te, "_one", one)
    monkeypatch.setattr(te, "_rows", rows)
    res = te.post_detail("owner", "frontend")
    assert res["org"]["current_holder"] is None and res["org"]["holders"] == []


def test_resolve_post_by_name_and_missing(monkeypatch):
    one, rows = _fake_detail_db([_post_row()])
    monkeypatch.setattr(te, "_one", one)
    monkeypatch.setattr(te, "_rows", rows)
    assert te.resolve_post("owner", "前端")["id"] == "post:frontend"
    assert te.resolve_post("owner", "不存在") is None
    with pytest.raises(ValueError):
        te.post_detail("owner", "不存在")


class _FakeReq:
    """够 register_team 路由用的最小请求替身（_uid 只碰 state/query_params）。"""

    def __init__(self, params):
        self.state = type("State", (), {"user": None})()
        self.query_params = params


def test_post_detail_route_registered_and_wired(monkeypatch):
    captured: dict = {}

    class _MCP:
        def custom_route(self, path, methods):
            def deco(fn):
                captured[path] = fn
                return fn
            return deco

    te.register_team(_MCP())
    assert "/console/api/team/post/detail" in captured
    handler = captured["/console/api/team/post/detail"]
    miss = handler(_FakeReq({}))
    assert miss.status_code == 400
    monkeypatch.setattr(te, "post_detail",
                        lambda uid, ref: {"ok": True, "post": {"id": ref}})
    ok = handler(_FakeReq({"post": "post:frontend"}))
    assert ok.status_code == 200 and b"post:frontend" in ok.body


# ── 离线：成员详情聚合（t-20261221-b888a7）──────────────────────────────────

def _roster_row(ai_id="catpaw", name="妙手", **kw):
    row = {"id": ai_id, "name": name, "vendor": "meituan", "model": "LongCat",
           "role": "arbiter", "tool_type": "agent", "base_url": "",
           "health_status": "ok", "current_task_id": "", "enabled": True,
           "is_free": False, "preferred_order": 10,
           "meta": {"migrated_to": "post:frontend"}, "updated_at": None}
    row.update(kw)
    return row


def _fake_member_db(roster_rows, post_rows=None, counts=None, tasks=None):
    """按 SQL 特征分发假行；返回 (fake_one, fake_rows)。"""
    post_rows = post_rows if post_rows is not None else []
    counts = counts if counts is not None else []
    tasks = tasks if tasks is not None else []

    def fake_one(sql, params=None):
        p = params or ()
        if "from mem.ai_roster where" in sql:
            ref = str(p[1])
            for r in roster_rows:
                if str(r.get("id") or "") == ref:
                    return r
            if "lower(name)" in sql:
                key = ref.lower()
                for r in roster_rows:
                    if str(r.get("name") or "").lower() == key:
                        return r
            return None
        if "from mem.post where" in sql:
            pid = str(p[1])
            for r in post_rows:
                if str(r.get("id") or "") == pid:
                    return r
            return None
        return None

    def fake_rows(sql, params=None):
        if "group by state" in sql:
            return list(counts)
        if "order by updated_at desc" in sql:
            return list(tasks)
        return []

    return fake_one, fake_rows


def test_member_detail_aggregates_profile_post_and_tasks(monkeypatch):
    one, rows = _fake_member_db(
        [_roster_row()],
        post_rows=[_post_row()],
        counts=[{"state": "done", "n": 2}, {"state": "running", "n": 1}],
        tasks=[{"id": "t-20261221-abc123", "title": "真卡", "kind": "task",
                "state": "running", "parent_card": "",
                "created_at": None, "updated_at": None}])
    monkeypatch.setattr(te, "_one", one)
    monkeypatch.setattr(te, "_rows", rows)

    res = te.member_detail("owner", "catpaw")
    assert res["ok"] and res["profile"]["id"] == "catpaw"
    assert res["profile"]["name"] == "妙手" and res["profile"]["model"] == "LongCat"
    assert res["profile"]["post_id"] == "post:frontend"
    assert res["post"]["duties"] == "做页面" and res["post"]["bound_tool"] == "catpaw"
    assert res["tasks"]["total"] == 3
    assert res["tasks"]["by_state"] == {"done": 2, "running": 1}
    assert [t["id"] for t in res["recent_tasks"]] == ["t-20261221-abc123"]


def test_resolve_member_by_name_and_missing(monkeypatch):
    one, rows = _fake_member_db([_roster_row()])
    monkeypatch.setattr(te, "_one", one)
    monkeypatch.setattr(te, "_rows", rows)
    assert te.resolve_member("owner", "妙手")["id"] == "catpaw"
    assert te.resolve_member("owner", "不存在") is None
    with pytest.raises(ValueError):
        te.member_detail("owner", "不存在")


def test_member_detail_route_registered_and_wired(monkeypatch):
    captured: dict = {}

    class _MCP:
        def custom_route(self, path, methods):
            def deco(fn):
                captured[path] = fn
                return fn
            return deco

    te.register_team(_MCP())
    assert "/console/api/team/member/detail" in captured
    handler = captured["/console/api/team/member/detail"]
    miss = handler(_FakeReq({}))
    assert miss.status_code == 400
    monkeypatch.setattr(te, "member_detail",
                        lambda uid, ref: {"ok": True, "profile": {"id": ref}})
    ok = handler(_FakeReq({"id": "catpaw"}))
    assert ok.status_code == 200 and b"catpaw" in ok.body
    # 不存在走 404 可读错误

    def _boom(uid, ref):
        raise ValueError(f"成员不存在：{ref}")

    monkeypatch.setattr(te, "member_detail", _boom)
    nf = handler(_FakeReq({"id": "ghost"}))
    assert nf.status_code == 404 and b"ghost" in nf.body
