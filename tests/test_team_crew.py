"""团队群聊「多老大并行」测试（app/team_crew.py + team_engine.py 并发层）。

集成用例需要本地库（docker compose，MEM_DSN）；无库显式 SKIP（不静默）。
覆盖：员工池复用/编号、消息秒回执入队（不调 LLM）、两条流程并行接待不同 boss、
流程取消、子卡绑定执行员工。
"""
from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor

import pytest

from app import team_crew as tc
from app import team_engine as te


def _db_up() -> bool:
    try:
        import psycopg
        from app.config import MEM_DSN
        with psycopg.connect(MEM_DSN, connect_timeout=5):
            return True
    except Exception:  # noqa: BLE001
        return False


needs_db = pytest.mark.skipif(not _db_up(),
                              reason="本地 MEM_DSN(41023/mem) 不可达；docker compose up -d 后重跑")

UID = "qa-teamcrew"
BOSS = "post:bossqa"
OPS = "post:opsqa"


@pytest.fixture()
def env_db():
    if not _db_up():
        pytest.skip("本地 MEM_DSN(41023/mem) 不可达；docker compose up -d 后重跑")
    from app.console import _conn
    from app.config import MEM_DSN
    with _conn(MEM_DSN) as c:
        with c.cursor() as cur:
            cur.execute("delete from mem.team_message where user_id=%s", (UID,))
            cur.execute("delete from mem.team_flow where user_id=%s", (UID,))
            cur.execute("delete from mem.team_crew where user_id=%s", (UID,))
            cur.execute("delete from mem.team_member where user_id=%s", (UID,))
            cur.execute("delete from mem.team_room where user_id=%s", (UID,))
            cur.execute("delete from mem.collab_event where user_id=%s", (UID,))
            cur.execute("delete from mem.task_run_log where user_id=%s", (UID,))
            cur.execute("delete from mem.collab_task where user_id=%s", (UID,))
            cur.execute("delete from mem.edge where user_id=%s and relation='depends-on'", (UID,))
            cur.execute("delete from mem.ai_roster where user_id=%s and id in ('qa-boss','qa-ops')",
                        (UID,))
            cur.execute("delete from mem.post where user_id=%s and id in (%s,%s)", (UID, BOSS, OPS))
            cur.execute(
                """insert into mem.ai_roster (id, user_id, name, enabled, role,
                                            health_status, last_seen_at, meta)
                   values ('qa-boss', %s, '老板通道', true, 'arbiter', 'ok', now(),
                           '{"migrated_to":"post:bossqa"}'::jsonb),
                          ('qa-ops',  %s, '运维通道', true, 'worker',  'ok', now(),
                           '{"migrated_to":"post:opsqa"}'::jsonb)
                   on conflict (id) do update set enabled=true, health_status='ok',
                                last_seen_at=now()""",
                (UID, UID))
            cur.execute(
                """insert into mem.post (id, user_id, name, title, bound_tool, enabled,
                                        role, preferred_order)
                   values (%s, %s, '总裁', '总裁', 'qa-boss', true, 'arbiter', 1),
                          (%s, %s, '运维', '运维', 'qa-ops',  true, 'worker',  10)
                   on conflict (id) do update set enabled=true, bound_tool=excluded.bound_tool""",
                (BOSS, UID, OPS, UID))
    yield UID
    with _conn(MEM_DSN) as c:
        with c.cursor() as cur:
            cur.execute("delete from mem.team_message where user_id=%s", (UID,))
            cur.execute("delete from mem.team_flow where user_id=%s", (UID,))
            cur.execute("delete from mem.team_crew where user_id=%s", (UID,))
            cur.execute("delete from mem.team_member where user_id=%s", (UID,))
            cur.execute("delete from mem.team_room where user_id=%s", (UID,))
            cur.execute("delete from mem.collab_event where user_id=%s", (UID,))
            cur.execute("delete from mem.task_run_log where user_id=%s", (UID,))
            cur.execute("delete from mem.collab_task where user_id=%s", (UID,))
            cur.execute("delete from mem.edge where user_id=%s and relation='depends-on'", (UID,))
            cur.execute("delete from mem.ai_roster where user_id=%s and id in ('qa-boss','qa-ops')",
                        (UID,))
            cur.execute("delete from mem.post where user_id=%s and id in (%s,%s)", (UID, BOSS, OPS))


@needs_db
def test_crew_pool_reuse_and_numbering(monkeypatch, env_db):
    """同一岗位：空闲员工复用；占用中再取则新建 2 号。"""
    uid = env_db
    monkeypatch.setattr(tc, "BOSS_POST_ENV", BOSS)
    c1 = tc.acquire(uid, "", tc.ROLE_BOSS, "flow-a")
    assert c1 and c1["label"] == "总裁1号" and c1["state"] == "busy"
    tc.release(c1["id"], user_id=uid)
    c2 = tc.acquire(uid, "", tc.ROLE_BOSS, "flow-b")
    assert c2["id"] == c1["id"]                      # 释放后被复用
    c3 = tc.acquire(uid, "", tc.ROLE_BOSS, "flow-c")  # c2 仍忙 → 新建
    assert c3["id"] != c1["id"]
    assert c3["label"] == "总裁2号"
    tc.release(c2["id"], user_id=uid)
    tc.release(c3["id"], user_id=uid)


@needs_db
def test_receive_message_enqueues_without_llm(monkeypatch, env_db):
    """秒回执路径：只落库+入队，绝不调用 LLM 判定。"""
    uid = env_db

    def _boom(*a, **k):  # noqa: ANN002, ANN003
        raise AssertionError("fast path must not call _judge")

    monkeypatch.setattr(te, "_judge", _boom)
    out = te.receive_message(uid, "qa-room", "我", "帮我查一下昨天的任务")
    # 查询类会走 SQL，这里换成非查询语句确保进队列分支
    out = te.receive_message(uid, "qa-room", "我", "帮我梳理一下明天的排期")
    assert out["ok"] and out["queued"] and out["flow"].startswith("flow-")
    msgs = te.message_list("qa-room", uid)["messages"]
    assert any(m["kind"] == "system" and "正在安排老大接待" in m["body"] for m in msgs)


@needs_db
def test_two_messages_parallel_two_bosses(monkeypatch, env_db):
    """两条消息并行接待：各占一名 boss，互不相同，都完成。"""
    uid = env_db
    monkeypatch.setattr(tc, "BOSS_POST_ENV", BOSS)

    def fake_chat(system: str, user: str, max_tokens: int = 2400, timeout: float = 180.0):
        if "正在群里和成员对话" in system:
            return json.dumps({"intent": "chat", "reply": "收到，明白了"}, ensure_ascii=False)
        return "交付内容\n【证据】锚点"

    monkeypatch.setattr(te, "_chat", fake_chat)
    f1 = te.receive_message(uid, "qa-room", "我", "第一件事：梳理排期")["flow"]
    f2 = te.receive_message(uid, "qa-room", "我", "第二件事：写周报")["flow"]

    with ThreadPoolExecutor(max_workers=2) as pool:
        # 必须两个都先 submit：逐个 .result() 会退化成串行（前者跑完释放，
        # 后者复用了同一名员工），就测不出并行抢员工了。
        j1 = pool.submit(te.run_flow, f1, uid)
        j2 = pool.submit(te.run_flow, f2, uid)
        r1 = j1.result(timeout=60)
        r2 = j2.result(timeout=60)
    assert r1.get("ok") and r2.get("ok"), (r1, r2)
    assert r1["crew"] != r2["crew"]
    assert {r1["crew"], r2["crew"]} == {"总裁1号", "总裁2号"}
    rows = tc.flow_list(uid)
    done = [f for f in rows if f["id"] in (f1, f2)]
    assert len(done) == 2 and all(f["state"] == "done" for f in done)
    bodies = [m["body"] for m in te.message_list("qa-room", uid)["messages"]]
    assert sum(1 for b in bodies if "收到，明白了" in b) == 2


@needs_db
def test_flow_cancel_before_run(env_db):
    uid = env_db
    flow = tc.flow_create(uid, "qa-room", 0)
    out = tc.flow_cancel(flow["id"], uid)
    assert out["ok"] and out["state"] == "cancelled"
    res = te.run_flow(flow["id"], uid)
    assert not res.get("ok")                        # 已取消的流程不再接待


@needs_db
def test_worker_node_binds_crew(monkeypatch, env_db):
    """子卡带 want_post 时分配运维员工，跑完释放回空闲。"""
    uid = env_db
    monkeypatch.setattr(tc, "BOSS_POST_ENV", BOSS)
    replies = {
        "brief": json.dumps({"background": "bg", "goal": "g", "constraints": [],
                             "acceptance": ["可核验"], "deliverables": ["报告"]},
                            ensure_ascii=False),
        "plan": json.dumps([{"title": "步骤一", "assignee": "运维", "deps": []}],
                           ensure_ascii=False),
        "run": "交付内容正文\n【证据】锚点",
    }

    def fake_chat(system: str, user: str, max_tokens: int = 2400, timeout: float = 180.0):
        if "任务卡交底" in system:
            return replies["brief"]
        if "工作节点" in system:
            return replies["plan"]
        return replies["run"]

    monkeypatch.setattr(te, "_chat", fake_chat)
    te.room_get(uid, "qa-room")
    flow = te.spawn_task_flow("qa-room", uid, "做一件事", "测试任务")
    sub = flow["nodes"][0]["id"]
    row = te._one("select want_post from mem.collab_task where user_id=%s and id=%s", (uid, sub))
    assert row["want_post"] == OPS
    out = te._execute_node(sub, uid)
    assert out.get("ok"), out
    crew = tc.crew_list(uid, post_id=OPS)
    assert len(crew) == 1 and crew[0]["label"] == "运维1号"
    assert crew[0]["state"] == "idle"               # 跑完即释放，可被下一张卡复用


@needs_db
def test_scheduler_end_to_end_two_bosses(monkeypatch, env_db):
    """端到端：两条消息 → scheduler_tick 排队接待 → 各拆一张卡 →
    子卡经 worker 池由运维员工执行完。验证队列/双池/回流全链路。"""
    import time

    uid = env_db
    monkeypatch.setattr(tc, "BOSS_POST_ENV", BOSS)
    replies = {
        "judge": '{"intent":"task","reply":"收到","title":"排期任务"}',
        "brief": json.dumps({"background": "bg", "goal": "g", "constraints": [],
                             "acceptance": ["可核验"], "deliverables": ["报告"]},
                            ensure_ascii=False),
        "plan": json.dumps([{"title": "步骤一", "assignee": "运维", "deps": []}],
                           ensure_ascii=False),
        "run": "交付内容正文\n【证据】锚点",
    }

    def fake_chat(system: str, user: str, max_tokens: int = 2400, timeout: float = 180.0):
        if "正在群里和成员对话" in system:
            return replies["judge"]
        if "任务卡交底" in system:
            return replies["brief"]
        if "工作节点" in system:
            return replies["plan"]
        return replies["run"]

    monkeypatch.setattr(te, "_chat", fake_chat)
    te.room_get(uid, "qa-room")
    f1 = te.receive_message(uid, "qa-room", "我", "第一件事：安排排期")["flow"]
    f2 = te.receive_message(uid, "qa-room", "我", "第二件事：写周报")["flow"]

    deadline = time.time() + 30
    while time.time() < deadline:
        te.scheduler_tick(uid)
        rows = {f["id"]: f["state"] for f in tc.flow_list(uid)}
        subs = te._rows("select id, state from mem.collab_task where user_id=%s "
                        "and parent_card <> ''", (uid,))
        if (rows.get(f1) == "done" and rows.get(f2) == "done"
                and len(subs) >= 2 and all(s["state"] == "done" for s in subs)):
            break
        time.sleep(0.25)

    rows = {f["id"]: f for f in tc.flow_list(uid)}
    assert rows[f1]["state"] == "done", rows[f1]
    assert rows[f2]["state"] == "done", rows[f2]
    assert rows[f1]["main_card"] and rows[f2]["main_card"]
    assert rows[f1]["main_card"] != rows[f2]["main_card"]
    bosses = {rows[f1]["crew_id"], rows[f2]["crew_id"]}
    assert bosses != {""}
    crews = {c["id"]: c["label"] for c in tc.crew_list(uid, role=tc.ROLE_BOSS)}
    assert {crews.get(x) for x in bosses} == {"总裁1号", "总裁2号"}
    # 两张子卡同时就绪、没有空闲执行员工 → 按岗位上下文各建一名（1 号/2 号）。
    workers = tc.crew_list(uid, post_id=OPS)
    assert {w["label"] for w in workers} == {"运维1号", "运维2号"}
    assert all(w["state"] == "idle" for w in workers)
    subs = te._rows("select id, state, crew_id from mem.collab_task "
                    "where user_id=%s and parent_card <> ''", (uid,))
    assert len(subs) == 2 and all(s["state"] == "done" and s["crew_id"] for s in subs)
    bodies = [m["body"] for m in te.message_list("qa-room", uid)["messages"]]
    assert sum(1 for b in bodies if "已建卡" in b) >= 2, bodies
    assert any("完成" in b for b in bodies), bodies
