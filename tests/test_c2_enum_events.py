"""【合规·C2】collab_event 枚举补 finish/progress + finish 写事件 + dispatch 写 run_log/清 claimed_at（t-20261209-ee374c）。

背景：review/tasklog-compliance-audit-20261207.md §5.1——规范要求执行方写
collab_event(type=finish/progress)，但表枚举曾无这两个值，AI 只能写 note 顶替，
全量 done 合规率 60.4%。枚举迁移已于 2026-12-07 落地（migrations/
2026-12-07-collab-event-finish-progress.sql，线上 CHECK 已含 finish/progress），
本文件钉住三条写路径不退化：
  ① finish() 成功后 collab_event 必须有 type='finish' 行（不是 note 顶替）；
  ② progress() 成功后 collab_event 必须有 type='progress' 行；
  ③ dispatch() 成功后 task_run_log 必须有 event='dispatch' 行；
  ④ 卡回到 dispatched（重派/回收）后 claimed_at 必须清空。

运行：cd <repo> && MEM_DSN=postgresql://postgres:postgres@127.0.0.1:41023/mem python -m pytest tests/test_c2_enum_events.py -v
隔离：独立 user_id=qa-c2 + 独立测试 AI，跑完自清；不触线上容器（41012 不重启）。
注意：连不上本地 41023/mem 时 FAIL（不静默 skip，单测不许假绿灯）。
"""
from __future__ import annotations

import pytest

from app.collab import claim, dispatch, finish, progress, roster_delete, task_create
from app.config import MEM_DSN
from app.task_board import _exec, _one, _rows

UID = "qa-c2"
AI = "qa-ai-c2"
AI2 = "qa-ai-c2b"


def _db_up() -> bool:
    import psycopg
    try:
        with psycopg.connect(MEM_DSN, connect_timeout=5):
            return True
    except Exception:  # noqa: BLE001
        return False


@pytest.fixture(scope="module", autouse=True)
def _guard_and_cleanup():
    if not _db_up():
        pytest.fail(f"本地 mem 库不可达（MEM_DSN={MEM_DSN}），请确认 127.0.0.1:41023 已启动——"
                    "C2 写路径必须真库验证，不做静默 skip")
    yield
    for sql in (
        "delete from mem.task_run_log where user_id=%s",
        "delete from mem.collab_event where user_id=%s",
        "delete from mem.collab_task where user_id=%s",
    ):
        _exec(sql, (UID,))
    roster_delete(AI, UID)
    roster_delete(AI2, UID)


def _setup() -> None:
    from app.collab import roster_save
    roster_save(AI, name="C2测试AI", enabled=True, preferred_order=900, user_id=UID)
    # 第二个测试 AI：force 重派会排除原执行 AI，需要有人接盘
    roster_save(AI2, name="C2测试AI·备", enabled=True, preferred_order=901, user_id=UID)
    # 派单修复（t-20261209-87167d）：_pick_ai 只派在线渠道，标记在线
    _exec("update mem.ai_roster set last_seen_at=now(), health_status='ok' "
          "where user_id=%s and id in (%s,%s)", (UID, AI, AI2))


def _mk_task(title: str) -> str:
    r = task_create(title, kind="task", requirement="C2 枚举测试卡", user_id=UID)
    assert r["ok"] is True
    return r["id"]


def _ev_rows(tid: str) -> list[dict]:
    return _rows("select type, from_ai, ts from mem.collab_event "
                 "where user_id=%s and task_id=%s order by ts", (UID, tid))


def _rl_rows(tid: str) -> list[dict]:
    return _rows("select seq, event, ai_id, state_after from mem.task_run_log "
                 "where user_id=%s and task_id=%s order by seq", (UID, tid))


def _claimed_at(tid: str):
    return _one("select claimed_at from mem.collab_task where user_id=%s and id=%s",
                (UID, tid))["claimed_at"]


def test_setup_roster():
    _setup()
    row = _one("select enabled, health_status from mem.ai_roster "
               "where user_id=%s and id=%s", (UID, AI))
    assert row["enabled"] is True and row["health_status"] == "ok"


def test_1_finish_writes_collab_event_finish_row():
    """① finish() 成功后 collab_event 必须有 type='finish'（不是 note 顶替）。"""
    _setup()
    tid = _mk_task("C2·finish 事件行")
    assert dispatch(tid, user_id=UID)["ok"] is True
    assert claim(tid, AI, user_id=UID)["ok"] is True
    assert progress(tid, ai_id=AI, done_items=["枚举验证"], note="C2 progress",
                    user_id=UID)["ok"] is True
    r = finish(tid, ok=True, anchor="tests/test_c2_enum_events.py:1", ai_id=AI,
               user_id=UID)
    assert r["ok"] is True and r["state"] == "done", r
    rows = _ev_rows(tid)
    fin = [e for e in rows if e["type"] == "finish"]
    assert len(fin) == 1, rows          # 恰好一条，不许多写也不许 note 顶替
    assert fin[0]["from_ai"] == AI
    print("\n[finish 事件]", fin)


def test_2_progress_writes_collab_event_progress_row():
    """② progress() 成功后 collab_event 必须有 type='progress' 行。"""
    _setup()
    tid = _mk_task("C2·progress 事件行")
    assert dispatch(tid, user_id=UID)["ok"] is True
    assert claim(tid, AI, user_id=UID)["ok"] is True
    assert progress(tid, ai_id=AI, done_items=["交付一块"], note="过程进度",
                    user_id=UID)["ok"] is True
    rows = _ev_rows(tid)
    prog = [e for e in rows if e["type"] == "progress"]
    assert len(prog) == 1, rows
    print("\n[progress 事件]", prog)


def test_3_dispatch_writes_run_log_row():
    """③ dispatch() 成功后 task_run_log 必须有 event='dispatch' 行（双表对账）。"""
    _setup()
    tid = _mk_task("C2·dispatch run_log 行")
    r = dispatch(tid, user_id=UID)
    assert r["ok"] is True, r
    rows = _rl_rows(tid)
    d = [x for x in rows if x["event"] == "dispatch"]
    assert len(d) == 1, rows
    assert d[0]["state_after"] == "dispatched" and d[0]["ai_id"] == AI
    print("\n[dispatch run_log]", d)


def test_4_dispatch_clears_claimed_at():
    """④ claim 后 claimed_at 有值；再派单（force 重派）回到 dispatched 必须清空。"""
    _setup()
    tid = _mk_task("C2·claimed_at 清空")
    assert dispatch(tid, user_id=UID)["ok"] is True
    assert claim(tid, AI, user_id=UID)["ok"] is True
    assert _claimed_at(tid) is not None, "claim 后 claimed_at 必须有值"
    # claim+无执行痕迹时直接 dispatch 会被重复派单闸拦；force 旁路重派
    r = dispatch(tid, user_id=UID, force=True)
    assert r["ok"] is True, r
    assert _claimed_at(tid) is None, "回到 dispatched 后 claimed_at 必须清空"
    print("\n[claimed_at 清空验证] claim→重派后 claimed_at =", _claimed_at(tid))
