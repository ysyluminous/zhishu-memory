#!/usr/bin/env python3
"""W2 + R4 全流程回归（t-20261218-01d6b2 runtime 统一）。

覆盖验收 a/b/c/d 的服务端面：
  S1 allow：enqueue → lease → approve(allow) → start/finish → run done；timeline 有 event/step
  S2 deny ：approve(deny) → step/run failed、error=[approval:deny]、审计落库(run_id,seq)、重复 approve 幂等回放
  S3 require：approve(require) → run blocked、step 保持 pending、五段式卡、审计+事件；
       答 B 保持 blocked 且 force resolve 后 approve 仍 require（无 grant）；
       答 A → queued → 再 approve 命中 grant=allow → 续跑完成（grant 消费、run done）

用法：
  python tools/wintool_runtime_regress.py --base http://mem.k3s.lan --key <x-api-key> [--session-id SID]
  python tools/wintool_runtime_regress.py --purge-sql     # 只打印测试数据清理 SQL

约定：测试 run 标题前缀 [regress-01d6b2]；结束时按需执行 --purge-sql 输出的语句清理。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request

PREFIX = "/api/wintool/v1"
TITLE = "[regress-01d6b2]"
FAILS: list[str] = []
PASSES = 0


def _opener() -> urllib.request.OpenerDirector:
    # 本机 .lan 会走代理导致假超时，显式禁用代理。
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def call(base: str, key: str, method: str, path: str, body: dict | None = None,
         timeout: int = 20) -> dict:
    url = f"{base}{PREFIX}{path}"
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("x-api-key", key)
    req.add_header("x-client", "regress-01d6b2")
    if data:
        req.add_header("content-type", "application/json")
    try:
        with _opener().open(req, timeout=timeout) as r:
            txt = r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        txt = e.read().decode("utf-8", "replace") if hasattr(e, "read") else str(e)
    except Exception as e:  # noqa: BLE001
        raise SystemExit(f"请求失败 {method} {path}: {type(e).__name__} {e}")
    try:
        return json.loads(txt)
    except Exception:  # noqa: BLE001
        raise SystemExit(f"响应非 JSON {method} {path}: {txt[:300]}")


def check(cond: bool, msg: str) -> None:
    global PASSES
    if cond:
        PASSES += 1
        print(f"  ok   {msg}")
    else:
        FAILS.append(msg)
        print(f"  FAIL {msg}")


def pick_session(base: str, key: str, sid: str) -> str:
    if sid:
        return sid
    res = call(base, key, "GET", "/runs?limit=5")
    for r in (res.get("runs") or []):
        if r.get("session_id"):
            return str(r["session_id"])
    raise SystemExit("找不到可用会话：请用 --session-id 指定（需已绑定智能体的会话）")


def mk_run(base: str, key: str, sid: str, steps: list[dict]) -> dict:
    res = call(base, key, "POST", "/run/enqueue", {
        "session_id": sid, "title": f"{TITLE} {steps[0].get('label', 'run')}",
        "source": "wintool", "steps": steps})
    if not res.get("ok"):
        raise SystemExit(f"enqueue 失败：{res}")
    return res["run"]


def get_run(base: str, key: str, rid: str) -> dict:
    return (call(base, key, "GET", f"/run/get?id={rid}").get("run") or {})


def get_steps(base: str, key: str, rid: str) -> list[dict]:
    return (call(base, key, "GET", f"/run/steps?run_id={rid}").get("steps") or [])


def timeline(base: str, key: str, rid: str) -> dict:
    return call(base, key, "GET", f"/run/timeline?run_id={rid}")


def s1_allow(base: str, key: str, sid: str) -> None:
    print("[S1] allow：正常两步跑通")
    run = mk_run(base, key, sid, [
        {"kind": "plan", "label": "s1-plan"},
        {"kind": "emit", "label": "s1-emit"},
    ])
    rid = run["id"]
    lease = call(base, key, "POST", "/run/lease", {"id": rid})
    check(lease.get("ok"), "lease 成功 queued→running")
    for seq in (1, 2):
        ap = call(base, key, "POST", "/run/approve", {"id": rid, "seq": seq})
        check(ap.get("verdict") == "allow" and ap.get("ok"), f"step{seq} approve=allow")
        st = call(base, key, "POST", "/run/step-start", {"id": rid, "seq": seq})
        check(st.get("ok"), f"step{seq} step-start ok")
        fin = call(base, key, "POST", "/run/step-finish",
                   {"id": rid, "seq": seq, "ok": True, "result": {"v": seq}})
        check(fin.get("ok"), f"step{seq} step-finish 受理")
    r = get_run(base, key, rid)
    check(r.get("status") == "done", f"run 完成（status={r.get('status')}）")
    tl = timeline(base, key, rid)
    kinds = {it["kind"] for it in tl.get("items", [])}
    check(tl.get("ok") and {"step", "event"} <= kinds, f"timeline 含 step/event（{kinds}）")


def s2_deny(base: str, key: str, sid: str) -> None:
    print("[S2] deny：危险动作拦截 + 审计 + 幂等")
    run = mk_run(base, key, sid, [
        {"kind": "tool", "label": "s2-danger",
         "payload": {"tool": "shell", "params": {"command": "docker restart pg"}}},
    ])
    rid = run["id"]
    call(base, key, "POST", "/run/lease", {"id": rid})
    ap = call(base, key, "POST", "/run/approve", {"id": rid, "seq": 1})
    check(ap.get("verdict") == "deny" and not ap.get("ok"), "approve=deny")
    check(bool(ap.get("audit_id")), "返回 audit_id")
    r = get_run(base, key, rid)
    check(r.get("status") == "failed", f"run 置 failed（{r.get('status')}）")
    st = get_steps(base, key, rid)[0]
    check(st["status"] == "failed" and "[approval:deny]" in (st.get("error") or ""),
          f"step 置 failed 且 error=[approval:deny]（{st['status']}）")
    ap2 = call(base, key, "POST", "/run/approve", {"id": rid, "seq": 1})
    check(bool(ap2.get("deduped")) and ap2.get("verdict") == "deny", "重复 approve 幂等回放（deduped）")
    tl = timeline(base, key, rid)
    audits = [it for it in tl.get("items", []) if it["kind"] == "audit"]
    check(len(audits) == 1 and audits[0]["title"].endswith("deny"),
          f"timeline 恰有 1 条 deny 审计（{len(audits)}）")
    check(bool(audits[0]["detail"].get("reason")), "审计带 reason")


def s3_require(base: str, key: str, sid: str) -> None:
    print("[S3] require：建卡 → 答 B 保持 blocked → 答 A 续跑（grant 消费）")
    run = mk_run(base, key, sid, [
        {"kind": "tool", "label": "s3-write-extract",
         "payload": {"tool": "write_extract", "params": {"path": "/etc/hosts"}}},
    ])
    rid = run["id"]
    call(base, key, "POST", "/run/lease", {"id": rid})
    ap = call(base, key, "POST", "/run/approve", {"id": rid, "seq": 1})
    check(ap.get("verdict") == "require_approval" and not ap.get("ok"), "approve=require_approval")
    ask_id = str(ap.get("ask_id") or "")
    check(bool(ask_id), "返回 ask_id")
    r = get_run(base, key, rid)
    check(r.get("status") == "blocked", f"run 置 blocked（{r.get('status')}）")
    st = get_steps(base, key, rid)[0]
    check(st["status"] == "pending", f"step 保持 pending（未启动）（{st['status']}）")
    asks = call(base, key, "GET", "/asks?state=pending&limit=50").get("asks") or []
    card = next((a for a in asks if str(a.get("id")) == ask_id
                 or str(a.get("source")) == "wintool-approve"), None)
    check(card is not None, "待拍板区可见该五段式问卡")
    if card:
        check(len(card.get("options") or []) >= 2, "问卡含 A/B 两选项")
    ap2 = call(base, key, "POST", "/run/approve", {"id": rid, "seq": 1})
    check(bool(ap2.get("deduped")), "blocked 期间重复 approve 回放（不重建卡）")

    # 答 B：run 仍 blocked，且不会产生 grant（force resolve 后再 approve 仍 require）
    ans_b = call(base, key, "POST", "/ask-answer", {"id": ask_id, "answer_key": "B", "note": "regress-B"})
    check(ans_b.get("ok"), "作答 B 受理")
    check(get_run(base, key, rid).get("status") == "blocked", "答 B 后 run 保持 blocked")
    res = call(base, key, "POST", "/run/resolve", {"id": rid, "force": True, "note": "regress-force"})
    check(res.get("ok"), "force resolve 应急解除")
    call(base, key, "POST", "/run/lease", {"id": rid})
    ap_b = call(base, key, "POST", "/run/approve", {"id": rid, "seq": 1})
    check(ap_b.get("verdict") == "require_approval" and not ap_b.get("granted"),
          "答 B 后无 grant：仍 require（不放行）")

    # 答 A（对第二次 require 建的卡）：auto_unblock → queued → 再 approve 命中 grant
    asks2 = call(base, key, "GET", "/asks?state=pending&limit=50").get("asks") or []
    card2 = next((a for a in asks2 if a.get("source") == "wintool-approve"
                  and str(a.get("anchor")) == rid), None)
    check(card2 is not None, "第二次 require 的问卡存在")
    if card2:
        ans_a = call(base, key, "POST", "/ask-answer",
                     {"id": str(card2["id"]), "answer_key": "A", "note": "regress-A"})
        check(ans_a.get("ok"), "作答 A 受理")
        ub = ans_a.get("unblocked") or []
        check(any(str(u.get("run_id")) == rid for u in ub), "答 A 触发 auto_unblock")
    check(get_run(base, key, rid).get("status") == "queued", "答 A 后 run=queued")
    call(base, key, "POST", "/run/lease", {"id": rid})
    ap_a = call(base, key, "POST", "/run/approve", {"id": rid, "seq": 1})
    check(ap_a.get("ok") and ap_a.get("verdict") == "allow" and ap_a.get("granted"),
          "grant 命中：approve=allow(granted)")
    st_a = call(base, key, "POST", "/run/step-start", {"id": rid, "seq": 1})
    check(st_a.get("ok"), "放行后 step-start 成功")
    call(base, key, "POST", "/run/step-finish", {"id": rid, "seq": 1, "ok": True, "result": {}})
    check(get_run(base, key, rid).get("status") == "done", "答 A 续跑后 run=done")
    tl = timeline(base, key, rid)
    kinds = [it["kind"] for it in tl.get("items", [])]
    check("audit" in kinds and "ask" in kinds and "event" in kinds,
          f"timeline 串起 audit/ask/event（{kinds}）")


def purge_sql() -> str:
    like = f"'{TITLE}%'"
    return f"""-- 在 pod 内 psql 执行（MEM_DSN 或 kubectl exec）：
delete from mem.ask where anchor in (select id from mem.agent_run where title like {like});
delete from mem.collab_event where task_id in (select id from mem.agent_run where title like {like});
delete from mem.run_approve_grant where run_id in (select id from mem.agent_run where title like {like});
delete from mem.approval_audit where run_id in (select id from mem.agent_run where title like {like});
delete from mem.agent_run_step where run_id in (select id from mem.agent_run where title like {like});
delete from mem.agent_run where title like {like};
"""


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default=os.environ.get("MEM_BASE", "http://mem.k3s.lan"))
    ap.add_argument("--key", default=os.environ.get("MEM_API_KEY", ""))
    ap.add_argument("--session-id", default="")
    ap.add_argument("--purge-sql", action="store_true", help="只打印清理 SQL")
    args = ap.parse_args()
    if args.purge_sql:
        print(purge_sql())
        return 0
    if not args.key:
        print("缺少 --key（或环境变量 MEM_API_KEY）", file=sys.stderr)
        return 2
    sid = pick_session(args.base, args.key, args.session_id)
    print(f"base={args.base} session={sid}")
    s1_allow(args.base, args.key, sid)
    s2_deny(args.base, args.key, sid)
    s3_require(args.base, args.key, sid)
    print(f"\nPASS={PASSES} FAIL={len(FAILS)}")
    for f in FAILS:
        print(f"  FAILED: {f}")
    if not FAILS:
        print("\n清理（pod 内 psql）：\n" + purge_sql())
    return 0 if not FAILS else 1


if __name__ == "__main__":
    sys.exit(main())
