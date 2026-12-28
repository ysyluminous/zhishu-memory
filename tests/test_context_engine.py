"""上下文归一引擎离线测试（app/context_engine.py）。"""
from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone

import pytest

from app import context_engine as ce


def _msg(seq: int, role: str, content: str, **kw):
    d = {"seq": seq, "role": role, "content": content}
    d.update(kw)
    return d


def test_summary_normalize_render_and_raw_fallback():
    raw = (
        "## 目标\n完成 C 盘清理任务交接\n\n"
        "## 需求与约束\n- 只读体检，不删原始数据\n- 输出要可核验\n\n"
        "## 已做决定\n- 采用统一的 ctx_item 分块库\n\n"
        "## 已完成\n- 体检\n\n"
        "## 下一步\n- 第 2 轮抽样\n\n"
        "## 相关文件\n- app/ai_chat.py\n"
    )
    obj = ce.normalize_summary(raw)
    assert obj["objective"] == "完成 C 盘清理任务交接"
    assert "只读体检，不删原始数据" in obj["requirements"]
    assert obj["decisions"] == ["采用统一的 ctx_item 分块库"]
    assert obj["completed"] == ["体检"]
    assert obj["next_move"] == ["第 2 轮抽样"]
    rendered = ce.render_summary(obj, max_chars=500)
    assert "## 目标" in rendered and "## 已完成" in rendered and "第 2 轮抽样" in rendered
    # JSON 结构输入
    js = ce.normalize_summary(json.dumps({"objective": "o", "decisions": ["d1", "d2"], "next_move": "n"}))
    assert js["objective"] == "o" and js["decisions"] == ["d1", "d2"] and js["next_move"] == ["n"]
    # 无结构文本 → raw 保留
    raw_only = ce.normalize_summary("一段没有标题的早期摘要")
    assert raw_only["raw"] == "一段没有标题的早期摘要"
    assert ce.render_summary(raw_only, max_chars=100) == "一段没有标题的早期摘要"
    assert len(ce.render_summary(raw_only, max_chars=10)) <= 10
    assert ce.render_summary(ce.empty_summary()) == ""


def test_deterministic_history_summary_format_and_cap():
    dropped = [
        {"seq": 1, "role": "user", "content": "第一个问题" * 30, "created_at": datetime(2026, 12, 26, 10, 0, tzinfo=timezone.utc)},
        {"seq": 2, "role": "assistant", "content": "答复" * 30, "created_at": datetime(2026, 12, 26, 10, 1, tzinfo=timezone.utc)},
    ]
    text = ce.deterministic_history_summary(dropped, max_chars=1200)
    assert text.startswith(ce.HISTORY_SUMMARY_TITLE)
    assert "已压缩 2 条较早消息" in text and "seq 1–2" in text
    assert "user: 第一个问题" in text and "assistant: 答复" in text
    assert len(text) <= 1200
    small = ce.deterministic_history_summary(dropped, max_chars=120)
    assert len(small) <= 120 and small.endswith("…")
    assert ce.deterministic_history_summary([]) == ""


def test_trim_history_by_char_budget():
    hist = [_msg(i, "user" if i % 2 else "assistant", "x" * 20) for i in range(1, 10)]
    kept, dropped, truncated = ce.trim_history_by_char_budget(hist, 70)
    # 每条成本 4/9 + 20；预算只容最近 2 条左右
    assert kept and not truncated
    assert kept[-1]["seq"] == 9
    assert sum(ce._msg_char_cost(m) for m in kept) <= 70
    assert [d["seq"] for d in dropped] == list(range(1, 10 - len(kept) + 1))[:len(dropped)]
    # 最新一条单条超预算 → 截断保留，旧消息全部 dropped
    hist2 = [{"role": "user", "content": "旧" * 100, "seq": 1},
             {"role": "assistant", "content": "A" * 200, "seq": 2}]
    kept2, dropped2, tr2 = ce.trim_history_by_char_budget(hist2, 40)
    assert tr2 and len(kept2) == 1 and kept2[0]["content"] == "A" * 30 + "…"
    assert [m["seq"] for m in dropped2] == [1]
    # 非 user/assistant 被剔除
    kept3, dropped3, _ = ce.trim_history_by_char_budget(
        [{"role": "system", "content": "s"}, {"role": "tool", "content": "t"}, {"role": "user", "content": "u"}], 100)
    assert [m["role"] for m in kept3] == ["user"] and dropped3 == []


def test_compact_messages_deterministic_fallback_with_existing():
    msgs = [_msg(i, "user" if i % 2 else "assistant", f"第{i}轮内容" * 5) for i in range(1, 9)]
    out = ce.compact_messages(msgs, keep_recent_tokens=20, existing_summary="旧检查点结论",
                              max_summary_chars=600)
    assert out["summary_source"] == "deterministic"
    assert out["dropped"] and out["kept"]
    assert out["covers_from_seq"] == 1
    assert out["covers_to_seq"] == out["dropped"][-1]["seq"]
    assert "旧检查点结论" in out["summary_text"]
    assert len(out["summary_text"]) <= 600
    assert out["kept_tokens"] > 0 and out["summary_tokens"] > 0
    # 不超预算 → 不压缩，保留原摘要
    out2 = ce.compact_messages(msgs[:2], keep_recent_tokens=10000, existing_summary="旧")
    assert out2["dropped"] == [] and out2["summary_source"] == "manual" and out2["summary_text"] == "旧"


def test_compact_messages_llm_success_and_failure():
    msgs = [_msg(i, "user" if i % 2 else "assistant", "长对话" * 40) for i in range(1, 9)]
    prompts = {}

    def llm_ok(system, user):
        prompts["system"] = system
        prompts["user"] = user
        return "## 目标\n交接任务\n## 已做决定\n- 走统一引擎\n## 下一步\n- 抽样验证\n"

    out = ce.compact_messages(msgs, keep_recent_tokens=10, llm_call=llm_ok, max_summary_chars=500)
    assert out["summary_source"] == "llm"
    assert out["summary"]["objective"] == "交接任务"
    assert out["summary"]["decisions"] == ["走统一引擎"]
    assert out["summary"]["next_move"] == ["抽样验证"]
    assert "## 旧检查点" not in prompts["user"] and "## 新增较早对话" in prompts["user"]
    assert "## 目标" in prompts["system"]

    def llm_empty(system, user):
        return "   "

    out2 = ce.compact_messages(msgs, keep_recent_tokens=10, llm_call=llm_empty)
    assert out2["summary_source"] == "deterministic"
    assert "回退" in out2["fallback_error"]

    def llm_boom(system, user):
        raise RuntimeError("upstream timeout sk-secret")

    out3 = ce.compact_messages(msgs, keep_recent_tokens=10, llm_call=llm_boom)
    assert out3["summary_source"] == "deterministic"
    assert "RuntimeError" in out3["fallback_error"]
    assert "sk-secret" not in out3["fallback_error"]


def test_usage_metrics_cache_and_trigger_ladder():
    usage = {
        "prompt_tokens": 64000, "completion_tokens": 500, "total_tokens": 64500,
        "prompt_tokens_details": {"cached_tokens": 32000},
    }
    um = ce.usage_metrics(usage, window_tokens=128000)
    assert um["prompt_tokens"] == 64000 and um["cache_read_tokens"] == 32000
    assert um["usage_pct"] == 50.0 and um["cache_hit_pct"] == 50.0
    um2 = ce.usage_metrics({"input_tokens": 1000, "output_tokens": 10, "cache_read_input_tokens": 900},
                           window_tokens=1000)
    assert um2["cache_hit_pct"] == 90.0 and um2["usage_pct"] == 100.0
    um3 = ce.usage_metrics({}, prompt_tokens_fallback=51000, window_tokens=100000)
    assert um3["usage_pct"] == 51.0 and um3["cache_hit_pct"] == 0.0
    assert ce.trigger_for_usage(39.9) == ""
    assert ce.trigger_for_usage(40) == "auto40"
    assert ce.trigger_for_usage(50) == "auto50"
    assert ce.trigger_for_usage(60) == "auto60"
    assert ce.trigger_for_usage(99, overflow=True) == "overflow"
    assert ce.trigger_for_usage(10, manual=True) == "manual"


def test_overflow_detection_and_retry_once():
    assert ce.is_context_overflow_error("HTTP 400: maximum context length exceeded")
    assert ce.is_context_overflow_error("上下文超过上限")
    assert not ce.is_context_overflow_error("HTTP 429 rate limit")
    state = {"calls": 0, "compacted": 0}

    def call():
        state["calls"] += 1
        if state["calls"] == 1:
            raise RuntimeError("This model's maximum context length is 8192 tokens")
        return "ok"

    def compact(exc):
        state["compacted"] += 1
        return True

    assert ce.run_with_overflow_retry(call, compact) == "ok"
    assert state == {"calls": 2, "compacted": 1}
    # compact 失败 / 非溢出错误不重试
    with pytest.raises(RuntimeError):
        ce.run_with_overflow_retry(lambda: (_ for _ in ()).throw(RuntimeError("maximum context length")),
                                   lambda exc: False)
    state2 = {"calls": 0}
    with pytest.raises(RuntimeError):
        ce.run_with_overflow_retry(lambda: (state2.__setitem__("calls", state2["calls"] + 1),
                                            (_ for _ in ()).throw(RuntimeError("HTTP 429")))[1],
                                   lambda exc: True)
    assert state2["calls"] == 1


def test_item_score_and_select_items_budget_deterministic():
    now = datetime(2026, 12, 26, 12, 0, tzinfo=timezone.utc)
    base = {"updated_at": now.isoformat(), "importance": 3, "quality": 0.5, "use_count": 0, "hit_count": 0}
    high = {**base, "id": "ci-high", "title": "C盘清理规范", "body": "回收站/临时目录", "tags": ["c盘清理"],
            "status": "active", "tokens_est": 100, "quality": 1.0, "importance": 5}
    low = {**base, "id": "ci-low", "title": "无关旧笔记", "body": "旅游", "status": "active",
           "tokens_est": 100, "quality": 0.2, "importance": 1}
    pinned = {**base, "id": "ci-pin", "title": "红线", "body": "禁止泄露密钥", "status": "pinned",
              "tokens_est": 50, "quality": 0.5, "importance": 5}
    old = {**base, "id": "ci-old", "title": "过期", "body": "x", "status": "active", "tokens_est": 10,
           "expires_at": (now - timedelta(days=1)).isoformat()}
    archived = {**base, "id": "ci-arch", "title": "归档", "body": "y", "status": "archived", "tokens_est": 10}
    assert ce.item_score(high, now=now) > ce.item_score(low, now=now)
    assert ce.item_score(high, relevance=1.5, now=now) > ce.item_score(high, relevance=1.0, now=now)
    sel = ce.select_items([low, high, pinned, old, archived], budget_tokens=150, query="C盘清理", now=now)
    ids = [x["id"] for x in sel["selected"]]
    assert ids == ["ci-pin", "ci-high"]
    assert "ci-low" in [x["id"] for x in sel["omitted"]]  # 预算外进入 omitted；过期/归档直接过滤
    assert sel["used_tokens"] == 150
    # 预算只够 pinned + 其它一个：pinned 优先；同输入顺序稳定
    sel2 = ce.select_items([low, high, pinned], budget_tokens=50, now=now)
    assert [x["id"] for x in sel2["selected"]] == ["ci-pin"]
    assert ce.select_items([low, high, pinned], budget_tokens=150, query="C盘清理", now=now) == sel

    # 贴高预算时无条件返回确定性排序
    sel3 = ce.select_items([low, high, pinned], budget_tokens=0, now=now)
    assert [x["id"] for x in sel3["selected"]] == ["ci-pin", "ci-high", "ci-low"]
    assert ce.select_items([low, high, pinned, old, archived], budget_tokens=150, query="C盘清理", now=now)["omitted"] == sel["omitted"]


def test_assemble_context_static_prefix_cache_and_categories():
    hist = [_msg(1, "user", "旧问题"), _msg(2, "assistant", "旧答复")]
    a = ce.assemble_context("owner", surface="team_chat", system_prompt="系统规则", rules="R1",
                            post_pack="岗位说明", skill="技能A", tools="工具目录", checkpoint="旧检查点",
                            history=hist, user_content="新问题", window_tokens=1000)
    b = ce.assemble_context("owner", surface="team_chat", system_prompt="系统规则", rules="R1",
                            post_pack="岗位说明", skill="技能A", tools="工具目录", checkpoint="新检查点",
                            history=[_msg(3, "user", "更多")], user_content="另一个问题", window_tokens=1000)
    assert a["prompt_prefix_hash"] == b["prompt_prefix_hash"]
    c = ce.assemble_context("owner", surface="team_chat", system_prompt="系统规则", rules="R2",
                            post_pack="岗位说明", skill="技能A", tools="工具目录", checkpoint="x")
    assert c["prompt_prefix_hash"] != a["prompt_prefix_hash"]
    roles = [m["role"] for m in a["messages"]]
    assert roles.count("system") == 1 and roles[-1] == "user" and a["messages"][-1]["content"] == "新问题"
    assert "旧检查点" in a["messages"][0]["content"] and a["messages"][0]["content"].index("岗位说明") < a["messages"][0]["content"].index("旧检查点")
    keys = {c["key"] for c in a["categories"]}
    assert {"rules", "post_pack", "skill", "tools", "checkpoint", "messages"} <= keys
    total = sum(c["tokens"] for c in a["categories"])
    assert total == a["tokens"]["used"] and all(c["label"] for c in a["categories"])
    # 过阈值给出触发档
    big = ce.assemble_context("owner", system_prompt="甲" * 900, window_tokens=100)
    assert big["trigger"] in ("auto40", "auto50", "auto60")


def test_assemble_context_ctx_items_budget_and_stability():
    items = [
        {"id": "i-static", "scope_kind": "post", "scope_id": "post:demo", "ctx_type": "rule",
         "title": "岗位红线", "body": "不删原始数据", "status": "active", "stability": "static",
         "quality": 1, "importance": 5, "tokens_est": 40, "updated_at": ce._now().isoformat()},
        {"id": "i-dyn", "scope_kind": "post", "scope_id": "post:demo", "ctx_type": "summary",
         "title": "当前进展", "body": "已完成体检", "status": "active", "stability": "dynamic",
         "quality": 1, "importance": 4, "tokens_est": 40, "updated_at": ce._now().isoformat()},
        {"id": "i-low", "scope_kind": "post", "scope_id": "post:demo", "ctx_type": "fact",
         "title": "无关", "body": "低价值", "status": "active", "stability": "dynamic",
         "quality": 0.1, "importance": 1, "tokens_est": 200, "updated_at": ce._now().isoformat()},
    ]
    out = ce.assemble_context("owner", post_id="post:demo", checkpoint="检查点", ctx_items=items,
                              budget_tokens=80, query="体检")
    assert set(out["selected_items"]) == {"i-static", "i-dyn"}
    sys_text = out["messages"][0]["content"]
    assert sys_text.index("岗位红线") < sys_text.index("检查点") < sys_text.index("当前进展")
    cats = {c["key"]: c for c in out["categories"]}
    assert "rules" in cats and "checkpoint" in cats
    assert cats["checkpoint"]["items"] == 2


def test_record_snapshot_enriches_tokens_and_categories(monkeypatch):
    calls = []

    def fake_exec(sql, params=()):
        calls.append((sql, params))
        return 1

    monkeypatch.setattr(ce, "_exec", fake_exec)
    snap = ce.record_snapshot(
        "owner", surface="ai_chat", session_id="s1", model_id="deepseek",
        summary={"objective": "o"}, summary_text="", summary_source="manual",
        categories=[{"key": "terminal", "tokens": 60, "chars": 100, "items": 2},
                    {"key": "checkpoint", "tokens": 40, "chars": 60, "items": 1}],
        tokens={"used": 100, "prompt_tokens": 100, "cache_read_tokens": 92, "window": 1000},
        trigger="auto50", prompt_prefix_hash="sha256:abc",
    )
    assert snap["id"].startswith("cs-") and snap["surface"] == "ai_chat"
    assert snap["summary"]["objective"] == "o" and snap["summary_source"] == "manual"
    cats = {c["key"]: c for c in snap["categories"]}
    assert cats["tool_output"]["tokens"] == 60 and cats["checkpoint"]["pct"] == 40.0
    assert snap["usage_pct"] == 10.0 and snap["cache_hit_pct"] == 92.0
    assert snap["tokens"]["cache_hit_pct"] == 92.0
    assert len(calls) == 1 and "insert into mem.ctx_snapshot" in calls[0][0].lower()
    assert "ON CONFLICT" not in calls[0][0].upper()
    # 校验非法枚举
    with pytest.raises(ValueError):
        ce.record_snapshot("owner", surface="bad", summary_text="x", summary_source="manual")
    with pytest.raises(ValueError):
        ce.record_snapshot("owner", surface="ai_chat", summary_text="x", summary_source="bad")
    with pytest.raises(ValueError):
        ce.record_snapshot("owner", surface="ai_chat", summary_text="x", summary_source="manual", trigger="bad")


def test_record_snapshot_idempotent_returns_existing(monkeypatch):
    existing = {
        "id": "cs-existing", "user_id": "owner", "surface": "qwen4_runner",
        "session_id": "", "goal_id": "goal-g", "summary_text": "旧摘要",
        "summary_source": "deterministic", "summary": {"raw": "旧摘要"},
        "categories": [], "tokens": {}, "usage_pct": 0, "cache_hit_pct": 0,
        "created_at": datetime.now(timezone.utc),
    }
    monkeypatch.setattr(ce, "_one", lambda sql, params=(): existing)
    monkeypatch.setattr(ce, "_exec", lambda *a, **k: (_ for _ in ()).throw(AssertionError("不应重复插入")))
    got = ce.record_snapshot("owner", surface="qwen4_runner", goal_id="goal-g",
                             covers_from_seq=1, covers_to_seq=3,
                             summary={"raw": "新摘要"}, summary_source="deterministic")
    assert got["id"] == "cs-existing"
    with pytest.raises(ValueError):
        ce.record_snapshot("owner", surface="qwen4_runner", covers_from_seq=1, covers_to_seq=3,
                           summary={"raw": "x"}, summary_source="llm", trigger="bad")


def test_create_item_list_items_and_review_validation(monkeypatch):
    execs = []

    def fake_exec(sql, params=()):
        execs.append((sql, params))
        return 1

    stored = {"id": "ci-1", "user_id": "owner", "scope_kind": "post", "scope_id": "post:disk",
              "ctx_type": "procedure", "title": "C盘清理流程", "body": "先体检再清理",
              "ref_path": "", "tokens_est": 10, "stability": "semi", "ctx_source": "manual",
              "source_refs": [{"kind": "task", "id": "t-1"}], "tags": ["c盘清理"],
              "content_hash": "sha256:x", "version": 1, "status": "candidate",
              "quality": 0.7, "importance": 4, "created_at": datetime.now(timezone.utc)}
    monkeypatch.setattr(ce, "_exec", fake_exec)
    monkeypatch.setattr(ce, "_one", lambda sql, params=(): stored)
    created = ce.create_item("owner", scope_kind="post", scope_id="post:disk", ctx_type="procedure",
                             title="C盘清理流程", body="先体检再清理", stability="semi",
                             importance=4, quality=0.7, source_refs=[{"kind": "task", "id": "t-1"}],
                             tags=["c盘清理"], status="candidate")
    assert created["ok"] and created["item"]["id"] == "ci-1"
    assert "insert into mem.ctx_item" in execs[0][0].lower()
    assert execs[0][1][2] == "post" and execs[0][1][4] == "procedure"
    # 参数校验
    with pytest.raises(ValueError):
        ce.create_item("owner", scope_kind="bad", title="x")
    with pytest.raises(ValueError):
        ce.create_item("owner", stability="bad", title="x")
    with pytest.raises(ValueError):
        ce.create_item("owner", status="bad", title="x")
    with pytest.raises(ValueError):
        ce.create_item("owner", quality=2, title="x")
    with pytest.raises(ValueError):
        ce.create_item("owner", title="  ")

    # list
    monkeypatch.setattr(ce, "_rows", lambda sql, params=(): [stored])
    lst = ce.list_items("owner", scope_kind="post", scope_id="post:disk", q="C盘 100%_")
    assert lst["count"] == 1 and lst["items"][0]["tags"] == ["c盘清理"]
    # review
    monkeypatch.setattr(ce, "_exec", lambda sql, params=(): 1)
    monkeypatch.setattr(ce, "_one", lambda sql, params=(): {**stored, "status": "active", "quality": 0.9})
    rev = ce.review_item("owner", "ci-1", status="active", quality=0.9, reviewed_by="post:mem-auditor",
                         review_note="复核通过")
    assert rev["item"]["status"] == "active" and rev["item"]["quality"] == 0.9
    with pytest.raises(ValueError):
        ce.review_item("owner", "ci-1", status="bad")
    with pytest.raises(ValueError):
        ce.review_item("owner", "ci-1", quality=3)
    with pytest.raises(ValueError):
        ce.review_item("owner", "ci-1", importance=9)
    with pytest.raises(ValueError):
        ce.review_item("owner", "", status="active")


def test_overview_series_latest_and_peak(monkeypatch):
    def row(i, used, cats):
        return {
            "id": f"cs-{i}", "user_id": "owner", "surface": "ai_chat", "session_id": "s1",
            "goal_id": "", "task_id": "", "post_id": "", "crew_id": "", "room_id": "", "ai_id": "",
            "model_id": "m", "model_pk": "", "vendor": "", "checkpoint_seq": 0,
            "covers_from_seq": None, "covers_to_seq": None, "summary": {"raw": "x" if i == 2 else ""},
            "summary_text": "x" if i == 2 else "", "summary_source": "deterministic" if i == 2 else "none",
            "prompt_prefix_hash": "h", "categories": cats,
            "tokens": {"used": used, "window": 1000}, "budget_tokens": 0, "window_tokens": 1000,
            "usage_pct": used / 10.0, "cache_hit_pct": 90.0, "trigger": "assemble",
            "created_at": datetime(2026, 12, 26, 12, i, tzinfo=timezone.utc),
        }

    rows = [row(2, 60, [{"key": "messages", "tokens": 60, "items": 1}]),
            row(1, 40, [{"key": "messages", "tokens": 40, "items": 1}])]
    monkeypatch.setattr(ce, "_rows", lambda sql, params=(): rows)
    ov = ce.context_overview("owner", surface="ai_chat", session_id="s1")
    assert ov["ok"] and ov["count"] == 2
    assert ov["latest"]["id"] == "cs-2" and ov["usage_pct"] == 6.0
    assert [x["id"] for x in ov["series"]] == ["cs-1", "cs-2"]  # 时间升序
    assert ov["peak_tokens"] == 60
    assert ov["categories"][0]["key"] == "messages"
    assert ov["category_labels"]["checkpoint"] == "检查点"
    # list_snapshots 过滤参数化（SQL 不含用户输入）
    sqls = []

    def fake_rows(sql, params=()):
        sqls.append((sql, params))
        return rows

    monkeypatch.setattr(ce, "_rows", fake_rows)
    ce.list_snapshots("owner", surface="ai_chat", goal_id="goal-x", limit=5)
    assert sqls and "goal_id=%s" in sqls[0][0] and "owner" in sqls[0][1] and "goal-x" in sqls[0][1]


def test_load_items_for_scope_gracefully_handles_missing_table(monkeypatch):
    monkeypatch.setattr(ce, "_rows", lambda sql, params=(): (_ for _ in ()).throw(RuntimeError("relation mem.ctx_item does not exist")))
    out = ce.load_items_for_scope("owner", post_id="post:x", budget_tokens=100)
    assert out["ok"] is False and out["selected"] == [] and "does not exist" in out["error"]

    item = {"id": "ci-a", "scope_kind": "post", "scope_id": "post:x", "ctx_type": "rule",
            "title": "t", "body": "b", "status": "active", "stability": "static",
            "quality": 1, "importance": 5, "tokens_est": 10, "updated_at": ce._now().isoformat()}
    monkeypatch.setattr(ce, "_rows", lambda sql, params=(): [item])
    ok = ce.load_items_for_scope("owner", post_id="post:x", query="t")
    assert ok["ok"] is True and [x["id"] for x in ok["selected"]] == ["ci-a"]


def test_ai_chat_ex_uses_unified_trim_and_checkpoint(monkeypatch):
    from app import ai_chat
    monkeypatch.setenv(ai_chat.HISTORY_CHAR_BUDGET_ENV, "120")
    monkeypatch.setattr(ai_chat, "build_system_prompt", lambda uid, extra="": "BASE-SYS")
    hist = [_msg(i, "user" if i % 2 else "assistant", "历" * 30) for i in range(1, 8)]
    msgs, parts = ai_chat._build_model_messages_ex("owner", hist, "当前问题", checkpoint_text="CHECKPOINT-X")
    assert msgs[0]["role"] == "system" and "CHECKPOINT-X" in msgs[0]["content"]
    assert ai_chat.HISTORY_SUMMARY_TITLE in msgs[0]["content"]
    assert msgs[-1] == {"role": "user", "content": "当前问题"}
    assert [m["role"] for m in msgs].count("system") == 1
    cats = {p["category"] for p in parts}
    assert {"rules", "checkpoint", "messages"} <= cats
    assert ai_chat.build_model_messages("owner", hist, "当前问题", checkpoint_text="CHECKPOINT-X") == msgs


def test_team_worker_context_parts_categories(monkeypatch):
    from app import team_engine as te
    import app.collab as collab
    post = {"id": "post:disk", "rules_refs": [{"path": "rules/a.md"}],
            "context_pack_path": "pack.md", "handover_doc_path": "hand.md"}
    monkeypatch.setattr(te, "_post_of", lambda task, uid: post)
    monkeypatch.setattr(collab, "role_preflight_block", lambda p: "ROLE-BLOCK")
    monkeypatch.setattr(te, "_doc_excerpt", lambda path, uid, max_chars=2500: f"DOC:{path}")
    item = {"id": "ci-1", "ctx_type": "procedure", "title": "C盘清理流程", "body": "先体检",
            "status": "active", "tokens_est": 20}
    monkeypatch.setattr(te.context_engine, "load_items_for_scope",
                        lambda *a, **k: {"ok": True, "selected": [item], "omitted": []})
    monkeypatch.setattr(te.context_engine, "get_latest_checkpoint",
                        lambda *a, **k: {"summary_text": "CP-1"})
    monkeypatch.setattr(te, "_rows", lambda sql, params=(): [
        {"id": "t-up", "title": "上游", "anchor": "UP-ANCHOR"}])
    task = {"id": "t-1", "title": "清理C盘", "requirement": "只读体检", "want_post": "post:disk",
            "parent_card": "t-main", "goal_id": "goal-g"}
    parts = te.build_worker_context_parts(task, "owner")
    cats = [p["category"] for p in parts]
    assert cats == ["post_pack", "rules", "post_pack", "checkpoint", "post_pack", "checkpoint", "checkpoint"]
    text = te.build_worker_context(task, "owner")
    for needle in ("ROLE-BLOCK", "DOC:rules/a.md", "DOC:pack.md", "DOC:hand.md", "C盘清理流程", "CP-1", "UP-ANCHOR"):
        assert needle in text


def test_register_context_routes_and_handlers(monkeypatch):
    captured = {}

    class _MCP:
        def custom_route(self, path, methods):
            method = (methods or ["GET"])[0]
            def deco(fn):
                captured[(path, method)] = fn
                return fn
            return deco

    ce.register_context(_MCP())
    for key in (("/console/api/context/overview", "GET"), ("/console/api/context/snapshots", "GET"),
                ("/console/api/context/checkpoint", "GET"), ("/console/api/context/items", "GET"),
                ("/console/api/context/items", "POST"), ("/console/api/context/items/review", "POST"),
                ("/console/api/context/snapshot", "POST"), ("/console/api/context/compact", "POST")):
        assert key in captured

    class _Req:
        def __init__(self, params=None, body=None, user="owner"):
            self.state = type("S", (), {"user": user})()
            self.query_params = params or {}
            self._body = body or {}
        async def json(self):
            return self._body

    monkeypatch.setattr(ce, "context_overview", lambda *a, **k: {"ok": True, "latest": {"id": "cs-x"}})
    r = captured[("/console/api/context/overview", "GET")](_Req({"session_id": "s1", "surface": "ai_chat"}))
    assert r.status_code == 200 and b"cs-x" in r.body

    monkeypatch.setattr(ce, "record_snapshot", lambda *a, **k: {"id": "cs-new"})
    async def _run():
        return await captured[("/console/api/context/snapshot", "POST")](
            _Req(body={"surface": "qwen4_runner", "summary_text": "滚动摘要", "summary_source": "llm"}))
    r2 = asyncio.run(_run())
    assert r2.status_code == 200 and b"cs-new" in r2.body

    monkeypatch.setattr(ce, "compact_messages", lambda *a, **k: {
        "kept": [], "dropped": [], "summary": {}, "summary_text": "s", "summary_source": "deterministic",
        "covers_from_seq": 1, "covers_to_seq": 2, "trigger": "manual"})
    async def _run2():
        return await captured[("/console/api/context/compact", "POST")](
            _Req(body={"surface": "ai_chat", "messages": [{"role": "user", "content": "x"}], "save": False}))
    r3 = asyncio.run(_run2())
    assert r3.status_code == 200 and b'"ok":true' in r3.body.lower()

    async def _bad():
        return await captured[("/console/api/context/compact", "POST")](
            _Req(body={"surface": "ai_chat", "messages": "not-list"}))
    assert asyncio.run(_bad()).status_code == 400
