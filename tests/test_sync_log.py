"""卡 L1（t-20261223-68f9c8）回归：mem.sync_log 只读 API + tools/local_sync.py 纯逻辑。

无库单测：不连生产 PG，不写本机 home；只读/写临时目录。
运行：python -m pytest tests/test_sync_log.py -q
"""
from __future__ import annotations

import hashlib
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import console  # noqa: E402
from tools import local_sync as ls  # noqa: E402


# ---------------------------------------------------------------------------
# 只读 API：GET /console/api/sync_log
# ---------------------------------------------------------------------------

class _FakeCursor:
    def __init__(self, conn):
        self.conn = conn
        self.description = None
        self._rows: list[tuple] = []

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=()):
        self.conn.executes.append((sql, tuple(params)))
        if "from mem.sync_log" in sql and "distinct on" not in sql:
            self.description = [
                ("id",), ("at",), ("direction",), ("tool",), ("action",),
                ("target",), ("count",), ("bytes",), ("ok",), ("hash",),
                ("run_id",), ("error",), ("meta",),
            ]
            self._rows = list(self.conn.log_rows)
        else:
            self.description = None
            self._rows = list(self.conn.summary_rows)

    def fetchall(self):
        return list(self._rows)


class _FakeConn:
    def __init__(self, log_rows=None, summary_rows=None, boom: bool = False):
        self.log_rows = log_rows or []
        self.summary_rows = summary_rows or []
        self.executes: list[tuple] = []
        self.boom = boom

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def cursor(self):
        if self.boom:
            raise RuntimeError("relation mem.sync_log does not exist")
        return _FakeCursor(self)


def _at() -> datetime:
    return datetime(2026, 12, 23, 6, 0, 0, tzinfo=timezone.utc)


def test_sync_log_api_rows_and_summary(monkeypatch):
    fake = _FakeConn(
        log_rows=[(7, _at(), "up", "opencode", "sessions", "D:/oc.db", 12, 345,
                   True, "", "r1", "", {"dry_run": False})],
        summary_rows=[("opencode", "up", _at(), "sessions", "D:/oc.db", 12, 345,
                       True, "", "")],
    )
    monkeypatch.setattr(console, "_conn", lambda dsn: fake)
    req = SimpleNamespace(query_params={"tool": "opencode", "direction": "up", "limit": "30"})
    resp = console.sync_log(req)
    assert resp.status_code == 200
    body = json.loads(resp.body)
    assert body["ok"] is True and body["limit"] == 30
    assert body["tool"] == "opencode" and body["direction"] == "up"
    row = body["rows"][0]
    assert row["tool"] == "opencode" and row["count"] == 12 and row["meta"] == {"dry_run": False}
    assert row["at"].startswith("2026-12-23T14:00:00")  # Asia/Shanghai 口径
    assert body["summary"][0]["tool"] == "opencode" and body["summary"][0]["hash"] == ""
    sql, params = fake.executes[0]
    assert "tool = %s" in sql and "direction = %s" in sql and "limit %s" in sql
    assert params == ("opencode", "up", 30)


def test_sync_log_api_filters_optional_and_caps_limit(monkeypatch):
    fake = _FakeConn()
    monkeypatch.setattr(console, "_conn", lambda dsn: fake)
    # 无过滤 + limit 超过上限 200 → 被夹到 200；非法 direction 不落 where
    resp = console.sync_log(SimpleNamespace(query_params={"direction": "sideways", "limit": "9999"}))
    body = json.loads(resp.body)
    assert resp.status_code == 200 and body["limit"] == 200
    sql, params = fake.executes[0]
    assert "where" not in sql
    assert params == (200,)


def test_sync_log_api_missing_table_is_explicit_error(monkeypatch):
    monkeypatch.setattr(console, "_conn", lambda dsn: _FakeConn(boom=True))
    resp = console.sync_log(SimpleNamespace(query_params={}))
    assert resp.status_code == 500
    body = json.loads(resp.body)
    assert body["ok"] is False and "mem.sync_log" in body["error"]
    assert body["rows"] == [] and body["summary"] == []


def test_sync_log_route_registered_get_only():
    routes: list[tuple] = []

    class FakeMCP:
        def custom_route(self, path, methods=None):
            def deco(fn):
                routes.append((path, tuple(methods or [])))
                return fn
            return deco

    console.register_console(FakeMCP())
    hits = [r for r in routes if r[0] == "/console/api/sync_log"]
    assert hits == [("/console/api/sync_log", ("GET",))]


# ---------------------------------------------------------------------------
# local_sync 纯逻辑：规则过滤 / 摘要预算 / 块渲染 / hash
# ---------------------------------------------------------------------------

def _rule(path: str, title: str, *, kind: str = "rule", priority: int = 50,
          pinned: bool = False, mandatory: bool = False, applies_to=None,
          approved: bool = True, deleted: bool = False) -> dict:
    return {
        "path": path, "kind": kind, "title": title, "summary": f"{title} 摘要",
        "priority": priority, "pinned": pinned, "mandatory": mandatory,
        "approved": approved, "deleted": deleted,
        "applies_to": applies_to or {}, "scope": "global",
        "ts": "2026-12-23T00:00:00+00:00",
    }


def test_select_rules_filters_by_tool_kind_and_state():
    rows = [
        _rule("a.md", "全局规则", mandatory=True),
        _rule("b.md", "opencode 专属", applies_to={"tools": ["opencode"]}),
        _rule("c.md", "WorkBuddy 专属", applies_to={"tools": ["workbuddy"]}),
        _rule("d.md", "项目规则", applies_to={"projects": ["zhishu"]}),
        _rule("e.md", "未批准", approved=False),
        _rule("f.md", "已删除", deleted=True),
        _rule("g.md", "decision 不算", kind="decision"),
        _rule("h.md", "红线", kind="redline", priority=100),
    ]
    got = ls.select_rules(rows, "opencode")
    titles = [r["title"] for r in got]
    assert "全局规则" in titles and "opencode 专属" in titles and "红线" in titles
    assert "WorkBuddy 专属" not in titles and "项目规则" not in titles
    assert "未批准" not in titles and "已删除" not in titles and "decision 不算" not in titles
    # 排序：mandatory → pinned → priority desc
    assert titles.index("全局规则") < titles.index("红线")


def test_rule_digest_budget_and_limit():
    rows = [_rule(f"p{i:02d}.md", f"规则标题 {i} " + "长" * 40, priority=50 + i)
            for i in range(60)]
    picked = ls.select_rules(rows, "opencode")
    digest, count = ls.format_rule_digest(picked)
    assert digest and count <= ls.DIGEST_LIMIT
    assert len(digest) <= ls.DIGEST_MAX_CHARS
    assert digest.startswith("## 当前规则摘要")
    # 空输入 → 空摘要
    assert ls.format_rule_digest([]) == ("", 0)


def test_rules_hash_changes_with_rule_fields_and_tool():
    row = _rule("a.md", "规则A", priority=60, pinned=True)
    picked = ls.select_rules([row], "opencode")
    h1 = ls.rules_hash("opencode", picked, "prompt-v1")
    assert len(h1) == 12
    assert h1 == ls.rules_hash("opencode", picked, "prompt-v1")
    assert h1 != ls.rules_hash("workbuddy", picked, "prompt-v1")
    assert h1 != ls.rules_hash("opencode", picked, "prompt-v2")
    changed = dict(row, priority=61)
    assert h1 != ls.rules_hash("opencode", [changed], "prompt-v1")
    assert h1 != ls.rules_hash("opencode", [dict(row, pinned=False)], "prompt-v1")


def test_render_block_replace_is_idempotent_and_outside_untouched(tmp_path):
    raw = "# 用户自己的指令\n\n请保留我。\n"
    block1 = ls.render_block(1, "## 记忆服务使用顺序\n提示词", "## 摘要\n- [rule/50] 规则A", "abc123def456")
    hit = ls._BLOCK_RE.search(raw)
    assert hit is None
    after1 = raw + "\n" + block1 + "\n"
    hit = ls._BLOCK_RE.search(after1)
    assert hit is not None
    assert "规则hash=abc123def456" in hit.group(0)
    # 再套一次同块：替换后完全相等（幂等）
    after2 = after1[:hit.start()] + block1 + after1[hit.end():]
    assert after2 == after1
    # 换 hash：块外字节不变
    block2 = ls.render_block(2, "## 记忆服务使用顺序\n提示词", "## 摘要\n- [rule/50] 规则B", "999999999999")
    after3 = after1[:hit.start()] + block2 + after1[hit.end():]
    assert ls._BLOCK_RE.sub("", after3) == ls._BLOCK_RE.sub("", after1)
    assert ls._BLOCK_RE.sub("", after1).startswith(raw)


def test_apply_block_outside_bytes_exact(tmp_path):
    block1 = ls.render_block(1, "## 提示", "## 摘要", "abc123def456")
    # 原文以换行结尾：追加后去掉块 == 原文（严格字节不变，不加空行/尾换行）
    raw = "用户正文。\n"
    after, mode = ls.apply_block(raw, block1)
    assert mode == "append" and after.startswith(raw)
    assert ls._BLOCK_RE.sub("", after) == raw
    # 再次 apply 同一块：mode=replace 且结果不变（幂等）
    after2, mode2 = ls.apply_block(after, block1)
    assert mode2 == "replace" and after2 == after
    # 换块只替换块内
    block2 = ls.render_block(2, "## 提示", "## 摘要", "ffffffffffff")
    after3, _ = ls.apply_block(after, block2)
    assert ls._BLOCK_RE.sub("", after3) == raw
    assert "规则hash=ffffffffffff" in after3 and "规则hash=abc123def456" not in after3
    # 原文不以换行结尾：补一个分隔换行，仍只改块外 1 个换行
    after4, mode4 = ls.apply_block("无尾换行", block1)
    assert mode4 == "append" and after4.startswith("无尾换行\n<!-- zhishu-memory:begin")


def test_down_targets_three_tools(monkeypatch, tmp_path):
    monkeypatch.setenv("WORKBUDDY_HOME", str(tmp_path / ".workbuddy"))
    targets = dict(ls._down_targets())
    assert set(targets) == {"opencode", "workbuddy", "catpaw"}
    assert targets["opencode"].name == "AGENTS.md"
    assert targets["workbuddy"].parent == tmp_path / ".workbuddy"
    assert targets["catpaw"].name == "MEMORY.md"


# ---------------------------------------------------------------------------
# workbuddy jsonl 增量扫描（临时目录，不写库）
# ---------------------------------------------------------------------------

def _wb_line(obj) -> str:
    return json.dumps(obj, ensure_ascii=False) + "\n"


def test_workbuddy_scan_incremental_offset_and_id(monkeypatch, tmp_path):
    wb = tmp_path / ".workbuddy"
    proj = wb / "projects" / "p1"
    proj.mkdir(parents=True)
    f = proj / "s1.jsonl"
    sid = "11111111-2222-3333-4444-555555555555"
    line1 = _wb_line({"type": "session-meta", "sessionId": sid, "cwd": "D:/code/x"})
    line2 = _wb_line({"type": "message", "role": "user", "timestamp": 1797988421212,
                      "content": [{"type": "input_text", "text": " 你好 workbuddy "}]})
    line3 = _wb_line({"type": "message", "role": "assistant", "timestamp": 1797988421300,
                      "content": [{"type": "output_text", "text": "收到"},
                                  {"type": "tool_use", "text": "ignored"}]})
    f.write_text(line1 + line2 + line3, encoding="utf-8")
    monkeypatch.setenv("WORKBUDDY_HOME", str(wb))

    convs, next_files, stats = ls.scan_workbuddy_sessions({})
    assert len(convs) == 1
    conv = convs[0]
    expect_id = f"{sid}-{hashlib.sha256(str(f).encode('utf-8')).hexdigest()[:8]}"
    assert conv["id"] == expect_id and conv["external_id"] == expect_id
    assert conv["cwd"] == "D:/code/x"
    assert [m["role"] for m in conv["messages"]] == ["user", "assistant"]
    assert [m["seq"] for m in conv["messages"]] == [0, 1]
    assert conv["messages"][1]["text"] == "收到"
    assert conv["message_count"] == 2
    key = str(f)

    # 再扫同一状态：没有新行 → 0 会话
    convs2, next2, _ = ls.scan_workbuddy_sessions({"workbuddy": {"files": next_files}})
    assert convs2 == []
    assert next2[key]["sent"] == 2

    # 增量追加一行（无换行结尾的半行不读），再补换行后可读，seq 接着 2
    with open(f, "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"type": "message", "role": "user", "timestamp": 1797988421400,
                             "content": [{"type": "input_text", "text": "继续"}]},
                            ensure_ascii=False))
    convs3, next3, _ = ls.scan_workbuddy_sessions({"workbuddy": {"files": next2}})
    assert convs3 == []  # 半行不解析
    with open(f, "a", encoding="utf-8") as fh:
        fh.write("\n")
    convs4, next4, _ = ls.scan_workbuddy_sessions({"workbuddy": {"files": next3}})
    assert len(convs4) == 1
    assert len(convs4[0]["messages"]) == 1
    assert convs4[0]["messages"][0]["seq"] == 2
    assert convs4[0]["messages"][0]["role"] == "user"

    # 文件变小（被重写）→ offset 归零重读
    f.write_text(line1, encoding="utf-8")
    convs5, next5, _ = ls.scan_workbuddy_sessions({"workbuddy": {"files": next4}})
    assert convs5 == []  # 只剩 session-meta，没有消息
    assert next5[key]["sent"] == 0
    assert next5[key]["offset"] == f.stat().st_size


def test_workbuddy_scan_limit_stops_at_budget(monkeypatch, tmp_path):
    wb = tmp_path / ".workbuddy"
    proj = wb / "projects"
    proj.mkdir(parents=True)
    f = proj / "s2.jsonl"
    lines = [_wb_line({"type": "session-meta", "sessionId": "sid-x", "cwd": ""})]
    for i in range(5):
        lines.append(_wb_line({"type": "message", "role": "user", "timestamp": 1797988421000 + i,
                               "content": [{"type": "input_text", "text": f"m{i}"}]}))
    f.write_text("".join(lines), encoding="utf-8")
    monkeypatch.setenv("WORKBUDDY_HOME", str(wb))
    convs, next_files, _ = ls.scan_workbuddy_sessions({}, limit=2)
    assert len(convs) == 1 and len(convs[0]["messages"]) == 2
    assert next_files[str(f)]["sent"] == 2
    # 第二轮从 offset 继续，拿到剩下 3 条
    convs2, next2, _ = ls.scan_workbuddy_sessions({"workbuddy": {"files": next_files}})
    assert len(convs2) == 1 and len(convs2[0]["messages"]) == 3
    assert [m["seq"] for m in convs2[0]["messages"]] == [2, 3, 4]
    assert next2[str(f)]["sent"] == 5


# ---------------------------------------------------------------------------
# 文档清单：workbuddy 根三 MD + memory/*_memory.md（跳过 .bak）
# ---------------------------------------------------------------------------

def test_workbuddy_docs_skip_bak(monkeypatch, tmp_path):
    wb = tmp_path / ".workbuddy"
    (wb / "memory").mkdir(parents=True)
    for name in ("MEMORY.md", "SOUL.md", "USER.md"):
        (wb / name).write_text(f"# {name}\n", encoding="utf-8")
    (wb / "memory" / "a_memory.md").write_text("# A\n", encoding="utf-8")
    (wb / "memory" / "a_memory.md.bak").write_text("old\n", encoding="utf-8")
    (wb / "memory" / "other.md").write_text("not matched\n", encoding="utf-8")
    monkeypatch.setenv("WORKBUDDY_HOME", str(wb))
    got = {doc_path: p.name for p, doc_path in ls._iter_workbuddy_docs()}
    assert got == {
        "tool/workbuddy/MEMORY.md": "MEMORY.md",
        "tool/workbuddy/SOUL.md": "SOUL.md",
        "tool/workbuddy/USER.md": "USER.md",
        "tool/workbuddy/memory/a_memory.md": "a_memory.md",
    }
