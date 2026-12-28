"""设备一次性配对码（N9，2026-12-26）：手机免手输 owner key 接入后端。

流程（不另造第二套鉴权）：
1. owner 在已登录面板 / 已配好的桌面端调 `POST /console/api/client/pairing/start`
   （ConsoleAuthMiddleware 既有 owner 鉴权：cookie / x-api-key owner / review token）
   → 返回 8 位人类短码 + 随机 pair_token（urlsafe 32 字节）+ 展示用 deeplink；
   库里只存 code/token 的 sha256 哈希，TTL（默认 300s，env CLIENT_PAIRING_TTL_SEC）。
2. 手机调公开 `POST /console/api/client/pairing/claim`（ConsoleAuthMiddleware 的
   EXEMPT 白名单放行，**无 api key 也能调**；但必须 code+token 双因子同时匹配）：
   参数化 CAS `update ... set used_at=now() ... returning *` 原子消费一条配对码，
   防并发一码双用；成功后复用 `app/keys.py::create_hashed_key` 新建一把
   **只存 sha256、key_plain=NULL** 的 api key（明文只在本次响应返回一次），
   并复用 `app/client_device.py::upsert_device` 登记设备，返回
   `{ok, api_key, key_id, device_id, device_uuid, user_id, base_url}`。
3. `POST /console/api/client/pairing/revoke`（owner 鉴权）：按 id / code / key_id
   调用 `keys.revoke_key` 删除该配对签发的 key（既有 resolve_user 立即不认），
   pairing 行标 revoked_at；重复调用幂等 200。
4. `GET /console/api/client/pairing/status?code=`（owner 鉴权）：只报 used/expired/
   revoked，不返回 token，也不回显任何哈希。

安全口径：
- 明文 key / pair_token / 短码 一律不写日志、不落库（只存 sha256）；claim 失败响应
  只给静态中文 error，绝不回显已有 key、内部 hash 或请求体。
- 表 `mem.client_pairing` 迁移 `migrations/2026-12-26-client-pairing.sql`；
  应用侧 ensure_schema 兜底幂等建表（生产以迁移为准）。
- base_url 优先 env `PUBLIC_BASE_URL`，否则按请求 scheme://host 拼，兜底
  http://127.0.0.1:41012；deeplink 仅作展示。
"""
from __future__ import annotations

import hashlib
import logging
import os
import secrets
import urllib.parse
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from starlette.requests import Request

from . import client_device as cd
from . import keys as keys_mod
from .config import MEM_DSN
from .console import _conn, _one
from .json_out import SafeJSONResponse as JSONResponse

log = logging.getLogger("zhishu-memory.client_pairing")

PAIRING_TTL_SEC = max(30, int(os.getenv("CLIENT_PAIRING_TTL_SEC") or "300"))
CODE_LEN = 8
# 去掉易混字符 I / O / 0 / 1（24 字母 + 8 数字 = 32 字符表）
CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
TOKEN_BYTES = 32
DEFAULT_PUBLIC_BASE = "http://127.0.0.1:41012"

_CAS_SQL = (
    "update mem.client_pairing set used_at=now() "
    "where code_hash=%s and token_hash=%s and used_at is null "
    "and revoked_at is null and expires_at > now() returning *"
)

_PAIRING_DDL = (
    """create table if not exists mem.client_pairing (
         id text primary key,
         code_hash text not null unique,
         token_hash text not null unique,
         user_id text not null default 'owner',
         device_name text not null default '',
         platform text not null default 'android',
         expires_at timestamptz not null,
         used_at timestamptz,
         revoked_at timestamptz,
         created_at timestamptz not null default now(),
         key_id text not null default '',
         device_id text not null default ''
       )""",
    "create index if not exists idx_client_pairing_expires "
    "on mem.client_pairing (expires_at)",
    "create index if not exists idx_client_pairing_user "
    "on mem.client_pairing (user_id, created_at desc)",
)
_schema_ready = False


class PairingError(Exception):
    """带 HTTP 状态码的配对失败（message 只允许静态中文，绝不带密钥/哈希）。"""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = int(status)
        self.message = message


def _exec(sql: str, params: tuple[Any, ...] = ()) -> int:
    with _conn(MEM_DSN) as c:
        with c.cursor() as cur:
            cur.execute(sql, params)
            n = int(getattr(cur, "rowcount", 0) or 0)
        if hasattr(c, "commit"):
            c.commit()
    return n


def ensure_schema() -> bool:
    """幂等建表兜底（生产以迁移文件为准；失败只告警，不拖垮请求）。"""
    global _schema_ready
    if _schema_ready:
        return True
    try:
        for sql in _PAIRING_DDL:
            _exec(sql)
        _schema_ready = True
    except Exception as exc:  # noqa: BLE001
        log.warning("client_pairing schema not ready: %s", exc)
    return _schema_ready


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def normalize_code(code: Any) -> str:
    return str(code or "").strip().upper()


def _gen_code() -> str:
    return "".join(secrets.choice(CODE_ALPHABET) for _ in range(CODE_LEN))


def _ts(v: Any) -> str:
    return v.isoformat() if hasattr(v, "isoformat") else str(v or "")


def _expired(at: Any) -> bool:
    if not isinstance(at, datetime):
        return False
    dt = at if at.tzinfo is not None else at.replace(tzinfo=timezone.utc)
    return dt <= datetime.now(timezone.utc)


def public_base(request: Any = None) -> str:
    """对外 base url：env PUBLIC_BASE_URL 优先 → 请求 scheme://host → 本机兜底。"""
    env = (os.getenv("PUBLIC_BASE_URL") or "").strip().rstrip("/")
    if env:
        return env
    url = getattr(request, "url", None) if request is not None else None
    if url is not None:
        scheme = str(getattr(url, "scheme", "") or "")
        netloc = str(getattr(url, "netloc", "") or "")
        if scheme and netloc:
            return f"{scheme}://{netloc}"
    return DEFAULT_PUBLIC_BASE


def deeplink(base: str, code: str, token: str) -> str:
    """仅展示用：zhishu://mem/add?url=<base>&code=<code>&token=<token>。"""
    query = urllib.parse.urlencode({"url": base, "code": code, "token": token})
    return f"zhishu://mem/add?{query}"


# ── 数据层 ──────────────────────────────────────────────────────────────────

def start_pairing(user_id: str, device_name: str = "", platform: str = "android",
                  base_url: str = "") -> dict[str, Any]:
    """新建一条一次性配对（每次新建一行，短码/令牌可并存多个）。"""
    ensure_schema()
    code = _gen_code()
    token = secrets.token_urlsafe(TOKEN_BYTES)
    pid = "pair-" + secrets.token_hex(6)
    pf = cd._norm_platform(platform) or "android"
    name = (device_name or "").strip()[:120]
    expires_at = datetime.now(timezone.utc) + timedelta(seconds=PAIRING_TTL_SEC)
    _exec(
        """insert into mem.client_pairing
               (id, code_hash, token_hash, user_id, device_name, platform, expires_at)
           values (%s,%s,%s,%s,%s,%s,%s)""",
        (pid, _hash(code), _hash(token), user_id, name, pf, expires_at),
    )
    base = (base_url or "").strip().rstrip("/") or public_base()
    return {
        "ok": True,
        "id": pid,
        "code": code,
        "token": token,
        "expires_in": PAIRING_TTL_SEC,
        "expires_at": expires_at.isoformat(),
        "platform": pf,
        "base_url": base,
        "deeplink": deeplink(base, code, token),
    }


def _row_dict(cur: Any, row: Any) -> dict[str, Any] | None:
    if row is None:
        return None
    if isinstance(row, dict):
        return row
    cols = [getattr(d, "name", "") for d in (getattr(cur, "description", None) or [])]
    if cols:
        return dict(zip(cols, row))
    return None


def _cas_consume(code_hash: str, token_hash: str) -> dict[str, Any] | None:
    """原子消费：同一行只可能被一个请求命中（used_at IS NULL 条件 + 行锁）。"""
    with _conn(MEM_DSN) as c:
        with c.cursor() as cur:
            cur.execute(_CAS_SQL, (code_hash, token_hash))
            row = _row_dict(cur, cur.fetchone())
        if hasattr(c, "commit"):
            c.commit()
    return row


def _diagnose(code_hash: str, token_hash: str) -> tuple[int, str]:
    """CAS 没命中时给可读原因；只有 code+token 都对上才区分过期/已用，否则统一 401。"""
    row = _one(
        "select used_at, revoked_at, expires_at from mem.client_pairing "
        "where code_hash=%s and token_hash=%s",
        (code_hash, token_hash),
    )
    if not row:
        return 401, "配对码或配对令牌无效"
    if row.get("revoked_at") is not None:
        return 410, "配对已撤销，请在面板重新生成"
    if row.get("used_at") is not None:
        return 410, "配对码已使用，请重新生成"
    if _expired(row.get("expires_at")):
        return 410, "配对码已过期，请重新生成"
    return 410, "配对码已失效，请重新生成"


def _mark_key_and_device(pid: str, key_id: str, device_id: str) -> None:
    _exec(
        "update mem.client_pairing set key_id=%s, device_id=%s where id=%s",
        (key_id, device_id, pid),
    )


def claim_pairing(code: str, token: str, device_uuid: str = "", device_name: str = "",
                  platform: str = "", base_url: str = "") -> dict[str, Any]:
    """公开 claim：code+token 双因子 → 原子消费 → 签发一次性明文 api key + 登记设备。"""
    code_norm = normalize_code(code)
    token_s = str(token or "").strip()
    if not code_norm or not token_s:
        raise PairingError(400, "配对码和配对令牌必填")
    ensure_schema()
    code_hash = _hash(code_norm)
    token_hash = _hash(token_s)
    row = _cas_consume(code_hash, token_hash)
    if row is None:
        status, msg = _diagnose(code_hash, token_hash)
        raise PairingError(status, msg)

    uid = str(row.get("user_id") or "owner")
    pf = cd._norm_platform(platform) or cd._norm_platform(str(row.get("platform") or "")) or "android"
    name = (device_name or str(row.get("device_name") or "")).strip()[:120] or "手机"
    uuid_norm = (device_uuid or "").strip()[:200] or ("pair-" + uuid.uuid4().hex)
    key_name = "phone-pair-" + (code_norm[:4] or "XXXX")

    try:
        key_info = keys_mod.create_hashed_key(
            uid, name=key_name, note=f"设备配对 {str(row.get('id') or '')}".strip()
        )
    except ValueError as exc:
        raise PairingError(400, str(exc)) from None
    except Exception:  # noqa: BLE001
        log.exception("client pairing key create failed")
        raise PairingError(500, "签发密钥失败，请重新生成配对码") from None

    try:
        dev = cd.upsert_device(
            uid, uuid_norm, name=name, platform=pf,
            api_key_name=key_name, note="配对码接入",
        )
        device_id = str(dev.get("id") or "")
    except Exception:  # noqa: BLE001
        log.exception("client pairing device upsert failed")
        try:
            keys_mod.revoke_key(uid, str(key_info.get("id") or ""))
        except Exception:  # noqa: BLE001
            log.warning("client pairing rollback key failed")
        raise PairingError(500, "设备登记失败，已回收新密钥，请重新生成配对码") from None

    try:
        _mark_key_and_device(str(row.get("id") or ""), str(key_info.get("id") or ""), device_id)
    except Exception:  # noqa: BLE001
        log.warning("client pairing meta update failed")

    base = (base_url or "").strip().rstrip("/") or public_base()
    return {
        "ok": True,
        "api_key": key_info["key"],
        "key_id": key_info["id"],
        "key_name": key_name,
        "device_id": device_id,
        "device_uuid": uuid_norm,
        "device_name": name,
        "platform": pf,
        "user_id": uid,
        "base_url": base,
    }


def revoke_pairing(user_id: str, pairing_id: str = "", code: str = "",
                   key_id: str = "") -> dict[str, Any]:
    """owner 撤销：删该配对签发的 api key + pairing 标 revoked_at；重复调用幂等。"""
    pid = str(pairing_id or "").strip()
    code_norm = normalize_code(code)
    kid = str(key_id or "").strip()
    if not pid and not code_norm and not kid:
        raise ValueError("id / code / key_id 至少填一个")
    ensure_schema()

    if kid and not pid and not code_norm:
        rows = _rows_pairing("select * from mem.client_pairing where user_id=%s and key_id=%s",
                             (user_id, kid))
        revoked = keys_mod.revoke_key(user_id, kid)
        for r in rows:
            _exec("update mem.client_pairing set revoked_at=coalesce(revoked_at, now()) "
                  "where id=%s and user_id=%s", (str(r.get("id") or ""), user_id))
        if not rows and not revoked:
            raise LookupError("配对记录或密钥不存在")
        return {"ok": True, "id": str(rows[0].get("id") or "") if rows else "",
                "key_id": kid, "key_revoked": bool(revoked),
                "already_revoked": all(r.get("revoked_at") is not None for r in rows) if rows else False}

    if code_norm:
        row = _one("select * from mem.client_pairing where user_id=%s and code_hash=%s",
                   (user_id, _hash(code_norm)))
    else:
        row = _one("select * from mem.client_pairing where user_id=%s and id=%s",
                   (user_id, pid))
    if not row:
        raise LookupError("配对记录不存在")
    kid = str(row.get("key_id") or kid or "")
    key_revoked = bool(keys_mod.revoke_key(user_id, kid)) if kid else False
    already = row.get("revoked_at") is not None
    if not already:
        _exec("update mem.client_pairing set revoked_at=coalesce(revoked_at, now()) "
              "where id=%s and user_id=%s", (str(row.get("id") or ""), user_id))
    return {"ok": True, "id": str(row.get("id") or ""), "key_id": kid,
            "key_revoked": key_revoked, "already_revoked": already,
            "used_at": _ts(row.get("used_at"))}


def _rows_pairing(sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
    from .console import _rows

    return _rows(sql, params)


def status_pairing(user_id: str, code: str) -> dict[str, Any]:
    """只报状态（不返回 token / hash）；code 对不上时 found=False。"""
    code_norm = normalize_code(code)
    if not code_norm:
        raise ValueError("code 必填")
    ensure_schema()
    row = _one(
        "select id, used_at, revoked_at, expires_at, device_id, created_at "
        "from mem.client_pairing where user_id=%s and code_hash=%s",
        (user_id, _hash(code_norm)),
    )
    if not row:
        return {"ok": True, "found": False, "used": False, "expired": False, "revoked": False}
    return {
        "ok": True,
        "found": True,
        "id": str(row.get("id") or ""),
        "used": row.get("used_at") is not None,
        "revoked": row.get("revoked_at") is not None,
        "expired": _expired(row.get("expires_at")),
        "device_id": str(row.get("device_id") or ""),
        "created_at": _ts(row.get("created_at")),
        "used_at": _ts(row.get("used_at")),
    }


# ── 路由 ────────────────────────────────────────────────────────────────────

async def _body(request: Request) -> tuple[dict[str, Any] | None, JSONResponse | None]:
    try:
        got = await request.json()
    except Exception:  # noqa: BLE001
        return None, JSONResponse({"ok": False, "error": "body 必须是 JSON"}, status_code=400)
    return (got if isinstance(got, dict) else {}), None


def register_client_pairing(mcp) -> None:  # noqa: ANN001
    """挂在 /console/api/client/pairing/*（mcp_server 调用；claim 走中间件 EXEMPT）。"""

    async def start(request: Request) -> JSONResponse:
        body, bad = await _body(request)
        if bad:
            return bad
        uid, _ = cd._owner(request)
        try:
            out = start_pairing(
                uid,
                device_name=str(body.get("device_name") or ""),
                platform=str(body.get("platform") or "android"),
                base_url=public_base(request),
            )
            return JSONResponse(out)
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        except Exception:  # noqa: BLE001
            log.exception("client pairing start failed")
            return JSONResponse({"ok": False, "error": "生成配对码失败，请稍后重试"}, status_code=500)

    async def claim(request: Request) -> JSONResponse:
        body, bad = await _body(request)
        if bad:
            return bad
        try:
            out = claim_pairing(
                code=str(body.get("code") or ""),
                token=str(body.get("token") or ""),
                device_uuid=str(body.get("device_uuid") or ""),
                device_name=str(body.get("device_name") or ""),
                platform=str(body.get("platform") or ""),
                base_url=public_base(request),
            )
            return JSONResponse(out)
        except PairingError as exc:
            return JSONResponse({"ok": False, "error": exc.message}, status_code=exc.status)
        except Exception:  # noqa: BLE001
            log.exception("client pairing claim failed")
            return JSONResponse({"ok": False, "error": "服务器内部错误，请稍后重试"}, status_code=500)

    async def revoke(request: Request) -> JSONResponse:
        body, bad = await _body(request)
        if bad:
            return bad
        uid, _ = cd._owner(request)
        try:
            out = revoke_pairing(
                uid,
                pairing_id=str(body.get("id") or ""),
                code=str(body.get("code") or ""),
                key_id=str(body.get("key_id") or ""),
            )
            return JSONResponse(out)
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        except LookupError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=404)
        except Exception:  # noqa: BLE001
            log.exception("client pairing revoke failed")
            return JSONResponse({"ok": False, "error": "撤销配对失败，请稍后重试"}, status_code=500)

    async def status(request: Request) -> JSONResponse:
        uid, _ = cd._owner(request)
        code = str(request.query_params.get("code") or "")
        try:
            return JSONResponse(status_pairing(uid, code))
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        except Exception:  # noqa: BLE001
            log.exception("client pairing status failed")
            return JSONResponse({"ok": False, "error": "查询配对状态失败"}, status_code=500)

    mcp.custom_route("/console/api/client/pairing/start", methods=["POST"])(start)
    mcp.custom_route("/console/api/client/pairing/claim", methods=["POST"])(claim)
    mcp.custom_route("/console/api/client/pairing/revoke", methods=["POST"])(revoke)
    mcp.custom_route("/console/api/client/pairing/status", methods=["GET"])(status)
