"""检索池噪声口径回归（2027-01-01）：event 流水 / tool/* dump 不进 doc 召回。

背景：internal API 原来「召回后丢弃」，limit 被噪声占掉——实测生产 10 条典型 query
粗筛候选池噪声占 28.3%、结果层 22.0%。现下沉到 SQL（粗筛/精排/门控快车道同口径），
默认开，MEM_SEARCH_NOISE_FILTER=0 逐字回退；显式 kind 过滤时点到名的意图优先。

不连库：假游标收 SQL 断言形状。运行：python -m pytest tests/test_search_noise_filter.py -q
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import app.service as svc  # noqa: E402

NOISE_FRAG = "kind <> 'event'"


class _FakeCursor:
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


def _params(n_terms=2, kind=""):
    params = {
        "uid": "owner", "lim": 15, "q": "甲 乙", "qpat": "%甲 乙%", "kind": kind,
        "incl_pending": False, "meta_re": "x", "meta_pen": 0.5, "sup": [],
        "cand_cap": 300,
    }
    for i in range(n_terms):
        params[f"p{i}"] = f"%t{i}%"
        params[f"t{i}"] = f"t{i}"
    return params


def _clear_env(monkeypatch):
    monkeypatch.delenv("MEM_SEARCH_NOISE_FILTER", raising=False)
    for k in ("MEM_SEARCH_TWO_STAGE", "MEM_SEARCH_TOPN_COARSE",
              "MEM_SEARCH_FINE_MATERIALIZED", "MEM_SEARCH_CAND_CAP"):
        monkeypatch.delenv(k, raising=False)


def test_helper_default_on_and_rollback(monkeypatch):
    _clear_env(monkeypatch)
    frag = svc.noise_pool_sql()
    assert NOISE_FRAG in frag and "tool/" in frag
    for v in ("0", "false", "no", "off"):
        monkeypatch.setenv("MEM_SEARCH_NOISE_FILTER", v)
        assert svc.noise_pool_sql() == ""


def test_coarse_sql_has_noise_by_default(monkeypatch):
    _clear_env(monkeypatch)
    cur = _FakeCursor(rows=[])
    svc._coarse_candidates(cur, _params(), 2, False, False, "", "", 300)
    doc_sql = cur.calls[0][0]
    assert NOISE_FRAG in doc_sql and "tool/" in doc_sql
    # conv 侧 SQL 不带 doc 语义的条件
    assert all("kind <>" not in sql for sql, _ in cur.calls[1:])


def test_coarse_sql_noise_off_with_env(monkeypatch):
    _clear_env(monkeypatch)
    monkeypatch.setenv("MEM_SEARCH_NOISE_FILTER", "0")
    cur = _FakeCursor(rows=[])
    svc._coarse_candidates(cur, _params(), 2, False, False, "", "", 300)
    assert NOISE_FRAG not in cur.calls[0][0]


def test_explicit_kind_skips_noise(monkeypatch):
    """点名要看 event/tool 时显式意图优先，不叠加噪声排除。"""
    _clear_env(monkeypatch)
    cur = _FakeCursor(rows=[])
    svc._coarse_candidates(cur, _params(kind="event"), 2, False, False, "event", "", 300)
    assert NOISE_FRAG not in cur.calls[0][0]


def test_fine_and_presel_sql_have_noise(monkeypatch):
    _clear_env(monkeypatch)
    main_cur = _FakeCursor(rows=[("cloud/owner/a.md", "note", "标题", "正文", None, 1.0)])
    conns: list[_FakeConn] = []

    def _factory(dsn, conn=None):
        conns.append(_FakeConn(conn) if conn is not None else _FakeConn())
        return conns[-1]

    monkeypatch.setattr(svc, "_conn", _factory)
    svc._personal_rows(main_cur, _params(), 2, 15, "cover", None, timing={})
    fine_sqls = [c.cursor().calls[0][0] for c in conns]
    assert len(fine_sqls) == 2
    assert any(NOISE_FRAG in s for s in fine_sqls)      # doc 精排带噪声条件
    assert any(NOISE_FRAG not in s for s in fine_sqls)  # conv 精排不带


def test_fine_sql_noise_off_with_env(monkeypatch):
    _clear_env(monkeypatch)
    monkeypatch.setenv("MEM_SEARCH_NOISE_FILTER", "0")
    main_cur = _FakeCursor(rows=[("cloud/owner/a.md", "note", "标题", "正文", None, 1.0)])
    conns: list[_FakeConn] = []

    def _factory(dsn, conn=None):
        conns.append(_FakeConn(conn) if conn is not None else _FakeConn())
        return conns[-1]

    monkeypatch.setattr(svc, "_conn", _factory)
    svc._personal_rows(main_cur, _params(), 2, 15, "cover", None, timing={})
    assert all(NOISE_FRAG not in c.cursor().calls[0][0] for c in conns)


def test_materialized_backend_has_noise(monkeypatch):
    _clear_env(monkeypatch)
    cur = _FakeCursor(rows=[("cloud/owner/a.md",)])
    svc._search_doc_candidates(cur, _params(), 2, False, "", 300)
    assert NOISE_FRAG in cur.calls[0][0] and "tool/" in cur.calls[0][0]


def test_fast_lane_has_noise(monkeypatch):
    """门控快车道（gate_fast 的索引与预筛）同口径。"""
    _clear_env(monkeypatch)
    sql = svc._fast_rows_sql()
    assert NOISE_FRAG in sql and "tool/" in sql
    qg = {"记", "忆"}
    w = {"记": 1.0, "忆": 1.0}
    pre, _params_list = svc._fast_prefilter_sql(qg, w, "owner", 2.0, 200)
    assert NOISE_FRAG in pre
    monkeypatch.setenv("MEM_SEARCH_NOISE_FILTER", "0")
    assert NOISE_FRAG not in svc._fast_rows_sql()
    pre2, _ = svc._fast_prefilter_sql(qg, w, "owner", 2.0, 200)
    assert NOISE_FRAG not in pre2
