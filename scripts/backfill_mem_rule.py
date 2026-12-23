#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Backfill mem.rule from mem.doc(kind in rule/redline) — card t-20261223-333379.

Usage:
  set MEM_DSN=postgresql://...        (or --dsn)
  python scripts/backfill_mem_rule.py            # dry-run (default)
  python scripts/backfill_mem_rule.py --apply    # write mem.rule

Rules:
- source of truth for rule body = mem.doc.path/kind/title/body + suffix [rule]/[redline]
- skip docs present in mem.supersede.superseded_id (14 known)
- parse suffix tokens: priority, pin, mandatory, project, topics (comma), review_on
- no-suffix docs (5 known): defaults priority=50, pinned=False, approved=True, needs_review=True
- upsert by path; never deletes mem.doc; existing mem.rule rows with other kinds (decision/postmortem) kept
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from typing import Any

MARKER_RE = re.compile(r"\[(rule|redline)\]\s*(.*)$", re.S)
KV_RE = re.compile(r"(priority|pin|mandatory|project|topics|review_on|source|by|scope)=([^\s]+)")


def _bool(v: str) -> bool:
    return str(v).strip().lower() in ("1", "true", "yes", "y")


def parse_doc(body: str, kind: str) -> dict[str, Any]:
    body = body or ""
    out: dict[str, Any] = {
        "priority": 50, "pinned": False, "mandatory": False, "project": "",
        "topics": [], "review_on": None, "parsed": False, "summary": body.strip()[:1200],
        "needs_review": False,
    }
    m = None
    for mm in MARKER_RE.finditer(body):
        if mm.group(1) in ("rule", "redline"):
            m = mm
    if m:
        out["parsed"] = True
        suf = m.group(2).strip()
        kv = dict(KV_RE.findall(suf))
        if "priority" in kv:
            try:
                out["priority"] = max(1, min(100, int(kv["priority"])))
            except ValueError:
                pass
        if "pin" in kv:
            out["pinned"] = _bool(kv["pin"])
        if "mandatory" in kv:
            out["mandatory"] = _bool(kv["mandatory"])
        if "project" in kv:
            out["project"] = kv["project"][:80]
        if "topics" in kv:
            out["topics"] = [t.strip() for t in kv["topics"].split(",") if t.strip()][:12]
        if "review_on" in kv:
            out["review_on"] = kv["review_on"]
        summary = body[:m.start()].strip()
        out["summary"] = summary[:1200] if summary else out["summary"]
    else:
        out["needs_review"] = True
    if not out["review_on"]:
        rm = re.search(r"review_on=(\d{4}-\d{2}-\d{2})", body)
        if rm:
            out["review_on"] = rm.group(1)
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dsn", default=os.environ.get("MEM_DSN") or os.environ.get("MEM_PG_DSN") or "")
    ap.add_argument("--apply", action="store_true", help="write to mem.rule (default dry-run)")
    ap.add_argument("--json", action="store_true", help="print JSON report")
    args = ap.parse_args()
    if not args.dsn:
        print("MEM_DSN required (env or --dsn)", file=sys.stderr)
        return 2
    try:
        import psycopg
    except Exception as exc:  # pragma: no cover
        print("psycopg missing:", exc, file=sys.stderr)
        return 2

    report: dict[str, Any] = {"dry_run": not args.apply, "docs": 0, "parsed": 0, "nosuffix": 0,
                              "superseded": 0, "pending": [], "applied": 0, "errors": []}
    with psycopg.connect(args.dsn, connect_timeout=10) as conn:
        with conn.cursor() as cur:
            cur.execute("select path, kind, title, body, user_id from mem.doc where kind in ('rule','redline') order by updated_at desc")
            docs = cur.fetchall()
            cur.execute("select superseded_id from mem.supersede")
            superseded = {r[0] for r in cur.fetchall()}
            report["docs"] = len(docs)
            cur.execute("select count(*) from mem.rule")
            report["rule_rows_before"] = cur.fetchone()[0]
            rows = []
            for path, kind, title, body, uid in docs:
                if path in superseded:
                    report["superseded"] += 1
                    continue
                p = parse_doc(body, kind)
                if p["parsed"]:
                    report["parsed"] += 1
                else:
                    report["nosuffix"] += 1
                rows.append((path, uid or "owner", kind, title or "", p, body))
            report["pending"] = len(rows)
            if args.apply:
                sql = """
                insert into mem.rule (path, user_id, kind, title, summary, priority, pinned, mandatory, project, topics,
                                      approved, source, anchor, by, agent_id, deleted, superseded_by,
                                      scope, applies_to, review_on, version, supersedes, created_at, updated_at)
                values (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb,true,'backfill:mem.doc',%s,'backfill','',false,'',
                        %s,%s::jsonb,%s,1,'',now(),now())
                on conflict (path) do update set
                  user_id=excluded.user_id, kind=excluded.kind, title=excluded.title, summary=excluded.summary,
                  priority=excluded.priority, pinned=excluded.pinned, mandatory=excluded.mandatory,
                  project=excluded.project, topics=excluded.topics, approved=excluded.approved,
                  source=excluded.source, anchor=excluded.anchor, by=excluded.by, deleted=false,
                  scope=excluded.scope, applies_to=excluded.applies_to, review_on=excluded.review_on,
                  updated_at=now()
                """
                for path, uid, kind, title, p, body in rows:
                    scope = "project" if p["project"] else "global"
                    applies_to = {"projects": [p["project"]]} if p["project"] else {}
                    review_on = p["review_on"] or None
                    try:
                        cur.execute(sql, (path, uid, kind, title, p["summary"], p["priority"], p["pinned"],
                                          p["mandatory"], p["project"], json.dumps(p["topics"], ensure_ascii=False),
                                          f"mem.doc:{path}", scope, json.dumps(applies_to, ensure_ascii=False),
                                          review_on))
                        report["applied"] += 1
                    except Exception as exc:  # collect and continue
                        report["errors"].append({"path": path, "error": str(exc)[:160]})
                conn.commit()
            cur.execute("select count(*), count(*) filter (where approved and not deleted) from mem.rule")
            total, active = cur.fetchone()
            report["rule_rows_after"] = total
            report["active_after"] = active
            cur.execute("select kind, count(*) from mem.rule group by 1 order by 2 desc")
            report["by_kind"] = dict(cur.fetchall())
            cur.execute("select count(*) from mem.rule where source='backfill:mem.doc'")
            report["backfilled"] = cur.fetchone()[0]
            cur.execute("select count(*) from mem.rule where applies_to <> '{}'::jsonb")
            report["applies_to_set"] = cur.fetchone()[0]
            cur.execute("select count(*) from mem.rule where review_on is not null")
            report["review_on_set"] = cur.fetchone()[0]
    if args.json:
        print(json.dumps(report, ensure_ascii=False))
    else:
        print("backfill report:", json.dumps({k: v for k, v in report.items() if k != "pending"}, ensure_ascii=False))
        print("pending rows:", report["pending"], "errors:", len(report["errors"]))
        if report["errors"]:
            print("first errors:", report["errors"][:3])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
