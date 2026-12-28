"""AI 模型供应商/模型管理 API（第一目标 FG1 · t-20261225-5ff1f3）。

复用既有模型供应链表与加密：
- 表：`mem.llm_vendor` / `mem.llm_model`（A1 / t-20261205-f01c48）；
- 密钥：只走 `apikey_crypto.encrypt` 写入 `api_key_enc`（`api_key` 明文列恒置空），
  任何响应/日志只回 `key_masked`（如 `sk-****abcd`），绝不回显明文；
- 路由：`/console/api/ai/*`（ConsoleAuthMiddleware 统一鉴权，x-api-key/cookie 均可）。

接口（契约 E:\\temp\\opencode\\firstgoal\\CONTRACT.md §1）：
  GET  /console/api/ai/vendors
  POST /console/api/ai/vendors                       {name, base_url, api_key, protocol?}
  PUT|PATCH /console/api/ai/vendors/{id}             {name?, base_url?, protocol?, api_key?}（N14）
  DELETE /console/api/ai/vendors/{id}?force=true     有模型默认 409；force 级联删模型+vendor（N14）
  POST /console/api/ai/vendors/{id}/test             {model?}
  POST /console/api/ai/vendors/{id}/discover         {apply?}   （N12：GET {base_url}/models，默认预览）
  POST /console/api/ai/vendors/{id}/default          {model?}
  GET  /console/api/ai/models                        ?vendor_id=
  POST /console/api/ai/models                        {vendor_id, model, label?, max_tokens?, is_default?}
  PUT|PATCH /console/api/ai/models/{id}              {label?/name?, max_tokens?, enabled?}（N14）
  DELETE /console/api/ai/models/{id}                 默认模型 400；普通物理删行（N14）
  POST /console/api/ai/models/{id}/default
  POST /console/api/ai/models/{id}/enable|disable    便利接口（N14）
  POST /console/api/ai/models/{id}/test

默认模型口径沿用 llm_panel_source：同一用户下 `is_default=true` 的模型唯一。
供应商的 `is_default` 由「该供应商下是否有默认模型」派生，不另存一份真源。
"""
from __future__ import annotations

import json
import logging
import secrets
import time
import urllib.error
import urllib.request
from typing import Any

from starlette.requests import Request

from .config import DEFAULT_USER
from .json_out import SafeJSONResponse as JSONResponse
from .task_board import _exec, _one, _rows
from . import apikey_crypto

log = logging.getLogger("zhishu-memory.ai_models")

MAX_BASE_URL = 300
MAX_NAME = 120
MAX_TOKENS_LIMIT = 1_000_000
FORCE_TRUE_VALUES = ("1", "true", "yes", "on")


class ConflictError(ValueError):
    """业务冲突（如删除仍有模型的供应商）→ HTTP 409；仍是 ValueError 子类兼容既有调用方。"""

# 应用侧幂等兜底（生产以 migrations/2026-12-25-ai-chat.sql 为准；同 team_ws 风格）。
_SCHEMA_DDL = (
    "alter table mem.llm_vendor add column if not exists protocol text not null default 'openai'",
    "alter table mem.llm_model add column if not exists concurrency integer not null default 1",
)
_schema_ready = False


def ensure_schema() -> bool:
    """确保 llm_vendor.protocol 列存在（幂等；失败只告警，不假装成功）。"""
    global _schema_ready
    if _schema_ready:
        return True
    try:
        for sql in _SCHEMA_DDL:
            _exec(sql)
        _schema_ready = True
    except Exception as exc:  # noqa: BLE001 - 建列失败不拖垮整个服务启动/只读面板
        log.warning("ai_models schema not ready: %s", exc)
    return _schema_ready


# ── 视图与掩码 ──────────────────────────────────────────────────────────────

def _mask_key(plain: str) -> str:
    """只输出掩码：sk-****abcd；空串回空。"""
    return apikey_crypto.mask_key(plain or "")


def _key_masked(enc: str, legacy: str = "") -> str:
    plain = apikey_crypto.decrypt(enc or "") or (legacy or "")
    if plain:
        return _mask_key(plain)
    return "****" if (enc or legacy) else ""


def _vendor_view(row: dict[str, Any]) -> dict[str, Any]:
    """Vendor 对外视图：绝不包含 api_key_enc / api_key_legacy / 明文。"""
    enc = str(row.get("api_key_enc") or "")
    legacy = str(row.get("api_key_legacy") or "")
    return {
        "id": row.get("id") or "",
        "name": row.get("name") or row.get("vendor_key") or "",
        "base_url": row.get("base_url") or "",
        "key_masked": _key_masked(enc, legacy),
        "has_key": bool(enc or legacy),
        "is_default": bool(row.get("is_default")),
        "protocol": row.get("protocol") or "openai",
        "created_at": row.get("created_at"),
    }


def _model_view(row: dict[str, Any]) -> dict[str, Any]:
    model = str(row.get("model_id") or row.get("model") or "")
    label = str(row.get("label") or "")
    try:
        max_tokens = int(row.get("max_output") or row.get("max_tokens") or 0)
    except (TypeError, ValueError):
        max_tokens = 0
    return {
        "id": row.get("id") or "",
        "vendor_id": row.get("vendor_id") or "",
        "name": label or model,
        "model": model,
        "label": label,
        "max_tokens": max_tokens,
        "concurrency": max(1, int(row.get("concurrency") or 1)),
        "is_default": bool(row.get("is_default")),
        "enabled": bool(row.get("enabled", True)),
        "created_at": row.get("created_at"),
    }


_VENDOR_SELECT = (
    "select v.id, v.vendor_key, v.name, v.base_url, v.protocol, v.auth_style, "
    "coalesce(v.api_key_enc,'') as api_key_enc, "
    "coalesce(v.api_key,'') as api_key_legacy, v.created_at, v.updated_at, "
    "(exists (select 1 from mem.llm_model m where m.user_id=v.user_id "
    " and m.vendor_id=v.id and m.is_default)) as is_default "
    "from mem.llm_vendor v "
)

_MODEL_COLS = "id, vendor_id, model_id, label, max_output, coalesce(concurrency,1) as concurrency, is_default, enabled, created_at"


# ── 供应商 CRUD ─────────────────────────────────────────────────────────────

def list_vendors(user_id: str = "") -> dict[str, Any]:
    uid = user_id or DEFAULT_USER
    ensure_schema()
    rows = _rows(_VENDOR_SELECT + "where v.user_id=%s order by v.created_at asc, v.id asc", (uid,))
    return {"ok": True, "items": [_vendor_view(r) for r in rows]}


def _get_vendor_row(uid: str, vendor_id: str) -> dict[str, Any] | None:
    return _one(_VENDOR_SELECT + "where v.user_id=%s and v.id=%s", (uid, vendor_id or ""))


def _slug(name: str) -> str:
    out = "".join(ch.lower() if ch.isalnum() or ch in ("-", "_") else "-" for ch in name)
    while "--" in out:
        out = out.replace("--", "-")
    return out.strip("-_")[:40]


def create_vendor(user_id: str, body: dict[str, Any]) -> dict[str, Any]:
    uid = user_id or DEFAULT_USER
    ensure_schema()
    b = body if isinstance(body, dict) else {}
    name = str(b.get("name") or "").strip()[:MAX_NAME]
    base_url = str(b.get("base_url") or "").strip().rstrip("/")[:MAX_BASE_URL]
    if not name:
        raise ValueError("name 必填")
    if not base_url:
        raise ValueError("base_url 必填")
    if not (base_url.startswith("http://") or base_url.startswith("https://")):
        raise ValueError("base_url 必须以 http:// 或 https:// 开头")
    protocol = str(b.get("protocol") or "openai").strip()[:20] or "openai"
    api_key = str(b.get("api_key") or "").strip()
    enc = apikey_crypto.encrypt(api_key) if api_key else ""
    vid = "vend-" + secrets.token_hex(6)
    prefix = _slug(name) or "vendor"
    vendor_key = (prefix + "-" + secrets.token_hex(3))[:60]
    _exec(
        "insert into mem.llm_vendor "
        "(id,user_id,vendor_key,name,base_url,auth_style,api_key,api_key_enc,protocol,status,meta) "
        "values (%s,%s,%s,%s,%s,'bearer','',%s,%s,'active','{}'::jsonb)",
        (vid, uid, vendor_key, name, base_url, enc, protocol),
    )
    log.info("ai vendor created id=%s name=%s has_key=%s protocol=%s",
             vid, name, bool(enc), protocol)
    row = _get_vendor_row(uid, vid) or {
        "id": vid, "name": name, "base_url": base_url, "api_key_enc": enc,
        "protocol": protocol, "is_default": False, "created_at": None,
    }
    return {"ok": True, "vendor": _vendor_view(row)}


def update_vendor(user_id: str, vendor_id: str, body: dict[str, Any]) -> dict[str, Any]:
    """N14 编辑供应商：name/base_url/protocol/api_key 可选。

    - `api_key` 缺省/None/空串 → **保留旧密文**（不重加密、不清空）；
      传非空新值 → 重新 Fernet 加密写入 api_key_enc，旧明文列 api_key 恒清空；
    - 响应只回 `key_masked`（绝不回明文/密文）；日志只记 has_key/key_rotated；
    - 校验同 create：name 必填、base_url 必填且 http(s):// 开头、protocol 默认 openai。
    """
    uid = user_id or DEFAULT_USER
    ensure_schema()
    row = _get_vendor_row(uid, vendor_id)
    if not row:
        raise ValueError("供应商不存在")
    b = body if isinstance(body, dict) else {}
    name = str(row.get("name") or row.get("vendor_key") or "")
    base_url = str(row.get("base_url") or "")
    protocol = str(row.get("protocol") or "openai")
    enc = str(row.get("api_key_enc") or "")
    if "name" in b:
        name = str(b.get("name") or "").strip()[:MAX_NAME]
        if not name:
            raise ValueError("name 必填")
    if "base_url" in b:
        base_url = str(b.get("base_url") or "").strip().rstrip("/")[:MAX_BASE_URL]
        if not base_url:
            raise ValueError("base_url 必填")
        if not (base_url.startswith("http://") or base_url.startswith("https://")):
            raise ValueError("base_url 必须以 http:// 或 https:// 开头")
    if "protocol" in b:
        protocol = str(b.get("protocol") or "openai").strip()[:20] or "openai"
    key_rotated = False
    if "api_key" in b:
        new_key = str(b.get("api_key") or "").strip()
        if new_key:
            enc = apikey_crypto.encrypt(new_key)
            key_rotated = True
    _exec(
        "update mem.llm_vendor set name=%s, base_url=%s, protocol=%s, "
        "api_key_enc=%s, api_key='', updated_at=now() where user_id=%s and id=%s",
        (name, base_url, protocol, enc, uid, vendor_id),
    )
    log.info("ai vendor updated id=%s name=%s protocol=%s key_rotated=%s has_key=%s",
             vendor_id, name, protocol, key_rotated, bool(enc))
    vrow = _get_vendor_row(uid, vendor_id) or {
        "id": vendor_id, "name": name, "base_url": base_url, "api_key_enc": enc,
        "protocol": protocol, "is_default": False, "created_at": None,
    }
    return {"ok": True, "vendor": _vendor_view(vrow)}


def delete_vendor(user_id: str, vendor_id: str, force: bool = False) -> dict[str, Any]:
    """N14 删除供应商。

    - 有模型且未 force → ConflictError（409）可读错误「请先删除/迁移模型或 force=true」；
    - `force=true`：该供应商下模型无一为默认时级联物理删 `mem.llm_model` 行 + vendor 行；
      含默认模型 → ValueError（400）「请先切换默认模型」，不删任何数据；
    - 不触碰 `mem.ai_chat_session`/`ai_chat_message`（会话 model_id 保留，仅本地模型不再可选）；
    - 不存在/非本用户 → 404「供应商不存在」；重复删除同 404（无软删）。
    """
    uid = user_id or DEFAULT_USER
    ensure_schema()
    row = _get_vendor_row(uid, vendor_id)
    if not row:
        raise ValueError("供应商不存在")
    models = _rows(
        "select id, is_default, enabled from mem.llm_model where user_id=%s and vendor_id=%s",
        (uid, vendor_id),
    ) or []
    if models:
        if not force:
            raise ConflictError(
                f"该供应商下还有 {len(models)} 个模型，请先删除/迁移模型；或传 force=true 级联删除"
            )
        if any(bool(m.get("is_default")) for m in models):
            raise ValueError("该供应商包含默认模型，请先切换默认模型后再删除")
        _exec("delete from mem.llm_model where user_id=%s and vendor_id=%s", (uid, vendor_id))
    _exec("delete from mem.llm_vendor where user_id=%s and id=%s", (uid, vendor_id))
    deleted_models = len(models)
    log.info("ai vendor deleted id=%s forced=%s deleted_models=%d",
             vendor_id, bool(force), deleted_models)
    return {"ok": True, "deleted": True, "id": vendor_id, "deleted_models": deleted_models}


# ── 模型 CRUD ───────────────────────────────────────────────────────────────

def list_models(user_id: str = "", vendor_id: str = "") -> dict[str, Any]:
    uid = user_id or DEFAULT_USER
    ensure_schema()
    sql = f"select {_MODEL_COLS} from mem.llm_model where user_id=%s"
    params: list[Any] = [uid]
    vid = (vendor_id or "").strip()
    if vid:
        sql += " and vendor_id=%s"
        params.append(vid)
    sql += " order by is_default desc, model_id asc, id asc"
    rows = _rows(sql, tuple(params))
    return {"ok": True, "items": [_model_view(r) for r in rows]}


def _get_model_row(uid: str, model_pk: str) -> dict[str, Any] | None:
    return _one(
        f"select {_MODEL_COLS} from mem.llm_model where user_id=%s and id=%s",
        (uid, model_pk or ""),
    )


def create_model(user_id: str, body: dict[str, Any]) -> dict[str, Any]:
    uid = user_id or DEFAULT_USER
    ensure_schema()
    b = body if isinstance(body, dict) else {}
    vendor_id = str(b.get("vendor_id") or "").strip()
    model = str(b.get("model") or "").strip()[:200]
    if not vendor_id:
        raise ValueError("vendor_id 必填")
    if not model:
        raise ValueError("model 必填")
    vendor = _one("select id from mem.llm_vendor where user_id=%s and id=%s", (uid, vendor_id))
    if not vendor:
        raise ValueError("供应商不存在")
    dup = _one(
        "select id from mem.llm_model where user_id=%s and vendor_id=%s and model_id=%s",
        (uid, vendor_id, model),
    )
    if dup:
        raise ValueError("该供应商下已存在同名模型")
    label = str(b.get("label") or "").strip()[:200] or model
    try:
        max_tokens = int(b.get("max_tokens") or 0)
    except (TypeError, ValueError):
        raise ValueError("max_tokens 必须是整数")
    if max_tokens < 0:
        raise ValueError("max_tokens 不能为负")
    is_default = bool(b.get("is_default"))
    mid = "mdl-" + secrets.token_hex(6)
    _exec(
        "insert into mem.llm_model "
        "(id,user_id,vendor_id,model_id,label,max_output,is_default,enabled) "
        "values (%s,%s,%s,%s,%s,%s,%s,true)",
        (mid, uid, vendor_id, model, label, max_tokens, is_default),
    )
    if is_default:
        _exec("update mem.llm_model set is_default=false where user_id=%s and id<>%s", (uid, mid))
    log.info("ai model created id=%s vendor=%s model=%s default=%s",
             mid, vendor_id, model, is_default)
    row = _get_model_row(uid, mid) or {
        "id": mid, "vendor_id": vendor_id, "model_id": model, "label": label,
        "max_output": max_tokens, "is_default": is_default, "enabled": True,
        "created_at": None,
    }
    return {"ok": True, "model": _model_view(row)}


def set_model_default(user_id: str, model_pk: str) -> dict[str, Any]:
    uid = user_id or DEFAULT_USER
    ensure_schema()
    row = _get_model_row(uid, model_pk)
    if not row:
        raise ValueError("模型不存在")
    _exec("update mem.llm_model set is_default=false where user_id=%s and id<>%s", (uid, model_pk))
    _exec(
        "update mem.llm_model set is_default=true, enabled=true, updated_at=now() "
        "where user_id=%s and id=%s",
        (uid, model_pk),
    )
    row = _get_model_row(uid, model_pk) or {**row, "is_default": True, "enabled": True}
    return {"ok": True, "model": _model_view(row)}


def _parse_bool(value: Any, field: str = "enabled") -> bool:
    """宽松但可读的布尔解析：bool / 0|1 / true|false|yes|no|on|off 字符串；其余 400。"""
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        s = value.strip().lower()
        if s in ("true", "1", "yes", "on"):
            return True
        if s in ("false", "0", "no", "off"):
            return False
    raise ValueError(f"{field} 必须是布尔值")


def _parse_max_tokens(value: Any) -> int:
    """max_tokens 必须是 0..1_000_000 的整数（拒绝 bool/浮点/非数字字符串）。"""
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        raise ValueError("max_tokens 必须是整数")
    try:
        n = int(value)
    except (TypeError, ValueError):
        raise ValueError("max_tokens 必须是整数")
    if n < 0 or n > MAX_TOKENS_LIMIT:
        raise ValueError("max_tokens 必须在 0..1000000 之间")
    return n


def update_model(user_id: str, model_pk: str, body: dict[str, Any]) -> dict[str, Any]:
    """N14 编辑模型：label（`name` 为同义别名，label 优先）/max_tokens/enabled 可选。

    - max_tokens 对应 `mem.llm_model.max_output`，必须为 0..1_000_000 整数；
    - 默认模型禁止禁用（`enabled=false`）→ ValueError（400）「请先切换默认模型」；
    - 返回 Model 视图（`name` = label||model）。
    """
    uid = user_id or DEFAULT_USER
    ensure_schema()
    row = _get_model_row(uid, model_pk)
    if not row:
        raise ValueError("模型不存在")
    b = body if isinstance(body, dict) else {}
    label = str(row.get("label") or "")
    try:
        max_tokens = int(row.get("max_output") or 0)
    except (TypeError, ValueError):
        max_tokens = 0
    enabled = bool(row.get("enabled", True))
    if "label" in b or "name" in b:
        raw_label = b.get("label") if "label" in b else b.get("name")
        label = str(raw_label or "").strip()[:200]
    if "max_tokens" in b:
        max_tokens = _parse_max_tokens(b.get("max_tokens"))
    if "enabled" in b:
        new_enabled = _parse_bool(b.get("enabled"))
        if not new_enabled and bool(row.get("is_default")):
            raise ValueError("默认模型不能禁用，请先切换默认模型")
        enabled = new_enabled
    _exec(
        "update mem.llm_model set label=%s, max_output=%s, enabled=%s, updated_at=now() "
        "where user_id=%s and id=%s",
        (label, max_tokens, enabled, uid, model_pk),
    )
    log.info("ai model updated id=%s label=%s max_tokens=%s enabled=%s",
             model_pk, label, max_tokens, enabled)
    mrow = _get_model_row(uid, model_pk) or {
        **row, "label": label, "max_output": max_tokens, "enabled": enabled,
    }
    return {"ok": True, "model": _model_view(mrow)}


def set_model_enabled(user_id: str, model_pk: str, enabled: bool) -> dict[str, Any]:
    """N14 便利接口：启用/禁用模型（禁用默认模型同样 400「先切换默认模型」；幂等）。"""
    return update_model(user_id, model_pk, {"enabled": bool(enabled)})


def delete_model(user_id: str, model_pk: str) -> dict[str, Any]:
    """N14 删除模型：默认模型拒删（400「先切换默认模型」），普通模型物理删 mem.llm_model 行。

    - 不存在/非本用户 → 404「模型不存在」；重复删除同 404；
    - 不物理删会话/消息；历史会话里的 model_id 若指向已删行，按既有 chat 解析口径处理（解析失败/回落）。
    """
    uid = user_id or DEFAULT_USER
    ensure_schema()
    row = _get_model_row(uid, model_pk)
    if not row:
        raise ValueError("模型不存在")
    if bool(row.get("is_default")):
        raise ValueError("默认模型不能删除，请先切换默认模型")
    _exec("delete from mem.llm_model where user_id=%s and id=%s", (uid, model_pk))
    log.info("ai model deleted id=%s vendor=%s", model_pk, row.get("vendor_id"))
    return {"ok": True, "deleted": True, "id": model_pk}


def set_vendor_default(user_id: str, vendor_id: str, model: str = "") -> dict[str, Any]:
    uid = user_id or DEFAULT_USER
    ensure_schema()
    if not _get_vendor_row(uid, vendor_id):
        raise ValueError("供应商不存在")
    mid = ""
    wanted = str(model or "").strip()
    if wanted:
        row = _one(
            "select id from mem.llm_model where user_id=%s and vendor_id=%s "
            "and (model_id=%s or id=%s) limit 1",
            (uid, vendor_id, wanted, wanted),
        )
        if not row:
            raise ValueError(f"该供应商下不存在模型：{wanted}")
        mid = str(row.get("id") or "")
    else:
        row = _one(
            "select id from mem.llm_model where user_id=%s and vendor_id=%s and enabled "
            "order by is_free desc, priority_order asc, model_id asc limit 1",
            (uid, vendor_id),
        )
        if not row:
            raise ValueError("该供应商还没有模型，请先新增模型")
        mid = str(row.get("id") or "")
    set_model_default(uid, mid)
    vrow = _get_vendor_row(uid, vendor_id) or {"id": vendor_id, "is_default": True}
    log.info("ai vendor default set vendor=%s model=%s", vendor_id, mid)
    return {"ok": True, "vendor": _vendor_view(vrow)}


# ── 连通性测试（可注入 _probe_http 供离线测试）─────────────────────────────

def _probe_http(url: str, headers: dict[str, str], method: str = "GET",
                body: dict[str, Any] | None = None, timeout: float = 12.0) -> Any:
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read(400_000)
    return json.loads(raw.decode("utf-8", "replace"))


def _auth_headers(auth_style: str, key: str, *, json_body: bool = False) -> dict[str, str]:
    headers = {"Accept": "application/json"}
    if json_body:
        headers["Content-Type"] = "application/json"
    if key:
        if auth_style == "header":
            headers["x-api-key"] = key
        else:
            headers["Authorization"] = f"Bearer {key}"
    return headers


def _redact(msg: str, key: str) -> str:
    text = str(msg or "")
    if key and key in text:
        text = text.replace(key, _mask_key(key))
    return text[:300]


def _vendor_key_plain(row: dict[str, Any]) -> str:
    # 密文列优先；历史明文列只用于兼容旧行，处理后仍只在内存使用。
    return apikey_crypto.decrypt(str(row.get("api_key_enc") or "")) or str(row.get("api_key_legacy") or "")


def _probe_vendor_row(row: dict[str, Any], model: str = "") -> dict[str, Any]:
    base = str(row.get("base_url") or "").rstrip("/")
    key = _vendor_key_plain(row)
    style = str(row.get("auth_style") or "bearer")
    t0 = time.monotonic()
    try:
        if model:
            url = base + "/chat/completions"
            headers = _auth_headers(style, key, json_body=True)
            payload = {
                "model": model,
                "messages": [{"role": "user", "content": "ping"}],
                "max_tokens": 8,
                "stream": False,
            }
            _probe_http(url, headers, method="POST", body=payload)
            latency = int((time.monotonic() - t0) * 1000)
            log.info("ai probe vendor=%s model=%s reachable=True latency_ms=%s",
                     row.get("id"), model, latency)
            return {"ok": True, "reachable": True, "latency_ms": latency, "model": model}
        url = base + "/models"
        headers = _auth_headers(style, key)
        data = _probe_http(url, headers, method="GET")
        items = data.get("data") if isinstance(data, dict) else data
        models: list[str] = []
        for item in items or []:
            if isinstance(item, dict) and item.get("id"):
                models.append(str(item["id"])[:200])
            elif isinstance(item, str) and item:
                models.append(item[:200])
        latency = int((time.monotonic() - t0) * 1000)
        log.info("ai probe vendor=%s reachable=True latency_ms=%s models=%d",
                 row.get("id"), latency, len(models))
        return {"ok": True, "reachable": True, "latency_ms": latency, "models": models[:100]}
    except Exception as exc:  # noqa: BLE001 - 任何网络/解析错误都折成可读错误返回
        latency = int((time.monotonic() - t0) * 1000)
        err = _redact(f"{type(exc).__name__}: {exc}", key)
        log.info("ai probe vendor=%s reachable=False latency_ms=%s error=%s",
                 row.get("id"), latency, err)
        return {"ok": True, "reachable": False, "latency_ms": latency, "error": err}


def probe_vendor(user_id: str, vendor_id: str, model: str = "") -> dict[str, Any]:
    uid = user_id or DEFAULT_USER
    ensure_schema()
    row = _get_vendor_row(uid, vendor_id)
    if not row:
        raise ValueError("供应商不存在")
    wanted = str(model or "").strip()
    model_name = wanted
    if wanted:
        # 允许传模型主键或模型名；主键就转成发给 LLM 的 model_id
        m = _one(
            "select model_id from mem.llm_model where user_id=%s and vendor_id=%s "
            "and (id=%s or model_id=%s) limit 1",
            (uid, vendor_id, wanted, wanted),
        )
        if m:
            model_name = str(m.get("model_id") or wanted)
    return _probe_vendor_row(row, model_name)


def probe_model(user_id: str, model_pk: str) -> dict[str, Any]:
    uid = user_id or DEFAULT_USER
    ensure_schema()
    row = _get_model_row(uid, model_pk)
    if not row:
        raise ValueError("模型不存在")
    vendor = _get_vendor_row(uid, str(row.get("vendor_id") or ""))
    if not vendor:
        raise ValueError("供应商不存在")
    out = _probe_vendor_row(vendor, str(row.get("model_id") or ""))
    out["model"] = str(row.get("model_id") or "")
    return out


# ── N12：供应商模型发现 POST /console/api/ai/vendors/{id}/discover ───────────

DISCOVER_MAX_MODELS = 200
DISCOVER_MODEL_ID_MAX = 200
DISCOVER_APPLY_MAX = 50
DISCOVER_TIMEOUT = 8.0


def _norm_model_key(value: Any) -> str:
    """apply 去重口径：去首尾空白 + 不区分大小写。"""
    return str(value or "").strip().lower()


def _parse_discover_models(data: Any) -> list[dict[str, Any]]:
    """解析 OpenAI /models 响应（{data:[{id, owned_by?}]} 或直接 list）→ 去重、≤200、id≤200。"""
    items = data.get("data") if isinstance(data, dict) else data
    if not isinstance(items, list):
        raise ValueError("响应不是 OpenAI models 格式（缺少 data 数组）")
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in items:
        if isinstance(item, dict):
            mid = str(item.get("id") or "").strip()[:DISCOVER_MODEL_ID_MAX]
            owned = str(item.get("owned_by") or "").strip()[:120]
        elif isinstance(item, str):
            mid = item.strip()[:DISCOVER_MODEL_ID_MAX]
            owned = ""
        else:
            continue
        if not mid:
            continue
        key = mid.lower()
        if key in seen:
            continue
        seen.add(key)
        rec: dict[str, Any] = {"id": mid}
        if owned:
            rec["owned_by"] = owned
        out.append(rec)
        if len(out) >= DISCOVER_MAX_MODELS:
            break
    return out


def discover_vendor(user_id: str, vendor_id: str, apply: bool = False) -> dict[str, Any]:
    """用 vendor 已存 base_url/key GET {base_url}/models；默认只预览，apply=true 才新增本地模型。

    口径（docs/spec/ai-chat-api-20261225.md · N12 节）：
    - 网络/HTTP/解析错误 → {ok:true, reachable:false, latency_ms, error:已脱敏}（同 probe_vendor）；
    - vendor 不存在 → ValueError("供应商不存在")（路由 404）；
    - apply=true：本地 mem.llm_model 不存在（vendor_id+model 去空格不区分大小写）的前 ≤50 条
      按 create_model 规则新增（enabled、is_default=false、max_tokens=0），不动已有/默认模型；
    - 响应/日志绝不回显 key 明文（错误文案经 _redact 掩码）。
    """
    uid = user_id or DEFAULT_USER
    ensure_schema()
    row = _get_vendor_row(uid, vendor_id)
    if not row:
        raise ValueError("供应商不存在")
    base = str(row.get("base_url") or "").rstrip("/")
    if not base:
        raise ValueError("供应商未配置 base_url")
    key = _vendor_key_plain(row)
    style = str(row.get("auth_style") or "bearer")
    t0 = time.monotonic()
    try:
        data = _probe_http(base + "/models", _auth_headers(style, key), method="GET",
                           timeout=DISCOVER_TIMEOUT)
        models = _parse_discover_models(data)
    except Exception as exc:  # noqa: BLE001 - 网络/解析错误折成可读且脱敏的结果
        latency = int((time.monotonic() - t0) * 1000)
        err = _redact(f"{type(exc).__name__}: {exc}", key)
        log.info("ai discover vendor=%s reachable=False latency_ms=%s error=%s",
                 row.get("id"), latency, err)
        return {"ok": True, "reachable": False, "latency_ms": latency, "error": err}
    latency = int((time.monotonic() - t0) * 1000)
    out: dict[str, Any] = {"ok": True, "reachable": True, "latency_ms": latency,
                           "models": models, "count": len(models), "apply": bool(apply)}
    if not apply:
        log.info("ai discover vendor=%s reachable=True latency_ms=%s count=%d apply=False",
                 row.get("id"), latency, len(models))
        return out
    existing_rows = _rows(
        "select model_id from mem.llm_model where user_id=%s and vendor_id=%s",
        (uid, vendor_id),
    ) or []
    existing = {_norm_model_key(r.get("model_id")) for r in existing_rows if isinstance(r, dict)}
    added_models: list[dict[str, Any]] = []
    for m in models:
        if len(added_models) >= DISCOVER_APPLY_MAX:
            break
        norm = _norm_model_key(m.get("id"))
        if not norm or norm in existing:
            continue
        existing.add(norm)
        try:
            created = create_model(uid, {
                "vendor_id": vendor_id, "model": str(m.get("id") or ""),
                "label": str(m.get("id") or ""), "max_tokens": 0, "is_default": False,
            })
        except ValueError:
            continue
        mv = created.get("model") or {}
        added_models.append({
            "id": str(mv.get("id") or ""),
            "model": str(mv.get("model") or m.get("id") or ""),
        })
    out["discovered"] = len(models)
    out["added"] = len(added_models)
    out["skipped"] = max(0, len(models) - len(added_models))
    out["added_models"] = added_models
    log.info("ai discover vendor=%s reachable=True discovered=%d added=%d",
             row.get("id"), len(models), len(added_models))
    return out


# ── 路由（/console/api/ai/*）───────────────────────────────────────────────

def _err(error: str, status: int = 400) -> JSONResponse:
    return JSONResponse({"ok": False, "error": error}, status_code=status)


def _status_for(exc: ValueError) -> int:
    if isinstance(exc, ConflictError):
        return 409
    return 404 if "不存在" in str(exc) else 400


def register_ai_models(mcp) -> None:  # noqa: ANN001
    async def _body(request: Request) -> dict[str, Any]:
        try:
            b = await request.json()
        except Exception:  # noqa: BLE001
            return {}
        return b if isinstance(b, dict) else {}

    def _uid(request: Request) -> str:
        u = getattr(request.state, "user", None) or request.query_params.get("user") or DEFAULT_USER
        return str(u)

    async def vendors_list(request: Request) -> JSONResponse:
        return JSONResponse(list_vendors(_uid(request)))

    async def vendor_create(request: Request) -> JSONResponse:
        try:
            return JSONResponse(create_vendor(_uid(request), await _body(request)))
        except ValueError as exc:
            return _err(str(exc), _status_for(exc))
        except Exception:  # noqa: BLE001
            log.exception("ai vendor create failed")
            return _err("新增供应商失败，请查看服务日志", 500)

    async def vendor_test(request: Request) -> JSONResponse:
        vid = str(request.path_params.get("id") or "")
        b = await _body(request)
        try:
            return JSONResponse(probe_vendor(_uid(request), vid, str(b.get("model") or "")))
        except ValueError as exc:
            return _err(str(exc), _status_for(exc))
        except Exception:  # noqa: BLE001
            log.exception("ai vendor test failed id=%s", vid)
            return _err("连通性测试失败，请查看服务日志", 500)

    async def vendor_discover(request: Request) -> JSONResponse:
        vid = str(request.path_params.get("id") or "")
        b = await _body(request)
        raw_apply = b.get("apply") if "apply" in b else request.query_params.get("apply")
        apply_flag = raw_apply is True or str(raw_apply or "").strip().lower() in (
            "1", "true", "yes", "on")
        try:
            return JSONResponse(discover_vendor(_uid(request), vid, apply_flag))
        except ValueError as exc:
            return _err(str(exc), _status_for(exc))
        except Exception:  # noqa: BLE001
            log.exception("ai vendor discover failed id=%s", vid)
            return _err("模型发现失败，请查看服务日志", 500)

    async def vendor_update(request: Request) -> JSONResponse:
        vid = str(request.path_params.get("id") or "")
        try:
            return JSONResponse(update_vendor(_uid(request), vid, await _body(request)))
        except ValueError as exc:
            return _err(str(exc), _status_for(exc))
        except Exception:  # noqa: BLE001
            log.exception("ai vendor update failed id=%s", vid)
            return _err("修改供应商失败，请查看服务日志", 500)

    async def vendor_delete(request: Request) -> JSONResponse:
        vid = str(request.path_params.get("id") or "")
        b = await _body(request)
        raw_force = b.get("force") if "force" in b else request.query_params.get("force")
        force_flag = raw_force is True or str(raw_force or "").strip().lower() in FORCE_TRUE_VALUES
        try:
            return JSONResponse(delete_vendor(_uid(request), vid, force_flag))
        except ValueError as exc:
            return _err(str(exc), _status_for(exc))
        except Exception:  # noqa: BLE001
            log.exception("ai vendor delete failed id=%s", vid)
            return _err("删除供应商失败，请查看服务日志", 500)

    async def vendor_default(request: Request) -> JSONResponse:
        vid = str(request.path_params.get("id") or "")
        b = await _body(request)
        try:
            return JSONResponse(set_vendor_default(_uid(request), vid, str(b.get("model") or "")))
        except ValueError as exc:
            return _err(str(exc), _status_for(exc))
        except Exception:  # noqa: BLE001
            log.exception("ai vendor default failed id=%s", vid)
            return _err("设置默认供应商失败，请查看服务日志", 500)

    async def models_list(request: Request) -> JSONResponse:
        return JSONResponse(list_models(_uid(request), str(request.query_params.get("vendor_id") or "")))

    async def model_create(request: Request) -> JSONResponse:
        try:
            return JSONResponse(create_model(_uid(request), await _body(request)))
        except ValueError as exc:
            return _err(str(exc), _status_for(exc))
        except Exception:  # noqa: BLE001
            log.exception("ai model create failed")
            return _err("新增模型失败，请查看服务日志", 500)

    async def model_default(request: Request) -> JSONResponse:
        mid = str(request.path_params.get("id") or "")
        try:
            return JSONResponse(set_model_default(_uid(request), mid))
        except ValueError as exc:
            return _err(str(exc), _status_for(exc))
        except Exception:  # noqa: BLE001
            log.exception("ai model default failed id=%s", mid)
            return _err("设置默认模型失败，请查看服务日志", 500)

    async def model_update(request: Request) -> JSONResponse:
        mid = str(request.path_params.get("id") or "")
        try:
            return JSONResponse(update_model(_uid(request), mid, await _body(request)))
        except ValueError as exc:
            return _err(str(exc), _status_for(exc))
        except Exception:  # noqa: BLE001
            log.exception("ai model update failed id=%s", mid)
            return _err("修改模型失败，请查看服务日志", 500)

    async def model_delete(request: Request) -> JSONResponse:
        mid = str(request.path_params.get("id") or "")
        try:
            return JSONResponse(delete_model(_uid(request), mid))
        except ValueError as exc:
            return _err(str(exc), _status_for(exc))
        except Exception:  # noqa: BLE001
            log.exception("ai model delete failed id=%s", mid)
            return _err("删除模型失败，请查看服务日志", 500)

    async def model_enable(request: Request) -> JSONResponse:
        mid = str(request.path_params.get("id") or "")
        try:
            return JSONResponse(set_model_enabled(_uid(request), mid, True))
        except ValueError as exc:
            return _err(str(exc), _status_for(exc))
        except Exception:  # noqa: BLE001
            log.exception("ai model enable failed id=%s", mid)
            return _err("启用模型失败，请查看服务日志", 500)

    async def model_disable(request: Request) -> JSONResponse:
        mid = str(request.path_params.get("id") or "")
        try:
            return JSONResponse(set_model_enabled(_uid(request), mid, False))
        except ValueError as exc:
            return _err(str(exc), _status_for(exc))
        except Exception:  # noqa: BLE001
            log.exception("ai model disable failed id=%s", mid)
            return _err("禁用模型失败，请查看服务日志", 500)

    async def model_test(request: Request) -> JSONResponse:
        mid = str(request.path_params.get("id") or "")
        try:
            return JSONResponse(probe_model(_uid(request), mid))
        except ValueError as exc:
            return _err(str(exc), _status_for(exc))
        except Exception:  # noqa: BLE001
            log.exception("ai model test failed id=%s", mid)
            return _err("模型连通性测试失败，请查看服务日志", 500)

    mcp.custom_route("/console/api/ai/vendors", methods=["GET"])(vendors_list)
    mcp.custom_route("/console/api/ai/vendors", methods=["POST"])(vendor_create)
    mcp.custom_route("/console/api/ai/vendors/{id}", methods=["PUT"])(vendor_update)
    mcp.custom_route("/console/api/ai/vendors/{id}", methods=["PATCH"])(vendor_update)
    mcp.custom_route("/console/api/ai/vendors/{id}", methods=["DELETE"])(vendor_delete)
    mcp.custom_route("/console/api/ai/vendors/{id}/test", methods=["POST"])(vendor_test)
    mcp.custom_route("/console/api/ai/vendors/{id}/discover", methods=["POST"])(vendor_discover)
    mcp.custom_route("/console/api/ai/vendors/{id}/default", methods=["POST"])(vendor_default)
    mcp.custom_route("/console/api/ai/models", methods=["GET"])(models_list)
    mcp.custom_route("/console/api/ai/models", methods=["POST"])(model_create)
    mcp.custom_route("/console/api/ai/models/{id}", methods=["PUT"])(model_update)
    mcp.custom_route("/console/api/ai/models/{id}", methods=["PATCH"])(model_update)
    mcp.custom_route("/console/api/ai/models/{id}", methods=["DELETE"])(model_delete)
    mcp.custom_route("/console/api/ai/models/{id}/default", methods=["POST"])(model_default)
    mcp.custom_route("/console/api/ai/models/{id}/enable", methods=["POST"])(model_enable)
    mcp.custom_route("/console/api/ai/models/{id}/disable", methods=["POST"])(model_disable)
    mcp.custom_route("/console/api/ai/models/{id}/test", methods=["POST"])(model_test)
    log.info("ai models routes registered: vendors/models")
