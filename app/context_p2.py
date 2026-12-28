"""上下文归一 P2：碎片整理/审计（体检基线、整理计划、软归档/升降级、审计报告）。

口径（卡 t-20261226-2153cb，父卡 t-20261226-7a0b91）：
  * 只做「软」变更：status 在 candidate/active/pinned/stale/archived/rejected 间迁移；
    永不硬删原始轨迹/块；所有改动走 mem.ctx_item 的 reviewed_by/review_note/reviewed_at 留痕。
  * 自审 → 审计专员（post:mem-auditor / post:review-auditor）复核：
      - 候选块满足 质量>=0.6、重要度>=4、有 source_refs、未过期 → 建议升 active；
      - 重复块（同 scope+type+content_hash）保留最优一块，其余建议 archive（注明 duplicate_of）；
      - 过期块 → stale；低质(<0.35)且无来源/候选 → rejected（软标记，不物理删除）；
      - pinned/active 不会被降级，除非过期；高风险(硬删/改原文)永远不自动做。
  * 接口（/console/api/context/*，ConsoleAuthMiddleware 鉴权）：
      GET  /context/audit         ?scope_kind=&scope_id=&limit=   体检统计（无副作用）
      POST /context/defrag/scan   {scope_kind?,scope_id?,limit?}   只算计划（无副作用）
      POST /context/defrag/apply  {scope_kind?,scope_id?,reviewer?,limit?} 审计复核并软应用
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Sequence

from starlette.requests import Request

from . import context_engine as ce
from .config import DEFAULT_USER
from .console import _one, _rows
from .json_out import SafeJSONResponse as JSONResponse
from .task_board import _exec

log = logging.getLogger("zhishu-memory.context_p2")
TZ = timezone(timedelta(hours=8))
PROMOTE_QUALITY = 0.60
PROMOTE_IMPORTANCE = 4
LOW_QUALITY = 0.35
ALLOWED_REVIEWERS = ("owner", "post:mem-auditor", "post:review-auditor", "opencode")


def _parse_dt(v: Any) -> datetime | None:
    return ce._parse_dt(v)


def _inventory(items: Sequence[dict[str, Any]], *, now: datetime | None = None) -> dict[str, Any]:
    cur = now or ce._now()
    by_status: dict[str, int] = {}
    by_scope: dict[str, int] = {}
    by_type: dict[str, int] = {}
    tokens_by_scope: dict[str, int] = {}
    total_tokens = 0
    no_source = 0
    expired = 0
    quality_sum = 0.0
    low_q = 0
    cand = 0
    for it in items or []:
        if not isinstance(it, dict):
            continue
        st = str(it.get("status") or "candidate")
        sk = str(it.get("scope_kind") or "global")
        ct = str(it.get("ctx_type") or "uncategorized")
        by_status[st] = by_status.get(st, 0) + 1
        by_scope[sk] = by_scope.get(sk, 0) + 1
        by_type[ct] = by_type.get(ct, 0) + 1
        try:
            tok = max(0, int(it.get("tokens_est") or 0))
        except (TypeError, ValueError):
            tok = 0
        total_tokens += tok
        tokens_by_scope[sk] = tokens_by_scope.get(sk, 0) + tok
        q = float(it.get("quality") if it.get("quality") is not None else 0.5)
        quality_sum += q
        if q < 0.5:
            low_q += 1
        if not ce._as_list(it.get("source_refs")):
            no_source += 1
        exp = _parse_dt(it.get("expires_at"))
        if exp is not None:
            try:
                if exp <= cur:
                    expired += 1
            except Exception:  # noqa: BLE001
                pass
        if st == "candidate":
            cand += 1
    n = sum(1 for x in items or [] if isinstance(x, dict))
    dup_groups = 0
    seen: dict[tuple[str, str, str, str], int] = {}
    for it in items or []:
        if not isinstance(it, dict) or str(it.get("status") or "") in ("archived", "rejected"):
            continue
        key = (str(it.get("scope_kind") or ""), str(it.get("scope_id") or ""),
               str(it.get("ctx_type") or ""), str(it.get("content_hash") or ""))
        if not key[3]:
            continue
        seen[key] = seen.get(key, 0) + 1
    dup_groups = sum(1 for v in seen.values() if v > 1)
    return {
        "total": n,
        "candidate": cand,
        "by_status": dict(sorted(by_status.items())),
        "by_scope_kind": dict(sorted(by_scope.items())),
        "by_ctx_type": dict(sorted(by_type.items())),
        "tokens_total": total_tokens,
        "tokens_by_scope": dict(sorted(tokens_by_scope.items())),
        "avg_quality": round(quality_sum / n, 4) if n else 0.0,
        "low_quality_count": low_q,
        "no_source_refs_count": no_source,
        "expired_count": expired,
        "duplicate_groups": dup_groups,
    }


def inventory(items: Sequence[dict[str, Any]], **kw: Any) -> dict[str, Any]:
    """纯函数：块库存统计（供 API/单测使用）。"""
    return _inventory(items, **kw)


def _rank_status(st: str) -> int:
    return {"pinned": 3, "active": 2, "candidate": 1}.get(str(st or "").lower(), 0)


def plan_actions(items: Sequence[dict[str, Any]], *, now: datetime | None = None) -> list[dict[str, Any]]:
    """纯函数：从块列表生成「软」整理动作（不改数据，不删 blocks）。"""
    cur = now or ce._now()
    rows = [x for x in (items or []) if isinstance(x, dict) and str(x.get("id") or "")]
    actions: list[dict[str, Any]] = []
    # 1) 重复组：保留最优，其余软归档
    groups: dict[tuple[str, str, str, str], list[dict[str, Any]]] = {}
    for it in rows:
        st = str(it.get("status") or "candidate")
        if st in ("archived", "rejected"):
            continue
        ch = str(it.get("content_hash") or "")
        if not ch:
            continue
        key = (str(it.get("scope_kind") or ""), str(it.get("scope_id") or ""),
               str(it.get("ctx_type") or ""), ch)
        groups.setdefault(key, []).append(it)
    for key, grp in groups.items():
        if len(grp) < 2:
            continue
        grp_sorted = sorted(grp, key=lambda x: (
            -_rank_status(str(x.get("status") or "")),
            -float(x.get("quality") if x.get("quality") is not None else 0.5),
            -int(x.get("importance") or 0), str(x.get("id") or "")))
        keep = grp_sorted[0]
        for it in grp_sorted[1:]:
            actions.append({
                "action": "archive", "id": str(it.get("id") or ""),
                "from_status": str(it.get("status") or ""), "to_status": "archived",
                "reason": f"duplicate_of:{keep.get('id')}",
                "scope_kind": key[0], "scope_id": key[1], "ctx_type": key[2],
                "title": str(it.get("title") or ""), "keep_id": str(keep.get("id") or ""),
            })
    # 2) 过期 → stale；低质无来源候选 → rejected；达标候选 → active
    for it in rows:
        iid = str(it.get("id") or "")
        st = str(it.get("status") or "candidate")
        if st in ("archived", "rejected"):
            continue
        if any(a["id"] == iid for a in actions):
            continue
        sk = str(it.get("scope_kind") or "")
        sid = str(it.get("scope_id") or "")
        ct = str(it.get("ctx_type") or "")
        title = str(it.get("title") or "")
        exp = _parse_dt(it.get("expires_at"))
        is_expired = False
        if exp is not None:
            try:
                is_expired = exp <= cur
            except Exception:  # noqa: BLE001
                is_expired = False
        q = float(it.get("quality") if it.get("quality") is not None else 0.5)
        try:
            imp = int(it.get("importance") or 0)
        except (TypeError, ValueError):
            imp = 0
        srcs = ce._as_list(it.get("source_refs"))
        if is_expired and st != "stale":
            actions.append({"action": "stale", "id": iid, "from_status": st, "to_status": "stale",
                            "reason": "expired", "scope_kind": sk, "scope_id": sid,
                            "ctx_type": ct, "title": title})
            continue
        if st == "candidate" and q < LOW_QUALITY and not srcs:
            actions.append({"action": "reject", "id": iid, "from_status": st, "to_status": "rejected",
                            "reason": "low_quality_no_source", "scope_kind": sk, "scope_id": sid,
                            "ctx_type": ct, "title": title})
            continue
        if st == "candidate" and q >= PROMOTE_QUALITY and imp >= PROMOTE_IMPORTANCE and srcs:
            actions.append({"action": "promote", "id": iid, "from_status": st, "to_status": "active",
                            "reason": "qualified_evidence_backed", "scope_kind": sk, "scope_id": sid,
                            "ctx_type": ct, "title": title})
    actions.sort(key=lambda a: (a["scope_kind"], a["scope_id"], a["ctx_type"], a["action"], a["id"]))
    return actions


def _list_items(uid: str, *, scope_kind: str = "", scope_id: str = "", limit: int = 2000) -> list[dict[str, Any]]:
    where = ["user_id=%s"]
    args: list[Any] = [uid]
    if str(scope_kind or "").strip():
        where.append("scope_kind=%s"); args.append(str(scope_kind).strip().lower())
    if str(scope_id or "").strip():
        where.append("scope_id=%s"); args.append(str(scope_id).strip())
    lim = max(1, min(int(limit or 2000), 5000))
    rows = _rows("select * from mem.ctx_item where " + " and ".join(where) +
                 " order by scope_kind, scope_id, ctx_type, updated_at desc limit %s", (*args, lim))
    return [ce._row_to_item(r) for r in rows]


def audit(user_id: str | None = None, *, scope_kind: str = "", scope_id: str = "",
          limit: int = 2000) -> dict[str, Any]:
    uid = user_id or DEFAULT_USER
    items = _list_items(uid, scope_kind=scope_kind, scope_id=scope_id, limit=limit)
    inv = _inventory(items)
    actions = plan_actions(items)
    return {"ok": True, "inventory": inv,
            "planned_actions": len(actions),
            "action_counts": _action_counts(actions),
            "generated_at": ce._iso_ts(ce._now())}


def _action_counts(actions: Sequence[dict[str, Any]]) -> dict[str, int]:
    out: dict[str, int] = {}
    for a in actions:
        k = str(a.get("action") or "")
        out[k] = out.get(k, 0) + 1
    return out


def defrag_scan(user_id: str | None = None, *, scope_kind: str = "", scope_id: str = "",
                apply: bool = False, reviewer: str = "", limit: int = 500) -> dict[str, Any]:
    uid = user_id or DEFAULT_USER
    items = _list_items(uid, scope_kind=scope_kind, scope_id=scope_id, limit=2000)
    inv = _inventory(items)
    actions = plan_actions(items)
    total_actions = len(actions)
    max_actions = max(1, min(int(limit or 500), 2000))
    todo = actions[:max_actions]
    applied: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    if apply:
        rv = str(reviewer or "").strip()
        if not rv:
            raise ValueError("apply=true 需要 reviewer（如 post:mem-auditor / post:review-auditor / owner）")
        if rv not in ALLOWED_REVIEWERS and not rv.startswith("post:"):
            raise ValueError("reviewer 非法（允许 owner / post:* / opencode）")
        for a in todo:
            try:
                ce.review_item(uid, a["id"], status=a["to_status"], reviewed_by=rv,
                               review_note=f"P2 defrag {a['action']}: {a['reason']}"[:500],
                               exec_fn=_exec, one_fn=_one)
                applied.append(a)
            except Exception as exc:  # noqa: BLE001
                errors.append({"id": a["id"], "action": a["action"], "error": type(exc).__name__})
    return {"ok": True, "applied": bool(apply), "reviewer": reviewer if apply else "",
            "inventory": inv, "action_counts": _action_counts(actions),
            "actions_total": total_actions, "actions": todo,
            "truncated": total_actions > len(todo),
            "applied_count": len(applied), "applied_actions": applied, "errors": errors,
            "generated_at": ce._iso_ts(ce._now())}


# ── HTTP 路由 ────────────────────────────────────────────────────────────────

def _uid(request: Request) -> str:
    state = getattr(request, "state", None)
    user = getattr(state, "user", None) if state is not None else None
    if isinstance(user, dict):
        user = user.get("user_id") or user.get("id")
    return str(user or DEFAULT_USER)


def _err(msg: str, code: int = 400) -> JSONResponse:
    return JSONResponse({"ok": False, "error": msg}, status_code=code)


def register_context_p2(mcp) -> None:
    def ctx_audit_route(request: Request) -> JSONResponse:
        qp = request.query_params
        try:
            lim = int(qp.get("limit", "2000"))
        except ValueError:
            lim = 2000
        try:
            return JSONResponse(audit(_uid(request), scope_kind=str(qp.get("scope_kind", "")),
                                      scope_id=str(qp.get("scope_id", "")), limit=lim))
        except Exception as exc:  # noqa: BLE001
            log.warning("context audit failed: %s", type(exc).__name__)
            return _err("上下文体检失败（请确认 ctx_item 迁移已执行）", 503)

    async def _body(request: Request) -> dict[str, Any]:
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            body = {}
        return body if isinstance(body, dict) else {}

    async def ctx_defrag_scan(request: Request) -> JSONResponse:
        body = await _body(request)
        try:
            return JSONResponse(defrag_scan(
                _uid(request), scope_kind=str(body.get("scope_kind", "")),
                scope_id=str(body.get("scope_id", "")), apply=False,
                limit=int(body.get("limit") or 500)))
        except Exception as exc:  # noqa: BLE001
            log.warning("context defrag scan failed: %s", type(exc).__name__)
            return _err("上下文碎片扫描失败", 503)

    async def ctx_defrag_apply(request: Request) -> JSONResponse:
        body = await _body(request)
        try:
            return JSONResponse(defrag_scan(
                _uid(request), scope_kind=str(body.get("scope_kind", "")),
                scope_id=str(body.get("scope_id", "")), apply=True,
                reviewer=str(body.get("reviewer") or "post:mem-auditor"),
                limit=int(body.get("limit") or 500)))
        except ValueError as exc:
            return _err(str(exc), 400)
        except Exception as exc:  # noqa: BLE001
            log.warning("context defrag apply failed: %s", type(exc).__name__)
            return _err("上下文碎片应用失败", 503)

    mcp.custom_route("/console/api/context/audit", methods=["GET"])(ctx_audit_route)
    mcp.custom_route("/console/api/context/defrag/scan", methods=["POST"])(ctx_defrag_scan)
    mcp.custom_route("/console/api/context/defrag/apply", methods=["POST"])(ctx_defrag_apply)
