"""c013 事实卡优先档（fact first）的无库回归。

锁住五件事：
① 开关 MEM_SEARCH_FACT_FIRST 默认开、=0/false/no/off 完全回退（事实卡不插队、
   不受限，可一键回滚）；
② 标题命中（_title_hit_count>0）的事实卡排到规则（rule/redline）之前——
   「服务现在跑在哪」类 query top1 是事实卡；
③ 未命中 query 的事实卡不插队（留在普通文档档，避免任何查询都塞事实卡）；
④ 事实卡之间按标题命中数 → updated_at（新的在前）排序；
⑤ top5 里事实卡最多 2 条（_RANK_V2_FACT_QUOTA），超出的顺延到 top5 之后。

运行：python -m pytest tests/test_search_fact.py tests/test_search_rank.py -q
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import app.service as svc  # noqa: E402


# ── 纯函数用例 ─────────────────────────────────────────────────────────────────


def test_switch_default_on_and_rollback_off(monkeypatch):
    """① 开关：默认开；=0/false/no/off 回退；=1/true 显式开。"""
    monkeypatch.delenv("MEM_SEARCH_FACT_FIRST", raising=False)
    assert svc._fact_first_enabled() is True
    for off in ("0", "false", "no", "off", "FALSE"):
        monkeypatch.setenv("MEM_SEARCH_FACT_FIRST", off)
        assert svc._fact_first_enabled() is False, off
    for on in ("1", "true", "yes", "ON"):
        monkeypatch.setenv("MEM_SEARCH_FACT_FIRST", on)
        assert svc._fact_first_enabled() is True, on


def test_fact_hit_ranks_before_rule_and_others():
    """② 标题命中的事实卡排第一档：规则（标题命中）与普通文档都在其后。"""
    cands = [
        _doc("rule-hit.md", "服务部署规则", 10.0, kind="rule"),
        _doc("fact-hit.md", "buildd 服务现在跑在哪", 3.0, kind="fact",
             date="2026-12-10T08:00:00+00:00"),
        _doc("plain.md", "普通文档讲别的", 8.0),
    ]
    out = svc._rank_v2_apply(cands, "服务现在跑在哪", limit=5, fact_first=True)
    assert out[0]["id"] == "fact-hit.md", out
    assert out[1]["id"] == "rule-hit.md", "事实卡应排在规则之前"
    assert out[2]["id"] == "plain.md"


def test_fact_no_hit_does_not_jump():
    """③ 未命中的事实卡不插队：标题不含 query 词 → 留在普通文档档（规则之前不插队）。"""
    cands = [
        _doc("fact-miss.md", "磁盘巡检记录", 9.0, kind="fact",
             date="2026-12-10T08:00:00+00:00"),
        _doc("rule-hit.md", "服务部署规则", 10.0, kind="rule"),
        _doc("plain.md", "普通文档", 5.0),
    ]
    out = svc._rank_v2_apply(cands, "服务现在跑在哪", limit=5, fact_first=True)
    ids = [r["id"] for r in out]
    assert ids[0] == "rule-hit.md", "标题命中的规则仍置前，事实卡未命中不插队: %s" % ids
    assert ids.index("fact-miss.md") > ids.index("rule-hit.md"), ids
    # 事实卡未命中时与普通文档同档，不享受优先档
    assert out[0]["kind"] == "rule"


def test_facts_sorted_by_hits_then_updated_at():
    """④ 事实卡之间：标题命中数优先，命中数相同 updated_at 新的在前。"""
    cands = [
        _doc("fact-few-hit.md", "buildd 跑在哪", 5.0, kind="fact",
             date="2026-12-12T00:00:00+00:00"),     # 命中 1 词但最新
        _doc("fact-multi-hit.md", "buildd 服务现在跑在哪", 4.0, kind="fact",
             date="2026-12-01T00:00:00+00:00"),     # 命中多词但更旧
        _doc("fact-old.md", "buildd 服务现在跑在哪 事实卡", 4.5, kind="fact",
             date="2026-11-01T00:00:00+00:00"),     # 命中多词且最旧
    ]
    out = svc._rank_v2_apply(cands, "buildd 服务现在跑在哪", limit=5, fact_first=True)
    ids = [r["id"] for r in out]
    # 命中数：fact-multi-hit/fact-old（多词）> fact-few-hit（1 词）
    assert ids[0] in ("fact-multi-hit.md", "fact-old.md"), ids
    assert ids[1] in ("fact-multi-hit.md", "fact-old.md"), ids
    assert ids[2] == "fact-few-hit.md", "命中数少的事实卡垫底: %s" % ids
    # 同命中数：新的（fact-multi-hit 12-01）排在旧的（fact-old 11-01）前
    assert ids[0] == "fact-multi-hit.md" and ids[1] == "fact-old.md", ids


def test_top5_fact_quota_max_two():
    """⑤ top5 事实卡最多 2 条：4 条标题命中的事实卡 → 前 2 进 top5，其余顺延到 6 名后。"""
    cands = [
        _doc("fact1.md", "buildd 服务现在跑在哪", 9.0, kind="fact",
             date="2026-12-12T00:00:00+00:00"),
        _doc("fact2.md", "buildd 服务现在跑在哪", 8.5, kind="fact",
             date="2026-12-11T00:00:00+00:00"),
        _doc("fact3.md", "buildd 服务现在跑在哪", 8.0, kind="fact",
             date="2026-12-10T00:00:00+00:00"),
        _doc("fact4.md", "buildd 服务现在跑在哪", 7.5, kind="fact",
             date="2026-12-09T00:00:00+00:00"),
        _doc("plain.md", "普通文档", 6.0),
        _doc("plain2.md", "另一份普通文档", 5.0),
        _doc("plain3.md", "再一份普通文档", 4.0),
    ]
    out = svc._rank_v2_apply(cands, "buildd 服务现在跑在哪", limit=7, fact_first=True)
    kinds5 = [r["kind"] for r in out[:5]]
    assert kinds5.count("fact") <= 2, kinds5
    assert out[0]["id"] == "fact1.md" and out[1]["id"] == "fact2.md", out[:5]
    # top5 位次 3-5 由普通文档补位（事实卡配额 2 条已满）
    assert [r["id"] for r in out[:5]] == ["fact1.md", "fact2.md", "plain.md", "plain2.md",
                                          "plain3.md"], out
    assert out[5]["id"] == "fact3.md" and out[6]["id"] == "fact4.md", out
    assert [r["id"] for r in out[5:]] == ["fact3.md", "fact4.md"], "顺延事实卡按新旧序进入 6 名后"
    # 纯重排：成员不变、score 不改
    assert sorted(c["id"] for c in out) == sorted(c["id"] for c in cands)


def test_fact_first_off_rolls_back(monkeypatch):
    """① 回滚：MEM_SEARCH_FACT_FIRST=0 → 事实卡不插队，回到 c012 排序（规则置前）。"""
    cands = [
        _doc("rule-hit.md", "服务部署规则", 10.0, kind="rule"),
        _doc("fact-hit.md", "buildd 服务现在跑在哪", 3.0, kind="fact",
             date="2026-12-10T08:00:00+00:00"),
        _doc("plain.md", "普通文档讲别的", 8.0),
    ]
    monkeypatch.setenv("MEM_SEARCH_FACT_FIRST", "0")
    out = svc._rank_v2_apply(cands, "服务现在跑在哪", limit=5)
    assert out[0]["id"] == "rule-hit.md", "回退后规则仍置前、事实卡不插队: %s" % out
    # 回退后事实卡与普通文档同档：标题命中加权（c012）仍在，只是不再独占优先档
    assert [r["id"] for r in out] == ["rule-hit.md", "fact-hit.md", "plain.md"], out


# ── search() 端到端（依赖打桩，沿用 test_search_rank.py 的无库风格）──────────


def _doc(path, title, score, kind="note", date=None):
    return {"id": path, "kind": kind, "title": title, "score": score,
            "type": "doc" if kind not in ("rule", "redline", "fact") else kind,
            "source": "mem.doc", **({"date": date} if date else {})}


def _patch_search_deps(monkeypatch, personal, rules):
    def fake_personal(q, uid, lim, *a, **k):
        return list(personal)[:max(1, min(int(lim), 50))]

    monkeypatch.setattr(svc, "search_personal", fake_personal)
    monkeypatch.setattr(svc, "search_public", lambda *a, **k: [])
    monkeypatch.setattr(svc, "_exact_id_path_hits", lambda *a, **k: [])

    def fake_rules(user_id, query, results, include_history=False):
        pinned = [r for r in rules if r["id"] not in {x["id"] for x in results}]
        return pinned + list(results), list(pinned)

    monkeypatch.setattr(svc, "_search_rule_results", fake_rules)
    monkeypatch.setattr(svc, "conv_search", lambda *a, **k: {"matches": []})
    monkeypatch.setattr(svc._doc_version, "annotate", lambda *a, **k: None)
    monkeypatch.setattr(svc._visibility, "hidden_ids", lambda: set())


def test_search_fact_top1_end_to_end(monkeypatch):
    """② 端到端：「服务现在跑在哪」→ 事实卡 top1，规则 ≤2、事实卡 ≤2。"""
    _patch_search_deps(monkeypatch, personal=[
        _doc("fact-svc.md", "buildd 服务现在跑在哪", 3.0, kind="fact",
             date="2026-12-10T08:00:00+00:00"),
        _doc("plain.md", "普通文档讲别的", 6.0),
        _doc("plain2.md", "再一份普通文档", 4.0),
    ], rules=[
        _doc("generic-rule.md", "检索质量每日评测规则", 10.0, kind="redline"),
        _doc("generic-rule2.md", "收益预估必须先有实测基线", 9.5, kind="rule"),
    ])
    monkeypatch.delenv("MEM_SEARCH_FACT_FIRST", raising=False)
    monkeypatch.delenv("MEM_SEARCH_RANK_V2", raising=False)
    res = svc.search("buildd 服务现在跑在哪", "owner", limit=5)
    top5 = res["results"][:5]
    assert top5[0]["id"] == "fact-svc.md", top5
    kinds = [r["kind"] for r in top5]
    assert kinds.count("fact") <= 2, kinds
    assert kinds.count("rule") + kinds.count("redline") <= 2, kinds
    # 返回结构不变
    assert set(res) == {"query", "scope", "kind_filter", "include_history",
                       "results", "count", "rules", "conversation_hits", "hints"}


def test_search_fact_first_off_end_to_end(monkeypatch):
    """① 端到端回滚：MEM_SEARCH_FACT_FIRST=0 → 事实卡不插队（规则置前的旧序）。"""
    _patch_search_deps(monkeypatch, personal=[
        _doc("fact-svc.md", "buildd 服务现在跑在哪", 3.0, kind="fact",
             date="2026-12-10T08:00:00+00:00"),
        _doc("plain.md", "普通文档讲别的", 6.0),
    ], rules=[
        _doc("rule-hit.md", "服务部署规则", 10.0, kind="rule"),
    ])
    monkeypatch.setenv("MEM_SEARCH_FACT_FIRST", "0")
    monkeypatch.delenv("MEM_SEARCH_RANK_V2", raising=False)
    res = svc.search("buildd 服务现在跑在哪", "owner", limit=5)
    ids = [r["id"] for r in res["results"][:5]]
    assert ids[0] == "rule-hit.md", "回退后规则置前、事实卡不插队: %s" % ids


def test_search_fact_no_hit_not_promoted_end_to_end(monkeypatch):
    """③ 端到端：事实卡未命中 query → 不插队（普通查询不被事实卡污染）。"""
    _patch_search_deps(monkeypatch, personal=[
        _doc("fact-miss.md", "磁盘巡检记录", 9.0, kind="fact",
             date="2026-12-10T08:00:00+00:00"),
        _doc("plain.md", "普通文档讲构建缓存", 6.0),
    ], rules=[
        _doc("rule-hit.md", "构建缓存规则", 10.0, kind="rule"),
    ])
    monkeypatch.delenv("MEM_SEARCH_FACT_FIRST", raising=False)
    monkeypatch.delenv("MEM_SEARCH_RANK_V2", raising=False)
    res = svc.search("构建缓存", "owner", limit=5)
    top5 = res["results"][:5]
    assert top5[0]["id"] == "rule-hit.md", top5
    assert top5[0]["kind"] == "rule", "未命中事实卡不插队: %s" % top5
