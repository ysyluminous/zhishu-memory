# -*- coding: utf-8 -*-
"""pending 存量对账（2027-01-01 pending 治理 P3-j）。

背景：pending/ 里的存量既不会被 nightly 消费（run_review 只出建议），人工审核也追不上新增，
门本身又拦不住东西（92% 的存量通不过「无出处/kind/冲突」三项检查才奇怪——实际上绝大多数
正文是真实结论）。本工具把 review() 的**同一份判据**（service._pending_problems）批量跑一遍：
  - 干净（三项全过）→ 调 service.review(..., "pass", actor="ai") 转进正式区；
  - 不干净 → 留在 pending/，等人工处理，并统计问题分布。

安全设计：
  - 默认 dry-run，只统计不动数据；
  - --apply 必须同时给 --yes 才会真改；
  - 改动前先把 mem.doc / mem.edge 里相关行备份到 mem.bak_pending_*_<时间戳> 表，
    回滚办法见输出 JSON 里的 rollback_sql；
  - 逐条走 service.review()，因此边缘/事项/规则/Observation 跟随逻辑与普通审核完全一致。

用法（在 mem pod 内，或任何能拿到 MEM_DSN 的地方）：
    python tools/reconcile_pending.py                 # dry-run
    python tools/reconcile_pending.py --apply --yes    # 真改（先备份）
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app import service  # noqa: E402
from app.config import DEFAULT_USER  # noqa: E402


def _q(name: str) -> str:
    """标识符引用：stamp 里带连字符，不加引号会被当成减法表达式。"""
    return '"' + name.replace('"', '""') + '"'


def _backup(cur, user_id: str, stamp: str) -> dict[str, str]:
    """把待审相关行备份成表，返回表名与回滚 SQL。"""
    doc_tbl = f"mem.bak_pending_doc_{stamp}"
    edge_tbl = f"mem.bak_pending_edge_{stamp}"
    cur.execute(f"drop table if exists {_q(doc_tbl)}")
    cur.execute(f"drop table if exists {_q(edge_tbl)}")
    cur.execute(
        f"create table {_q(doc_tbl)} as select * from mem.doc "
        f"where user_id=%(uid)s and path like '%%/pending/%%'",
        {"uid": user_id},
    )
    cur.execute(
        f"create table {_q(edge_tbl)} as select * from mem.edge "
        f"where user_id=%(uid)s and src like '%%/pending/%%'",
        {"uid": user_id},
    )
    return {
        "doc_table": doc_tbl,
        "edge_table": edge_tbl,
        "rollback_sql": (
            f"-- 回滚：把路径改回去（两张表都存了改前状态）\n"
            f"update mem.doc d set path=b.path, kind=b.kind, title=b.title, body=b.body, "
            f"hash=b.hash, updated_at=b.updated_at from {_q(doc_tbl)} b "
            f"where d.user_id=b.user_id and d.path = replace(b.path, '/pending/', '/');\n"
            f"update mem.edge e set src=b.src from {_q(edge_tbl)} b "
            f"where e.user_id=b.user_id and e.src = replace(b.src, '/pending/', '/');\n"
            f"-- 注意：review 通过时若发生过 supersede 登记/rules.approve，回滚需另行清理。"
        ),
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="pending 存量对账（dry-run 默认）")
    ap.add_argument("--apply", action="store_true", help="真正执行转区（须配 --yes）")
    ap.add_argument("--yes", action="store_true", help="确认执行 --apply")
    ap.add_argument("--user", default=DEFAULT_USER, help=f"用户 id（默认 {DEFAULT_USER}）")
    ap.add_argument("--limit", type=int, default=0, help="最多处理多少条（调试用，0=全部）")
    args = ap.parse_args()

    apply_mode = bool(args.apply and args.yes)
    if args.apply and not args.yes:
        print(json.dumps({"ok": False, "error": "--apply 需要同时给 --yes 才会执行"},
                         ensure_ascii=False))
        return 2

    started = datetime.now(timezone.utc).isoformat()
    with service._conn(service.MEM_DSN) as c:
        with c.cursor() as cur:
            cur.execute(
                "select path, kind, title, body from mem.doc "
                "where user_id=%s and path like '%%/pending/%%' order by updated_at",
                (args.user,),
            )
            rows = cur.fetchall()

    total = len(rows)
    targets = rows[: args.limit] if args.limit > 0 else rows
    by_kind: Counter[str] = Counter()
    problem_counts: Counter[str] = Counter()
    passed: list[str] = []
    kept: list[dict] = []

    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    backup: dict[str, str] = {}
    if apply_mode:
        with service._conn(service.MEM_DSN) as c:
            with c.cursor() as cur:
                backup = _backup(cur, args.user, stamp)
            c.commit()

    for path, kind, title, body in targets:
        by_kind[kind or ""] += 1
        with service._conn(service.MEM_DSN) as c:
            with c.cursor() as cur:
                problems, _info = service._pending_problems(
                    cur, args.user, path, kind, body or "", title or "")
        if problems:
            for p in problems:
                key = ("kind" if p.startswith("kind") else
                       "source" if "出处" in p else
                       "conflict" if "方向相反" in p else "other")
                problem_counts[key] += 1
            kept.append({"id": path, "kind": kind, "title": (title or "")[:80],
                         "problems": problems})
            continue
        if not apply_mode:
            passed.append(path)
            continue
        try:
            rev = service.review(args.user, path, "pass",
                                 reason=(f"bulk reconcile {stamp}：三项检查全过"
                                         f"（存量对账，非人工逐条确认）"),
                                 actor="ai")
            if rev.get("ok") and rev.get("decision") == "pass":
                passed.append(rev.get("id") or path)
            else:
                kept.append({"id": path, "kind": kind, "title": (title or "")[:80],
                             "problems": [f"review 未通过：{rev.get('decision')}"]})
        except Exception as exc:  # noqa: BLE001
            kept.append({"id": path, "kind": kind, "title": (title or "")[:80],
                         "problems": [f"{type(exc).__name__}: {exc}"]})

    out = {
        "ok": True,
        "mode": "apply" if apply_mode else "dry-run",
        "user": args.user,
        "started_at": started,
        "finished_at": datetime.now(timezone.utc).isoformat(),
        "pending_total": total,
        "examined": len(targets),
        "clean": len(passed),
        "dirty": len(kept),
        "by_kind": dict(by_kind.most_common()),
        "problem_counts": dict(problem_counts.most_common()),
        "backup": backup,
        "kept_sample": kept[:20],
        "kept_all_count": len(kept),
    }
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
