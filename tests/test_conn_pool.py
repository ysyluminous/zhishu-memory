"""L6 连接池（2026-12-09 P0-C t-20261209-69e2e9；2026-12-10 poolfix t-C）。

断言：并发 20 次 `with _conn(...)` 不泄漏、并发被 max_size 封顶（借出/归还成对）；
psycopg_pool 缺失时回退直连（旧行为）；poolfix 后新增：
  - env 覆盖（MEM_POOL_MAX_SIZE / MEM_POOL_TIMEOUT / MEM_POOL_CHECK）与默认值 16/10/true；
  - _build_pool 传 check=check_connection + max_lifetime=1800（psycopg_pool 支持时）；
  - _conn 获取超时重试 1 次（间隔 0.5s）：第一次超时第二次成功 → 整体成功；
    两次都超时 → 抛异常且确实等过一个 0.5s 间隔。

宿主机没装 psycopg_pool → monkeypatch 假连接池/假异常（任务卡允许）；镜像内走真池。
运行：python -m pytest tests/test_conn_pool.py -q
"""

from __future__ import annotations

import contextlib
import sys
import threading
import time
import types
from pathlib import Path

import psycopg
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import service  # noqa: E402


class _FakeCursor:
    def __init__(self, conn: "_FakeConn") -> None:
        self.conn = conn

    def execute(self, sql: str, params=None) -> None:
        self.conn.executed += 1

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _FakeConn:
    def __init__(self, pool: "_FakePool") -> None:
        self.pool = pool
        self.executed = 0

    def cursor(self):
        return _FakeCursor(self)


class _FakePool:
    """假连接池：证明借出/归还成对、并发被 max_size 封顶（不是 20 条真连接）。"""

    def __init__(self, max_size: int) -> None:
        self.max_size = max_size
        self.in_use = 0
        self.checkouts = 0
        self.max_seen = 0

    @contextlib.contextmanager
    def connection(self):
        while self.in_use >= self.max_size:      # 池满就等（模拟池等待语义）
            time.sleep(0.001)
        self.in_use += 1
        self.checkouts += 1
        self.max_seen = max(self.max_seen, self.in_use)
        try:
            yield _FakeConn(self)
        finally:
            self.in_use -= 1                     # 归还：不泄漏


def test_concurrent_20_no_leak(monkeypatch):
    pool = _FakePool(max_size=service._POOL_MAX_SIZE)
    monkeypatch.setattr(service, "_build_pool", lambda dsn: pool)
    monkeypatch.setattr(service, "_POOLS", {})

    errors: list[Exception] = []

    def worker(i: int) -> None:
        try:
            with service._conn("postgresql://fake/db") as c:
                with c.cursor() as cur:
                    cur.execute("select 1", (i,))
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(20)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errors, errors
    assert pool.checkouts == 20, "20 次 with 各借出一次"
    assert pool.max_seen <= service._POOL_MAX_SIZE, \
        f"并发被 max_size={service._POOL_MAX_SIZE} 封顶，实际峰值 {pool.max_seen}"
    assert pool.in_use == 0, "全部归还，无泄漏"


def test_fallback_direct_connect_when_pool_unavailable(monkeypatch):
    """psycopg_pool 缺失（_build_pool 返回 None）→ 回退 psycopg.connect 直连。"""
    monkeypatch.setattr(service, "_build_pool", lambda dsn: None)
    monkeypatch.setattr(service, "_POOLS", {})

    class _DirectConn:
        executed = 0

        def cursor(self):
            return _FakeCursor(self)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def fake_connect(dsn, connect_timeout=None):
        assert connect_timeout == 3
        return _DirectConn()

    monkeypatch.setattr(psycopg, "connect", fake_connect)
    with service._conn("postgresql://fake/db") as c:
        with c.cursor() as cur:
            cur.execute("select 1")


class _FakePoolTimeout(Exception):
    """假 PoolTimeout：宿主机没装 psycopg_pool，service._PoolTimeout=None 时注入。"""


def _reload_service(monkeypatch, **env):
    """按给定 env 重载 app.service，让模块级池常量重新解析（env 覆盖/默认值用）。"""
    for k in ("MEM_POOL_MAX_SIZE", "MEM_POOL_TIMEOUT", "MEM_POOL_CHECK"):
        monkeypatch.delenv(k, raising=False)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    import importlib

    import app.service as svc

    importlib.reload(svc)
    monkeypatch.setattr(svc, "_POOLS", {})
    return svc


def test_env_override(monkeypatch):
    """poolfix：MEM_POOL_MAX_SIZE / MEM_POOL_TIMEOUT / MEM_POOL_CHECK 覆盖默认值。"""
    svc = _reload_service(monkeypatch, MEM_POOL_MAX_SIZE="32", MEM_POOL_TIMEOUT="7",
                          MEM_POOL_CHECK="0")
    assert svc._POOL_MAX_SIZE == 32, "env 覆盖 max_size"
    assert svc._POOL_TIMEOUT_S == 7.0, "env 覆盖 timeout"
    assert svc._POOL_CHECK is False, "MEM_POOL_CHECK=0 → 关闭活性校验"


def test_pool_defaults(monkeypatch):
    """poolfix：不设 env 时默认 16 / 10.0 / True（旧值 8 / 3.0 已作废）。"""
    svc = _reload_service(monkeypatch)
    assert svc._POOL_MAX_SIZE == 16, "默认 max_size=16"
    assert svc._POOL_TIMEOUT_S == 10.0, "默认 timeout=10s"
    assert svc._POOL_CHECK is True, "默认开启活性校验"
    bad = _reload_service(monkeypatch, MEM_POOL_MAX_SIZE="abc", MEM_POOL_TIMEOUT="-2")
    assert bad._POOL_MAX_SIZE == 16, "非法值回退默认，不静默用坏值"
    assert bad._POOL_TIMEOUT_S == 10.0


def test_build_pool_passes_check_and_max_lifetime(monkeypatch):
    """poolfix：psycopg_pool 支持时 ConnectionPool 收到 check=check_connection + max_lifetime=1800。"""
    captured: dict[str, object] = {}

    class _CapPool:
        def __init__(self, dsn, **kw):
            captured.update(kw)

    def _check_connection(conn):
        return True

    fake_mod = types.SimpleNamespace(ConnectionPool=_CapPool, check_connection=_check_connection)
    monkeypatch.setitem(sys.modules, "psycopg_pool", fake_mod)
    svc = _reload_service(monkeypatch)

    pool = svc._build_pool("postgresql://fake/db")
    assert pool is not None
    assert captured["max_size"] == 16
    assert captured["timeout"] == 10.0
    assert captured["check"] is _check_connection, "check=check_connection"
    assert captured["max_lifetime"] == 1800, "max_lifetime=1800"

    # MEM_POOL_CHECK=0：不传 check（其余照旧）
    captured.clear()
    svc = _reload_service(monkeypatch, MEM_POOL_CHECK="0")
    monkeypatch.setitem(sys.modules, "psycopg_pool", fake_mod)
    svc._build_pool("postgresql://fake/db")
    assert "check" not in captured, "关闭校验时不传 check"
    assert captured["max_lifetime"] == 1800


def test_conn_retries_once_on_pool_timeout(monkeypatch):
    """poolfix：第一次获取超时 → 等 0.5s 重试 → 第二次成功，整体不报错。"""
    svc = _reload_service(monkeypatch)
    monkeypatch.setattr(svc, "_PoolTimeout", _FakePoolTimeout)
    monkeypatch.setattr(svc, "_POOLS", {})

    calls = {"n": 0}

    class _RetryPool:
        @contextlib.contextmanager
        def connection(self):
            calls["n"] += 1
            if calls["n"] == 1:
                raise _FakePoolTimeout("couldn't get a connection after 3.00 sec")
            try:
                yield _FakeConn(self)
            finally:
                pass

    monkeypatch.setattr(svc, "_build_pool", lambda dsn: _RetryPool())

    t0 = time.monotonic()
    with svc._conn("postgresql://fake/db") as c:
        with c.cursor() as cur:
            cur.execute("select 1")
    elapsed = time.monotonic() - t0
    assert calls["n"] == 2, "第一次超时后重试了一次"
    assert elapsed >= 0.4, f"重试前确实等过 0.5s（实际 {elapsed:.2f}s）"


def test_conn_raises_after_two_timeouts(monkeypatch):
    """poolfix：两次都拿不到连接 → 抛 PoolTimeout（重试救不回就如实报错）。"""
    svc = _reload_service(monkeypatch)
    monkeypatch.setattr(svc, "_PoolTimeout", _FakePoolTimeout)
    monkeypatch.setattr(svc, "_POOLS", {})

    class _DeadPool:
        @contextlib.contextmanager
        def connection(self):
            raise _FakePoolTimeout("couldn't get a connection after 10.00 sec")

    monkeypatch.setattr(svc, "_build_pool", lambda dsn: _DeadPool())

    t0 = time.monotonic()
    with pytest.raises(_FakePoolTimeout):
        with svc._conn("postgresql://fake/db"):
            pass
    elapsed = time.monotonic() - t0
    assert elapsed >= 0.4, "两次尝试之间等过一个 0.5s 间隔"
