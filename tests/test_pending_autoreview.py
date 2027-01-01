"""pending 治理（2027-01-01）无库单测：三项检查的唯一判据 + 幂等登记改指。

不连库：`_pending_problems` 只依赖传入的 cursor（用桩替代），`_idem_retarget`
只读写 jsonl（monkeypatch `_IDEM_PATH` 到 tmp）。覆盖：
- kind 白名单 / 出处缺失 各自产生 problem；
- 冲突与自我修正（supersede）走 info，不进 problems；
- 干净条目 problems 为空；
- 自动审核后同键回放必须指向新路径（否则调用方拿死 id）。

运行：python -m pytest tests/test_pending_autoreview.py -q
"""
from __future__ import annotations

import json
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import service  # noqa: E402


class _StubCur:
    """只实现 execute/fetchall 的游桩：_find_conflict 的查询结果由 rows 决定。"""

    def __init__(self, rows=None):
        self.rows = list(rows or [])
        self.queries = []

    def execute(self, *args, **kwargs):  # noqa: ANN002, ANN003
        self.queries.append((args, kwargs))

    def fetchall(self):
        return list(self.rows)


def test_kind_whitelist_and_source_missing():
    cur = _StubCur()
    problems, info = service._pending_problems(
        cur, "u", "cloud/u/pending/20260101-abcdef.md", "doc", "随便一句话，没有任何出处形态")
    assert any("kind 不在白名单" in p for p in problems)
    assert any("无出处" in p for p in problems)
    assert info == {}


def test_clean_item_has_no_problems():
    cur = _StubCur()
    problems, info = service._pending_problems(
        cur, "u", "cloud/u/pending/20260101-abcdef.md", "decision",
        "引用: task:t-1 file:a.md@ab12\n结论：采用双通道")
    assert problems == [] and info == {}


def test_conflict_goes_to_problems_supersede_to_info():
    cur = _StubCur(rows=[("cloud/u/20251230-deadbeef.md", "旧结论", "未修复，待修")])
    problems, info = service._pending_problems(
        cur, "u", "cloud/u/pending/20260101-abcdef.md", "decision",
        "引用: docs/x.md:12\n结论：这个问题已修复")
    assert any("方向相反" in p for p in problems)
    assert info.get("conflict", {}).get("path") == "cloud/u/20251230-deadbeef.md"

    cur2 = _StubCur()
    problems2, info2 = service._pending_problems(
        cur2, "u", "cloud/u/pending/20260101-abcdef.md", "decision",
        "引用: docs/x.md:12\n修正：前述结论作废，改为双通道")
    assert problems2 == []
    assert info2.get("supersede_of") == "cloud/u/pending/20260101-abcdef.md"


def test_idem_retarget_points_replay_at_new_path(tmp_path, monkeypatch):
    path = tmp_path / "audit" / "idem.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    now = datetime.now(timezone.utc).isoformat()
    path.write_text(
        "\n".join([
            json.dumps({"ts": now, "key": "k1", "doc_id": "cloud/u/pending/old.md"},
                       ensure_ascii=False),
            json.dumps({"ts": now, "key": "k2", "doc_id": "cloud/u/pending/keep.md"},
                       ensure_ascii=False),
        ]) + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(service, "_IDEM_PATH", path)

    service._idem_retarget("k1", "cloud/u/pending/old.md", "cloud/u/new.md")

    assert service._idem_lookup("k1")["doc_id"] == "cloud/u/new.md"
    assert service._idem_lookup("k2")["doc_id"] == "cloud/u/pending/keep.md"
    # 没变化时不重写（避免无谓的读改写放大共享卷上的竞态窗口）
    before = path.read_bytes()
    service._idem_retarget("k1", "cloud/u/new.md", "cloud/u/new.md")
    assert path.read_bytes() == before
    assert len(path.read_text(encoding="utf-8").splitlines()) == 2
