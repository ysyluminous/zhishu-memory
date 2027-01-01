"""gate p95 三/四轮：导航语料（_nav_text + 2-gram）复用与 BM25 增量索引回归。

背景（生产实测）：navigate 稳态 ~104ms，其中 95.7ms 是每请求对全部事项重算匹配文本与
2-gram；命中缓存后同等循环 0.84ms。p3 按文件指纹整体缓存后，agent 每次 remember 写
issues.jsonl 都会让缓存整体失效（下一请求 ~95ms gram + ~150ms BM25 全量重建），
生产 issue 阶段仍 p50 62ms / p90 302ms。p4 改为逐条签名复用 + BM25.replace_docs 增量。

锁住五件事：
① 文件指纹未变时零加载、原对象返回；
② 单个事项变更只重算它自己，其余条目的 text/gram 对象原样复用；
③ 增量维护的 BM25 索引与「按最新语料全新构建」在 TF/df/分数上完全一致；
④ archive 后条目从语料与索引中消失；
⑤ 冷启动与复用后的 navigate 结果逐字段一致。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import issues  # noqa: E402


def _mk(iid: str, title: str, summary: str = "", ts: str = "2027-01-01T00:00:00+00:00") -> dict:
    return {"ts": ts, "action": "create", "issue_id": iid, "title": title,
            "project": "p", "path": f"cloud/p/{iid}.md",
            "priority": 2, "method": "rule", "summary": summary}


def _upd(iid: str, **fields) -> dict:
    return {"ts": "2027-01-02T00:00:00+00:00", "action": "update", "issue_id": iid, **fields}


def _arc(iid: str) -> dict:
    return {"ts": "2027-01-03T00:00:00+00:00", "action": "archive", "issue_id": iid}


def _write(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n",
        encoding="utf-8")


def _append(path: Path, rec: dict) -> None:
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec, ensure_ascii=False) + "\n")


def _reset(monkeypatch, path: Path) -> None:
    monkeypatch.setattr(issues, "_ISSUES", path)
    issues._NAV_CACHE.update({"stamp": False, "sig": {}, "texts": {}, "grams": {}})
    issues._BM25_INDEX = None
    issues.begin_request()


def _counted_loads(monkeypatch) -> list[int]:
    calls: list[int] = []
    orig = issues.load_issues

    def counted(*args, **kwargs):
        calls.append(1)
        return orig(*args, **kwargs)

    monkeypatch.setattr(issues, "load_issues", counted)
    return calls


def _assert_index_matches_fresh(texts: dict[str, str]) -> None:
    idx = issues._BM25_INDEX
    fresh = issues._BM25(dict(texts))
    assert idx.tfs == fresh.tfs
    assert idx.dls == fresh.dls
    assert idx.df == fresh.df
    assert abs(idx.avgdl - fresh.avgdl) < 1e-12
    for q in ("记忆与检索", "部署与运维 端口", "CMS 图书页 分类"):
        got, want = idx.scores(q), fresh.scores(q)
        assert got.keys() == want.keys(), q
        for k in got:
            assert abs(got[k] - want[k]) < 1e-9, (q, k, got[k], want[k])


def test_unchanged_file_zero_reload_and_same_objects(monkeypatch, tmp_path):
    path = tmp_path / "issues.jsonl"
    _write(path, [_mk("a", "记忆与检索"), _mk("b", "部署与运维")])
    _reset(monkeypatch, path)
    calls = _counted_loads(monkeypatch)

    t1, g1 = issues._nav_corpus()
    t2, g2 = issues._nav_corpus()
    assert len(calls) == 1, "文件指纹未变不该重新加载"
    assert t1 is t2 and g1 is g2
    assert set(t1) == {"a", "b"}
    _assert_index_matches_fresh(t1)


def test_single_change_recomputes_only_that_item(monkeypatch, tmp_path):
    path = tmp_path / "issues.jsonl"
    _write(path, [_mk("a", "记忆与检索"), _mk("b", "部署与运维", "服务守护")])
    _reset(monkeypatch, path)
    calls = _counted_loads(monkeypatch)

    t1, g1 = issues._nav_corpus()
    n = len(calls)

    _append(path, _upd("a", title="记忆与检索（含门控）"))
    issues.begin_request()
    t2, g2 = issues._nav_corpus()

    assert len(calls) == n + 1
    assert t2["a"] != t1["a"]
    assert t2["b"] is t1["b"] and g2["b"] is g1["b"], "未变条目必须原对象复用"
    _assert_index_matches_fresh(t2)


def test_archive_removes_from_corpus_and_index(monkeypatch, tmp_path):
    path = tmp_path / "issues.jsonl"
    _write(path, [_mk("a", "记忆与检索"), _mk("b", "部署与运维")])
    _reset(monkeypatch, path)
    issues._nav_corpus()

    _append(path, _arc("a"))
    issues.begin_request()
    texts, grams = issues._nav_corpus()
    assert set(texts) == {"b"} and set(grams) == {"b"}
    scores = issues._bm25_scores("记忆与检索")
    assert "a" not in scores
    _assert_index_matches_fresh(texts)


def test_many_mutations_stay_equal_to_fresh(monkeypatch, tmp_path):
    path = tmp_path / "issues.jsonl"
    rows = [_mk(f"i{i}", f"事项 {i}", f"摘要内容 {i} " * (i % 5 + 1)) for i in range(12)]
    _write(path, rows)
    _reset(monkeypatch, path)
    issues._nav_corpus()

    for step in range(6):
        # 更新一个已有事项（保留在 rows 里），再按步交替做归档/新建
        _append(path, _upd(f"i{step}", title=f"事项 {step} 改"))
        if step % 2 == 0:
            _append(path, _arc(f"i{step + 6}"))
            rows = [r for r in rows if r["issue_id"] != f"i{step + 6}"]
        else:
            new_id = f"n{step}"
            rec = _mk(new_id, f"新增 {step}", "新事项摘要")
            rows.append(rec)
            _append(path, rec)
        issues.begin_request()
        texts, _ = issues._nav_corpus()
        expect_ids = {r["issue_id"] for r in rows}
        assert set(texts) == expect_ids, (step, set(texts) ^ expect_ids)
        _assert_index_matches_fresh(texts)


def test_random_mutations_index_equals_fresh(monkeypatch=None, tmp_path=None):
    """随机增删改 30 轮：增量索引每一步都要和全新构建逐字段一致（含分数）。"""
    import random

    rng = random.Random(20270101)
    words = ["记忆", "检索", "部署", "运维", "门控", "缓存", "索引", "镜像",
             "网关", "端口", "归档", "摘要"]

    def rand_text(n):
        return "".join(rng.choice(words) for _ in range(n))

    docs = {f"d{i}": rand_text(rng.randint(1, 40)) for i in range(40)}
    idx = issues._BM25(dict(docs))
    for _ in range(30):
        op = rng.random()
        if op < 0.4:
            did = f"d{rng.randrange(60)}"
            docs[did] = rand_text(rng.randint(1, 40))
        elif op < 0.7 and docs:
            docs.pop(rng.choice(list(docs)), None)
        else:
            did = rng.choice(list(docs))
            docs[did] = rand_text(rng.randint(1, 40))
        idx.replace_docs(docs)
        fresh = issues._BM25(dict(docs))
        assert idx.tfs == fresh.tfs and idx.dls == fresh.dls and idx.df == fresh.df
        assert abs(idx.avgdl - fresh.avgdl) < 1e-12
        for _q in range(3):
            q = rand_text(rng.randint(1, 6))
            got, want = idx.scores(q), fresh.scores(q)
            assert got.keys() == want.keys(), q
            for k in got:
                assert abs(got[k] - want[k]) < 1e-9, (q, k)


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
            self._undo.append((obj, name, getattr(obj, name)))
            setattr(obj, name, value)

        def undo(self):
            for obj, name, old in reversed(self._undo):
                setattr(obj, name, old)

    for case in (test_unchanged_file_zero_reload_and_same_objects,
                 test_single_change_recomputes_only_that_item,
                 test_archive_removes_from_corpus_and_index,
                 test_many_mutations_stay_equal_to_fresh,
                 test_random_mutations_index_equals_fresh,
                 test_navigate_cold_and_warm_identical):
        mp = _MP()
        with tempfile.TemporaryDirectory() as d:
            case(mp, Path(d))
        mp.undo()
        print(f"PASS {case.__name__}")


if __name__ == "__main__":
    main()
