"""卡 04：实体目录一致性校验的单元测试（纯函数，不依赖真库）。

运行：python -m pytest tests/test_registry_consistency.py -q
有真库时（可选）：设置 MEM_DSN 后最后一个用例会真连；无 MEM_DSN / 连不上时 skip（不红）。
"""
from __future__ import annotations

import importlib.util
import pathlib
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import check_registry_consistency as crc  # noqa: E402


def _load_inventory_module():
    path = SCRIPTS / "registry_inventory_offline.py"
    spec = importlib.util.spec_from_file_location("registry_inventory_offline", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# ---------- 纯函数 ----------

def test_normalize_table():
    assert crc.normalize_table("mem.doc") == "doc"
    assert crc.normalize_table("DOC") == "doc"
    assert crc.normalize_table('mem."extract"') == "extract"
    assert crc.normalize_table("") is None
    assert crc.normalize_table(None) is None


def test_classify_tables_clean():
    out = crc.classify_tables(["doc", "todo"], ["mem.doc", "mem.todo"])
    assert out["unregistered_tables"] == []
    assert out["registered_missing_tables"] == []


def test_classify_tables_diffs_and_whitelist():
    out = crc.classify_tables(
        ["doc", "doc_version", "_snapshot_meta", "agent_job", "team_room"],
        ["mem.doc", "mem.todo"],
    )
    assert out["unregistered_tables"] == ["agent_job", "team_room"]
    assert out["registered_missing_tables"] == ["todo"]
    # 白名单表不进入未登记差集
    assert out["exempt_present"] == ["_snapshot_meta", "doc_version"]


def test_classify_tables_custom_exempt():
    out = crc.classify_tables(["a", "b"], ["a"], exempt={"b": "test"})
    assert out["unregistered_tables"] == []
    assert out["exempt_present"] == ["b"]


def test_doc_kinds_from_registry():
    keys = ["doc.log", "doc.rule", "doc.note", "extract.fact", "doc.", "DOC.DECISION"]
    assert crc.doc_kinds_from_registry(keys) == {"log", "rule", "note", "decision"}


def test_classify_doc_kinds_log_gap():
    out = crc.classify_doc_kinds(
        {"event": 10, "decision": 5, "log": 62},
        {"event", "decision"},
    )
    assert out["unregistered_doc_kinds"] == [{"kind": "log", "live_count": 62}]
    assert out["registered_without_docs"] == []
    assert out["live_kinds_count"] == 3
    assert out["registered_doc_kinds_count"] == 2


def test_classify_doc_kinds_registered_but_zero():
    out = crc.classify_doc_kinds({"event": 1}, {"event", "lesson"})
    assert out["unregistered_doc_kinds"] == []
    assert out["registered_without_docs"] == ["lesson"]


def test_build_report_pass():
    rows = [
        {"entity_key": "doc.event", "primary_table": "mem.doc"},
        {"entity_key": "doc.decision", "primary_table": "mem.doc"},
        {"entity_key": "todo", "primary_table": "mem.todo"},
    ]
    report = crc.build_report(
        ["doc", "todo", "doc_version"],
        rows,
        {"event": 3, "decision": 1},
    )
    assert report["ok"] is True
    text = crc.format_report(report)
    assert "PASS" in text
    assert "[1] 未登记表（0）" in text
    assert "[4] 已登记 doc.* 但线上 0 条（0）" in text


def test_build_report_fail_four_categories():
    rows = [
        {"entity_key": "doc.event", "primary_table": "mem.doc"},
        {"entity_key": "doc.lesson", "primary_table": "mem.doc"},
        {"entity_key": "ghost", "primary_table": "mem.ghost_table"},
    ]
    report = crc.build_report(
        ["doc", "agent_job"],
        rows,
        {"event": 3, "log": 62},
    )
    assert report["ok"] is False
    assert report["tables"]["unregistered_tables"] == ["agent_job"]
    assert report["tables"]["registered_missing_tables"] == ["ghost_table"]
    assert report["doc_kinds"]["unregistered_doc_kinds"] == [{"kind": "log", "live_count": 62}]
    assert report["doc_kinds"]["registered_without_docs"] == ["lesson"]
    text = crc.format_report(report)
    assert "FAIL" in text
    assert "mem.agent_job" in text
    assert "mem.ghost_table" in text
    assert "log（线上 62 条）" in text
    assert "doc.lesson" in text


def test_whitelist_matches_offline_inventory_script():
    inv = _load_inventory_module()
    assert crc.EXEMPT_TABLES == inv.EXEMPT_TABLES


# ---------- CLI（不连库） ----------

def test_cli_without_dsn_exits_2(monkeypatch, capsys):
    monkeypatch.delenv("MEM_DSN", raising=False)
    rc = crc.main([])
    err = capsys.readouterr().err
    assert rc == 2
    assert "MEM_DSN" in err


def test_cli_help_exits_0(capsys):
    assert crc.main(["--help"]) == 0
    out = capsys.readouterr().out
    assert "用法" in out


# ---------- 真库（可选；不可达时 skip） ----------

def test_live_consistency_skips_when_db_unavailable():
    import os

    dsn = os.environ.get("MEM_DSN")
    if not dsn:
        pytest.skip("未设置 MEM_DSN（线上 mem DB 直连当前 blocked，见 docs/superclean/01-inventory.md）")
    try:
        live_tables, registry_rows, doc_kind_counts = crc.fetch_live(dsn, timeout=3)
    except Exception as e:  # noqa: BLE001
        pytest.skip(f"MEM_DSN 已设置但连接 mem 失败，跳过真库校验: {type(e).__name__}: {e}")
    report = crc.build_report(live_tables, registry_rows, doc_kind_counts)
    # 真库结果只做结构断言；差集是否为空由 scripts/check_registry_consistency.py 输出决定
    assert "ok" in report and "tables" in report and "doc_kinds" in report
