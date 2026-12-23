"""c010（2026-12-11）优化开关回归：默认关 = c011 行为逐字不变；变体 A/B 结构锁测。

不连库：_conn 换假连接，_coarse_candidates 真跑（假游标收 SQL 断言形状）。
运行：python -m pytest tests/test_search_c010_opts.py -q
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import app.service as svc  # noqa: E402


class _FakeCursor:
    """按 SQL 目标表返回对应形状行：粗筛/精排 doc 给 6 列、conv 给 7 列。"""

    def __init__(self, rows=None):
        self.rows = rows
        self.calls: list[tuple[str, dict]] = []

    def execute(self, sql, params=None):
        self.calls.append((sql, params or {}))
        if self.rows is None:
            if "mem.conv" in sql:
                self.rows = [("c1", "s1", "标题", "正文", None, 3, 0.5)]
            else:
                self.rows = [("cloud/owner/a.md", "note", "标题", "正文", None, 1.0)]

    def fetchall(self):
        return self.rows

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _FakeConn:
    def __init__(self, cursor=None):
        self._cursor = cursor or _FakeCursor()

    def cursor(self):
        return self._cursor

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _params(n_terms=2):
    params = {
        "uid": "owner", "lim": 15, "q": "甲 乙", "qpat": "%甲 乙%", "kind": "",
        "incl_pending": False, "meta_re": "x", "meta_pen": 0.5, "sup": [],
        "cand_cap": 300,
    }
    for i in range(n_terms):
        params[f"p{i}"] = f"%t{i}%"
        params[f"t{i}"] = f"t{i}"
    return params


def _run(monkeypatch, **env):
    """清开关 → 设 env → 假连接跑 _personal_rows，返回 (主游标调用, 精排 SQL 列表)。"""
    for k in ("MEM_SEARCH_TWO_STAGE", "MEM_SEARCH_TOPN_COARSE",
              "MEM_SEARCH_FINE_MATERIALIZED", "MEM_SEARCH_CAND_CAP"):
        monkeypatch.delenv(k, raising=False)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    main_cur = _FakeCursor(rows=[("cloud/owner/a.md", "note", "标题", "正文", None, 1.0)])
    conns: list[_FakeConn] = []

    def _factory(dsn, conn=None):
        conns.append(_FakeConn(conn) if conn is not None else _FakeConn())
        return conns[-1]

    monkeypatch.setattr(svc, "_conn", _factory)
    rows = svc._personal_rows(main_cur, _params(), 2, 15, "cover", None,
                              timing={})
    fine_sqls = [c.cursor().calls[0][0] for c in conns]
    return rows, main_cur, conns, fine_sqls


def test_defaults_off_keeps_c011_shape(monkeypatch):
    """默认（开关全关）：粗筛一条 OR 大查询、精排不带 materialized、两支并行。"""
    rows, main_cur, conns, fine_sqls = _run(monkeypatch)
    coarse_sql = main_cur.calls[0][0]
    assert "or (title ilike" in coarse_sql or "(title ilike %(p0)s or body ilike %(p0)s)" in coarse_sql
    assert "limit %(cand_cap)s" in coarse_sql
    assert len(conns) == 2  # doc/conv 各一条精排连接
    for sql in fine_sqls:
        assert "materialized" not in sql
    assert rows and rows[0]["id"] == "cloud/owner/a.md"


def test_topn_coarse_per_term(monkeypatch):
    """MEM_SEARCH_TOPN_COARSE>0：粗筛每词一条 ilike + similarity 排序（n_terms×2 条）。"""
    rows, main_cur, conns, fine_sqls = _run(monkeypatch, MEM_SEARCH_TOPN_COARSE="300")
    coarse_calls = main_cur.calls
    assert len(coarse_calls) == 4  # doc 2 词 + conv 2 词
    for sql, _ in coarse_calls:
        assert "order by similarity(lower(title), lower(%(q)s)) desc" in sql
        assert "limit %(topn)s" in sql
    assert len({c[1]["topn"] for c in coarse_calls}) == 1
    assert coarse_calls[0][1]["topn"] == 300


def test_materialized_fine_sql(monkeypatch):
    """MEM_SEARCH_FINE_MATERIALIZED=1：精排 SQL 走 materialized CTE，match 原样复用。"""
    rows, main_cur, conns, fine_sqls = _run(monkeypatch, MEM_SEARCH_FINE_MATERIALIZED="1")
    assert len(fine_sqls) == 2
    for sql in fine_sqls:
        assert sql.startswith("with s as materialized")
        assert "order by score desc, updated_at desc limit %(lim)s" in sql
    # match 条件仍在外层 where（表达式没丢）
    assert fine_sqls[0].count("(title ilike %(p0)s or body ilike %(p0)s)") >= 1


def test_materialized_off_variants(monkeypatch):
    """开关值解析：false/no/off 都算关。"""
    for v in ("0", "false", "no", "off"):
        rows, main_cur, conns, fine_sqls = _run(monkeypatch, MEM_SEARCH_FINE_MATERIALIZED=v)
        assert len(fine_sqls) == 2
        for sql in fine_sqls:
            assert "materialized" not in sql


def test_topn_env_int_parse(monkeypatch):
    """MEM_SEARCH_TOPN_COARSE 非法值回退 0（= 关）。"""
    monkeypatch.delenv("MEM_SEARCH_TOPN_COARSE", raising=False)
    assert svc._env_int("MEM_SEARCH_TOPN_COARSE", 0) == 0
    monkeypatch.setenv("MEM_SEARCH_TOPN_COARSE", "250")
    assert svc._env_int("MEM_SEARCH_TOPN_COARSE", 0) == 250
    monkeypatch.setenv("MEM_SEARCH_TOPN_COARSE", "abc")
    assert svc._env_int("MEM_SEARCH_TOPN_COARSE", 0) == 0


def test_c2_reuse_skips_coarse(monkeypatch):
    """doc_cands_override/conv_cands_override 传入时不再跑粗筛（c010 变体 C2）。"""
    for k in ("MEM_SEARCH_TWO_STAGE", "MEM_SEARCH_CAND_REUSE"):
        monkeypatch.delenv(k, raising=False)
    main_cur = _FakeCursor()
    conns: list[_FakeConn] = []

    def _factory(dsn, conn=None):
        conns.append(_FakeConn(conn) if conn is not None else _FakeConn())
        return conns[-1]

    monkeypatch.setattr(svc, "_conn", _factory)
    rows = svc._personal_rows(main_cur, _params(), 2, 15, "cover", None,
                             doc_cands_override=["cloud/owner/a.md"],
                             conv_cands_override=["c1"], timing={})
    # 粗筛被跳过：主游标零调用；精排两支照跑
    assert main_cur.calls == []
    assert len(conns) == 2
    assert rows and {r["type"] for r in rows} == {"doc", "conversation"}
