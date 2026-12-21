"""客户端设备注册表（多端协同，卡 t-20261220-49b8a3）。

手机与桌面共用同一套 `/console/api/*`；这里给「哪台设备在用、是否在线、
换机/丢失后怎么停用」一个落点。只做登记 / 列表 / 停用：
- 密钥本身仍归 `mem.api_key`，本表只记 key **名**（`api_key_name`），永不存密钥值；
- 配对码只存哈希（`pair_code_hash`），不存明文；
- 在线态不落冗余字段，按 `last_seen_at` 由应用侧计算（默认 5 分钟窗口）。

路由挂在 `/console/api/client/*`，鉴权沿用既有 `ConsoleAuthMiddleware`
（owner x-api-key / 登录会话 / review token 三条路任选其一），本模块不另造门。
口径与 team_engine 一致：响应用 `SafeJSONResponse`，避免 datetime 让响应 500。

契约：
* GET  /console/api/client/devices?active=1    列表（active=1 只看未停用）
* POST /console/api/client/upsert  {device_uuid, name?, platform?, note?, pair_code_hash?}
     按 (user_id, device_uuid) 幂等 upsert；已停用的设备再次登记视为重新配对（复活）
* POST /console/api/client/revoke   {id | device_uuid, note?}
     停用一台设备；重复停用幂等
* POST /console/api/client/touch    {device_uuid, name?, platform?}
     在线态心跳：只刷新**未停用**设备的 last_seen_at；
     设备不存在报 404（不静默建号），已停用一律不刷新、不复活
"""
from __future__ import annotations

import logging
import os
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any

from starlette.requests import Request

from .config import DEFAULT_USER, MEM_DSN
from .console import _conn, _one, _rows
from .json_out import SafeJSONResponse as JSONResponse

log = logging.getLogger("dsh-zhishu-memory.client_device")

TZ = timezone(timedelta(hours=8))
ONLINE_WINDOW_MIN = max(1, int(os.getenv("CLIENT_ONLINE_WINDOW_MIN") or "5"))
_PLATFORMS = ("windows", "android", "ios", "web")


def _ts(v: Any) -> str:
    return v.isoformat() if hasattr(v, "isoformat") else str(v or "")


def _owner(request: Request) -> tuple[str, str]:
    """认 owner：优先用 x-api-key 反查用户（含 key 名），其余走 state/query 兜底。

    中间件已保证到达这里的请求必属 owner（非 owner 的 key 一律 401），
    所以这里只需要把「是哪个用户 + 用的哪把 key」取出来。
    """
    got = (request.headers.get("x-api-key") or "").strip()
    if got:
        try:
            from .service import resolve_user

            u = resolve_user(got, client=str(request.headers.get("x-client") or "")[:80])
            if u:
                return str(u.get("id")), str(u.get("key_name") or "")
        except Exception:  # noqa: BLE001
            log.exception("resolve api key owner failed")
    uid = getattr(request.state, "user", None) or request.query_params.get("user") or DEFAULT_USER
    return str(uid), ""


def _norm_platform(p: str) -> str:
    """平台白名单收敛到迁移里的 check 约束；未知非空值归 other，空串保持空。"""
    s = (p or "").strip().lower()
    if not s:
        return ""
    return s if s in _PLATFORMS else "other"


def _device_view(row: dict[str, Any]) -> dict[str, Any]:
    """行 → 对外视图：补 online 判定，时间统一 ISO。"""
    last = row.get("last_seen_at")
    try:
        delta = datetime.now(TZ) - last if isinstance(last, datetime) else timedelta.max
    except TypeError:  # last 为 None 或 naive 时不猜，直接判离线
        delta = timedelta.max
    online = bool(row.get("revoked_at") is None
                 and isinstance(last, datetime)
                 and delta <= timedelta(minutes=ONLINE_WINDOW_MIN))
    return {
        "id": str(row.get("id") or ""),
        "user_id": str(row.get("user_id") or ""),
        "name": str(row.get("name") or ""),
        "platform": str(row.get("platform") or ""),
        "api_key_name": str(row.get("api_key_name") or ""),
        "device_uuid": str(row.get("device_uuid") or ""),
        "paired_at": _ts(row.get("paired_at")),
        "last_seen_at": _ts(row.get("last_seen_at")),
        "revoked_at": _ts(row.get("revoked_at")),
        "online": online,
        "note": str(row.get("note") or ""),
        "create_time": _ts(row.get("create_time")),
        "update_time": _ts(row.get("update_time")),
    }


# ── 数据层 ──────────────────────────────────────────────────────────────────

def list_devices(user_id: str, active_only: bool = False) -> dict[str, Any]:
    sql = ("select * from mem.client_device where user_id=%s "
           + ("and revoked_at is null " if active_only else "")
           + "order by (revoked_at is not null), last_seen_at desc")
    rows = _rows(sql, (user_id,))
    devices = [_device_view(r) for r in rows]
    return {"ok": True, "count": len(devices),
            "online_window_min": ONLINE_WINDOW_MIN, "devices": devices}


def upsert_device(user_id: str, device_uuid: str, name: str = "", platform: str = "",
                  api_key_name: str = "", note: str = "",
                  pair_code_hash: str = "") -> dict[str, Any]:
    """按 (user_id, device_uuid) 登记或更新设备；幂等，可反复调。

    已停用（revoked_at 非空）的设备再次登记 = 重新配对，会清掉 revoked_at。
    """
    uuid_norm = (device_uuid or "").strip()
    if not uuid_norm:
        raise ValueError("device_uuid 不能为空")
    prev = _one("select id, revoked_at from mem.client_device "
                "where user_id=%s and device_uuid=%s", (user_id, uuid_norm))
    new_id = "dev-" + secrets.token_hex(4)
    with _conn(MEM_DSN) as c:
        with c.cursor() as cur:
            cur.execute(
                """insert into mem.client_device
                       (id, user_id, name, platform, api_key_name, device_uuid,
                        pair_code_hash, paired_at, last_seen_at, note)
                   values (%s,%s,%s,%s,%s,%s,%s,now(),now(),%s)
                   on conflict (user_id, device_uuid) do update set
                       name=excluded.name,
                       platform=excluded.platform,
                       api_key_name=excluded.api_key_name,
                       pair_code_hash=case when excluded.pair_code_hash<>''
                                          then excluded.pair_code_hash
                                          else mem.client_device.pair_code_hash end,
                       last_seen_at=now(),
                       revoked_at=null,
                       note=excluded.note,
                       update_time=now()
                   returning id""",
                (new_id, user_id, (name or "").strip()[:120], _norm_platform(platform),
                 (api_key_name or "").strip()[:120], uuid_norm,
                 (pair_code_hash or "").strip()[:200], (note or "").strip()[:500]),
            )
            row = cur.fetchone()
    dev_id = str((row[0] if row else "") or (prev or {}).get("id") or new_id)
    view = _one("select * from mem.client_device where user_id=%s and id=%s",
                (user_id, dev_id))
    return {"ok": True, "id": dev_id,
            "created": prev is None,
            "re_paired": bool(prev and prev.get("revoked_at")),
            "device": _device_view(view or {})}


def revoke_device(user_id: str, ref: str, note: str = "") -> dict[str, Any]:
    """停用设备：ref 支持 id 或 device_uuid；找不到抛 ValueError，重复停用幂等。"""
    key = (ref or "").strip()
    if not key:
        raise ValueError("id 或 device_uuid 必填")
    row = _one("select * from mem.client_device where user_id=%s and (id=%s or device_uuid=%s) "
               "order by id limit 1", (user_id, key, key))
    if row is None:
        raise ValueError(f"设备不存在：{ref}")
    already = row.get("revoked_at") is not None
    if not already:
        extra = (note or "").strip()
        merged = f"{row.get('note') or ''}｜停用：{extra}" if extra else (row.get("note") or "")
        _exec_revoked(user_id, str(row["id"]), merged[:500])
    fresh = _one("select * from mem.client_device where user_id=%s and id=%s",
                 (user_id, str(row["id"])))
    return {"ok": True, "id": str(row["id"]), "already_revoked": already,
            "device": _device_view(fresh or {})}


def touch_device(user_id: str, device_uuid: str, name: str = "", platform: str = "") -> dict[str, Any]:
    """心跳：刷新未停用设备的 last_seen_at（在线态由 last_seen 推算）。

    - 设备不存在 → ValueError（路由走 404，绝不静默建号）；
    - 已停用（revoked_at 非空）→ 不写库、不复活，如实回 revoked=True；
    - 传了非空 name/platform 才顺带更新这两列，其余保持原值。
    """
    uuid_norm = (device_uuid or "").strip()
    if not uuid_norm:
        raise ValueError("device_uuid 不能为空")
    row = _one("select * from mem.client_device where user_id=%s and device_uuid=%s",
               (user_id, uuid_norm))
    if row is None:
        raise ValueError(f"设备不存在：{uuid_norm}")
    if row.get("revoked_at") is not None:
        return {"ok": False, "touched": False, "revoked": True,
                "error": "设备已停用，心跳被忽略（不会自动复活）",
                "id": str(row.get("id") or ""), "device": _device_view(row)}

    sets = ["last_seen_at=now()", "update_time=now()"]
    params: list[Any] = []
    nm = (name or "").strip()[:120]
    pf = _norm_platform(platform)
    if nm:
        sets.append("name=%s")
        params.append(nm)
    if pf:
        sets.append("platform=%s")
        params.append(pf)
    params += [user_id, uuid_norm]
    with _conn(MEM_DSN) as c:
        with c.cursor() as cur:
            cur.execute(
                "update mem.client_device set " + ", ".join(sets) +
                " where user_id=%s and device_uuid=%s and revoked_at is null"
                " returning id",
                tuple(params),
            )
            cur.fetchone()
    fresh = _one("select * from mem.client_device where user_id=%s and device_uuid=%s",
                 (user_id, uuid_norm))
    return {"ok": True, "touched": True, "revoked": False,
            "id": str((fresh or {}).get("id") or row.get("id") or ""),
            "device": _device_view(fresh or row)}


def _exec_revoked(user_id: str, dev_id: str, note: str) -> None:
    with _conn(MEM_DSN) as c:
        with c.cursor() as cur:
            cur.execute("update mem.client_device set revoked_at=now(), note=%s, "
                        "update_time=now() where user_id=%s and id=%s and revoked_at is null",
                        (note, user_id, dev_id))


# ── 路由 ────────────────────────────────────────────────────────────────────

async def _body(request: Request) -> tuple[dict[str, Any] | None, JSONResponse | None]:
    try:
        got = await request.json()
    except Exception:  # noqa: BLE001
        return None, JSONResponse({"ok": False, "error": "body 必须是 JSON"}, status_code=400)
    return (got if isinstance(got, dict) else {}), None


def register_client_device(mcp) -> None:  # noqa: ANN001
    """挂到 console（由 app/mcp_server.py 调用，模式同 register_team）。"""

    def devices(request: Request) -> JSONResponse:
        uid, _ = _owner(request)
        active_only = (request.query_params.get("active") or "").strip() == "1"
        try:
            return JSONResponse(list_devices(uid, active_only))
        except Exception as exc:  # noqa: BLE001
            log.exception("client devices list failed")
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)

    async def upsert(request: Request) -> JSONResponse:
        body, bad = await _body(request)
        if bad:
            return bad
        uid, key_name = _owner(request)
        try:
            return JSONResponse(upsert_device(
                uid,
                str(body.get("device_uuid") or ""),
                name=str(body.get("name") or ""),
                platform=str(body.get("platform") or ""),
                api_key_name=str(body.get("api_key_name") or key_name),
                note=str(body.get("note") or ""),
                pair_code_hash=str(body.get("pair_code_hash") or ""),
            ))
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        except Exception as exc:  # noqa: BLE001
            log.exception("client upsert failed")
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)

    async def revoke(request: Request) -> JSONResponse:
        body, bad = await _body(request)
        if bad:
            return bad
        uid, _ = _owner(request)
        ref = str(body.get("id") or body.get("device_uuid") or "").strip()
        if not ref:
            return JSONResponse({"ok": False, "error": "id 或 device_uuid 必填"}, status_code=400)
        try:
            return JSONResponse(revoke_device(uid, ref, note=str(body.get("note") or "")))
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=404)
        except Exception as exc:  # noqa: BLE001
            log.exception("client revoke failed")
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)

    async def touch(request: Request) -> JSONResponse:
        body, bad = await _body(request)
        if bad:
            return bad
        uid, _ = _owner(request)
        try:
            return JSONResponse(touch_device(
                uid,
                str(body.get("device_uuid") or ""),
                name=str(body.get("name") or ""),
                platform=str(body.get("platform") or ""),
            ))
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=404)
        except Exception as exc:  # noqa: BLE001
            log.exception("client touch failed")
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)

    mcp.custom_route("/console/api/client/devices", methods=["GET"])(devices)
    mcp.custom_route("/console/api/client/upsert", methods=["POST"])(upsert)
    mcp.custom_route("/console/api/client/revoke", methods=["POST"])(revoke)
    mcp.custom_route("/console/api/client/touch", methods=["POST"])(touch)
