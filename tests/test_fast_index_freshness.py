"""快车道索引新鲜度回归（纯逻辑，不连库）：锁住 2027-01-01 的 TTL 语义改造。

背景：旧实现里 `_FAST_TTL_SECONDS=60` 一到期就全量重建（即使 count+max(updated_at)
指纹未变）。实测低流量时段每个查询 burst 的首个 gate 吃 ~0.5-2s 冷重建，docs 阶段
p95 1.6s、gate p95 长期破 1s。新语义：指纹未变直接复用；仅超过
`_FAST_STALE_REFRESH_SECONDS` 才强制校准一次（兜底绕过 updated_at 的外部直改）。
"""

from __future__ import annotations

import sys
import time
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import service  # noqa: E402


class _FakeDB:
    def __init__(self, rows):
        self.rows = rows
        self.cnt = len(rows)
        self.max_at = max((r[4] for r in rows), default=None)
        self.full_calls = 0
        self.incr_calls = 0
        self.count_calls = 0
        self.deep_calls = 0
        self.chk = 999999
        self.queries = []


class _Cur:
    def __init__(self, db):
        self.db = db
        self.sql = ""
        self.params = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        self.sql = sql
        self.params = params
        self.db.queries.append(sql)
        if "sum(length" in sql:
            pass  # 深指纹计入 fetchone 分支，避免与快指纹重复计数
        elif "count(*), max(updated_at)" in sql:
            self.db.count_calls += 1
        elif "updated_at >" in sql:
            self.db.incr_calls += 1
        else:
            self.db.full_calls += 1

    def fetchone(self):
        assert "count(*), max(updated_at)" in self.sql, self.sql
        if "sum(length" in self.sql:
            self.db.deep_calls += 1
            return (self.db.cnt, self.db.max_at, self.db.chk)
        return (self.db.cnt, self.db.max_at)

    def fetchall(self):
        if "updated_at >" in self.sql:
            cutoff = self.params[1]
            return [r for r in self.db.rows if r[4] > cutoff]
        return list(self.db.rows)


class _Conn:
    def __init__(self, db):
        self.db = db

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def cursor(self):
        return _Cur(self.db)


def _reset(monkeypatch, db):
    monkeypatch.setattr(service, "_conn", lambda dsn: _Conn(db))
    service._FAST_CACHE.clear()
    service._FAST_CACHE.update({
        "stamp": None, "rows": [], "by_path": {}, "df": {}, "n": 0,
        "at": 0.0, "max_at": None, "count": 0, "chk": None,
    })


def _row(path, at, title="标题", desc="描述"):
    return (path, "note", title, desc, at)


def test_fingerprint_hit_skips_rebuild(monkeypatch):
    t0 = datetime(2027, 1, 1, tzinfo=timezone.utc)
    db = _FakeDB([_row("cloud/a.md", t0)])
    _reset(monkeypatch, db)
    service._fast_index("owner")
    assert db.full_calls == 1

    # TTL 早已过期（>60s）但指纹未变、未到 stale 阈值 → 直接复用，不查 rows
    service._FAST_CACHE["at"] = time.monotonic() - 120
    service._fast_index("owner")
    assert db.full_calls == 1 and db.incr_calls == 0 and db.count_calls == 2 \
        and db.deep_calls == 1


def test_stale_window_reuses_via_deep_stamp(monkeypatch):
    t0 = datetime(2027, 1, 1, tzinfo=timezone.utc)
    db = _FakeDB([_row("cloud/a.md", t0)])
    _reset(monkeypatch, db)
    service._fast_index("owner")

    # 超过 stale 阈值但深指纹一致 → 只花一次深查询续期，不做全量重建
    service._FAST_CACHE["at"] = time.monotonic() - (
        service._FAST_STALE_REFRESH_SECONDS + 1)
    service._fast_index("owner")
    assert db.full_calls == 1 and db.incr_calls == 0 and db.deep_calls == 2
    assert service._FAST_CACHE["chk"] == (1, t0, 999999)


def test_deep_mismatch_triggers_rebuild(monkeypatch):
    t0 = datetime(2027, 1, 1, tzinfo=timezone.utc)
    db = _FakeDB([_row("cloud/a.md", t0)])
    _reset(monkeypatch, db)
    service._fast_index("owner")

    # 绕过 updated_at 的外部直改：快指纹不变、深指纹变 → 全量重建
    db.chk = 1
    service._FAST_CACHE["at"] = time.monotonic() - (
        service._FAST_STALE_REFRESH_SECONDS + 1)
    service._fast_index("owner")
    assert db.full_calls == 2 and db.deep_calls == 3
    assert service._FAST_CACHE["chk"][2] == 1


def test_incremental_then_stale_adopts_deep_baseline(monkeypatch):
    t0 = datetime(2027, 1, 1, tzinfo=timezone.utc)
    t1 = datetime(2027, 1, 2, tzinfo=timezone.utc)
    db = _FakeDB([_row("cloud/a.md", t0)])
    _reset(monkeypatch, db)
    service._fast_index("owner")

    db.rows.append(_row("cloud/b.md", t1))
    db.cnt = len(db.rows)
    db.max_at = t1
    service._fast_index("owner")
    assert service._FAST_CACHE["chk"] is None  # 增量后基线未知

    # stale 窗口：无旧基线可比亚 → 直接采信深指纹并续期，不重建
    service._FAST_CACHE["at"] = time.monotonic() - (
        service._FAST_STALE_REFRESH_SECONDS + 1)
    service._fast_index("owner")
    assert db.full_calls == 1 and db.deep_calls == 2
    assert service._FAST_CACHE["chk"] == (2, t1, 999999)


def test_changed_stamp_goes_incremental(monkeypatch):
    t0 = datetime(2027, 1, 1, tzinfo=timezone.utc)
    t1 = datetime(2027, 1, 2, tzinfo=timezone.utc)
    db = _FakeDB([_row("cloud/a.md", t0)])
    _reset(monkeypatch, db)
    service._fast_index("owner")
    assert db.full_calls == 1

    db.rows.append(_row("cloud/b.md", t1))
    db.cnt = len(db.rows)
    db.max_at = t1
    service._fast_index("owner")
    assert db.full_calls == 1 and db.incr_calls == 1
    assert service._FAST_CACHE["count"] == 2
    assert service._FAST_CACHE["n"] == 2


def test_large_change_goes_full_rebuild(monkeypatch):
    t0 = datetime(2027, 1, 1, tzinfo=timezone.utc)
    t1 = datetime(2027, 1, 2, tzinfo=timezone.utc)
    db = _FakeDB([_row(f"cloud/{i}.md", t0) for i in range(10)])
    _reset(monkeypatch, db)
    service._fast_index("owner")

    # 变更行数 > max(50, cnt//10) → 放弃增量走全量
    db.rows.extend(_row(f"cloud/n{i}.md", t1) for i in range(80))
    db.cnt = len(db.rows)
    db.max_at = t1
    service._fast_index("owner")
    # 变更 80 > max(50, 90//10)=50：先尝试增量拉取，超限后仍走全量重建
    assert db.full_calls == 2 and db.incr_calls == 1
    assert service._FAST_CACHE["count"] == 90
