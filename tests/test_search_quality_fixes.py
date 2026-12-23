"""c043 search 质量 7 修的无库回归（任务卡 t-20261212-c043）。

对应 overnight/review/search-spotcheck-20261212.md 的 7 条建议：
① 同一规则多 id 去重（g001）          ② 探针/测试会话降权（g003）
③ rule/redline 规范意图加权（g001/g003）④ 口语 query 归一化（g004/g006）
⑤ 多意图拆分（g010）                   ⑥ 召回缺口：分句轮转取词 + 规则 gram 匹配（g005/g006）
⑦ score 与输出顺序一致性（rank/rank_score）

每项都有独立环境变量开关，默认开；=0 时逐项回退旧行为。全部用例不连库。

运行：python -m pytest tests/test_search_quality_fixes.py -q
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import app.service as svc  # noqa: E402


# ── 公共 ─────────────────────────────────────────────────────────────────────

_SWITCHES = (
    "MEM_SEARCH_DEDUPE",
    "MEM_SEARCH_PROBE_DOWNWEIGHT",
    "MEM_SEARCH_RULE_INTENT",
    "MEM_SEARCH_COLLOQUIAL",
    "MEM_SEARCH_MULTI_INTENT",
    "MEM_SEARCH_RULE_GRAM",
    "MEM_SEARCH_TERM_BALANCE",
    "MEM_SEARCH_ORDER_META",
)


def _doc(path, title, score, kind="note", **kw):
    item = {"id": path, "kind": kind, "title": title, "score": score,
            "type": "doc" if kind not in ("rule", "redline") else kind,
            "source": "mem.doc", "snippet": kw.pop("snippet", "")}
    item.update(kw)
    return item


def _rec(path, title, summary="", topics=None, priority=100, pinned=True, kind="rule"):
    return {"path": path, "title": title, "summary": summary, "topics": topics or [],
            "priority": priority, "pinned": pinned, "kind": kind}


def _patch_search_deps(monkeypatch, personal, rules=()):
    """把 search() 的 IO 依赖换成假实现（沿用 test_search_rank.py 的无库风格）。"""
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


# ── 开关：默认全开、=0 可回退 ─────────────────────────────────────────────────

def test_all_switches_default_on_and_rollback(monkeypatch):
    for env in _SWITCHES:
        monkeypatch.delenv(env, raising=False)
        assert svc._c043_on(env) is True, env
        for off in ("0", "false", "no", "off", "FALSE"):
            monkeypatch.setenv(env, off)
            assert svc._c043_on(env) is False, (env, off)
        monkeypatch.setenv(env, "1")
        assert svc._c043_on(env) is True, env


# ── ① 同一规则多 id 去重（g001）───────────────────────────────────────────────

def test_dedupe_same_rule_title_keeps_one_seat():
    a = _doc("cloud/owner/a.md", "REDLINE 改代码前先确认目标仓库/进程/端口/DB", 0.3015, kind="rule")
    b = _doc("cloud/owner/b.md", "REDLINE 改代码前先确认目标仓库/进程/端口/DB", 0.2978, kind="redline")
    c = _doc("cloud/owner/c.md", "另一条完全不同的文档", 0.5)
    out = svc._dedupe_results([a, b, c])
    assert [x["id"] for x in out] == ["cloud/owner/b.md", "cloud/owner/c.md"], "同标题只留一席且 redline 优先"


def test_dedupe_trailing_qualifier_and_short_title():
    a = _doc("x1.md", "可携带任务清单（state）", 1.0)
    b = _doc("x2.md", "可携带任务清单（log）", 0.9)
    short1 = _doc("s1.md", "端口", 1.0)
    short2 = _doc("s2.md", "端口", 0.8)
    out = svc._dedupe_results([a, b, short1, short2])
    assert [x["id"] for x in out] == ["x1.md", "s1.md", "s2.md"], "尾部括注合并；短标题不误合并"


def test_dedupe_off_end_to_end(monkeypatch):
    dup = [_doc("a.md", "同一条规则标题甲乙丙丁", 1.0, kind="rule"),
           _doc("b.md", "同一条规则标题甲乙丙丁", 0.9, kind="redline")]
    _patch_search_deps(monkeypatch, personal=dup)
    monkeypatch.setenv("MEM_SEARCH_DEDUPE", "0")
    res = svc.search("规则", "owner", limit=5)
    assert len([r for r in res["results"] if r["id"] in ("a.md", "b.md")]) == 2
    monkeypatch.delenv("MEM_SEARCH_DEDUPE")
    res = svc.search("规则", "owner", limit=5)
    assert len([r for r in res["results"] if r["id"] in ("a.md", "b.md")]) == 1


# ── ② 探针/测试会话降权（g003）───────────────────────────────────────────────

def test_probe_item_detection():
    assert svc._is_probe_item({"id": "probe-teleai-154628", "title": "在线", "snippet": "在线"})
    assert svc._is_probe_item({"id": "dsh:session-x", "source": "probe-qiniu",
                               "title": "只回复两个字：在线", "snippet": "在线"})
    assert svc._is_probe_item({"id": "c1", "title": "调用 zhishu 服务器的 capabilities 工具",
                               "snippet": "工具列表"})
    assert not svc._is_probe_item({"id": "cloud/owner/x.md", "title": "派单在线判定看心跳",
                                   "snippet": "正常文档正文"})


def test_probe_downweighted_below_normal_doc(monkeypatch):
    probe = {"id": "probe-teleai-1", "kind": "conversation", "type": "conversation",
             "source": "probe-teleai", "title": "只回复两个字：在线", "snippet": "在线",
             "score": 1.343}
    doc = _doc("doc.md", "派单在线判定看心跳不看健康位", 0.9, kind="rule")
    monkeypatch.delenv("MEM_SEARCH_PROBE_DOWNWEIGHT", raising=False)
    out = svc._rank_v2_apply([probe, doc], "渠道在线不在线", limit=5)
    assert [x["id"] for x in out] == ["doc.md", "probe-teleai-1"]


def test_probe_downweight_off_restores_old_order(monkeypatch):
    probe = {"id": "probe-teleai-1", "kind": "conversation", "type": "conversation",
             "source": "probe-teleai", "title": "只回复两个字：在线", "snippet": "在线",
             "score": 1.343}
    doc = _doc("doc.md", "派单在线判定看心跳不看健康位", 0.9)  # 非规则：同档位比较
    monkeypatch.setenv("MEM_SEARCH_PROBE_DOWNWEIGHT", "0")
    out = svc._rank_v2_apply([probe, doc], "渠道在线不在线", limit=5)
    assert [x["id"] for x in out] == ["probe-teleai-1", "doc.md"]


# ── ③ rule/redline 规范意图加权 ───────────────────────────────────────────────

def test_rule_intent_detection():
    for q in ("有没有硬性规定", "能不能派单", "这算不算巡检", "该不该接受"):
        assert svc._rule_intent(q) is True, q
    assert svc._rule_intent("磁盘写满了怎么清理") is False


def test_rule_intent_boost_rank(monkeypatch):
    rule = _doc("r.md", "内部访问走域名", 1.0, kind="redline")
    plain = _doc("d.md", "端口占用排查", 1.2)
    monkeypatch.delenv("MEM_SEARCH_RULE_INTENT", raising=False)
    assert [x["id"] for x in svc._rank_v2_apply([plain, rule], "有没有硬性规定", limit=5)] == \
        ["r.md", "d.md"]


def test_rule_intent_off_restores_old_order(monkeypatch):
    rule = _doc("r.md", "内部访问走域名", 1.0, kind="redline")
    plain = _doc("d.md", "端口占用排查", 1.2)
    monkeypatch.setenv("MEM_SEARCH_RULE_INTENT", "0")
    assert [x["id"] for x in svc._rank_v2_apply([plain, rule], "有没有硬性规定", limit=5)] == \
        ["d.md", "r.md"]


# ── ④ 口语 query 归一化（g004/g006）───────────────────────────────────────────

def test_colloquial_expand_g004_g006(monkeypatch):
    monkeypatch.delenv("MEM_SEARCH_COLLOQUIAL", raising=False)
    g004 = svc._colloquial_terms("有人拍胸脯说优化能提升好几倍，但没给实测前后数据",
                                ["优化", "提升"])
    assert "实测基线" in g004 and "收益预估" in g004
    g006 = svc._colloquial_terms("派出去的子任务三个小时没动静", ["子任", "任务"])
    assert "超时" in g006 and "无进展" in g006 and "主动介入" in g006

def test_colloquial_off_no_expand(monkeypatch):
    monkeypatch.setenv("MEM_SEARCH_COLLOQUIAL", "0")
    terms = ["优化", "提升"]
    assert svc._colloquial_terms("有人拍胸脯说优化能提升好几倍", terms) == terms


# ── ⑤ 多意图拆分（g010）──────────────────────────────────────────────────────

def test_split_intents_g010():
    segs = svc._split_intents("k3s 集群 VIP 和域名怎么收尾的？etcd 3 票和应用双副本定了吗")
    assert len(segs) == 2
    assert "etcd" in segs[1]
    assert len(svc._split_intents("只有一个问题")) == 1
    assert svc._split_intents("") == []


def test_multi_intent_merge_round_robin(monkeypatch):
    monkeypatch.delenv("MEM_SEARCH_MULTI_INTENT", raising=False)
    q = "第一问是什么？第二问又是什么"
    def fn(seg):
        return ([{"id": "a1"}, {"id": "a2"}] if "第一" in seg
                else [{"id": "b1"}, {"id": "b2"}])
    merged = svc._multi_intent_search(q, 5, fn)
    assert [x["id"] for x in merged] == ["a1", "b1", "a2", "b2"]


def test_multi_intent_off_returns_none(monkeypatch):
    monkeypatch.setenv("MEM_SEARCH_MULTI_INTENT", "0")
    q = "第一问是什么？第二问又是什么"
    assert svc._multi_intent_search(q, 5, lambda seg: []) is None


def test_multi_intent_end_to_end(monkeypatch):
    def fake_personal(q, uid, lim, *a, **k):
        if "etcd" in q:
            return [_doc("etcd.md", "etcd 三票与双副本收尾", 2.0)]
        return [_doc("vip.md", "k3s VIP 与域名收尾", 2.0)]

    _patch_search_deps(monkeypatch, personal=[])
    monkeypatch.setattr(svc, "search_personal", fake_personal)
    monkeypatch.delenv("MEM_SEARCH_MULTI_INTENT", raising=False)
    res = svc.search("k3s 集群 VIP 和域名怎么收尾的？etcd 3 票和应用双副本定了吗",
                     "owner", limit=5)
    ids = [r["id"] for r in res["results"]]
    assert "vip.md" in ids and "etcd.md" in ids


# ── ⑥ 召回缺口：分句轮转取词 + 规则 gram 匹配（g005/g006）────────────────────

def test_term_balance_keeps_second_clause_terms(monkeypatch):
    q = "磁盘写满了还能正常 build 镜像吗要注意什么"
    monkeypatch.delenv("MEM_SEARCH_TERM_BALANCE", raising=False)
    assert "镜像" in svc._gram_terms(q)
    monkeypatch.setenv("MEM_SEARCH_TERM_BALANCE", "0")
    assert "镜像" not in svc._gram_terms(q)


def test_rule_gram_recall_g005_g006(monkeypatch):
    monkeypatch.delenv("MEM_SEARCH_RULE_GRAM", raising=False)
    g005 = _rec("cloud/owner/20261209-b278cd9f.md",
                "【强制】巡检必须有调度方：只挂 HTTP 入口的巡检等于不存在",
                topics=[])
    g006 = _rec("cloud/owner/20261209-939794a2.md",
                "【强制】子任务超过 3 小时无实质进展 = 异常，必须主动介入")
    q5 = "巡检脚本只挂了 HTTP 接口没人定时触发，这算巡检存在吗"
    q6 = "派出去的子任务三个小时没动静，算异常吗该怎么处理"
    assert svc._rule_gram_score(g005, q5) >= 2
    assert svc._rule_gram_score(g006, q6) >= 2
    assert svc._rule_hit(g005, q5, gram=True) is True
    assert svc._rule_hit(g006, q6, gram=True) is True


def test_rule_gram_off_rolls_back(monkeypatch):
    g005 = _rec("cloud/owner/20261209-b278cd9f.md",
                "【强制】巡检必须有调度方：只挂 HTTP 入口的巡检等于不存在",
                topics=[])
    q5 = "巡检脚本只挂了 HTTP 接口没人定时触发，这算巡检存在吗"
    assert svc._rule_hit_score(g005, q5, gram=True) > svc._rule_hit_score(g005, q5, gram=False)


def test_search_rule_results_orders_by_gram_overlap(monkeypatch):
    expected = _rec("cloud/owner/expected.md", "【强制】巡检必须有调度方：只挂 HTTP 入口的巡检等于不存在")
    noise = _rec("cloud/owner/noise.md", "夜间批量整理记录", priority=100)
    monkeypatch.setattr(svc._rules, "active", lambda uid, include_voided=False: [noise, expected])
    monkeypatch.delenv("MEM_SEARCH_RULE_GRAM", raising=False)

    class _Cur:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def execute(self, *a, **k):
            pass

        def fetchone(self):
            return ("规则正文", None)

    class _Conn:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def cursor(self):
            return _Cur()

    monkeypatch.setattr(svc, "_conn", lambda dsn: _Conn())
    results, items = svc._search_rule_results(
        "owner", "巡检脚本只挂了 HTTP 接口没人定时触发，这算巡检存在吗", [])
    assert [r["id"] for r in items][0] == "cloud/owner/expected.md"
    assert "cloud/owner/noise.md" not in [r["id"] for r in items]


# ── ⑦ score 与输出顺序一致性 ─────────────────────────────────────────────────

def test_annotate_order_monotone():
    rows = [{"id": "a"}, {"id": "b"}, {"id": "c"}]
    svc._annotate_order(rows)
    assert [r["rank"] for r in rows] == [1, 2, 3]
    assert [r["rank_score"] for r in rows] == [1.0, 0.5, 0.3333]
    assert rows[0]["rank_score"] > rows[1]["rank_score"] > rows[2]["rank_score"]


def test_search_annotates_rank_end_to_end(monkeypatch):
    _patch_search_deps(monkeypatch, personal=[
        _doc("d1.md", "文档一", 3.0),
        _doc("d2.md", "文档二", 2.0),
    ])
    monkeypatch.delenv("MEM_SEARCH_ORDER_META", raising=False)
    res = svc.search("文档", "owner", limit=5)
    assert [r["rank"] for r in res["results"]] == [1, 2]
    assert res["results"][0]["rank_score"] > res["results"][1]["rank_score"]
    assert any("rank_score" in h for h in res["hints"])


def test_order_meta_off_no_rank_fields(monkeypatch):
    _patch_search_deps(monkeypatch, personal=[_doc("d1.md", "文档一", 3.0)])
    monkeypatch.setenv("MEM_SEARCH_ORDER_META", "0")
    res = svc.search("文档", "owner", limit=5)
    assert "rank" not in res["results"][0]
    assert not any("rank_score" in h for h in res["hints"])
