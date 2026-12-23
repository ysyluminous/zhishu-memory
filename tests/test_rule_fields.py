"""卡 03（t-20261223-8e870a）：规则新字段 + applies_to 匹配 + rule_history 回归。

纯单测（不依赖 DB）：FakePg 顶掉 rules 的 PG 低层 + FakeConn 顶掉 service._conn 的读 doc。
运行：python -m pytest tests/test_rule_fields.py -q
"""
from __future__ import annotations

import contextlib
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import mcp_server, rules, service  # noqa: E402


# ---------------------------------------------------------------------------
# Fake PG（内存）
# ---------------------------------------------------------------------------

class _FakePg:
    def __init__(self) -> None:
        self.rows: dict[str, dict] = {}
        self.voided: set[str] = set()
        self.history: list[tuple] = []

    def load(self):
        return [dict(r) for r in self.rows.values()], set(self.voided)

    def get(self, path: str):
        r = self.rows.get(path)
        if not r or r.get("deleted"):
            return None
        return dict(r)

    def upsert(self, rec: dict):
        ex = self.rows.get(rec["path"])
        out = dict(rec)
        out["version"] = int((ex or {}).get("version") or 0) + 1
        out["deleted"] = False
        out["ts"] = f"2026-12-23T00:00:{out['version']:02d}+00:00"
        self.rows[rec["path"]] = dict(out)
        return dict(out)

    def soft_delete(self, path: str, by: str = "review") -> bool:
        r = self.rows.get(path)
        if not r or r.get("deleted"):
            return False
        r["deleted"] = True
        r["version"] = int(r.get("version") or 0) + 1
        return True

    def history_write(self, path: str, actor: str, action: str, diff: dict) -> None:
        self.history.append((path, actor, action, diff))


@pytest.fixture
def fake_pg(monkeypatch):
    fake = _FakePg()
    monkeypatch.setenv("MEM_RULES_BACKEND", "pg")
    monkeypatch.setenv("MEM_RULES_TTL", "0")
    monkeypatch.setattr(rules, "_pg_load", fake.load)
    monkeypatch.setattr(rules, "_pg_get", fake.get)
    monkeypatch.setattr(rules, "_pg_upsert_rec", fake.upsert)
    monkeypatch.setattr(rules, "_pg_soft_delete", fake.soft_delete)
    monkeypatch.setattr(rules, "_pg_history_write", fake.history_write)
    rules.invalidate_cache()
    yield fake
    rules.invalidate_cache()


class _FakeCursor:
    def __init__(self) -> None:
        self._row = None

    def execute(self, sql, params=None):
        # service.rule_set 只查 mem.doc 一行
        self._row = ("cloud/owner/doc-x.md", "rule", "原始标题", "正文" * 80)

    def fetchone(self):
        return self._row

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _FakeConn:
    def cursor(self):
        return _FakeCursor()

    def commit(self):
        pass


@contextlib.contextmanager
def _fake_service_conn(dsn):
    yield _FakeConn()


# ---------------------------------------------------------------------------
# 归一化
# ---------------------------------------------------------------------------

def test_norm_applies_to():
    assert rules._norm_applies_to(None) == {}
    assert rules._norm_applies_to("") == {}
    assert rules._norm_applies_to({}) == {}
    assert rules._norm_applies_to(
        '{"tools":["opencode"],"posts":["post:ops"],"projects":["zhishu"],"agents":["wintool"]}'
    ) == {"tools": ["opencode"], "posts": ["post:ops"],
          "projects": ["zhishu"], "agents": ["wintool"]}
    # 字符串单值 / 空值清理 / 未知键忽略
    assert rules._norm_applies_to({"tools": "opencode", "posts": ["", "  "],
                                   "unknown": ["x"]}) == {"tools": ["opencode"]}
    with pytest.raises(ValueError):
        rules._norm_applies_to("{bad json")
    with pytest.raises(ValueError):
        rules._norm_applies_to(["opencode"])


def test_norm_review_on_and_scope():
    assert rules._norm_review_on(None) == ""
    assert rules._norm_review_on("") == ""
    assert rules._norm_review_on("2027-01-01") == "2027-01-01"
    for bad in ("2027/01/01", "2027-13-01", "tomorrow"):
        with pytest.raises(ValueError):
            rules._norm_review_on(bad)
    assert rules._norm_scope(None) == "global"
    for ok in ("global", "project", "post", "tool", "agent", " TOOL "):
        rules._norm_scope(ok)
    with pytest.raises(ValueError):
        rules._norm_scope("galaxy")


# ---------------------------------------------------------------------------
# rule_matches 纯函数
# ---------------------------------------------------------------------------

def test_rule_matches_global_and_single():
    assert rules.rule_matches({"applies_to": {}}, tool="opencode") is True
    assert rules.rule_matches({"applies_to": {"tools": []}}, tool="") is True
    rec = {"applies_to": {"tools": ["opencode"]}}
    assert rules.rule_matches(rec, tool="opencode") is True
    assert rules.rule_matches(rec, tool="claude") is False
    assert rules.rule_matches(rec, tool="") is False          # 拿不到上下文不命中
    assert rules.rule_matches(rec, tool=["x", "opencode"]) is True
    assert rules.rule_matches(rec, tool="OpenCode") is True    # 大小写不敏感


def test_rule_matches_all_declared_fields_must_hit():
    rec = {"applies_to": {"tools": ["opencode", "claude"],
                          "posts": ["post:ops"],
                          "projects": ["zhishu"],
                          "agents": ["wintool"]}}
    assert rules.rule_matches(rec, tool="opencode", post="post:ops",
                              project="zhishu", agent="wintool") is True
    # 任一非空字段未命中 → 不匹配
    assert rules.rule_matches(rec, tool="opencode", post="post:other",
                              project="zhishu", agent="wintool") is False
    assert rules.rule_matches(rec, tool="opencode", post="post:ops",
                              project="other", agent="wintool") is False
    assert rules.rule_matches(rec, tool="claude", post="post:ops",
                              project="zhishu", agent="wintool") is True
    # 多值上下文：list 命中任一即可
    assert rules.rule_matches(rec, tool=["opencode"], post=["x", "post:ops"],
                              project="zhishu", agent="wintool") is True
    # applies_to 以 JSON 字符串形式给出也识别
    assert rules.rule_matches({"applies_to": '{"tools":["opencode"]}'},
                              tool="opencode") is True


# ---------------------------------------------------------------------------
# service.rule_set / rule_list 新字段生效
# ---------------------------------------------------------------------------

def test_service_rule_set_new_fields_and_version(fake_pg, monkeypatch):
    monkeypatch.setattr(service, "_conn", _fake_service_conn)
    monkeypatch.setattr(service._rules, "active", lambda uid="", *a, **kw: rules._pg_active(uid, *a, **kw))

    res = service.rule_set(
        "owner", "cloud/owner/doc-x.md", priority=88,
        scope="tool",
        applies_to='{"tools":["opencode"],"posts":["post:ops"],'
                   '"projects":["zhishu"],"agents":["wintool"]}',
        review_on="2027-01-01", supersedes="cloud/owner/old.md",
    )
    assert res["ok"] is True
    rule = res["rule"]
    assert rule["scope"] == "tool"
    assert rule["applies_to"] == {"tools": ["opencode"], "posts": ["post:ops"],
                                  "projects": ["zhishu"], "agents": ["wintool"]}
    assert rule["review_on"] == "2027-01-01"
    assert rule["supersedes"] == "cloud/owner/old.md"
    assert rule["version"] == 1
    assert rule["approved"] is True and rule["priority"] == 88

    # 再改 scope：version+1，未传字段保留，history 记 update
    res2 = service.rule_set("owner", "cloud/owner/doc-x.md", scope="post")
    assert res2["rule"]["version"] == 2
    assert res2["rule"]["scope"] == "post"
    assert res2["rule"]["applies_to"] == rule["applies_to"]
    assert res2["rule"]["review_on"] == "2027-01-01"
    assert [h[2] for h in fake_pg.history] == ["set", "update"]
    assert "scope" in fake_pg.history[1][3]["changed"]

    # rule_list 返回新字段
    listed = service.rule_list("owner")
    row = next(r for r in listed["rules"] if r["path"] == "cloud/owner/doc-x.md")
    for key in ("scope", "applies_to", "review_on", "version", "supersedes"):
        assert key in row, key
    assert row["version"] == 2 and row["scope"] == "post"

    # 显式清空：review_on="" / applies_to=""（→ 全局）
    res3 = service.rule_set("owner", "cloud/owner/doc-x.md",
                            review_on="", applies_to="")
    assert res3["rule"]["review_on"] == ""
    assert res3["rule"]["applies_to"] == {}
    assert res3["rule"]["version"] == 3

    # 非法参数直接报错、不写库
    with pytest.raises(ValueError):
        service.rule_set("owner", "cloud/owner/doc-x.md", scope="galaxy")
    with pytest.raises(ValueError):
        service.rule_set("owner", "cloud/owner/doc-x.md", applies_to="{not-json")
    with pytest.raises(ValueError):
        service.rule_set("owner", "cloud/owner/doc-x.md", review_on="2027/01/01")
    assert fake_pg.rows["cloud/owner/doc-x.md"]["version"] == 3


def test_mcp_rule_set_and_list_forward(monkeypatch):
    captured: dict = {}

    def fake_rule_set(uid, doc_id, **kw):
        captured.update({"uid": uid, "doc_id": doc_id, **kw})
        return {"ok": True, "rule": {"scope": kw.get("scope")}}

    monkeypatch.setattr(mcp_server, "_need_user", lambda: {"id": "owner"})
    monkeypatch.setattr(mcp_server.service, "rule_set", fake_rule_set)
    got = mcp_server.rule_set(
        "cloud/owner/doc-x.md", priority=90, scope="tool",
        applies_to='{"tools":["opencode"]}', review_on="2027-01-01",
        supersedes="old.md",
    )
    assert got["ok"] is True
    assert captured["scope"] == "tool"
    assert captured["applies_to"] == '{"tools":["opencode"]}'
    assert captured["review_on"] == "2027-01-01"
    assert captured["supersedes"] == "old.md"

    monkeypatch.setattr(mcp_server.service, "rule_list",
                        lambda uid, include_all=False: {"ok": True, "uid": uid,
                                                        "include_all": include_all,
                                                        "rules": [{"scope": "global"}]})
    listed = mcp_server.rule_list(include_all=True)
    assert listed["ok"] is True and listed["include_all"] is True
    assert listed["rules"][0]["scope"] == "global"
