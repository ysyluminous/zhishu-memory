"""幂等登记簿（_idem_*）回归契约。

背景：2027-01-01 mem P2 上线联调时，同一 idempotency_key 的头两次回放都返回
`idem=miss` 并各自落了一条登记（第三次起才 hit）。机制最终表现正确（同键不再新增
mem.doc 行），但「头一次 miss」说明登记与查询之间存在时序/可见性边界。

这里不测真库 remember（需要 PG），只锁住幂等原语本身：
- 显式键优先，且同键重复登记后 lookup 命中的是已存 doc_id；
- 未登记过的键返回 None；
- 超过 TTL（30 分钟）的记录不再命中；
- 未给显式键时按 (source, conversation_id, body) 稳定派生。

注意：`service._IDEM_PATH` 当前是硬编码路径（不受 MEM_AUDIT_DIR 控制），
本文件用 monkeypatch 指到 tmp_path，避免污染宿主/生产 audit 目录。
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

from app import service


def _journal(tmp_path, monkeypatch):
    path = tmp_path / "audit" / "idem.jsonl"
    monkeypatch.setattr(service, "_IDEM_PATH", path)
    return path


def test_explicit_key_hit_and_replay_returns_first_doc(tmp_path, monkeypatch):
    _journal(tmp_path, monkeypatch)
    assert service._idem_lookup("k-1") is None
    service._idem_record("k-1", "cloud/u/first.md")
    hit = service._idem_lookup("k-1")
    assert hit is not None
    assert hit["doc_id"] == "cloud/u/first.md"
    # 同键再次登记（模拟客户端重放）不应改变已存映射
    service._idem_record("k-1", "cloud/u/second.md")
    again = service._idem_lookup("k-1")
    assert again is not None and again["doc_id"] == "cloud/u/first.md"


def test_distinct_keys_do_not_collide(tmp_path, monkeypatch):
    _journal(tmp_path, monkeypatch)
    service._idem_record("k-a", "cloud/u/a.md")
    service._idem_record("k-b", "cloud/u/b.md")
    assert service._idem_lookup("k-a")["doc_id"] == "cloud/u/a.md"
    assert service._idem_lookup("k-b")["doc_id"] == "cloud/u/b.md"
    assert service._idem_lookup("k-c") is None


def test_expired_record_does_not_hit(tmp_path, monkeypatch):
    path = _journal(tmp_path, monkeypatch)
    path.parent.mkdir(parents=True, exist_ok=True)
    old = (datetime.now(timezone.utc) - timedelta(seconds=service.IDEM_TTL_SECONDS + 60)).isoformat()
    path.write_text(json.dumps({"ts": old, "key": "k-old", "doc_id": "cloud/u/old.md"}) + "\n",
                    encoding="utf-8")
    assert service._idem_lookup("k-old") is None


def test_implicit_key_is_stable_per_source_conv_body():
    a = service._idem_key("", "zhishu-agent", "conv-1", "正文")
    b = service._idem_key("", "zhishu-agent", "conv-1", "正文")
    c = service._idem_key("", "zhishu-agent", "conv-2", "正文")
    assert a == b and a != c and len(a) == 32


def test_lookup_survives_blank_or_corrupt_lines(tmp_path, monkeypatch):
    path = _journal(tmp_path, monkeypatch)
    path.parent.mkdir(parents=True, exist_ok=True)
    good = json.dumps({"ts": datetime.now(timezone.utc).isoformat(), "key": "k-2",
                       "doc_id": "cloud/u/good.md"}, ensure_ascii=False)
    path.write_text("\nnot-json\n" + good + "\n", encoding="utf-8")
    hit = service._idem_lookup("k-2")
    assert hit is not None and hit["doc_id"] == "cloud/u/good.md"
