"""gate p95 三轮：导航语料（_nav_text + 2-gram）进程级缓存回归。

线上实测（Pod 内探针）：navigate 稳态 ~104ms，其中 ~96ms 是每请求对全部事项重算
匹配文本与 2-gram；命中缓存后同样的循环只要 ~0.8ms。这里锁住四件事：
① 同一文件重复取语料只加载一次 issues.jsonl；
② 文件内容变化（mtime/size 变）立即失效重建；
③ BM25 与导航共用同一份语料，不额外触发加载；
④ 冷启动与命中缓存的 navigate 结果逐字段一致（缓存不许改变排序/分数）。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import issues  # noqa: E402


def _mk(iid: str, title: str, summary: str = "") -> dict:
    return {"ts": "2027-01-01T00:00:00+00:00", "action": "create", "issue_id": iid,
            "title": title, "project": "p", "path": f"cloud/p/{iid}.md",
            "priority": 2, "method": "rule", "summary": summary}


def _write(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n",
        encoding="utf-8")


def _reset(monkeypatch, path: Path) -> None:
    monkeypatch.setattr(issues, "_ISSUES", path)
    issues._NAV_CACHE.update({"stamp": False, "texts": {}, "grams": {}})
    issues._BM25_CACHE.update({"stamp": None, "index": None})
    issues.begin_request()


def _counted_loads(monkeypatch) -> list[int]:
    calls: list[int] = []
    orig = issues.load_issues

    def counted(*args, **kwargs):
        calls.append(1)
        return orig(*args, **kwargs)

    monkeypatch.setattr(issues, "load_issues", counted)
    return calls


def test_corpus_reused_until_file_changes(monkeypatch, tmp_path):
    path = tmp_path / "issues.jsonl"
    _write(path, [_mk("a", "记忆与检索"), _mk("b", "部署与运维")])
    _reset(monkeypatch, path)
    calls = _counted_loads(monkeypatch)

    t1, g1 = issues._nav_corpus()
    t2, g2 = issues._nav_corpus()
    assert len(calls) == 1, calls
    assert t1 == t2 and g1 == g2
    assert set(t1) == {"a", "b"}

    # 语料一变（新增事项，文件 mtime/size 同时变）必须重建；
    # begin_request 模拟下一轮 gate：请求级快照换成新文件内容
    _write(path, [_mk("a", "记忆与检索"), _mk("b", "部署与运维"),
                  _mk("c", "新增事项", "补充一段摘要")])
    issues.begin_request()
    t3, g3 = issues._nav_corpus()
    assert len(calls) == 2, calls
    assert set(t3) == {"a", "b", "c"}
    assert g3.keys() == t3.keys()


def test_bm25_shares_corpus_no_extra_load(monkeypatch, tmp_path):
    path = tmp_path / "issues.jsonl"
    _write(path, [_mk("a", "记忆与检索", "检索链路")])
    _reset(monkeypatch, path)
    calls = _counted_loads(monkeypatch)

    issues._nav_corpus()
    n = len(calls)
    scores = issues._bm25_scores("记忆与检索")
    assert scores.get("a", 0) > 0
    assert len(calls) == n, "BM25 复用导航语料缓存，不该再加载事项"


def test_navigate_cold_and_warm_identical(monkeypatch, tmp_path):
    path = tmp_path / "issues.jsonl"
    _write(path, [
        _mk("mem", "记忆与检索", "检索链路、分层与噪声口径"),
        _mk("deploy", "部署与运维", "服务守护与容器上线"),
        _mk("cms", "CMS 图书页改造", "详情页与分类徽标"),
    ])
    _reset(monkeypatch, path)

    cold = issues.navigate("记忆与检索 分几步做")
    warm = issues.navigate("记忆与检索 分几步做")

    def strip(res):
        return {k: v for k, v in res.items() if k != "ms"}

    assert strip(cold) == strip(warm)
    assert cold["matched"] is True
    assert cold["issues"][0]["issue_id"] == "mem"


def main() -> None:
    import tempfile

    class _MP:
        def __init__(self):
            self._undo = []

        def setattr(self, obj, name, value):
            old = getattr(obj, name)
            self._undo.append((obj, name, old))
            setattr(obj, name, value)

        def undo(self):
            for obj, name, old in reversed(self._undo):
                setattr(obj, name, old)

    for case in (test_corpus_reused_until_file_changes,
                 test_bm25_shares_corpus_no_extra_load,
                 test_navigate_cold_and_warm_identical):
        mp = _MP()
        with tempfile.TemporaryDirectory() as d:
            case(mp, Path(d))
        mp.undo()
        print(f"PASS {case.__name__}")


if __name__ == "__main__":
    main()
