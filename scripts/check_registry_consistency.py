#!/usr/bin/env python3
"""实体目录一致性校验（只读）：mem 物理表集合 ↔ mem.entity_registry，doc.kind ↔ doc.* 登记。

用法：
  set MEM_DSN=postgresql://<user>:<pass>@pg.k3s.lan:31025/mem
  python scripts/check_registry_consistency.py              # 从环境变量 MEM_DSN 取连接串
  python scripts/check_registry_consistency.py --dsn "$MEM_DSN" --json
  python scripts/check_registry_consistency.py --help

退出码：
  0 = 无差集（或只剩白名单内忽略项）
  1 = 发现差集（打印四类差集）
  2 = 未提供 DSN（打印用法）
  3 = 连接/查询失败（打印失败原文，不写库）

只读：仅 SELECT information_schema / mem.entity_registry / mem.doc，不写库、不改表。
"""
from __future__ import annotations

import argparse
import json
import os
import sys

# 白名单：这些 mem 表不要求登记为实体（理由必须写清；与 scripts/registry_inventory_offline.py 保持一致）
EXEMPT_TABLES = {
    "doc_version": "文档版本历史（mem.doc 的从表），无独立实体语义，12-04 快照起豁免登记",
    "_snapshot_meta": "2026-11-29 baseline 快照元数据表，非业务实体（registry 里另有同名实体行）",
    "entity_registry": "注册表自身，不登记自己",
}

USAGE = """\
用法: MEM_DSN=postgresql://<user>:<pass>@<host>:<port>/mem python scripts/check_registry_consistency.py
      python scripts/check_registry_consistency.py --dsn "postgresql://..." [--json]

环境变量:
  MEM_DSN   mem 库连接串（必填；未设置时退出码 2）
  MEM_CONNECT_TIMEOUT  连接超时秒数（默认 5）

输出四类差集:
  1. 未登记表（线上 mem schema 有、entity_registry.primary_table 无；已扣白名单）
  2. 登记但表不存在（entity_registry.primary_table 有、线上无）
  3. 未登记 doc.kind（mem.doc.kind 线上有、无 doc.<kind> 登记）
  4. 已登记 doc.* 但线上无该类 doc（登记了但 0 条）

白名单（不参与差集）:
  doc_version / _snapshot_meta / entity_registry（理由见脚本 EXEMPT_TABLES）
"""


def normalize_table(name: str | None) -> str | None:
    """把 'mem.foo' / 'foo' / 'MEM.FOO' 统一成 'foo'。"""
    if not name:
        return None
    n = str(name).strip().lower().strip('"')
    if n.startswith("mem."):
        n = n.split(".", 1)[1]
    return n.strip('"') or None


def classify_tables(live_tables, registry_tables, exempt=None) -> dict:
    """纯函数：表集合 ↔ registry.primary_table 两类差集（扣白名单）。"""
    exempt_set = {normalize_table(x) for x in (EXEMPT_TABLES if exempt is None else exempt)}
    live = {normalize_table(t) for t in live_tables} - {None}
    reg = {normalize_table(t) for t in registry_tables} - {None}
    live_biz = live - exempt_set
    reg_biz = reg - exempt_set
    return {
        "unregistered_tables": sorted(live_biz - reg_biz),
        "registered_missing_tables": sorted(reg_biz - live_biz),
        "exempt_present": sorted(live & exempt_set),
        "live_tables_count": len(live),
        "registry_tables_count": len(reg),
    }


def classify_doc_kinds(live_kind_counts: dict, registered_doc_kinds) -> dict:
    """纯函数：doc.kind 线上分布 ↔ doc.* 登记两类差集。"""
    registered = {str(k).strip().lower() for k in registered_doc_kinds if k}
    live = {str(k).strip().lower(): int(v) for k, v in (live_kind_counts or {}).items() if k}
    return {
        "unregistered_doc_kinds": [
            {"kind": k, "live_count": live[k]}
            for k in sorted(set(live) - registered)
        ],
        "registered_without_docs": sorted(registered - set(live)),
        "live_kinds_count": len(live),
        "registered_doc_kinds_count": len(registered),
    }


def doc_kinds_from_registry(entity_keys) -> set:
    """从 entity_key 列表里取 doc.* 的 kind 集合。"""
    out = set()
    for k in entity_keys or []:
        k = str(k).strip().lower()
        if k.startswith("doc.") and len(k) > 4:
            out.add(k[4:])
    return out


def build_report(live_tables, registry_rows, doc_kind_counts) -> dict:
    """汇总四类差集。registry_rows: [{entity_key, primary_table, ...}]。"""
    reg_tables = [r.get("primary_table") for r in registry_rows if r.get("primary_table")]
    doc_keys = [r.get("entity_key") for r in registry_rows]
    t = classify_tables(live_tables, reg_tables)
    d = classify_doc_kinds(doc_kind_counts, doc_kinds_from_registry(doc_keys))
    ok = not (
        t["unregistered_tables"]
        or t["registered_missing_tables"]
        or d["unregistered_doc_kinds"]
        or d["registered_without_docs"]
    )
    return {"ok": ok, "tables": t, "doc_kinds": d}


def format_report(report: dict) -> str:
    t, d = report["tables"], report["doc_kinds"]
    lines = []
    lines.append(f"一致性校验结果: {'PASS（无差集）' if report['ok'] else 'FAIL（发现差集）'}")
    lines.append(
        f"表: 线上 {t['live_tables_count']} 张 / registry 去重 {t['registry_tables_count']} 张"
        f" / 白名单忽略 {t['exempt_present']}"
    )
    lines.append(f"[1] 未登记表（{len(t['unregistered_tables'])}）:")
    for x in t["unregistered_tables"]:
        lines.append(f"    - mem.{x}")
    lines.append(f"[2] 登记但表不存在（{len(t['registered_missing_tables'])}）:")
    for x in t["registered_missing_tables"]:
        lines.append(f"    - mem.{x}")
    lines.append(
        f"doc.kind: 线上 {d['live_kinds_count']} 种 / 登记 doc.* {d['registered_doc_kinds_count']} 个"
    )
    lines.append(f"[3] 未登记 doc.kind（{len(d['unregistered_doc_kinds'])}）:")
    for x in d["unregistered_doc_kinds"]:
        lines.append(f"    - {x['kind']}（线上 {x['live_count']} 条）")
    lines.append(f"[4] 已登记 doc.* 但线上 0 条（{len(d['registered_without_docs'])}）:")
    for x in d["registered_without_docs"]:
        lines.append(f"    - doc.{x}")
    return "\n".join(lines)


def fetch_live(dsn: str, timeout: float = 5.0):
    """连 mem 库取只读快照：表集合 / registry 行 / doc.kind 分布。"""
    import psycopg

    with psycopg.connect(dsn, connect_timeout=int(max(1, timeout)), options="-c default_transaction_read_only=on") as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT table_name FROM information_schema.tables "
                "WHERE table_schema = 'mem' AND table_type = 'BASE TABLE' ORDER BY table_name"
            )
            live_tables = [r[0] for r in cur.fetchall()]

            cur.execute(
                "SELECT entity_key, primary_table, l1_category, l2_category, "
                "is_source_of_truth, status FROM mem.entity_registry ORDER BY entity_key"
            )
            cols = [c.name for c in cur.description]
            registry_rows = [dict(zip(cols, r)) for r in cur.fetchall()]

            cur.execute(
                "SELECT kind, count(*) FROM mem.doc WHERE kind IS NOT NULL GROUP BY kind"
            )
            doc_kind_counts = {r[0]: int(r[1]) for r in cur.fetchall()}

    return live_tables, registry_rows, doc_kind_counts


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(add_help=False)
    ap.add_argument("--dsn", default=None)
    ap.add_argument("--json", action="store_true")
    ap.add_argument("-h", "--help", action="store_true")
    args = ap.parse_args(argv)

    if args.help:
        print(USAGE)
        return 0
    dsn = args.dsn or os.environ.get("MEM_DSN")
    if not dsn:
        print(USAGE, file=sys.stderr)
        print("错误: 未设置 MEM_DSN 且未传 --dsn", file=sys.stderr)
        return 2

    timeout = float(os.environ.get("MEM_CONNECT_TIMEOUT", "5") or 5)
    try:
        live_tables, registry_rows, doc_kind_counts = fetch_live(dsn, timeout)
    except Exception as e:  # noqa: BLE001 - 需要打印失败原文
        print(f"连接/查询 mem 失败: {type(e).__name__}: {e}", file=sys.stderr)
        return 3

    report = build_report(live_tables, registry_rows, doc_kind_counts)
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(format_report(report))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
