#!/usr/bin/env python3
"""离线盘点：migrations/*.sql 里的 mem.* 表集合 vs mem.entity_registry 快照（2026-12-04）vs doc.kind。

不连数据库；线上实时数字需 DB 可连后跑 docs/superclean/01-live-queries.sql。

用法：
  python scripts/registry_inventory_offline.py            # 生成 docs/superclean/inventory-offline.json
  python scripts/registry_inventory_offline.py --print    # 同时打印摘要

数据来源：
  - entity_registry 快照：docs/superclean/snapshots/entity-registry-20261204/backfill.sql
    （原文件 D:\\temp\\ai\\dsh-zhishu-memory\\entity-registry-20261204\\backfill.sql，sha256 记录在输出 JSON）
  - 迁移里的表：migrations/*.sql 中 `create table [if not exists] mem.<name>`（去注释、去重）
  - doc.kind 线上分布：2026-12-23 通过 MCP 取得（硬编码在 LIVE_DOC_KIND，来源见文件内注释）
"""
from __future__ import annotations

import argparse
import glob
import hashlib
import json
import os
import re
import sys

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

DEFAULT_SNAPSHOT = os.path.join(
    REPO, "docs", "superclean", "snapshots", "entity-registry-20261204", "backfill.sql"
)
FALLBACK_SNAPSHOT = r"D:\temp\ai\dsh-zhishu-memory\entity-registry-20261204\backfill.sql"
OUT_JSON = os.path.join(REPO, "docs", "superclean", "inventory-offline.json")

# 2026-12-23 通过 zhishu-memory MCP 查 mem.doc 得到的线上 kind 分布（DB 直连当前不可用）。
# 来源：父卡 t-20261223-bbd3c2 background / 主智能体 2026-12-23 MCP 查询结果。
LIVE_DOC_KIND = {
    "event": 3379, "decision": 1176, "artifact": 908, "doc": 231, "note": 223,
    "rule": 183, "entity": 71, "skill": 69, "report": 69, "spec": 68,
    "log": 62, "postmortem": 60, "state": 55, "review": 36, "preset": 32,
    "fact": 13, "redline": 13, "design": 8, "idea": 7, "plan": 5,
    "accept": 2, "data": 1, "ctx-health": 1, "flow": 1, "handover": 1, "lesson": 1,
}
LIVE_DOC_TOTAL = 6675
LIVE_DOC_KIND_AS_OF = "2026-12-23 (MCP query, DB direct blocked)"

# 2026-12-04 registry 快照覆盖 65 张物理表（其中 doc_version 豁免登记）。
# 豁免/非实体表白名单（脚本校验时跳过；理由写进 docs/superclean/04-consistency.md）。
EXEMPT_TABLES = {
    "doc_version": "文档版本历史（mem.doc 的从表），无独立实体语义，12-04 快照起豁免登记",
    "_snapshot_meta": "2026-11-29 baseline 快照元数据表，非业务实体（registry 里另有同名实体行）",
    "entity_registry": "注册表自身，不登记自己",
}

CREATE_RE = re.compile(
    r"create\s+table\s+(?:if\s+not\s+exists\s+)?mem\.\"?([a-zA-Z_][a-zA-Z0-9_]*)\"?",
    re.I,
)
IDENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def strip_sql_comments(sql: str) -> str:
    """去掉 -- 行注释与 /* */ 块注释，保留换行以保持行号大致可用。"""
    sql = re.sub(r"/\*.*?\*/", lambda m: "\n" * m.group(0).count("\n"), sql, flags=re.S)
    sql = re.sub(r"--[^\n]*", "", sql)
    return sql


def scan_migrations(migrations_dir: str) -> dict:
    """返回 {table: [{file, line}]}，只认 mem.<name> 的 create table。"""
    found: dict[str, list[dict]] = {}
    for path in sorted(glob.glob(os.path.join(migrations_dir, "*.sql"))):
        raw = open(path, encoding="utf-8", errors="replace").read()
        clean = strip_sql_comments(raw)
        for m in CREATE_RE.finditer(clean):
            table = m.group(1).lower()
            line = clean[: m.start()].count("\n") + 1
            found.setdefault(table, []).append(
                {"file": os.path.basename(path), "line": line}
            )
    return found


def _split_tuples(values_sql: str) -> list[str]:
    """切出 VALUES 里的顶层 (...) 元组文本（处理单引号转义 '' 与嵌套括号）。"""
    tuples, depth, buf, in_str, i, n = [], 0, [], False, 0, len(values_sql)
    while i < n:
        ch = values_sql[i]
        if in_str:
            buf.append(ch)
            if ch == "'":
                if i + 1 < n and values_sql[i + 1] == "'":
                    buf.append("'")
                    i += 2
                    continue
                in_str = False
        else:
            if ch == "'":
                in_str = True
                buf.append(ch)
            elif ch == "(":
                depth += 1
                if depth == 1:
                    buf = []
                else:
                    buf.append(ch)
            elif ch == ")":
                depth -= 1
                if depth == 0:
                    tuples.append("".join(buf))
                else:
                    buf.append(ch)
            elif depth >= 1:
                buf.append(ch)
        i += 1
    return tuples


def _parse_fields(tuple_sql: str) -> list[str | None]:
    """解析单行 VALUES 元组：'str'（'' 转义）| NULL | 裸数字/布尔。"""
    fields, i, n = [], 0, len(tuple_sql)
    while i < n:
        while i < n and tuple_sql[i] in " \t\r\n,":
            i += 1
        if i >= n:
            break
        if tuple_sql[i] == "'":
            i += 1
            buf = []
            while i < n:
                if tuple_sql[i] == "'":
                    if i + 1 < n and tuple_sql[i + 1] == "'":
                        buf.append("'")
                        i += 2
                        continue
                    i += 1
                    break
                buf.append(tuple_sql[i])
                i += 1
            fields.append("".join(buf))
        else:
            j = i
            while j < n and tuple_sql[j] != ",":
                j += 1
            token = tuple_sql[i:j].strip()
            if token.upper() == "NULL":
                fields.append(None)
            elif token.lower() == "true":
                fields.append(True)
            elif token.lower() == "false":
                fields.append(False)
            else:
                try:
                    fields.append(int(token))
                except ValueError:
                    fields.append(token)
            i = j
    return fields


COLUMNS = [
    "id", "entity_key", "name_cn", "l1_category", "l2_category", "parent_key",
    "sort_order", "description", "primary_table", "primary_key_col",
    "lifecycle_cols", "relations", "is_source_of_truth", "retention",
    "owner_user", "status",
]


def parse_backfill(path: str) -> list[dict]:
    sql = open(path, encoding="utf-8", errors="replace").read()
    m = re.search(r"\bvalues\b(.*?)\bon\s+conflict\b", sql, re.I | re.S)
    if not m:
        raise SystemExit(f"backfill.sql 里找不到 VALUES ... ON CONFLICT 段: {path}")
    rows = []
    for tup in _split_tuples(m.group(1)):
        fields = _parse_fields(tup)
        if len(fields) != len(COLUMNS):
            raise SystemExit(f"列数不符({len(fields)} != {len(COLUMNS)}): {tup[:120]}")
        rows.append(dict(zip(COLUMNS, fields)))
    return rows


def doc_kind_of(entity: dict) -> str | None:
    """doc.* 实体的 kind 取自 entity_key 前缀 doc.<kind>。"""
    key = entity["entity_key"]
    return key.split(".", 1)[1] if key.startswith("doc.") else None


def primary_table_name(entity: dict) -> str | None:
    pt = entity.get("primary_table")
    if not pt:
        return None
    return pt.split(".", 1)[1] if pt.startswith("mem.") else pt


def build(snapshot: str, migrations_dir: str) -> dict:
    entities = parse_backfill(snapshot)
    mig = scan_migrations(migrations_dir)

    registry_tables = {}
    for e in entities:
        t = primary_table_name(e)
        if t:
            registry_tables.setdefault(t, []).append(e["entity_key"])

    mig_tables = set(mig) - set(EXEMPT_TABLES)
    reg_tables = set(registry_tables) - set(EXEMPT_TABLES)

    unregistered_tables = sorted(mig_tables - reg_tables)
    missing_tables = sorted(reg_tables - mig_tables)

    doc_entities = [e for e in entities if doc_kind_of(e)]
    registered_doc_kinds = {doc_kind_of(e): e for e in doc_entities}
    live_kinds = set(LIVE_DOC_KIND)
    unregistered_doc_kinds = sorted(live_kinds - set(registered_doc_kinds))
    registered_no_data_kinds = sorted(set(registered_doc_kinds) - live_kinds)

    l1 = {}
    for e in entities:
        l1.setdefault(e["l1_category"], []).append(e)

    sha = hashlib.sha256(open(snapshot, "rb").read()).hexdigest()

    return {
        "generated_by": "scripts/registry_inventory_offline.py",
        "note": "离线盘点：线上 12-04 registry 快照 + 12-23 MCP doc.kind 数字；DB 直连 blocked（旧密码认证失败），行数/实时表集合待 DB 可连后跑 docs/superclean/01-live-queries.sql 确认",
        "sources": {
            "registry_snapshot": {
                "path": os.path.relpath(snapshot, REPO).replace("\\", "/"),
                "sha256": sha,
                "rows": len(entities),
            },
            "migrations_dir": "migrations/*.sql",
            "doc_kind_live": {"as_of": LIVE_DOC_KIND_AS_OF, "total": LIVE_DOC_TOTAL},
        },
        "counts": {
            "registry_entities": len(entities),
            "registry_distinct_primary_tables": len(registry_tables),
            "migration_mem_tables_total": len(mig),
            "migration_mem_tables_after_exempt": len(mig_tables),
            "exempt_tables": EXEMPT_TABLES,
            "unregistered_tables": len(unregistered_tables),
            "registered_tables_missing_in_migrations": len(missing_tables),
            "doc_entities": len(doc_entities),
            "live_doc_kinds": len(live_kinds),
            "unregistered_doc_kinds": len(unregistered_doc_kinds),
            "registered_doc_kinds_without_live_data": len(registered_no_data_kinds),
        },
        "unregistered_tables": [
            {"table": t, "first_seen": mig[t][0], "all_migrations": mig[t]} for t in unregistered_tables
        ],
        "registered_tables_missing_in_migrations": missing_tables,
        "doc_kind_gap": {
            "live_total": LIVE_DOC_TOTAL,
            "live_distribution": dict(sorted(LIVE_DOC_KIND.items(), key=lambda kv: -kv[1])),
            "registered_doc_kinds": sorted(registered_doc_kinds),
            "unregistered_doc_kinds": [
                {"kind": k, "live_count": LIVE_DOC_KIND[k]} for k in unregistered_doc_kinds
            ],
            "registered_doc_kinds_without_live_data": registered_no_data_kinds,
        },
        "entities_by_l1": {
            cat: [
                {
                    "entity_key": e["entity_key"],
                    "name_cn": e["name_cn"],
                    "l2_category": e["l2_category"],
                    "primary_table": e["primary_table"],
                    "primary_key_col": e["primary_key_col"],
                    "is_source_of_truth": e["is_source_of_truth"],
                    "status": e["status"],
                }
                for e in sorted(items, key=lambda x: x["entity_key"])
            ]
            for cat, items in l1.items()
        },
        "all_migration_tables": {t: mig[t] for t in sorted(mig)},
        "registry_entities": entities,
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--backfill", default=None, help="entity_registry 回填 SQL 快照路径")
    ap.add_argument("--migrations", default=os.path.join(REPO, "migrations"))
    ap.add_argument("--out", default=OUT_JSON)
    ap.add_argument("--print", action="store_true")
    args = ap.parse_args()

    snapshot = args.backfill
    if not snapshot:
        snapshot = DEFAULT_SNAPSHOT if os.path.exists(DEFAULT_SNAPSHOT) else FALLBACK_SNAPSHOT
    if not os.path.exists(snapshot):
        print(f"找不到 backfill.sql 快照: {snapshot}", file=sys.stderr)
        return 2

    data = build(snapshot, args.migrations)
    os.makedirs(os.path.dirname(args.out), exist_ok=True)
    with open(args.out, "w", encoding="utf-8", newline="\n") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.write("\n")

    if args.print:
        c = data["counts"]
        print(json.dumps(c, ensure_ascii=False, indent=2))
        print("未登记表:", [x["table"] for x in data["unregistered_tables"]])
        print("未登记 doc.kind:", data["doc_kind_gap"]["unregistered_doc_kinds"])
        print("登记但无线上数据的 doc.kind:", data["doc_kind_gap"]["registered_doc_kinds_without_live_data"])
    print(f"wrote {os.path.relpath(args.out, REPO)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
