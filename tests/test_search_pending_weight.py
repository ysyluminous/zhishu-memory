"""c039 pending 排序降权（include_pending 时待审条目不再抢位）的无库回归。

锁住五件事：
① 开关 MEM_SEARCH_PENDING_WEIGHT 默认开、=0/false/no/off 完全回退旧排序（可一键回滚）；
② 待审判定：doc 路径含 /pending/ 段 或 显式 item_state='pending'（与召回 SQL 同口径）；
③ 同分降权：score 相同时 pending 一律排在正式条目之后（含 pending 日期更新的场景——
   正是 c038 里 pending 抢 #1 的成因），且该位在 date 之前；
④ 正式文档彼此顺序不变、score 字段与返回结构不被改写（纯重排）；
⑤ 端到端：search(include_pending=True) 下 pending 不再占 #1；=0 回退后旧排序复现。

运行：python -m pytest tests/test_search_pending_weight.py -q
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import app.service as svc  # noqa: E402


# ── 开关与判定 ─────────────────────────────────────────────────────────────────


def test_switch_default_on_and_rollback_off(monkeypatch):
    """① 开关：默认开（=新排序生效）；=0/false/no/off 回退旧排序；=1/true 显式开。"""
    monkeypatch.delenv("MEM_SEARCH_PENDING_WEIGHT", raising=False)
    assert svc._pending_weight_enabled() is True
    for off in ("0", "false", "no", "off", "FALSE"):
        monkeypatch.setenv("MEM_SEARCH_PENDING_WEIGHT", off)
        assert svc._pending_weight_enabled() is False, off
    for on in ("1", "true", "yes", "ON"):
        monkeypatch.setenv("MEM_SEARCH_PENDING_WEIGHT", on)
        assert svc._pending_weight_enabled() is True, on


def test_is_pending_item_detection():
    """② 待审判定：path 含 /pending/ 段、显式 item_state='pending'；正式文档/会话不算。"""
    assert svc._is_pending_item({"source": "mem.doc", "id": "cloud/owner/pending/x.md"}) is True
    assert svc._is_pending_item({"source": "mem.doc", "id": "cloud/owner/20261211-a1b2c3d4.md"}) is False
    assert svc._is_pending_item({"type": "doc", "id": "review/pending/report.md"}) is True
    assert svc._is_pending_item({"item_state": "pending", "id": "anything.md"}) is True
    assert svc._is_pending_item({"item_state": "approved", "id": "a.md"}) is False
    assert svc._is_pending_item({"source": "mem.conv", "id": "ses_abc123", "item_state": None}) is False


# ── _personal_sort_key（search_personal 层）────────────────────────────────────


def _doc(path, title, score, date="2026-12-01", kind="note"):
    return {"id": path, "kind": kind, "title": title, "score": score, "date": date,
            "type": "doc" if kind not in ("rule", "redline") else kind,
            "source": "mem.doc"}


def test_personal_sort_key_pending_last_on_same_score():
    """③ 同分降权：score 相同时 pending 排最后（哪怕 pending 日期更新——c038 成因）。"""
    formal = _doc("cloud/owner/formal.md", "正式文档", 5.0, date="2026-12-01")
    pending = _doc("cloud/owner/pending/p.md", "待审文档", 5.0, date="2026-12-10")
    ordered = sorted([formal, pending], key=svc._personal_sort_key, reverse=True)
    assert [r["id"] for r in ordered] == ["cloud/owner/formal.md", "cloud/owner/pending/p.md"]


def test_personal_sort_key_word_identical_pending_last(monkeypatch):
    """③ word 完全相同（score 与 date 都一致）：pending 仍排最后。"""
    monkeypatch.delenv("MEM_SEARCH_PENDING_WEIGHT", raising=False)
    formal = _doc("cloud/owner/formal.md", "正式文档", 5.0, date="2026-12-05")
    pending = _doc("cloud/owner/pending/p.md", "待审文档", 5.0, date="2026-12-05")
    ordered = sorted([formal, pending], key=svc._personal_sort_key, reverse=True)
    assert ordered[0]["id"] == "cloud/owner/formal.md"
    assert ordered[1]["id"] == "cloud/owner/pending/p.md"


def test_personal_sort_key_formal_relative_order_unchanged():
    """④ 正式文档彼此顺序不变：同分按日期新的在前，pending 整块后移。"""
    a = _doc("cloud/owner/a.md", "甲", 5.0, date="2026-12-01")
    b = _doc("cloud/owner/b.md", "乙", 5.0, date="2026-12-08")
    p = _doc("cloud/owner/pending/p.md", "待审", 5.0, date="2026-12-12")  # 日期最新
    c = _doc("cloud/owner/c.md", "丙", 3.0, date="2026-12-09")
    ordered = sorted([a, b, c, p], key=svc._personal_sort_key, reverse=True)
    assert [r["id"] for r in ordered] == ["cloud/owner/b.md", "cloud/owner/a.md",
                                          "cloud/owner/pending/p.md", "cloud/owner/c.md"]


def test_personal_sort_key_rollback_off_restores_old_order(monkeypatch):
    """① 回滚：MEM_SEARCH_PENDING_WEIGHT=0 → 旧键 (score, date)，新日期待审抢回 #1。"""
    monkeypatch.setenv("MEM_SEARCH_PENDING_WEIGHT", "0")
    formal = _doc("cloud/owner/formal.md", "正式文档", 5.0, date="2026-12-01")
    pending = _doc("cloud/owner/pending/p.md", "待审文档", 5.0, date="2026-12-10")
    ordered = sorted([formal, pending], key=svc._personal_sort_key, reverse=True)
    assert [r["id"] for r in ordered] == ["cloud/owner/pending/p.md", "cloud/owner/formal.md"]


# ── _rank_v2_key / _rank_v2_apply（search 排序 v2 层）───────────────────────────


def test_rank_v2_pending_demoted_on_same_score():
    """③ v2 层：同分 pending 排正式之后；score 字段不被改写。"""
    formal = _doc("cloud/owner/formal.md", "正式文档", 5.0)
    pending = _doc("cloud/owner/pending/p.md", "待审文档", 5.0)
    cands = [pending, formal]  # 旧排序里 pending 在前（日期新）
    out = svc._rank_v2_apply(cands, "文档", limit=5)
    assert [r["id"] for r in out] == ["cloud/owner/formal.md", "cloud/owner/pending/p.md"]
    for r in out:
        assert r["score"] in (5.0, 5.0)


def test_rank_v2_higher_score_pending_still_first():
    """边界：降权只对「同分」生效——pending 分数严格更高时仍排前面（不改分数的必然）。"""
    formal = _doc("cloud/owner/formal.md", "正式文档", 4.0)
    pending = _doc("cloud/owner/pending/p.md", "待审文档", 9.0)
    out = svc._rank_v2_apply([formal, pending], "文档", limit=5)
    assert out[0]["id"] == "cloud/owner/pending/p.md"


def test_rank_v2_pending_weight_off_rollback():
    """① 回滚：pending_weight=False → 键逐字回退旧形态（同分保输入序）。"""
    formal = _doc("cloud/owner/formal.md", "正式文档", 5.0)
    pending = _doc("cloud/owner/pending/p.md", "待审文档", 5.0)
    out = svc._rank_v2_apply([pending, formal], "文档", limit=5, pending_weight=False)
    assert [r["id"] for r in out] == ["cloud/owner/pending/p.md", "cloud/owner/formal.md"]


def test_rank_v2_word_identical_pending_demoted():
    """③ word 完全相同（同分同命中）：v2 键里 pending 排在正式之后。"""
    formal = _doc("cloud/owner/formal.md", "完全一样", 5.0)
    pending = _doc("cloud/owner/pending/p.md", "完全一样", 5.0)
    out = svc._rank_v2_apply([pending, formal], "完全一样", limit=5)
    assert out[0]["id"] == "cloud/owner/formal.md"


def test_rank_v2_pending_demoted_regardless_of_original_index():
    """③ 回归（c039 重试修复）：待审原序在 idx=0、正式在 idx=2 时，待审仍排后。

    旧实现正式键 5 元组 (…, idx) vs 待审键 6 元组 (…, 1, idx)：正式 idx≥2 时
    第 5 位 idx 与待审的 1 错位比较，待审反而抢前——同分降权只对 idx=0 的正式条目
    生效。修复后两边统一 6 元组极性位，正式恒排待审之前。
    """
    f0 = _doc("cloud/owner/f0.md", "检索排序", 5.0)
    f2 = _doc("cloud/owner/formal.md", "检索排序", 5.0)
    p = _doc("cloud/owner/pending/p.md", "检索排序", 5.0)
    out = svc._rank_v2_apply([p, f0, f2], "检索排序", limit=5)
    assert out[0]["id"] == "cloud/owner/f0.md"
    assert out[1]["id"] == "cloud/owner/formal.md"
    assert out[2]["id"] == "cloud/owner/pending/p.md"


# ── search() 端到端（依赖打桩，无库）────────────────────────────────────────────


def _patch_search_deps(monkeypatch, personal):
    """把 search() 的 IO 依赖换成假实现（沿用 test_search_rank.py 的无库风格）。"""

    def fake_personal(q, uid, lim, *a, **k):
        return list(personal)[:max(1, min(int(lim), 50))]

    monkeypatch.setattr(svc, "search_personal", fake_personal)
    monkeypatch.setattr(svc, "search_public", lambda *a, **k: [])
    monkeypatch.setattr(svc, "_exact_id_path_hits", lambda *a, **k: [])
    monkeypatch.setattr(svc, "_search_rule_results",
                        lambda *a, **k: (list(a[2]) if len(a) > 2 else [], []))
    monkeypatch.setattr(svc, "conv_search", lambda *a, **k: {"matches": []})
    monkeypatch.setattr(svc._doc_version, "annotate", lambda *a, **k: None)
    monkeypatch.setattr(svc._visibility, "hidden_ids", lambda: set())


def test_search_end_to_end_pending_not_top1(monkeypatch):
    """⑤ 端到端：include_pending=True，pending（同分+日期新）不再占 #1；结构/分数不变。"""
    monkeypatch.delenv("MEM_SEARCH_PENDING_WEIGHT", raising=False)
    monkeypatch.delenv("MEM_SEARCH_RANK_V2", raising=False)
    formal = _doc("cloud/owner/20261211-formal.md", "正式文档讲检索", 5.0, date="2026-12-01")
    pending = _doc("cloud/owner/pending/20261211-pending.md", "待审文档讲检索", 5.0,
                   date="2026-12-11")
    _patch_search_deps(monkeypatch, personal=[pending, formal])
    res = svc.search("检索排序", "owner", limit=5, include_pending=True)
    top1 = res["results"][0]
    assert top1["id"] == "cloud/owner/20261211-formal.md", res["results"]
    assert top1["score"] == 5.0, "score 字段不许被降权改写"
    # 返回结构不变
    assert set(res) == {"query", "scope", "kind_filter", "include_history",
                        "results", "count", "rules", "conversation_hits", "hints"}
    assert res["count"] == len(res["results"])


def test_search_end_to_end_rollback_pending_top1(monkeypatch):
    """① 端到端回滚：MEM_SEARCH_PENDING_WEIGHT=0 → 旧排序复现，pending 回到 #1。"""
    monkeypatch.setenv("MEM_SEARCH_PENDING_WEIGHT", "0")
    monkeypatch.delenv("MEM_SEARCH_RANK_V2", raising=False)
    formal = _doc("cloud/owner/20261211-formal.md", "正式文档讲检索", 5.0, date="2026-12-01")
    pending = _doc("cloud/owner/pending/20261211-pending.md", "待审文档讲检索", 5.0,
                   date="2026-12-11")
    _patch_search_deps(monkeypatch, personal=[pending, formal])  # 旧排序：pending 在前
    res = svc.search("检索排序", "owner", limit=5, include_pending=True)
    assert res["results"][0]["id"] == "cloud/owner/pending/20261211-pending.md"
