# -*- coding: utf-8 -*-
"""任务卡 brief 模板校验器（只读校验；--write-report 才写报告）。

用法（容器内 PYTHONPATH=/app）：
  python tools/task_card_validate.py --check t-20261203-e97a5c
  python tools/task_card_validate.py --coverage [--write-report]
规范：v1 = docs/task-card-template-v1.md（11+1 键）；v2 = docs/task-card-template-v2.md
（v1 全部 + entity_target / precheck_flow / lifecycle，B3 / t-20261217-7d8109）。

v2 判定：brief.template_version == 'v2'。未声明的卡按 v1 校验（历史兼容，不追责），
但在 --check 输出里给 upgrade_hint。
"""
import argparse
import datetime
import json

from app.collab import _exec as run, entity_targets_valid
from app.console import _rows

REQUIRED = [
    "role_prerequisite", "background", "goal", "steps", "clues", "constraints",
    "acceptance", "deliverables", "writeback", "reply_format", "handoff_script",
    # t-20261203-c11b38：验证工具必填（浏览器验收必须写 ego-browser + 凭据获取路径）
    "verify_tool",
]
V2_EXTRA = ["entity_target", "precheck_flow", "lifecycle"]


def card_rows(where=""):
    return _rows(
        "select id,state,ai_id,brief,created_at from mem.collab_task "
        "where brief is not null " + where + " order by id"
    )


def _flow_ids() -> set:
    try:
        return {str(r["id"]) for r in _rows("select id from mem.flow_process")}
    except Exception:  # noqa: BLE001
        return set()


def check_one(brief):
    """返回 issues 列表。自动识别 v1/v2；v2 额外校验实体登记与流程引用。"""
    issues = []
    version = str(brief.get("template_version") or "v1").lower()
    required = REQUIRED + (V2_EXTRA if version == "v2" else [])
    for k in required:
        if k not in brief or brief[k] in (None, "", [], {}):
            issues.append("missing:" + k)
    hs = str(brief.get("handoff_script") or "")
    if "handoff_script" in brief and len(hs) < 400:
        issues.append("weak:handoff_script_len=%d(<400)" % len(hs))
    steps = brief.get("steps") or []
    if steps and not any(("claim" in str(s).lower()) or ("认领" in str(s)) for s in steps[:1]):
        issues.append("weak:steps[0]_no_claim")
    acc = " ".join(str(a) for a in (brief.get("acceptance") or []))
    if acc and ("验收" not in acc):
        issues.append("weak:acceptance_no_reviewer")
    if version != "v2":
        if str(brief.get("template_version") or "").strip():
            issues.append("unknown_template_version:" + version)
        return issues
    # ---- v2 追加校验 ----
    ok, bad = entity_targets_valid(brief.get("entity_target"))
    if bad:
        issues.append("v2_entity_target_unregistered:" + ",".join(bad[:5]))
    pf = str(brief.get("precheck_flow") or "").strip()
    if pf.startswith("flow:"):
        if pf not in _flow_ids():
            issues.append("v2_precheck_flow_missing:" + pf)
    lc = str(brief.get("lifecycle") or "").strip().lower()
    if lc not in ("transient", "persistent"):
        issues.append("v2_lifecycle_bad:" + (lc or "(空)"))
    return issues


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--check")
    ap.add_argument("--coverage", action="store_true")
    ap.add_argument("--write-report", action="store_true")
    args = ap.parse_args()

    if args.check:
        row = _rows("select id,state,ai_id,brief,created_at from mem.collab_task where id=%s",
                    (args.check,))
        if not row:
            print("NO CARD:", args.check)
            return
        r = row[0]
        b = r["brief"] or {}
        issues = check_one(b)
        ver = str(b.get("template_version") or "v1").lower()
        print(json.dumps({"id": r["id"], "state": r["state"], "version": ver,
                          "issues": issues, "keys": sorted(b.keys()),
                          "upgrade_hint": "" if ver == "v2" else "可升级 v2（补 entity_target/precheck_flow/lifecycle）"},
                         ensure_ascii=False, indent=1))
        return

    rows = card_rows()
    total = len(rows)
    bad = []
    cov = {k: 0 for k in REQUIRED}
    cov_v2 = {k: 0 for k in V2_EXTRA}
    n_v2 = 0
    for r in rows:
        b = r["brief"] or {}
        if str(b.get("template_version") or "").lower() == "v2":
            n_v2 += 1
        for k in REQUIRED:
            if k in b and b[k] not in (None, "", [], {}):
                cov[k] += 1
        for k in V2_EXTRA:
            if k in b and b[k] not in (None, "", [], {}):
                cov_v2[k] += 1
        iss = check_one(b)
        if iss:
            bad.append({"id": r["id"], "state": r["state"],
                        "version": str(b.get("template_version") or "v1").lower(),
                        "issues": iss})
    print("total=%d unqualified=%d v2_cards=%d" % (total, len(bad), n_v2))
    print("coverage(v1):", json.dumps({k: "%d/%d" % (v, total) for k, v in cov.items()}, ensure_ascii=False))
    print("coverage(v2 extra):", json.dumps({k: "%d/%d" % (v, n_v2 or 1) for k, v in cov_v2.items()}, ensure_ascii=False))
    for x in bad[:40]:
        print(" ", x["id"], x["state"], x["version"], ";".join(x["issues"]))

    if args.write_report:
        body = "# 任务卡模板覆盖率报告（含 v2）\n\n生成时间：%s\n\n总卡数 %d，不合格 %d，v2 卡 %d。\n\n" % (
            datetime.date.today().isoformat(), total, len(bad), n_v2)
        body += "## v1 必填键覆盖\n\n" + "\n".join(
            "- `%s`: %d/%d" % (k, v, total) for k, v in cov.items()) + "\n\n"
        body += "## v2 新增键覆盖（分母=v2 卡数）\n\n" + "\n".join(
            "- `%s`: %d/%d" % (k, v, n_v2 or 1) for k, v in cov_v2.items()) + "\n\n## 不合格清单\n\n"
        body += "\n".join("- `%s` (%s/%s) %s" % (x["id"], x["state"], x["version"], ";".join(x["issues"])) for x in bad) + "\n"
        path = "review/task-card-coverage-%s.md" % datetime.date.today().isoformat()
        import hashlib
        digest = hashlib.sha256(body.encode("utf-8")).hexdigest()
        run("""insert into mem.doc(path,kind,title,body,hash,user_id,visibility,updated_at)
               values(%s,'review','任务卡模板覆盖率报告（含 v2）',%s,%s,'owner','personal',now())
               on conflict (path) do update set body=excluded.body,hash=excluded.hash,updated_at=now()""",
            (path, body, digest))
        print("report saved:", path)


if __name__ == "__main__":
    main()
