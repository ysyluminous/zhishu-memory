"""卡 04（t-20261223-c88291）：投递融合回归（gate 上下文过滤 / compat 规则摘要 / 只读 API）。

无库单测：FakePg 顶掉 rules 的 PG 低层；compat 用临时目录，不碰真实 ~/.claude 等文件。
运行：python -m pytest tests/test_rule_delivery.py -q
"""
from __future__ import annotations

import json
import contextlib
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import compat, console, mcp_server, rules, service  # noqa: E402


# ---------------------------------------------------------------------------
# Fake PG（内存）
# ---------------------------------------------------------------------------

class _FakePg:
    def __init__(self) -> None:
        self.rows: dict[str, dict] = {}
        self.voided: set[str] = set()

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
        return True

    def history_write(self, *a, **kw) -> None:
        pass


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


def _rule(path: str, title: str, *, kind: str = "rule", priority: int = 50,
          pinned: bool = False, mandatory: bool = False, approved: bool = True,
          applies_to: dict | None = None, summary: str = "") -> dict:
    return {
        "path": path, "uid": "owner", "kind": kind, "title": title,
        "summary": summary or f"{title} 摘要", "priority": priority,
        "pinned": pinned, "mandatory": mandatory, "project": "",
        "topics": [], "approved": approved, "source": "test", "anchor": "",
        "by": "test", "agent_id": "", "deleted": False, "scope": "global",
        "applies_to": applies_to or {}, "review_on": "", "version": 1,
        "supersedes": "", "ts": "2026-12-23T00:00:00+00:00",
    }


# ---------------------------------------------------------------------------
# gate 规则段按上下文过滤
# ---------------------------------------------------------------------------

def test_gate_rule_items_filters_by_context(fake_pg):
    rules.set_rule("cloud/owner/global.md", uid="owner", kind="rule",
                   title="全局规则", summary="对谁都可用的规则", approved=True)
    rules.set_rule("cloud/owner/tool.md", uid="owner", kind="rule",
                   title="opencode 规则", summary="只给 opencode",
                   approved=True, scope="tool",
                   applies_to={"tools": ["opencode"]})
    rules.set_rule("cloud/owner/claude.md", uid="owner", kind="rule",
                   title="claude 规则", summary="只给 claude",
                   approved=True, scope="tool",
                   applies_to={"tools": ["claude"]})
    rules.set_rule("cloud/owner/post.md", uid="owner", kind="rule",
                   title="运维岗位规则", summary="只给 post:ops",
                   approved=True, scope="post",
                   applies_to={"posts": ["post:ops"]})
    rules.set_rule("cloud/owner/multi.md", uid="owner", kind="rule",
                   title="多目标规则", summary="opencode+运维+智枢+wintool",
                   approved=True,
                   applies_to={"tools": ["opencode"], "posts": ["post:ops"],
                               "projects": ["zhishu"], "agents": ["wintool"]})

    def titles(**kw):
        proj = kw.pop("project", "")
        items = service._gate_rule_items("owner", "zz-unrelated-query", proj, **kw)
        return {it["title"] for it in items}, items

    got, items = titles(tool="opencode")
    assert got == {"全局规则", "opencode 规则"}, got
    # 输出格式兼容旧契约
    sample = items[0]
    for key in ("scope", "type", "source", "kind", "id", "title", "snippet",
                "score", "priority", "pinned", "mandatory", "project",
                "topics", "match"):
        assert key in sample, key

    got, _ = titles(tool="opencode", post="post:ops", project="zhishu",
                    agent_id="wintool")
    assert got == {"全局规则", "opencode 规则", "运维岗位规则", "多目标规则"}, got

    got, _ = titles(tool="claude")
    assert got == {"全局规则", "claude 规则"}, got

    # 无任何上下文：只投放 applies_to 为空的全局规则
    got, _ = titles()
    assert got == {"全局规则"}, got


def test_gate_rule_caps_and_budget_preserved(fake_pg):
    for i in range(30):
        rules.set_rule(f"cloud/owner/n{i:02d}.md", uid="owner", kind="rule",
                       title=f"普通规则 {i:02d}", summary="摘" * 200,
                       priority=50 + (i % 5), approved=True)
    rules.set_rule("cloud/owner/m0.md", uid="owner", kind="rule",
                   title="强制规则 A", summary="强" * 200, priority=1,
                   mandatory=True, approved=True)
    rules.set_rule("cloud/owner/m1.md", uid="owner", kind="rule",
                   title="强制规则 B", summary="强" * 200, priority=2,
                   mandatory=True, approved=True)
    items = service._gate_rule_items("owner", "zz-unrelated", "", tool="opencode")
    titles = {it["title"] for it in items}
    assert "强制规则 A" in titles and "强制规则 B" in titles
    rest = [it for it in items if not it["mandatory"]]
    assert len(rest) <= service._GATE_RULE_MAX, len(rest)
    # 渲染层预算逻辑未改：mandatory 全量、非 mandatory 按预算截
    shown = service._fast_rule_items_for_context(items)
    shown_mand = [r for r in shown if r.get("mandatory")]
    assert len(shown_mand) == 2
    assert len(service._render_fast_rule_block(shown)) > 0


def test_gate_passes_context_to_rule_items_and_fast(monkeypatch):
    # 快速通道转发：tool/post/agent_id；source 为工具名时回填 tool
    captured: dict = {}

    def fake_gate_fast(query, user_id, source, conversation_id, role, limit,
                       include_pending, log_sink, *, tool="", post="", agent_id=""):
        captured.update({"tool": tool, "post": post, "agent_id": agent_id})
        return {"ok": True}

    monkeypatch.setattr(service, "gate_fast", fake_gate_fast)
    monkeypatch.setattr(service._query_clean, "log_strip", lambda *a, **k: None)
    out = service.gate("想查一下规则", "owner", source="dsh", mode="fast",
                       tool="", post="post:ops", agent_id="wintool")
    assert out["ok"] is True
    assert captured == {"tool": "dsh", "post": "post:ops", "agent_id": "wintool"}

    out = service.gate("想查一下规则", "owner", source="mcp", mode="fast",
                       tool="opencode", post="", agent_id="")
    assert out["ok"] is True
    assert captured == {"tool": "opencode", "post": "", "agent_id": ""}

    # MCP/Tool 层：gate 透传 tool/post/agent_id；tool 空时用 x-client 推断
    monkeypatch.setattr(mcp_server, "_need_user", lambda: {"id": "owner"})
    monkeypatch.setattr(mcp_server, "_client_from_headers", lambda: "opencode")
    got: dict = {}
    monkeypatch.setattr(mcp_server.service, "gate",
                        lambda *a, **kw: got.update({"args": a, "kw": kw}) or {"ok": True})
    mcp_server.gate("q", post="post:ops", agent_id="wintool")
    assert got["kw"].get("tool") == "opencode"
    assert got["kw"].get("post") == "post:ops"
    assert got["kw"].get("agent_id") == "wintool"


def test_service_rule_list_filters_and_limit(fake_pg):
    rules.set_rule("cloud/owner/g.md", uid="owner", kind="rule", title="G",
                   approved=True)
    rules.set_rule("cloud/owner/t.md", uid="owner", kind="rule", title="T",
                   approved=True, applies_to={"tools": ["opencode"]})
    rules.set_rule("cloud/owner/p.md", uid="owner", kind="rule", title="P",
                   approved=True, applies_to={"posts": ["post:ops"]})

    all_rows = service.rule_list("owner")
    assert all_rows["count"] == 3
    tool_rows = service.rule_list("owner", tool="opencode")
    assert {r["path"] for r in tool_rows["rules"]} == {"cloud/owner/g.md",
                                                      "cloud/owner/t.md"}
    post_rows = service.rule_list("owner", post="post:ops")
    assert {r["path"] for r in post_rows["rules"]} == {"cloud/owner/g.md",
                                                      "cloud/owner/p.md"}
    limited = service.rule_list("owner", tool="opencode", limit=1)
    assert limited["count"] == 1


# ---------------------------------------------------------------------------
# compat 规则摘要
# ---------------------------------------------------------------------------

def test_format_rule_digest_filters_orders_and_budgets():
    rows = [
        _rule("a.md", "全局普通", priority=80),
        _rule("b.md", "opencode 规则", priority=70, applies_to={"tools": ["opencode"]}),
        _rule("c.md", "claude 规则", priority=90, applies_to={"tools": ["claude"]}),
        _rule("d.md", "运维规则", priority=100, applies_to={"posts": ["post:ops"]}),
        _rule("e.md", "强制规则", priority=10, mandatory=True),
        _rule("f.md", "固定规则", priority=20, pinned=True),
        _rule("g.md", "决策", kind="decision", priority=100),
        _rule("h.md", "已删", priority=100, approved=True),
        _rule("i.md", "未批", priority=100, approved=False),
    ]
    rows[7]["deleted"] = True
    body = compat.format_rule_digest(rows, tool="opencode")
    assert body.startswith("## 当前规则摘要")
    assert "强制规则" in body and "固定规则" in body
    assert "全局普通" in body and "opencode 规则" in body
    for excluded in ("claude 规则", "运维规则", "决策", "已删", "未批"):
        assert excluded not in body, excluded
    lines = [ln for ln in body.splitlines() if ln.startswith("- ")]
    assert lines[0].startswith("- [rule/10 强制] 强制规则")
    assert lines[1].startswith("- [rule/20 pin] 固定规则")
    assert len(body) <= compat.DIGEST_MAX_CHARS

    # tool=""（无上下文）：只出全局规则
    global_only = compat.format_rule_digest(rows, tool="")
    assert "全局普通" in global_only
    assert "opencode 规则" not in global_only and "claude 规则" not in global_only

    # 预算：长标题/摘要也不超过 max_chars
    long_rows = [_rule(f"x{i}.md", "长标题" * 30, summary="摘要" * 100,
                       mandatory=(i == 0)) for i in range(40)]
    cut = compat.format_rule_digest(long_rows, tool="opencode", max_chars=300)
    assert 0 < len(cut) <= 300
    assert len([ln for ln in cut.splitlines() if ln.startswith("- ")]) < 40

    # 条数上限
    many = [_rule(f"y{i}.md", f"标题{i}", priority=100 - i) for i in range(10)]
    two = compat.format_rule_digest(many, tool="opencode", limit=2)
    assert len([ln for ln in two.splitlines() if ln.startswith("- ")]) == 2

    # 空集/全被过滤 → 空串
    assert compat.format_rule_digest([], tool="opencode") == ""
    assert compat.format_rule_digest(
        [_rule("z.md", "只给 claude", applies_to={"tools": ["claude"]})],
        tool="opencode") == ""


def test_rule_digest_fetches_active_with_tool(monkeypatch):
    calls = []

    def fake_active(uid="", *a, **kw):
        calls.append(uid)
        return [
            _rule("g.md", "全局规则", summary="全局摘要"),
            _rule("t.md", "opencode 规则", summary="opencode 摘要",
                  applies_to={"tools": ["opencode"]}),
            _rule("c.md", "claude 规则", summary="claude 摘要",
                  applies_to={"tools": ["claude"]}),
        ]

    monkeypatch.setattr(rules, "active", fake_active)
    got = compat.rule_digest("opencode")
    assert "全局规则" in got and "opencode 规则" in got
    assert "claude 规则" not in got
    from app.config import DEFAULT_USER
    assert calls == [DEFAULT_USER]

    # 开关关闭 / 规则层异常：返回空串，不影响写入
    monkeypatch.setenv("MEM_COMPAT_RULE_DIGEST", "0")
    assert compat.rule_digest("opencode") == ""
    monkeypatch.delenv("MEM_COMPAT_RULE_DIGEST", raising=False)
    monkeypatch.setattr(rules, "active", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("db down")))
    assert compat.rule_digest("opencode") == ""


def test_compat_preview_apply_block_with_digest(tmp_path, monkeypatch):
    prompt_file = tmp_path / "prompt.json"
    prompt_file.write_text(json.dumps({"version": 1, "text": "## 记忆服务使用顺序\n调 gate"}),
                           encoding="utf-8")
    monkeypatch.setattr(compat, "_PROMPT", prompt_file)
    monkeypatch.setattr(compat, "_BACKUPS", tmp_path / "backups")
    md = tmp_path / "CLAUDE.md"
    md.write_text("用户自己的内容\n不要动这一行\n", encoding="utf-8")
    item = {"id": "claude", "name": "Claude Code", "path": md, "auto": False}
    monkeypatch.setattr(compat, "tools", lambda: [item])
    digest_calls = []

    def fake_digest(tool="", **kw):
        digest_calls.append(tool)
        return "## 当前规则摘要\n- [rule/100 强制] 全局规则：摘要"

    monkeypatch.setattr(compat, "rule_digest", fake_digest)

    # preview：只算不写，next 含标记块 + 规则摘要
    pv = compat.preview("claude")
    assert pv["ok"] is True and pv["status"] == "no_block"
    assert "zhishu-memory:begin v1" in pv["next"]
    assert "当前规则摘要" in pv["next"]
    assert pv["next"].startswith("用户自己的内容\n不要动这一行\n")
    assert md.read_text(encoding="utf-8") == "用户自己的内容\n不要动这一行\n"
    assert digest_calls == ["claude"]

    # apply：只替换/追加标记块，保留原内容，留备份
    res = compat.apply("claude")
    assert res["ok"] is True and res["written"] is True
    assert Path(res["backup"]).read_text(encoding="utf-8") == "用户自己的内容\n不要动这一行\n"
    text = md.read_text(encoding="utf-8")
    assert text.startswith("用户自己的内容\n不要动这一行\n")
    assert "zhishu-memory:begin v1" in text and "zhishu-memory:end" in text
    assert "当前规则摘要" in text and "调 gate" in text

    # 已存在块：再次 apply 幂等不重写；replace 只动块内，不动块外
    again = compat.apply("claude")
    assert again["ok"] is True and again["written"] is False
    st = compat.scan()
    assert st["ok"] is True and st["version"] == 1

    # 用户块外新增内容后再次 apply：仍只替换标记块，不动块外
    md.write_text(text + "追加在块后的用户内容\n", encoding="utf-8")
    monkeypatch.setattr(compat, "rule_digest",
                        lambda tool="", **kw: "## 当前规则摘要\n- [rule/100] 新规则：摘要")
    res3 = compat.apply("claude")
    assert res3["written"] is True
    after = md.read_text(encoding="utf-8")
    assert after.endswith("追加在块后的用户内容\n")
    assert after.count("zhishu-memory:begin") == 1
    assert after.count("zhishu-memory:end") == 1
    assert "新规则" in after and "全局规则" not in after
    assert "用户自己的内容" in after


# ---------------------------------------------------------------------------
# 只读 API：GET /console/api/rules
# ---------------------------------------------------------------------------

def test_console_rules_api_filters(monkeypatch):
    captured: dict = {}

    def fake_rule_list(uid, **kw):
        captured.update({"uid": uid, **kw})
        return {"ok": True, "count": 1, "rules": [{"path": "a.md", "scope": "tool"}],
                "stats": {"total": 1}}

    monkeypatch.setattr(service, "rule_list", fake_rule_list)
    req = SimpleNamespace(query_params={"tool": "opencode", "post": "post:ops",
                                        "project": "zhishu", "limit": "7"})
    resp = console.rules_api(req)
    assert resp.status_code == 200
    body = json.loads(resp.body)
    assert body["ok"] is True and body["count"] == 1
    assert captured == {"uid": "owner", "tool": "opencode", "post": "post:ops",
                        "project": "zhishu", "limit": 7}


def test_console_rules_api_default_limit(monkeypatch):
    captured: dict = {}
    monkeypatch.setattr(service, "rule_list",
                        lambda uid, **kw: captured.update({"uid": uid, **kw}) or {"ok": True, "rules": []})
    resp = console.rules_api(SimpleNamespace(query_params={}))
    assert resp.status_code == 200
    assert captured["uid"] == "owner"
    assert captured["tool"] == "" and captured["post"] == "" and captured["project"] == ""
    assert captured["limit"] == 50


def test_console_rules_route_registered_get_only():
    routes: list[tuple] = []

    class FakeMCP:
        def custom_route(self, path, methods=None):
            def deco(fn):
                routes.append((path, tuple(methods or [])))
                return fn
            return deco

    console.register_console(FakeMCP())
    hits = [r for r in routes if r[0] == "/console/api/rules"]
    assert hits == [("/console/api/rules", ("GET",))]
