"""两阶段召回 + doc/conv 并行精排（2026-12-11 c011 search 提速）的无库回归。

锁住四件事：
① MEM_SEARCH_TWO_STAGE 默认开、=0 回退旧串行全表（开关可一键回滚）；
② 开启时：粗筛先跑（GIN trgm ilike 候选），doc/conv 精排各走独立连接并行，
   精排 SQL 与旧全表版逐字一致、只多一个候选集过滤（path/id = any(...)）；
③ 任一支精排异常 → 整体回退旧串行全表，结果集不拼半截（异常可回收）；
④ _GRAM_LIMIT 默认 8、MEM_GRAM_LIMIT=12 可回滚旧预算。

DB 侧等价性（golden 40 条 recall/MRR 对拍）不在此处，走 review/ 评测脚本。
运行：python -m pytest tests/test_search_two_stage.py -q
"""
from __future__ import annotations

import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import app.service as svc  # noqa: E402

_NOW = datetime(2026, 12, 11, tzinfo=timezone.utc)


class _FakeCursor:
    """假游标：fetchall 按 execute 次序依次返回 batches（一次 execute 一批）。"""

    def __init__(self, rows=None, fail_on=None, batches=None):
        self.batches = batches if batches is not None else [rows or []]
        self.rows = self.batches[-1]
        self.fail_on = fail_on or []
        self.calls: list[tuple[str, dict]] = []

    def execute(self, sql, params=None):
        self.calls.append((sql, params or {}))
        for marker in self.fail_on:
            if marker in sql:
                raise RuntimeError(f"boom:{marker}")

    def fetchall(self):
        if len(self.batches) > 1:
            return self.batches.pop(0)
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
        "uid": "owner", "lim": 5, "q": "甲 乙", "qpat": "%甲 乙%", "kind": "",
        "incl_pending": False, "meta_re": "x", "meta_pen": 0.5, "sup": [],
    }
    for i in range(n_terms):
        params[f"p{i}"] = f"%t{i}%"
        params[f"t{i}"] = f"t{i}"
    return params


def _doc_row(path="cloud/owner/a.md", score=1.0):
    return (path, "note", "标题甲", "正文乙", _NOW, score)


def _conv_row(cid="c1", score=0.5):
    return (cid, "sess-1", "会话标题", "会话正文", _NOW, 3, score)


@pytest.fixture
def two_stage(monkeypatch):
    """开关开 + _conn 换成「按借出顺序返回预设假连接」的工厂。"""
    monkeypatch.delenv("MEM_SEARCH_TWO_STAGE", raising=False)
    conns: list[_FakeConn] = []

    def _factory(dsn, conn=None):
        conns.append(_FakeConn(conn) if conn is not None else _FakeConn())
        return conns[-1]

    monkeypatch.setattr(svc, "_conn", _factory)
    return conns


def _patch_coarse(monkeypatch, doc_cands, conv_cands):
    """跳过真粗筛（它要 DB），直接回填候选——本文件只验证两阶段结构。"""
    def fake_coarse(cur, params, n_terms, include_pending, include_history,
                    kind, sup_filter, cand_cap, topn_per_term=0):
        return doc_cands, conv_cands
    monkeypatch.setattr(svc, "_coarse_candidates", fake_coarse)


def test_gram_limit_default_eight(monkeypatch):
    """term 预算默认 8（12 term ≈ 28s 的全表展开是主因）；MEM_GRAM_LIMIT 可回滚。"""
    assert svc._GRAM_LIMIT == 8
    monkeypatch.setenv("MEM_GRAM_LIMIT", "12")
    assert svc._env_int("MEM_GRAM_LIMIT", 8) == 12
    assert len(svc._terms("一二三四五六七八九十甲乙丙丁戊己庚辛壬癸子丑")) == 8


def test_coarse_candidates_shape():
    """粗筛 SQL：每 term 的 title/body（或 snippet）ilike 分支 + 可见性过滤 + 候选封顶。"""
    cur = _FakeCursor(
        batches=[[("cloud/owner/a.md",), ("cloud/owner/b.md",)], []]
    )
    doc_cands, conv_cands = svc._coarse_candidates(
        cur, _params(), n_terms=2, include_pending=False, include_history=False,
        kind="", sup_filter="", cand_cap=300,
    )
    assert doc_cands == ["cloud/owner/a.md", "cloud/owner/b.md"]
    assert conv_cands == []
    doc_sql, conv_sql = [sql for sql, _ in cur.calls]
    assert doc_sql.count("ilike") >= 4            # doc：2 term × (title or body)
    assert "%%/pending/%%" in doc_sql and "%%/rejected/%%" in doc_sql
    assert "limit %(cand_cap)s" in doc_sql
    assert "snippet ilike" in conv_sql           # conv：snippet 吃 conv_snippet_trgm
    assert cur.calls[0][1]["cand_cap"] == 300 and cur.calls[1][1]["cand_cap"] == 300


def test_two_stage_on_runs_parallel_fine(two_stage, monkeypatch):
    """开关开：粗筛 → doc/conv 精排并行（两条连接），结果合集与旧映射一致。"""
    conns = two_stage
    queue: list[_FakeConn] = [
        _FakeConn(_FakeCursor(rows=[_doc_row()])),   # 第 1 次借出 = doc 精排
        _FakeConn(_FakeCursor(rows=[_conv_row()])),  # 第 2 次借出 = conv 精排
    ]

    def _ordered_factory(dsn):
        conn = queue.pop(0) if queue else _FakeConn()
        conns.append(conn)
        return conn

    monkeypatch.setattr(svc, "_conn", _ordered_factory)
    _patch_coarse(monkeypatch, ["cloud/owner/a.md"], ["c1"])
    main = _FakeCursor()
    rows = svc._personal_rows(main, _params(), 2, 5, "cover", None, False, False, "")
    assert len(conns) == 2, "doc/conv 精排应各借一条连接（并行）"
    assert {r["id"] for r in rows} == {"cloud/owner/a.md", "c1"}
    assert {r["type"] for r in rows} == {"doc", "conversation"}
    fine_sqls = [sql for conn in conns for sql, _ in conn.cursor().calls]
    assert any("path = any(%(doc_cands)s)" in s for s in fine_sqls)
    assert any("id = any(%(conv_cands)s)" in s for s in fine_sqls)
    assert not any("= any(" in s for s, _ in main.calls), "主连接不应跑精排"


def test_two_stage_off_serial_fullscan(two_stage, monkeypatch):
    """MEM_SEARCH_TWO_STAGE=0：旧串行全表——主连接连跑两条查询，无候选过滤。"""
    conns = two_stage
    monkeypatch.setenv("MEM_SEARCH_TWO_STAGE", "0")
    main = _FakeCursor(batches=[[_doc_row()], [_conv_row()]])
    rows = svc._personal_rows(main, _params(), 2, 5, "cover", None, False, False, "")
    assert len(conns) == 0, "回退模式不应借第二条连接"
    assert {r["id"] for r in rows} == {"cloud/owner/a.md", "c1"}
    sqls = [sql for sql, _ in main.calls]
    assert len(sqls) == 2 and not any("= any(" in s for s in sqls)
    assert "select path, kind, title, body" in sqls[0]
    assert "from mem.conv" in sqls[1]


def test_fine_exception_falls_back_to_serial(two_stage, monkeypatch):
    """doc 精排抛异常 → 整体回退旧串行全表（不拼半截结果，异常可回收）。"""
    conns = two_stage
    _patch_coarse(monkeypatch, ["cloud/owner/a.md"], ["c1"])
    queue: list[_FakeConn] = [
        _FakeConn(_FakeCursor(fail_on=["path = any"], rows=[_doc_row()])),  # doc 精排炸
        _FakeConn(_FakeCursor(rows=[_conv_row()])),                          # conv 正常
    ]

    def _ordered_factory(dsn):
        conn = queue.pop(0) if queue else _FakeConn()
        conns.append(conn)
        return conn

    monkeypatch.setattr(svc, "_conn", _ordered_factory)
    main = _FakeCursor(batches=[[_doc_row()], [_conv_row()]])   # 回退串行全表的数据源
    rows = svc._personal_rows(main, _params(), 2, 5, "cover", None, False, False, "")
    assert {r["id"] for r in rows} == {"cloud/owner/a.md", "c1"}
    serial_sqls = [sql for sql, _ in main.calls]
    assert any("from mem.doc" in s for s in serial_sqls)
    assert not any("= any(" in s for s in serial_sqls), "回退路径必须是旧全表 SQL"
