"""卡 02（t-20261223-060435）：app/rules.py 切 PG（mem.rule 唯一真源）回归。

- 无库单测：用内存 FakePg 顶掉 PG 低层（_pg_load/_pg_get/_pg_upsert_rec/...），
  覆盖 active 过滤（approved/deleted/voided/superseded）、set_rule upsert
  与 version+1、approve/remove、applies_to 过滤、JSONL 回退开关。
- 集成用例：仅当显式设置 MEM_DSN 且可连通时运行（写 zz-test-* 临时行，跑完清理）；
  否则 skip，不依赖生产库。

运行：python -m pytest tests/test_rules_pg.py -q
"""
from __future__ import annotations

import os
import sys
import uuid
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import rules  # noqa: E402


# ---------------------------------------------------------------------------
# 无库单测：内存 FakePg
# ---------------------------------------------------------------------------

class FakePg:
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
    fake = FakePg()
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


def test_upsert_version_and_new_fields(fake_pg):
    rec = rules.set_rule(
        "cloud/owner/r1.md", uid="owner", kind="rule", title="规则一",
        summary="摘要一", priority=100, pinned=True, approved=True,
        scope="tool",
        applies_to={"tools": ["opencode"], "posts": ["post:ops"],
                    "projects": ["zhishu"], "agents": ["wintool"]},
        review_on="2027-01-01", supersedes="cloud/owner/old.md",
        source="test", by="ai",
    )
    assert rec["version"] == 1
    assert rec["scope"] == "tool"
    assert rec["applies_to"] == {"tools": ["opencode"], "posts": ["post:ops"],
                                 "projects": ["zhishu"], "agents": ["wintool"]}
    assert rec["review_on"] == "2027-01-01"
    assert rec["supersedes"] == "cloud/owner/old.md"
    assert rec["approved"] is True and rec["deleted"] is False

    got = rules.get("cloud/owner/r1.md")
    assert got and got["version"] == 1 and got["title"] == "规则一"

    # 同 path 再写：upsert（不是新增行），version+1，未传的新字段保留
    rec2 = rules.set_rule(
        "cloud/owner/r1.md", uid="owner", kind="rule", title="规则一改",
        summary="摘要一", priority=90, pinned=True, approved=True,
        scope="post", by="ai",
    )
    assert rec2["version"] == 2
    assert rec2["scope"] == "post"
    assert rec2["applies_to"] == rec["applies_to"]   # 未传 → 保留
    assert rec2["review_on"] == "2027-01-01"
    assert len(fake_pg.rows) == 1

    updated = rules.update("cloud/owner/r1.md", priority=88, scope="agent")
    assert updated and updated["version"] == 3
    assert updated["priority"] == 88 and updated["scope"] == "agent"

    # history（卡 03）：set + update + update
    actions = [h[2] for h in fake_pg.history if h[0] == "cloud/owner/r1.md"]
    assert actions == ["set", "update", "update"], actions
    assert "scope" in fake_pg.history[1][3]["changed"]


def test_active_filters_approved_deleted_voided(fake_pg):
    rules.set_rule("cloud/u/a.md", uid="u", title="A", priority=90,
                   pinned=True, approved=True)
    rules.set_rule("cloud/u/pending.md", uid="u", title="P", priority=100,
                   approved=False)
    rules.set_rule("cloud/u/voided.md", uid="u", title="V", priority=100,
                   approved=True)
    rules.set_rule("cloud/u/gone.md", uid="u", title="G", priority=100,
                   approved=True)
    fake_pg.voided.add("cloud/u/voided.md")
    rules.remove("cloud/u/gone.md")

    rows = rules.active("u")
    assert [r["path"] for r in rows] == ["cloud/u/a.md"]
    assert rules.get("cloud/u/gone.md") is None
    assert rules.get("cloud/u/voided.md") is not None  # 软作废只是隐藏规则层

    # include_voided=True 只在显式看历史时放回被软作废的规则
    hist = rules.active("u", include_voided=True)
    assert {r["path"] for r in hist} == {"cloud/u/a.md", "cloud/u/voided.md"}

    # 未批准/待审不 active；只影响本 uid
    assert rules.active("other") == []
    assert "cloud/u/pending.md" not in {r["path"] for r in rules.active("u")}

    st = rules.stats("u")
    assert st["total"] == 1 and st["pinned"] == 1 and st["backend"] == "pg"
    assert st["path"] == "mem.rule"


def test_active_ordering_and_limit(fake_pg):
    for i in range(4):
        rules.set_rule(f"cloud/u/o{i}.md", uid="u", title=f"O{i}",
                       priority=50 + i, approved=True)
    rules.set_rule("cloud/u/pin.md", uid="u", title="PIN", priority=10,
                   pinned=True, approved=True)
    rules.set_rule("cloud/u/must.md", uid="u", title="MUST", priority=1,
                   mandatory=True, approved=True)
    order = [r["title"] for r in rules.active("u")]
    assert order[0] == "MUST" and order[1] == "PIN"
    assert order[2:] == ["O3", "O2", "O1", "O0"]
    assert len(rules.active("u", limit=2)) == 2


def test_approve_moves_and_remove(fake_pg):
    rules.set_rule("cloud/u/pending/a.md", uid="u", kind="rule", title="A",
                   priority=90, pinned=True, approved=False, scope="tool",
                   applies_to={"tools": ["opencode"]})
    assert rules.active("u") == []

    moved = rules.approve("cloud/u/pending/a.md", "cloud/u/a.md")
    assert moved and moved["approved"] is True
    assert moved["path"] == "cloud/u/a.md"
    assert moved["scope"] == "tool"
    assert moved["applies_to"] == {"tools": ["opencode"]}
    assert rules.get("cloud/u/pending/a.md") is None
    assert [r["path"] for r in rules.active("u")] == ["cloud/u/a.md"]

    rules.remove("cloud/u/a.md")
    assert rules.get("cloud/u/a.md") is None
    assert rules.active("u") == []
    actions = [h[2] for h in fake_pg.history]
    assert "approve" in actions and "remove" in actions


def test_rule_matches_and_active_context_filter(fake_pg):
    rules.set_rule("cloud/u/global.md", uid="u", title="G", approved=True)
    rules.set_rule("cloud/u/tool.md", uid="u", title="T", approved=True,
                   scope="tool", applies_to={"tools": ["opencode"]})
    rules.set_rule("cloud/u/post.md", uid="u", title="P", approved=True,
                   applies_to={"posts": ["post:ops"]})
    rules.set_rule("cloud/u/multi.md", uid="u", title="M", approved=True,
                   applies_to={"tools": ["opencode", "claude"],
                               "posts": ["post:ops"], "projects": ["zhishu"]})

    got = rules.active("u", filter_context=True, tool="opencode")
    paths = {r["path"] for r in got}
    assert "cloud/u/global.md" in paths
    assert "cloud/u/tool.md" in paths
    assert "cloud/u/post.md" not in paths
    assert "cloud/u/multi.md" not in paths  # posts/projects 未命中

    got = rules.active("u", filter_context=True, tool="opencode",
                       post="post:ops", project="zhishu")
    paths = {r["path"] for r in got}
    assert paths == {"cloud/u/global.md", "cloud/u/tool.md",
                     "cloud/u/post.md", "cloud/u/multi.md"}

    # 没有任何上下文：只保留 applies_to 为空的全局规则
    noctx = rules.active("u", filter_context=True)
    assert [r["path"] for r in noctx] == ["cloud/u/global.md"]

    # 不过滤时（rule_list/搜索）仍返回全部 approved 规则
    assert len(rules.active("u")) == 4

    # 纯函数
    assert rules.rule_matches({"applies_to": {}}, tool="anything") is True
    assert rules.rule_matches({"applies_to": {"tools": ["claude"]}}, tool="opencode") is False
    assert rules.rule_matches({"applies_to": {"tools": ["claude"]}}, tool=["x", "claude"]) is True
    assert rules.rule_matches({"applies_to": {"agents": ["wintool"]}}, agent="") is False


def test_jsonl_backend_fallback(tmp_path, monkeypatch):
    monkeypatch.setenv("MEM_RULES_BACKEND", "jsonl")
    monkeypatch.setattr(rules, "_PATH", tmp_path / "rules.jsonl")
    rules.begin_request()
    assert rules.active("u") == []
    rec = rules.set_rule("cloud/u/x.md", uid="u", title="X", approved=True)
    assert rec["version"] == 1
    rules.begin_request()
    rows = rules.active("u")
    assert [r["path"] for r in rows] == ["cloud/u/x.md"]
    assert rules.update("cloud/u/x.md", priority=80)["priority"] == 80
    rules.begin_request()
    assert rules.get("cloud/u/x.md")["priority"] == 80


# ---------------------------------------------------------------------------
# 集成用例（显式 MEM_DSN 才跑；写 zz-test-* 临时行并清理）
# ---------------------------------------------------------------------------

def _dsn() -> str:
    return (os.environ.get("MEM_DSN") or "").strip()


def _db_ok() -> bool:
    if not _dsn():
        return False
    try:
        import psycopg
        from app.config import MEM_DSN
        with psycopg.connect(MEM_DSN, connect_timeout=3) as c:
            with c.cursor() as cur:
                cur.execute("select 1")
                return cur.fetchone()[0] == 1
    except Exception:
        return False


def _cleanup_prefix(prefix: str) -> None:
    import psycopg
    from app.config import MEM_DSN
    stmts = [
        ("delete from mem.rule where path like %s", (prefix + "%",)),
        ("delete from mem.rule_history where path like %s", (prefix + "%",)),
        ("delete from mem.supersede where superseded_id like %s", (prefix + "%",)),
    ]
    for sql, params in stmts:
        try:
            with psycopg.connect(MEM_DSN, connect_timeout=5) as c:
                with c.cursor() as cur:
                    cur.execute(sql, params)
                c.commit()
        except Exception:
            pass          # 表可能尚未建（如 rule_history 在卡 03 才建）


def test_pg_integration_roundtrip(monkeypatch):
    if not _db_ok():
        pytest.skip("MEM_DSN 未设置或库不可达（集成用例可 skip）")
    import psycopg
    from app.config import MEM_DSN

    prefix = f"zz-test-rules-{uuid.uuid4().hex[:8]}/"
    monkeypatch.setenv("MEM_RULES_BACKEND", "pg")
    monkeypatch.setenv("MEM_RULES_TTL", "0")
    rules.invalidate_cache()
    _cleanup_prefix(prefix)
    try:
        path = prefix + "rule-a.md"
        rec = rules.set_rule(
            path, uid="owner", kind="rule", title="zz-test 规则",
            summary="zz-test 摘要", priority=100, pinned=True, approved=True,
            scope="tool",
            applies_to={"tools": ["opencode"], "posts": ["post:ops"],
                        "projects": ["zhishu"], "agents": ["wintool"]},
            review_on="2027-01-01", supersedes=prefix + "old.md",
            source="tests/test_rules_pg.py", by="test",
        )
        assert rec["version"] == 1
        assert rec["scope"] == "tool"
        assert rec["applies_to"]["tools"] == ["opencode"]
        assert rec["review_on"] == "2027-01-01"
        assert rec["supersedes"] == prefix + "old.md"

        rec2 = rules.set_rule(path, uid="owner", kind="rule", title="zz-test 规则2",
                              priority=95, pinned=True, approved=True,
                              scope="post", by="test")
        assert rec2["version"] == 2 and rec2["scope"] == "post"

        got = rules.get(path)
        assert got and got["version"] == 2 and got["title"] == "zz-test 规则2"
        assert got["applies_to"]["tools"] == ["opencode"]  # 未传保留

        upd = rules.update(path, priority=77, applies_to={"posts": ["post:ops"]})
        assert upd and upd["version"] == 3 and upd["priority"] == 77
        assert upd["applies_to"] == {"posts": ["post:ops"]}

        # 卡 03：mem.rule_history 有 set/update/update 记录，diff 标出改了哪些字段
        with psycopg.connect(MEM_DSN, connect_timeout=5) as c:
            with c.cursor() as cur:
                cur.execute(
                    "select action, diff from mem.rule_history "
                    "where path=%s order by id", (path,))
                hist = cur.fetchall()
        actions = [h[0] for h in hist]
        assert actions == ["set", "update", "update"], actions
        changed_union = {k for h in hist[1:] for k in (h[1].get("changed") or [])}
        assert "scope" in changed_union and "priority" in changed_union, changed_union

        paths = {r["path"] for r in rules.active("owner", limit=rules.MAX_RULES)}
        assert path in paths

        # 软作废（mem.supersede 投影）→ active 隐藏、include_voided 放回
        with psycopg.connect(MEM_DSN, connect_timeout=5) as c:
            with c.cursor() as cur:
                cur.execute(
                    "insert into mem.supersede (superseded_id, user_id, by_id, reason, actor, ts, source) "
                    "values (%s,'owner','zz-test','test','test','2026-12-23T00:00:00Z','test')",
                    (path,))
            c.commit()
        assert path not in {r["path"] for r in rules.active("owner", limit=rules.MAX_RULES)}
        assert path in rules.voided_ids()
        assert path in {r["path"] for r in rules.active("owner", include_voided=True,
                                                         limit=rules.MAX_RULES)}

        # review 搬家：pending → 正式
        pending = prefix + "pending/rule-b.md"
        final = prefix + "rule-b.md"
        rules.set_rule(pending, uid="owner", kind="rule", title="zz-test 待审规则",
                       summary="zz-test", priority=100, approved=False, by="test")
        assert pending not in {r["path"] for r in rules.active("owner", limit=rules.MAX_RULES)}
        moved = rules.approve(pending, final)
        assert moved and moved["approved"] is True and moved["path"] == final
        assert rules.get(pending) is None
        active_paths = {r["path"] for r in rules.active("owner", limit=rules.MAX_RULES)}
        assert final in active_paths and pending not in active_paths

        # 删除软删（规则层不可见，行保留）
        rules.remove(final)
        assert rules.get(final) is None
        assert final not in {r["path"] for r in rules.active("owner", limit=rules.MAX_RULES)}

        # 回退开关：临时切 jsonl 仍读旧文件路径（不读 mem.rule）
        monkeypatch.setenv("MEM_RULES_BACKEND", "jsonl")
        rules.begin_request()
        assert path not in {r["path"] for r in rules.active("owner")}
    finally:
        rules.invalidate_cache()
        _cleanup_prefix(prefix)
