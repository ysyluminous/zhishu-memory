"""外部采集器推送面（winTool 等）：``POST /api/wintool/v1/sessions``。

由来（2026-12-11 用户拍板）：本机常驻工具**不该直连记忆库**——凭据散落各机、
库结构一改全体炸。改由记忆服务自己开一个窄接口，采集方只拿
``url + api key``（面板里填 ip/端口/key，像配 OSS 那样），把增量会话推过来。

契约（与 tools/sync_sessions.py 完全同口径，服务端重算幂等键，不信任客户端）：

* 请求体::

      {"source": "catpaw", "dry_run": false,
       "items": [{ "id": "catpaw:<uuid>", "external_id": "<uuid>",
                   "title": "", "project": "", "cwd": "", "model": "",
                   "created_at": "ISO8601", "updated_at": "ISO8601",
                   "snippet": "", "hash": "", "meta": {},
                   "messages": [{"seq": 1, "role": "user", "kind": "text",
                                 "created_at": "ISO8601", "text": "..."}] }]}

* 响应::

      {"ok": true, "source": "catpaw", "convs": 2, "messages": 57,
       "new_messages": 57, "dry_run": false}

* 幂等：消息 omni_id 由 ``session_sources.message_id(band, source, id, seq, role)``
  在服务端计算，号段只用已登记的 Pi/Paseo/catpaw 三段（omnihist 1..7.2e16 之外）；
  同一条重推命中主键即跳过，不产生副本。

边界（红线）：
- 只写 ``mem.conv`` / ``mem.conv_message``，只 INSERT + 按主键 UPSERT；
  不删不改其它来源的行，不动标题摘要保护（summary_ai='true' 不被覆盖）。
- 单批硬上限：8 MB / 200 会话 / 20000 条消息，超限整批 413，不做「截断后写入」。
- 无有效 key 一律 401（resolve_user 的现成口径，require_key 关闭时按默认用户）。
- 审计只记条数与来源，**不记正文**；日志落 ``logs/ingest-api.jsonl``。
"""
from __future__ import annotations

import json
import logging
import os
import time
from pathlib import Path
from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse

from . import service
from .config import BASE, require_key_now
from .session_sources import (
    CATPAW_BAND, PASEO_BAND, PI_BAND, message_id, parse_ts, sha,
)

log = logging.getLogger("dsh-zhishu-memory.ingest")

# 已登记的号段（未登记来源一律拒收：宁缺毋滥，避免撞 omnihist 号段）
BANDS = {"pi": PI_BAND, "paseo": PASEO_BAND, "catpaw": CATPAW_BAND}

MAX_BODY = 8 * 1024 * 1024
MAX_CONVS = 200
MAX_MESSAGES = 20000
TEXT_LIMIT = 200_000           # 单条正文上限，超出截断（正常会话远小于此）

_AUDIT_LOG = BASE / "logs" / "ingest-api.jsonl"

# 与 tools/sync_sessions.py 同源：已 AI 摘要的会话重扫不覆盖 title/snippet
UPSERT_CONV = """
insert into mem.conv
  (id, source, external_id, title, project, cwd, model,
   created_at, updated_at, message_count, snippet, hash, user_id, meta)
values (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb)
on conflict (id) do update set
  source = excluded.source,
  external_id = excluded.external_id,
  title = case when mem.conv.meta->>'summary_ai' = 'true'
               then mem.conv.title
               else coalesce(nullif(trim(excluded.title),''), mem.conv.title) end,
  project = excluded.project,
  cwd = excluded.cwd,
  model = coalesce(nullif(trim(excluded.model),''), mem.conv.model),
  created_at = coalesce(excluded.created_at, mem.conv.created_at),
  updated_at = coalesce(excluded.updated_at, mem.conv.updated_at),
  message_count = greatest(excluded.message_count, mem.conv.message_count),
  snippet = case when mem.conv.meta->>'summary_ai' = 'true'
                 then mem.conv.snippet else excluded.snippet end,
  hash = excluded.hash,
  meta = excluded.meta || jsonb_strip_nulls(jsonb_build_object(
            'summary_ai', mem.conv.meta->'summary_ai',
            'summary_at', mem.conv.meta->'summary_at',
            'summary_model', mem.conv.meta->'summary_model'))
"""

INSERT_MESSAGE = """
insert into mem.conv_message
  (omni_id, conversation_id, seq, role, kind, created_at, text, content_hash, meta, synced_at)
values (%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb, now())
on conflict (omni_id) do nothing
"""


def _audit(**kw: Any) -> None:
    """审计只记条数/来源/耗时，永不记正文。写失败不影响主流程。"""
    try:
        _AUDIT_LOG.parent.mkdir(parents=True, exist_ok=True)
        with _AUDIT_LOG.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"ts": int(time.time()), "source": "ingest_api", **kw},
                                ensure_ascii=False, default=str) + "\n")
    except Exception:  # noqa: BLE001
        pass


def _bad(error: str, status: int = 400, **extra: Any) -> JSONResponse:
    return JSONResponse({"ok": False, "error": error, **extra}, status_code=status)


def _clip_text(value: Any) -> str:
    return ("" if value is None else str(value))[:TEXT_LIMIT]


def _normalize_conv(raw: dict) -> dict[str, Any]:
    """把客户端条目收敛成写库形态；缺字段给安全默认，不猜内容。"""
    conv_id = str(raw.get("id") or "").strip()
    msgs_raw = raw.get("messages") or []
    messages = []
    for i, m in enumerate(msgs_raw, start=1):
        seq = m.get("seq")
        seq = int(seq) if isinstance(seq, int) else i
        messages.append({
            "seq": seq,
            "role": str(m.get("role") or "user").strip()[:16],
            "kind": str(m.get("kind") or "text").strip()[:16],
            "created_at": parse_ts(m.get("created_at")),
            "text": _clip_text(m.get("text")),
            "content_hash": sha(_clip_text(m.get("text"))),
            "meta": m.get("meta") if isinstance(m.get("meta"), dict) else {},
        })
    return {
        "id": conv_id,
        "external_id": str(raw.get("external_id") or conv_id).strip(),
        "title": _clip_text(raw.get("title"))[:60],
        "project": _clip_text(raw.get("project"))[:120],
        "cwd": _clip_text(raw.get("cwd"))[:400],
        "model": _clip_text(raw.get("model"))[:120],
        "created_at": parse_ts(raw.get("created_at")),
        "updated_at": parse_ts(raw.get("updated_at")),
        "message_count": len(messages),
        "snippet": _clip_text(raw.get("snippet"))[:300],
        "hash": str(raw.get("hash") or "").strip()[:64],
        "meta": raw.get("meta") if isinstance(raw.get("meta"), dict) else {},
        "messages": messages,
    }


async def ingest_sessions(request: Request) -> JSONResponse:
    """接收一批会话，落 mem.conv / mem.conv_message（幂等）。"""
    started = time.time()
    client = str(request.headers.get("x-client") or "")[:80]
    user = service.resolve_user(request.headers.get("x-api-key"), client=client)
    if not user:
        _audit(event="denied", client=client)
        return _bad("无效或缺少 API key", 401)

    length = request.headers.get("content-length") or ""
    if length.isdigit() and int(length) > MAX_BODY:
        return _bad(f"body 超过 {MAX_BODY} 字节上限", 413)
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return _bad("body 必须是 JSON")
    if not isinstance(body, dict):
        return _bad("body 必须是 JSON 对象")

    source = str(body.get("source") or "").strip().lower()
    band = BANDS.get(source)
    if not band:
        return _bad(f"未知来源 {source!r}（仅支持 {sorted(BANDS)}）")
    items = body.get("items")
    if not isinstance(items, list):
        return _bad("items 必须是数组")
    # 空批只允许 dry_run：给「验 key / 连通性自检」用（不写库、不猜内容）。
    # 非 dry_run 的空批仍是噪音请求，照旧拒绝。
    if not items and not body.get("dry_run"):
        return _bad("items 必须是非空数组（自检请带 dry_run=true）")
    if len(items) > MAX_CONVS:
        return _bad(f"单批最多 {MAX_CONVS} 个会话", 413)

    convs = [_normalize_conv(x) for x in items if isinstance(x, dict)]
    total_msgs = sum(len(c["messages"]) for c in convs)
    if total_msgs > MAX_MESSAGES:
        return _bad(f"单批最多 {MAX_MESSAGES} 条消息", 413)
    if any(not c["id"] for c in convs):
        return _bad("每个会话必须有 id")

    dry_run = bool(body.get("dry_run"))
    dsn = (os.getenv("MEM_DSN") or "").strip()
    if not dsn:
        return _bad("服务端未配置 MEM_DSN", 500)
    try:
        import psycopg
        with psycopg.connect(dsn, connect_timeout=8) as conn:
            with conn.cursor() as cur:
                if dry_run:
                    known = set()
                    if total_msgs:
                        cur.execute(
                            "select omni_id from mem.conv_message where omni_id = any(%s)",
                            ([message_id(band, source, c["id"], m["seq"], m["role"])
                              for c in convs for m in c["messages"]],))
                        known = {int(r[0]) for r in cur.fetchall()}
                    new_msgs = total_msgs - len(known)
                    return JSONResponse({
                        "ok": True, "dry_run": True, "source": source,
                        "convs": len(convs), "messages": total_msgs,
                        "new_convs_hint": None, "new_messages": new_msgs,
                        "user": user["id"],
                    })

                conv_n = msg_n = new_msg_n = 0
                for c in convs:
                    cur.execute(UPSERT_CONV, (
                        c["id"], source, c["external_id"], c["title"],
                        c["project"], c["cwd"], c["model"],
                        c["created_at"], c["updated_at"], c["message_count"],
                        c["snippet"], c["hash"], user["id"],
                        json.dumps(c["meta"], ensure_ascii=False),
                    ))
                    conv_n += 1
                    rows = [(
                        message_id(band, source, c["id"], m["seq"], m["role"]),
                        c["id"], m["seq"], m["role"], m["kind"],
                        m["created_at"], m["text"], m["content_hash"],
                        json.dumps(m["meta"], ensure_ascii=False),
                    ) for m in c["messages"]]
                    if rows:
                        cur.executemany(INSERT_MESSAGE, rows)
                        msg_n += len(rows)
                        # 真实新增数以主键冲突为准（executemany 不回报行数）
                        cur.execute(
                            "select count(*) from mem.conv_message where omni_id = any(%s)",
                            ([r[0] for r in rows],))
                        new_msg_n += int(cur.fetchone()[0])
                conn.commit()
        took_ms = int((time.time() - started) * 1000)
        _audit(event="ingest", client=client, user=user["id"], key_name=user.get("key_name"),
               batch_source=source, convs=conv_n, messages=msg_n,
               matched=new_msg_n, took_ms=took_ms)
        return JSONResponse({
            "ok": True, "dry_run": False, "source": source,
            "convs": conv_n, "messages": msg_n, "matched_existing": new_msg_n,
            "user": user["id"], "took_ms": took_ms,
        })
    except Exception as exc:  # noqa: BLE001
        log.exception("ingest failed source=%s", source)
        retryable = type(exc).__name__ in ("OperationalError", "InterfaceError")
        return _bad(f"{type(exc).__name__}: {exc}", 503 if retryable else 400,
                    retryable=retryable)


async def ping(_request: Request) -> JSONResponse:
    """连通性探针：只报服务在位与是否需要 key，不吐任何数据。"""
    return JSONResponse({"ok": True, "service": "wintool-ingest",
                         "require_key": require_key_now(),
                         "sources": sorted(BANDS)})


def register_ingest(mcp) -> None:  # noqa: ANN001
    """挂到服务本体（与 register_conv_tools 同一处）。"""
    mcp.custom_route("/api/wintool/v1/ping", methods=["GET"])(ping)
    mcp.custom_route("/api/wintool/v1/sessions", methods=["POST"])(ingest_sessions)
