"""c012 search 排序 v2（kind 配额 + 标题命中加权）的无库回归。

锁住六件事：
① 开关 MEM_SEARCH_RANK_V2 默认开、=0 完全回退旧排序（可一键回滚）；
② v2 开启时 personal 内部扩池（_RANK_V2_POOL），配额从 top5 之外顺延补位——
   扩池前 results 只有 limit 条，被顺延的规则空出的位次无候选可补；
③ top5 里 rule/redline ≤ 2（纯重排，score 字段与成员集合在扩池后不变）；
④ 标题命中加权：query 有效词命中标题的文档越过「只靠正文/主题沾边」的通用规则，
   「问域名」类问题优先命中讲域名的文档；
⑤ 防回归：规则类 query（如「红线 删除 校验」）top1 仍是对应 rule（WO-F2 契约）；
⑥ search() 返回结构不变（键集合一致、各条 score 不被 v2 改写）。

运行：python -m pytest tests/test_search_rank.py -q
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import app.service as svc  # noqa: E402


# ── 纯函数用例 ─────────────────────────────────────────────────────────────────


def test_switch_default_on_and_rollback_off(monkeypatch):
    """① 开关：默认开（=旧行为不回退）；=0/false/no/off 回退；=1 显式开。"""
    monkeypatch.delenv("MEM_SEARCH_RANK_V2", raising=False)
    assert svc._rank_v2_enabled() is True
    for off in ("0", "false", "no", "off", "FALSE"):
        monkeypatch.setenv("MEM_SEARCH_RANK_V2", off)
        assert svc._rank_v2_enabled() is False, off
    for on in ("1", "true", "yes", "ON"):
        monkeypatch.setenv("MEM_SEARCH_RANK_V2", on)
        assert svc._rank_v2_enabled() is True, on


def test_title_hit_count_basic():
    """③ 标题命中数：中文词 + 英文词（大小写不敏感）各计一次，空标题 0。"""
    assert svc._title_hit_count("域名 DNS 解析", "域名与DNS解析访问规范") == 3
    assert svc._title_hit_count("Domain DNS", "domain dns 规范") == 2
    assert svc._title_hit_count("域名", "") == 0
    assert svc._title_hit_count("", "随便什么标题") == 0


def _doc(path, title, score, kind="note"):
    return {"id": path, "kind": kind, "title": title, "score": score,
            "type": "doc" if kind not in ("rule", "redline") else kind,
            "source": "mem.doc"}


def test_apply_quota_caps_rules_at_two_and_keeps_scores():
    """② 配额：前 5 条旧顺序全是规则时，top5 只留 2 条规则，后续文档补位。

    同时验证「只改选取顺序」：成员集合不变、每条 score 字段原样。
    （候选形态贴近生产：search_personal 出 limit 条文档 + 规则层再插规则，
    非规则候选总是够填窗口；配额是「上限」不是「精确配额」，候选枯竭时
    宁可让第 3 条规则补位也不丢结果。）
    """
    cands = [_doc(f"rule{i}.md", f"通用规则{i}", 10.0 + i, kind="rule") for i in range(5)]
    cands += [_doc("doc6.md", "讲域名的文档", 3.0),
              _doc("doc7.md", "另一份普通文档", 2.5),
              _doc("doc8.md", "再一份普通文档", 2.0)]
    before = {c["id"]: dict(c) for c in cands}
    out = svc._rank_v2_apply(cands, "域名", limit=8)
    kinds5 = [r["kind"] for r in out[:5]]
    assert kinds5.count("rule") <= 2, kinds5
    assert out[0]["id"] == "doc6.md", "标题命中的文档应补位到 top5（讲域名优先）"
    # 池内次序：标题命中的 doc6 最前 → 规则按加权分占 2 个配额位 → 其余文档补位
    assert [r["id"] for r in out[:5]] == ["doc6.md", "rule4.md", "rule3.md",
                                           "doc7.md", "doc8.md"], out[:5]
    # 第 3 条规则起顺延：仍留在结果里（limit=8 时位次 6-8），保持相对顺序
    assert [r["id"] for r in out[5:]] == ["rule2.md", "rule1.md", "rule0.md"], out[5:]
    # 纯重排：成员不变、score 不改
    assert sorted(c["id"] for c in out) == sorted(c["id"] for c in cands)
    for r in out:
        assert r["score"] == before[r["id"]]["score"], "v2 不许改 score 字段"


def test_apply_title_bonus_beats_generic_rule():
    """③ 标题命中加权：讲 query 主题的文档（标题命中）越过通用规则浮到池顶。"""
    cands = [
        _doc("generic-rule.md", "检索质量每日评测规则", 10.0, kind="redline"),
        _doc("domain-doc.md", "内网域名访问规范", 5.0),
        _doc("other-doc.md", "完全无关的文档", 8.0),
    ]
    out = svc._rank_v2_apply(cands, "域名访问", limit=5)
    assert out[0]["id"] == "domain-doc.md", "标题命中「域名」的文档应排第一"
    # 池内其余按加权分：通用规则 10 > 无关文档 8（标题命中加权只改相对次序）
    assert out[1]["id"] == "generic-rule.md"
    assert out[2]["id"] == "other-doc.md"


def test_rule_query_top1_still_rule():
    """④ 防回归（断言 1）：规则类 query「红线 删除 校验」→ top1 仍是对应 rule。"""
    cands = [
        _doc("redline-del.md", "删除/移动本地源前必须校验 sha256", 11.0, kind="redline"),
        _doc("redline-2.md", "磁盘写满构建必须 no-cache", 10.5, kind="redline"),
        _doc("redline-3.md", "派单在线判定看心跳", 10.2, kind="rule"),
        _doc("domain-doc.md", "内网域名访问规范", 5.0),
        _doc("plain-doc.md", "普通文档", 4.0),
        _doc("plain-doc2.md", "另一份普通文档", 3.0),
    ]
    out = svc._rank_v2_apply(cands, "红线 删除 校验", limit=8)
    top1 = out[0]
    assert top1["kind"] in ("rule", "redline"), top1
    assert "删除" in top1["title"] and "校验" in top1["title"], top1
    assert top1["id"] == "redline-del.md"
    # 配额仍生效：top5 内 rule/redline ≤ 2（第 3 条规则顺延到位次 6）
    assert sum(1 for r in out[:5] if r["kind"] in ("rule", "redline")) <= 2
    assert out[5]["id"] == "redline-3.md"


def test_rule_query_top1_rule_via_search_end_to_end(monkeypatch):
    """④+⑤ 端到端：search() 在规则置前 + exact 置顶之后套 v2，top1 仍是规则、返回结构不变。"""
    _patch_search_deps(monkeypatch, personal=[
        _doc("domain-doc.md", "内网域名访问规范", 5.0),
        _doc("plain-doc.md", "普通文档", 4.0),
        _doc("plain-doc2.md", "另一份普通文档", 3.0),
    ], rules=[
        _doc("redline-del.md", "删除/移动本地源前必须校验 sha256", 11.0, kind="redline"),
        _doc("redline-2.md", "磁盘写满构建必须 no-cache", 10.5, kind="redline"),
        _doc("redline-3.md", "派单在线判定看心跳", 10.2, kind="rule"),
    ])
    monkeypatch.delenv("MEM_SEARCH_RANK_V2", raising=False)
    res = svc.search("红线 删除 校验", "owner", limit=5)
    top1 = res["results"][0]
    assert top1["kind"] == "redline" and top1["id"] == "redline-del.md"
    assert sum(1 for r in res["results"][:5]
               if r["kind"] in ("rule", "redline")) <= 2
    # 返回结构不变：search() 的键集合与旧契约一致
    assert set(res) == {"query", "scope", "kind_filter", "include_history",
                       "results", "count", "rules", "conversation_hits", "hints"}


def test_domain_query_promotes_domain_doc(monkeypatch):
    """③+② 端到端（断言 2）：「问域名」类 query → 讲域名的文档优先，规则 ≤2 条。"""
    _patch_search_deps(monkeypatch, personal=[
        _doc("domain-doc.md", "内网域名访问规范", 5.0),
        _doc("plain-doc.md", "普通文档讲别的", 6.0),
        _doc("plain-doc2.md", "再一份文档", 4.0),
    ], rules=[
        _doc("generic-rule.md", "检索质量每日评测规则", 10.0, kind="redline"),
        _doc("generic-rule2.md", "收益预估必须先有实测基线", 9.5, kind="rule"),
        _doc("generic-rule3.md", "巡检必须有调度方", 9.0, kind="rule"),
    ])
    monkeypatch.delenv("MEM_SEARCH_RANK_V2", raising=False)
    res = svc.search("内网服务该用域名还是 IP 端口访问？", "owner", limit=5)
    top5 = res["results"][:5]
    kinds = [r["kind"] for r in top5]
    assert kinds.count("rule") + kinds.count("redline") <= 2, kinds
    assert "domain-doc.md" in [r["id"] for r in top5]
    # 讲域名的文档应排在通用规则之前（标题命中加权生效）
    domain_rank = next(i for i, r in enumerate(top5) if r["id"] == "domain-doc.md")
    first_rule_rank = next(i for i, r in enumerate(top5)
                          if r["kind"] in ("rule", "redline"))
    assert domain_rank < first_rule_rank, top5


def test_rank_v2_off_rolls_back_to_old_order(monkeypatch):
    """① 端到端回滚：MEM_SEARCH_RANK_V2=0 → search 结果顺序 = 旧排序（规则置前）。"""
    _patch_search_deps(monkeypatch, personal=[
        _doc("domain-doc.md", "内网域名访问规范", 5.0),
    ], rules=[
        _doc("generic-rule.md", "检索质量每日评测规则", 10.0, kind="redline"),
    ])
    monkeypatch.setenv("MEM_SEARCH_RANK_V2", "0")
    res = svc.search("域名", "owner", limit=5)
    # 旧排序：规则无条件置前
    assert res["results"][0]["id"] == "generic-rule.md"
    assert res["results"][1]["id"] == "domain-doc.md"


def test_search_expands_pool_and_fills_beyond_original_top5(monkeypatch):
    """② 扩池补位：讲域名的文档旧排序排第 8（top5 之外）→ v2 扩池后进 top5。

    旧排序（规则置前 + doc 按分）：rule1/rule2/rule3 > docHi/docHi2 占满 top5，
    域名文档被挤到第 8。v2 扩池取到它 → 标题命中加权 + 配额补位把它拉进 top5。
    """
    personal = [
        _doc("docHi.md", "高分的无关文档", 9.0),
        _doc("docHi2.md", "另一份高分文档", 8.5),
        _doc("docMid.md", "中等文档", 6.0),
        _doc("docMid2.md", "中等文档二", 5.5),
        _doc("docMid3.md", "中等文档三", 5.0),
        _doc("docMid4.md", "中等文档四", 4.5),
        _doc("domain-doc.md", "内网域名访问规范", 4.0),   # 旧排序第 8，top5 之外
        _doc("docLo.md", "低分文档", 1.0),
    ]
    _patch_search_deps(monkeypatch, personal=personal, rules=[
        _doc("rule1.md", "检索质量每日评测规则", 10.0, kind="redline"),
        _doc("rule2.md", "收益预估必须先有实测基线", 9.5, kind="rule"),
        _doc("rule3.md", "巡检必须有调度方", 9.0, kind="rule"),
    ])
    monkeypatch.delenv("MEM_SEARCH_RANK_V2", raising=False)
    res = svc.search("内网服务该用域名还是 IP 端口访问？", "owner", limit=5)
    top5 = res["results"][:5]
    ids = [r["id"] for r in top5]
    assert "domain-doc.md" in ids, "扩池后讲域名的文档应补位进 top5: %s" % ids
    assert ids[0] == "domain-doc.md", "标题命中文档应排第一: %s" % ids
    kinds = [r["kind"] for r in top5]
    assert kinds.count("rule") + kinds.count("redline") <= 2, kinds
    assert res["count"] == 5, "返回条数仍受 limit 约束"


# ── search() 依赖打桩（沿用 test_search_two_stage.py 的无库风格）────────────────


def _patch_search_deps(monkeypatch, personal, rules):
    """把 search() 的 IO 依赖换成假实现：personal 按 limit 截取（模拟扩池）、
    规则置前（模拟 _search_rule_results）。"""
    def fake_personal(q, uid, lim, *a, **k):
        return list(personal)[:max(1, min(int(lim), 50))]

    monkeypatch.setattr(svc, "search_personal", fake_personal)
    monkeypatch.setattr(svc, "search_public", lambda *a, **k: [])
    monkeypatch.setattr(svc, "_exact_id_path_hits", lambda *a, **k: [])

    def fake_rules(user_id, query, results, include_history=False):
        # 模拟生产行为：命中规则的置前（WO-F2），其余保持传入顺序
        pinned = [r for r in rules if r["id"] not in {x["id"] for x in results}]
        return pinned + list(results), list(pinned)

    monkeypatch.setattr(svc, "_search_rule_results", fake_rules)
    monkeypatch.setattr(svc, "conv_search",
                        lambda *a, **k: {"matches": []})
    monkeypatch.setattr(svc._doc_version, "annotate", lambda *a, **k: None)
    monkeypatch.setattr(svc._visibility, "hidden_ids", lambda: set())
