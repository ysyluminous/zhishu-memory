"""c023（2026-12-11 P0）：gate 平台事实卡注入的无库回归。

锁住五件事：
① query 命中服务名（buildd/mem/panel/guoxue/xprobe/kuboard/postgres/pg/k3s/vip，
   大小写不敏感）→ gate 响应出现 platform_facts 段（最多 3 条，body 摘要 ≤300 字）
   + hints 一条「平台现状以 platform_facts 为准，旧文档可能已 supersede」；
② 未命中服务名 → 不加 platform_facts/hints 字段（保持原响应结构）；
③ MEM_GATE_FACTS=0 → 完全回退（不查库、不加字段）；
④ DB 查询失败 → 返回 []，gate 不死；
⑤ 原有 rules/ctx 字段与顺序不变（未命中时响应键集合与改动前一致）。

运行：python -m pytest tests/test_gate_facts.py -q
"""
from __future__ import annotations

import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import app.service as svc  # noqa: E402


# ── 开关与命中判定（纯函数） ─────────────────────────────────────────────────


def test_switch_default_on_and_rollback_off(monkeypatch):
    """③ 开关：默认开；=0/false/no/off 回退；=1/true 显式开。"""
    monkeypatch.delenv("MEM_GATE_FACTS", raising=False)
    assert svc._gate_facts_enabled() is True
    for off in ("0", "false", "no", "off", "FALSE"):
        monkeypatch.setenv("MEM_GATE_FACTS", off)
        assert svc._gate_facts_enabled() is False, off
    monkeypatch.setenv("MEM_GATE_FACTS", "1")
    assert svc._gate_facts_enabled() is True


def test_hit_service_first_match_and_case_insensitive():
    """① 命中判定：大小写不敏感子串；表序即优先级；未命中 None。"""
    assert svc._gate_hit_service("buildd 怎么部署") == "buildd"
    assert svc._gate_hit_service("BuildD 部署") == "buildd"
    assert svc._gate_hit_service("kuboard 看板") == "kuboard"
    assert svc._gate_hit_service("pg 备份") == "pg"
    assert svc._gate_hit_service("xprobe 探测") == "xprobe"
    assert svc._gate_hit_service("今天天气怎么样") is None
    assert svc._gate_hit_service("") is None


# ── _platform_facts：SQL 映射（假 _conn，无真库） ────────────────────────────


class _FakeCursor:
    def __init__(self, rows):
        self.rows = rows
        self.sql = ""
        self.params = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        self.sql, self.params = sql, params
        # 模拟 SQL LIMIT：真实查询 limit %(lim)s，fake 也按它截行
        lim = (params or {}).get("lim")
        if lim is not None:
            self.rows = self.rows[: int(lim)]

    def fetchall(self):
        return self.rows


class _FakeConn:
    def __init__(self, rows):
        self.rows = rows
        self.last = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def cursor(self):
        cur = _FakeCursor(self.rows)
        self.last = cur
        return cur


def _rows(n=1):
    return [(f"facts/services/s{i}.md", f"服务 {i} 现状", f"正文 {i} " * 40,
             datetime(2026, 12, 10, 8, 0, tzinfo=timezone.utc)) for i in range(n)]


def test_platform_facts_returns_items(monkeypatch):
    """① 命中 → items：id/title/snippet(≤300)/verified_at，SQL 带三层过滤。"""
    conn = _FakeConn(_rows(1))
    monkeypatch.setattr(svc, "_conn", lambda dsn: conn)
    out = svc._platform_facts("u", "buildd 怎么部署")
    assert len(out) == 1
    item = out[0]
    assert item["id"] == "facts/services/s0.md"
    assert item["title"] == "服务 0 现状"
    assert item["verified_at"] == "2026-12-10T08:00:00+00:00"
    assert len(item["snippet"]) <= 300, "body 摘要 300 字"
    sql, params = conn.last.sql, conn.last.params
    assert "kind='fact'" in sql and "facts/%%" in sql, "kind=fact + path like facts/%"
    assert "title ilike" in sql and "body ilike" in sql, "title/body 含服务名"
    assert params["svc"] == "%buildd%" and params["lim"] == 3, "最多 3 条"


def test_platform_facts_caps_at_three(monkeypatch):
    """① 最多 3 条：库里有 5 条也只回 3。"""
    monkeypatch.setattr(svc, "_conn", lambda dsn: _FakeConn(_rows(5)))
    out = svc._platform_facts("u", "buildd 怎么部署")
    assert len(out) == 3, out


def test_platform_facts_no_hit_skips_db(monkeypatch):
    """② 未命中服务名 → [] 且不查库（保持原响应结构的性能面）。"""
    called = []

    def _conn(dsn):
        called.append(dsn)
        return _FakeConn(_rows())

    monkeypatch.setattr(svc, "_conn", _conn)
    assert svc._platform_facts("u", "今天天气怎么样") == []
    assert called == [], "未命中不应查库"


def test_platform_facts_db_error_returns_empty(monkeypatch):
    """④ DB 失败 → []，gate 不死（与 core 注入同口径）。"""
    def _conn(dsn):
        raise RuntimeError("pg down")
    monkeypatch.setattr(svc, "_conn", _conn)
    assert svc._platform_facts("u", "buildd 怎么部署") == []


def test_platform_facts_switch_off(monkeypatch):
    """③ MEM_GATE_FACTS=0 → 完全回退：不查库、不加字段。"""
    called = []
    monkeypatch.setenv("MEM_GATE_FACTS", "0")
    monkeypatch.setattr(svc, "_conn",
                        lambda dsn: called.append(dsn) or _FakeConn(_rows()))
    assert svc._platform_facts("u", "buildd 怎么部署") == []
    assert called == [], "=0 不应查库"


# ── gate_fast 集成（monkeypatch 事实卡函数，其余降级路径不碰真库） ─────────────


def test_gate_fast_hit_adds_platform_facts_and_hints(monkeypatch):
    """① gate_fast 命中：platform_facts + hints + context 渲染段。"""
    facts = [{"id": "facts/services/buildd.md", "title": "buildd 部署现状",
              "snippet": "buildd 跑在 k3s node1，镜像 tag v1.2.3",
              "verified_at": "2026-12-10T08:00:00+00:00"}]
    monkeypatch.setattr(svc, "_platform_facts", lambda uid, q, limit=3: facts)
    res = svc.gate_fast("buildd 怎么部署", "u")
    assert res["platform_facts"] == facts
    assert res["hints"] == ["平台现状以 platform_facts 为准，旧文档可能已 supersede"]
    assert "平台事实卡" in res["context"]
    assert "facts/services/buildd.md" in res["context"]


def test_gate_fast_miss_keeps_original_structure(monkeypatch):
    """② 未命中：不加 platform_facts/hints 字段；原有字段与顺序不变。"""
    monkeypatch.setattr(svc, "_platform_facts", lambda uid, q, limit=3: [])
    res = svc.gate_fast("今天天气怎么样", "u")
    assert "platform_facts" not in res
    assert "hints" not in res
    assert list(res)[:6] == ["ok", "trace_id", "query", "mode", "count", "rule_count"]
    for key in ("rules", "issue", "results", "context", "recall_mode",
                "extract_hint", "project_reads"):
        assert key in res, key


def test_gate_fast_switch_off_real_path(monkeypatch):
    """③ MEM_GATE_FACTS=0 端到端回退：真实 _platform_facts 不查库、响应无该段。"""
    monkeypatch.setenv("MEM_GATE_FACTS", "0")
    called = []
    real = svc._platform_facts

    def _spy(uid, q, limit=3):
        called.append(q)
        return real(uid, q, limit)  # 真实函数自查开关 =0 → 不查库直接 []

    monkeypatch.setattr(svc, "_platform_facts", _spy)
    res = svc.gate_fast("buildd 怎么部署", "u")
    assert called == ["buildd 怎么部署"], "gate_fast 应走事实卡路径（真实函数自查开关=0 → []）"
    assert "platform_facts" not in res and "hints" not in res
