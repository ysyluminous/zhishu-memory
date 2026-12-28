"""账号主授权台账（owner_grant）——把「这类操作我已授权」记成可查询、可撤销、可审计的授权。

设计口径（2026-12-26，账号主提出「权限表……记录一下后期就不用重复授权」）：
  * 授权归 owner 所有，只能由 owner 会话 / owner key 创建与撤销（复用 ConsoleAuthMiddleware）；
  * 一条授权 = scope（操作类别）+ resource（资源，如 repo/服务名，空=该 scope 通用）+ constraints
    （执行前必须满足的前置，如备份/回滚/测试）+ 原因/证据 + 有效期/次数；过期或撤销即失效；
  * 硬红线不可预授权（见 HARD_NO_GRANT_SCOPES）：密钥导出/打印、删库删数据、付费消费、公网暴露、
    绕过备份/审批等，永远逐次明确授权；
  * 授权只是「可以执行」的前置凭据，不代替执行记录：每次使用由调用方写审计/run_log（grant_consume
    可记录 used_count/last_used_at）；执行失败/回滚仍按原运维流程。
  * 表：mem.owner_grant（迁移 migrations/2026-12-26-owner-grant.sql）。
接口（/console/api/grants*，ConsoleAuthMiddleware 鉴权）：
  GET  /grants?scope=&status=&limit=   列表
  GET  /grants/check?scope=&resource=  检查是否已有有效授权（不消耗次数）
  POST /grants/create                  新建（scope/resource/constraints/reason/evidence/expires_at/max_uses）
  POST /grants/revoke                  {id, reason}
  POST /grants/consume                 {id, note} → used_count+1 / last_used_at
"""
from __future__ import annotations

import json
import logging
import re
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any

from starlette.requests import Request

from .config import DEFAULT_USER
from .console import _one, _rows
from .json_out import SafeJSONResponse as JSONResponse
from .task_board import _exec

log = logging.getLogger("zhishu-memory.owner_grants")

TZ = timezone(timedelta(hours=8))
_SCOPE_RE = re.compile(r"^[a-z0-9][a-z0-9_.:-]{1,80}$")
_STATUS = ("active", "revoked", "expired")

#: 永不可预授权的硬红线 scope 前缀（仍须账号主逐次明确授权）
HARD_NO_GRANT_SCOPES = (
    "secrets.", "secret.", "data.delete", "db.drop", "billing.", "spend.",
    "security.expose", "prod.bypass_backup", "prod.bypass_approval",
)


def _now() -> datetime:
    return datetime.now(TZ)


def _fmt(v: Any) -> str:
    if not v:
        return ""
    return v.isoformat() if hasattr(v, "isoformat") else str(v)


def _new_id() -> str:
    return "grant-" + datetime.now(TZ).strftime("%Y%m%d") + "-" + secrets.token_hex(3)


def _as_dict(v: Any) -> dict[str, Any]:
    if isinstance(v, dict):
        return v
    if isinstance(v, str) and v.strip():
        try:
            x = json.loads(v)
            return x if isinstance(x, dict) else {}
        except Exception:  # noqa: BLE001
            return {}
    return {}


def _scope_ok(scope: str) -> str:
    s = (scope or "").strip().lower()
    if not s or not _SCOPE_RE.match(s):
        raise ValueError("scope 格式非法（小写字母数字 . _ : -，2~81 字符）")
    return s


def _hard_no_grant(scope: str) -> bool:
    s = (scope or "").strip().lower()
    return any(s == p.rstrip(".") or s.startswith(p) for p in HARD_NO_GRANT_SCOPES)


def _row_to_grant(r: dict[str, Any]) -> dict[str, Any]:
    status = str(r.get("status") or "active")
    exp = r.get("expires_at")
    if status == "active" and exp is not None:
        try:
            now = _now()
            expdt = exp if getattr(exp, "tzinfo", None) else exp.replace(tzinfo=timezone.utc)
            if expdt <= now:
                status = "expired"
        except Exception:  # noqa: BLE001
            pass
    return {
        "id": str(r.get("id") or ""),
        "scope": str(r.get("scope") or ""),
        "resource": str(r.get("resource") or ""),
        "effect": str(r.get("effect") or "allow"),
        "constraints": _as_dict(r.get("constraints")),
        "reason": str(r.get("reason") or ""),
        "evidence": str(r.get("evidence") or ""),
        "status": status,
        "granted_by": str(r.get("granted_by") or "owner"),
        "valid_from": _fmt(r.get("valid_from")),
        "expires_at": _fmt(r.get("expires_at")),
        "max_uses": r.get("max_uses"),
        "used_count": int(r.get("used_count") or 0),
        "last_used_at": _fmt(r.get("last_used_at")),
        "revoked_at": _fmt(r.get("revoked_at")),
        "revoked_by": str(r.get("revoked_by") or ""),
        "revoke_reason": str(r.get("revoke_reason") or ""),
        "created_at": _fmt(r.get("created_at")),
        "updated_at": _fmt(r.get("updated_at")),
        "hard_no_grant": _hard_no_grant(str(r.get("scope") or "")),
    }


def grant_list(user_id: str | None = None, scope: str = "", status: str = "",
               limit: int = 50) -> dict[str, Any]:
    uid = user_id or DEFAULT_USER
    lim = max(1, min(int(limit or 50), 200))
    where = ["user_id=%s"]
    args: list[Any] = [uid]
    if (scope or "").strip():
        where.append("scope=%s")
        args.append(scope.strip().lower())
    if (status or "").strip():
        if status.strip() not in _STATUS:
            raise ValueError("status 只能是 active/revoked/expired")
        where.append("status=%s")
        args.append(status.strip())
    rows = _rows(
        f"select * from mem.owner_grant where {' and '.join(where)} "
        "order by case status when 'active' then 0 else 1 end, created_at desc limit %s",
        (*args, lim))
    out = [_row_to_grant(r) for r in rows]
    return {"ok": True, "count": len(out), "grants": out}


def grant_create(scope: str, resource: str = "", constraints: Any = None,
                 reason: str = "", evidence: str = "", expires_at: str | None = None,
                 max_uses: int | None = None, user_id: str | None = None,
                 granted_by: str = "owner") -> dict[str, Any]:
    uid = user_id or DEFAULT_USER
    sc = _scope_ok(scope)
    if _hard_no_grant(sc):
        raise ValueError(
            f"硬红线操作不可预授权（{sc}）：密钥导出/删除数据/付费消费/公网暴露/绕过备份审批等仍须逐次明确授权")
    res = (resource or "").strip()[:200]
    cons = constraints if isinstance(constraints, dict) else {}
    exp = (expires_at or "").strip() or None
    if exp:
        try:
            datetime.fromisoformat(exp.replace("Z", "+00:00"))
        except Exception as exc:  # noqa: BLE001
            raise ValueError("expires_at 须为 ISO8601 时间（如 2027-01-31T23:59:59+08:00）") from exc
    mu = None
    if max_uses is not None and str(max_uses) != "":
        try:
            mu = int(max_uses)
        except Exception as exc:  # noqa: BLE001
            raise ValueError("max_uses 须为正整数或留空") from exc
        if mu < 1:
            raise ValueError("max_uses 须 >=1 或留空（不限次数）")
    gid = _new_id()
    _exec(
        """insert into mem.owner_grant
             (id, user_id, scope, resource, effect, constraints, reason, evidence,
              status, granted_by, expires_at, max_uses)
           values (%s,%s,%s,%s,'allow',%s::jsonb,%s,%s,'active',%s,%s,%s)""",
        (gid, uid, sc, res, json.dumps(cons, ensure_ascii=False),
         (reason or "")[:500], (evidence or "")[:2000], (granted_by or "owner")[:60],
         exp, mu),
    )
    log.info("owner_grant created id=%s scope=%s resource=%s", gid, sc, res or "*")
    row = _one("select * from mem.owner_grant where user_id=%s and id=%s", (uid, gid))
    return {"ok": True, "grant": _row_to_grant(row or {"id": gid, "scope": sc, "resource": res,
                                                     "status": "active", "constraints": cons,
                                                     "reason": reason, "evidence": evidence})}


def grant_revoke(grant_id: str, reason: str = "", user_id: str | None = None,
                 revoked_by: str = "owner") -> dict[str, Any]:
    uid = user_id or DEFAULT_USER
    gid = (grant_id or "").strip()
    if not gid:
        raise ValueError("id 必填")
    row = _one("select * from mem.owner_grant where user_id=%s and id=%s", (uid, gid))
    if not row:
        raise ValueError(f"授权 {gid} 不存在")
    _exec(
        """update mem.owner_grant set status='revoked', revoked_at=now(), revoked_by=%s,
             revoke_reason=%s, updated_at=now()
           where user_id=%s and id=%s and status='active'""",
        ((revoked_by or "owner")[:60], (reason or "")[:300], uid, gid))
    row2 = _one("select * from mem.owner_grant where user_id=%s and id=%s", (uid, gid))
    return {"ok": True, "grant": _row_to_grant(row2 or row)}


def grant_check(scope: str, resource: str = "", user_id: str | None = None) -> dict[str, Any]:
    """检查是否有有效授权（不消耗次数）；resource 为空/匹配；过期/撤销/超次数/硬红线均拒绝。"""
    uid = user_id or DEFAULT_USER
    sc = (scope or "").strip().lower()
    res = (resource or "").strip()[:200]
    if not sc:
        raise ValueError("scope 必填")
    if _hard_no_grant(sc):
        return {"ok": True, "allowed": False, "scope": sc, "resource": res,
                "reason": "硬红线操作不可预授权，仍须逐次明确授权", "grant": None}
    rows = _rows(
        """select * from mem.owner_grant
            where user_id=%s and scope=%s and status='active'
              and (resource='' or resource=%s or resource='*')
              and valid_from <= now()
              and (expires_at is null or expires_at > now())
              and (max_uses is null or used_count < max_uses)
            order by (resource=%s) desc, created_at desc limit 1""",
        (uid, sc, res, res),
    )
    if not rows:
        return {"ok": True, "allowed": False, "scope": sc, "resource": res,
                "reason": "无有效授权（未记录/已撤销/已过期/次数用尽）；须向上请示账号主",
                "grant": None}
    g = _row_to_grant(rows[0])
    return {"ok": True, "allowed": True, "scope": sc, "resource": res,
            "reason": "命中已记录授权", "grant": g}


def grant_consume(grant_id: str, note: str = "", user_id: str | None = None) -> dict[str, Any]:
    uid = user_id or DEFAULT_USER
    gid = (grant_id or "").strip()
    if not gid:
        raise ValueError("id 必填")
    row = _one("select * from mem.owner_grant where user_id=%s and id=%s", (uid, gid))
    if not row:
        raise ValueError(f"授权 {gid} 不存在")
    g = _row_to_grant(row)
    if g["status"] != "active":
        raise ValueError(f"授权 {gid} 当前状态={g['status']}，不能使用")
    if g["hard_no_grant"]:
        raise ValueError("硬红线授权不可使用")
    n = _exec(
        """update mem.owner_grant set used_count=used_count+1, last_used_at=now(), updated_at=now()
            where user_id=%s and id=%s and status='active'
              and (max_uses is null or used_count < max_uses)""",
        (uid, gid))
    if int(n or 0) != 1:
        raise ValueError("授权次数已用尽或状态已变化")
    row2 = _one("select * from mem.owner_grant where user_id=%s and id=%s", (uid, gid))
    g2 = _row_to_grant(row2 or row)
    log.info("owner_grant consumed id=%s scope=%s used=%s note=%s", gid, g2["scope"], g2["used_count"], (note or "")[:120])
    return {"ok": True, "grant": g2, "note": (note or "")[:300]}


# ── 路由 ────────────────────────────────────────────────────────────────────
def _uid(request: Request) -> str:
    u = getattr(request.state, "user", None) or request.query_params.get("user") or DEFAULT_USER
    return str(u)


def register_grants(mcp) -> None:  # noqa: ANN001
    """挂载授权台账路由（由 app/mcp_server.py 调用，模式同 register_goals）。"""

    def grants_list(request: Request) -> JSONResponse:
        try:
            return JSONResponse(grant_list(
                scope=request.query_params.get("scope", ""),
                status=request.query_params.get("status", ""),
                limit=int(request.query_params.get("limit", "50") or 50),
                user_id=_uid(request)))
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        except Exception as exc:  # noqa: BLE001
            log.exception("grants list failed")
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)

    def grants_check(request: Request) -> JSONResponse:
        try:
            return JSONResponse(grant_check(
                scope=request.query_params.get("scope", ""),
                resource=request.query_params.get("resource", ""),
                user_id=_uid(request)))
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        except Exception as exc:  # noqa: BLE001
            log.exception("grants check failed")
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)

    async def grants_create(request: Request) -> JSONResponse:
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            body = {}
        try:
            return JSONResponse(grant_create(
                scope=str(body.get("scope") or ""),
                resource=str(body.get("resource") or ""),
                constraints=body.get("constraints"),
                reason=str(body.get("reason") or ""),
                evidence=str(body.get("evidence") or ""),
                expires_at=body.get("expires_at"),
                max_uses=body.get("max_uses"),
                user_id=_uid(request)))
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        except Exception as exc:  # noqa: BLE001
            log.exception("grants create failed")
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)

    async def grants_revoke(request: Request) -> JSONResponse:
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            body = {}
        try:
            return JSONResponse(grant_revoke(
                grant_id=str(body.get("id") or ""),
                reason=str(body.get("reason") or ""),
                user_id=_uid(request)))
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=404)
        except Exception as exc:  # noqa: BLE001
            log.exception("grants revoke failed")
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)

    async def grants_consume(request: Request) -> JSONResponse:
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            body = {}
        try:
            return JSONResponse(grant_consume(
                grant_id=str(body.get("id") or ""),
                note=str(body.get("note") or ""),
                user_id=_uid(request)))
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        except Exception as exc:  # noqa: BLE001
            log.exception("grants consume failed")
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)

    mcp.custom_route("/console/api/grants", methods=["GET"])(grants_list)
    mcp.custom_route("/console/api/grants/check", methods=["GET"])(grants_check)
    mcp.custom_route("/console/api/grants/create", methods=["POST"])(grants_create)
    mcp.custom_route("/console/api/grants/revoke", methods=["POST"])(grants_revoke)
    mcp.custom_route("/console/api/grants/consume", methods=["POST"])(grants_consume)
