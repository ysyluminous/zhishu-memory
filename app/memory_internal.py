"""内部类型化记忆接口（方案 C 控制面；供 zhishu-agent 的 HttpMemoryAdapter 调用）。

与对外 MCP 工具（gate/search/doc_get/remember）读同一底层 service.*，不是第二真源：
- 鉴权：`Authorization: Bearer <MEM_AGENT_SERVICE_TOKEN>` 或 `x-agent-token`；
  token 未配置时 fail-closed 503（不裸奔）。
- trace：请求头/body `trace_id` 原样回显，并写入日志（不打印正文/密钥）。
- 路由（不挂 /console/api，不走 ConsoleAuthMiddleware）：
    POST /internal/memory/context/assemble   {query, limit?, budget_tokens?, source?}
    POST /internal/memory/search             {query, limit?, scope?, kind?}
    GET  /internal/memory/doc/{doc_id}?max_chars=
    POST /internal/memory/remember           {text, kind?, title?, topics?, anchor?, idempotency_key?, source?, auto_review?}
    GET  /internal/memory/ping
"""
from __future__ import annotations

import asyncio
import hmac
import logging
import os
import secrets
from typing import Any

from starlette.requests import Request

from . import service
from .config import DEFAULT_USER
from .json_out import SafeJSONResponse as JSONResponse

log = logging.getLogger("zhishu-memory.memory_internal")

# agent 通道 kind 白名单（2027-01-01 写回治理 P2）：只收「结论/知识类」实体；
# event 流水不从这里进（走 mem 会话层 ingest_event / conversation_sync），
# 避免引擎公告与事件流水淹掉检索池（存量 tool/* dump 的增量侧对应措施）。
_AGENT_KINDS = {"decision", "rule", "redline", "postmortem", "artifact", "note"}


def _tokens() -> tuple[str, str, str]:
    """(owner, read, write) 三档令牌；未单独配置 read/write 时回落 owner。"""
    owner = (os.getenv("MEM_AGENT_SERVICE_TOKEN") or "").strip()
    read = (os.getenv("MEM_AGENT_SERVICE_TOKEN_READ") or "").strip() or owner
    write = (os.getenv("MEM_AGENT_SERVICE_TOKEN_WRITE") or "").strip() or owner
    return owner, read, write


def _auth_error(request: Request, need: str = "read") -> JSONResponse | None:
    owner, read_tok, write_tok = _tokens()
    if not owner and not read_tok and not write_tok:
        return JSONResponse({"ok": False, "error": "internal memory API 未配置 MEM_AGENT_SERVICE_TOKEN"}, status_code=503)
    got = (request.headers.get("x-agent-token") or "").strip()
    if not got:
        auth = (request.headers.get("authorization") or "").strip()
        if auth.lower().startswith("bearer "):
            got = auth[7:].strip()
    allowed = {write_tok} if need == "write" else {read_tok, write_tok}
    allowed.discard("")
    if not got or not any(hmac.compare_digest(got, t) for t in allowed):
        return JSONResponse({"ok": False, "error": f"unauthorized（需要 {need} 权限）"}, status_code=401)
    return None


def _is_noise_item(item: dict[str, Any]) -> bool:
    """检索池噪声：event 流水 与 tool/* dump（控制面/模型工具dump 不进检索池）。

    2027-01-01：service 检索 SQL 已按同一口径排除（noise_pool_sql，默认开），
    这里是双保险——即便 MEM_SEARCH_NOISE_FILTER=0 回退，internal 面仍不返回噪声。
    """
    if not isinstance(item, dict):
        return True
    rid = str(item.get("id") or item.get("path") or "")
    kind = str(item.get("kind") or "").lower()
    return kind == "event" or rid.startswith("tool/")


def _trace(request: Request, body: dict[str, Any] | None = None) -> str:
    raw = ""
    if isinstance(body, dict):
        raw = str(body.get("trace_id") or "")
    raw = raw or str(request.headers.get("x-trace-id") or "")
    return raw.strip()[:80] or f"mem-int-{secrets.token_hex(4)}"


def _estimate_tokens(text: str) -> int:
    return max(1, int(len(text or "") / 1.6))


def _shape_assemble(g: dict[str, Any], *, budget_tokens: int, limit: int) -> dict[str, Any]:
    max_chars = max(200, int(budget_tokens * 1.6))
    rules: list[dict[str, Any]] = []
    for r in (g.get("rules") or [])[:12]:
        if not isinstance(r, dict):
            continue
        title = str(r.get("title") or r.get("name") or "").strip()
        if not title:
            continue
        rules.append({
            "id": str(r.get("id") or r.get("path") or ""),
            "title": title[:120],
            "snippet": str(r.get("snippet") or r.get("summary") or "").replace("\n", " ").strip()[:180],
            "priority": r.get("priority"),
            "mandatory": bool(r.get("mandatory")),
        })
    docs: list[dict[str, Any]] = []
    citations: list[dict[str, Any]] = []
    for d in (g.get("results") or [])[: max(1, min(int(limit or 5), 10))]:
        if not isinstance(d, dict):
            continue
        did = str(d.get("id") or d.get("path") or "")
        if not did:
            continue
        if _is_noise_item(d):
            continue
        docs.append({
            "id": did, "title": str(d.get("title") or did)[:160],
            "kind": str(d.get("kind") or ""), "snippet": str(d.get("snippet") or "").replace("\n", " ").strip()[:220],
            "anchor": str(d.get("anchor") or ("mem.doc:" + did)),
        })
        citations.append({"doc_id": did, "title": str(d.get("title") or did)[:160],
                          "anchor": str(d.get("anchor") or ("mem.doc:" + did))})
    context_text = str(g.get("context") or "")
    truncated = len(context_text) > max_chars
    if truncated:
        context_text = context_text[:max_chars].rstrip() + "\n…（已按预算截断）"
    return {
        "context_text": context_text,
        "rules": rules,
        "docs": docs,
        "citations": citations,
        "truncated": truncated,
        "tokens": _estimate_tokens(context_text),
        "budget_tokens": int(budget_tokens),
        "chars": len(context_text),
        "trace_id_gate": g.get("trace_id"),
        "latency_ms": g.get("latency_ms"),
        "recall_mode": g.get("recall_mode") or "fast_index",
    }


def register_memory_internal(mcp) -> None:

    async def assemble(request: Request) -> JSONResponse:
        err = _auth_error(request)
        if err is not None:
            return err
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            return JSONResponse({"ok": False, "error": "body 必须是 JSON"}, status_code=400)
        body = body if isinstance(body, dict) else {}
        query = str(body.get("query") or "").strip()
        if not query:
            return JSONResponse({"ok": False, "error": "query 必填"}, status_code=400)
        trace_id = _trace(request, body)
        try:
            limit = max(1, min(int(body.get("limit") or 5), 10))
            budget = max(200, min(int(body.get("budget_tokens") or 1200), 8000))
        except (TypeError, ValueError):
            return JSONResponse({"ok": False, "error": "limit/budget_tokens 必须是整数"}, status_code=400)
        source = str(body.get("source") or "zhishu-agent")[:60]
        try:
            g = await asyncio.to_thread(
                lambda: service.gate(query, DEFAULT_USER, source=source, limit=limit, mode="fast")
            )
            result = _shape_assemble(g or {}, budget_tokens=budget, limit=limit)
            log.info("memory_internal assemble trace_id=%s chars=%s budget=%s truncated=%s",
                     trace_id, result["chars"], budget, result["truncated"])
            return JSONResponse({"ok": True, "result": result, "trace_id": trace_id})
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc), "trace_id": trace_id}, status_code=400)
        except Exception as exc:  # noqa: BLE001
            log.exception("memory_internal assemble failed trace_id=%s", trace_id)
            return JSONResponse({"ok": False, "error": f"{type(exc).__name__}: {exc}"[:300], "trace_id": trace_id}, status_code=500)

    async def search(request: Request) -> JSONResponse:
        err = _auth_error(request)
        if err is not None:
            return err
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            body = {}
        body = body if isinstance(body, dict) else {}
        query = str(body.get("query") or "").strip()
        if not query:
            return JSONResponse({"ok": False, "error": "query 必填"}, status_code=400)
        trace_id = _trace(request, body)
        try:
            limit = max(1, min(int(body.get("limit") or 5), 50))
        except (TypeError, ValueError):
            return JSONResponse({"ok": False, "error": "limit 必须是整数"}, status_code=400)
        scope = str(body.get("scope") or "auto")
        kind = str(body.get("kind") or "")
        try:
            res = await asyncio.to_thread(
                lambda: service.search(query, DEFAULT_USER, limit=limit, scope=scope, kind=kind)
            )
            # 控制面检索池收敛：event 流水与 tool/* dump 默认不进结果（2027-01-01 P2-b）。
            if isinstance(res, dict):
                for key in ("results", "rules"):
                    items = res.get(key)
                    if isinstance(items, list):
                        kept = [r for r in items if not _is_noise_item(r)]
                        if len(kept) != len(items):
                            log.info("memory_internal search filtered %s=%d->%d",
                                     key, len(items), len(kept))
                        res[key] = kept
                if isinstance(res.get("count"), int):
                    res["count"] = len(res.get("results") or [])
            log.info("memory_internal search trace_id=%s limit=%s scope=%s", trace_id, limit, scope)
            return JSONResponse({"ok": True, "result": res, "trace_id": trace_id})
        except Exception as exc:  # noqa: BLE001
            log.exception("memory_internal search failed trace_id=%s", trace_id)
            return JSONResponse({"ok": False, "error": f"{type(exc).__name__}: {exc}"[:300], "trace_id": trace_id}, status_code=500)

    async def doc(request: Request) -> JSONResponse:
        err = _auth_error(request)
        if err is not None:
            return err
        trace_id = _trace(request)
        # path converter 可能带回尾部斜杠/空白，清一下再查库
        doc_id = str(request.path_params.get("doc_id") or "").strip().strip("/")
        if not doc_id:
            return JSONResponse({"ok": False, "error": "doc_id 必填"}, status_code=400)
        try:
            max_chars = int(request.query_params.get("max_chars") or 12000)
        except ValueError:
            max_chars = 12000
        try:
            res = await asyncio.to_thread(lambda: service.doc_get(DEFAULT_USER, doc_id, max_chars=max(200, min(max_chars, 100000))))
            log.info("memory_internal doc trace_id=%s doc=%s ok=%s", trace_id, doc_id[:120], bool(res.get("ok")))
            return JSONResponse({"ok": True, "result": res, "trace_id": trace_id})
        except Exception as exc:  # noqa: BLE001
            log.exception("memory_internal doc failed trace_id=%s", trace_id)
            return JSONResponse({"ok": False, "error": f"{type(exc).__name__}: {exc}"[:300], "trace_id": trace_id}, status_code=500)

    async def remember(request: Request) -> JSONResponse:
        err = _auth_error(request, need="write")
        if err is not None:
            return err
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            return JSONResponse({"ok": False, "error": "body 必须是 JSON"}, status_code=400)
        body = body if isinstance(body, dict) else {}
        text = str(body.get("text") or "").strip()
        if not text:
            return JSONResponse({"ok": False, "error": "text 必填"}, status_code=400)
        kind = str(body.get("kind") or "note").strip().lower() or "note"
        if kind not in _AGENT_KINDS:
            return JSONResponse({
                "ok": False, "trace_id": _trace(request, body),
                "error": (f"kind 不在 agent 白名单（{kind}）：只收 {sorted(_AGENT_KINDS)}；"
                          "event 流水请走会话层 ingest_event / conversation_sync"),
            }, status_code=400)
        topics = str(body.get("topics") or "").strip()[:300]
        anchor = str(body.get("anchor") or "").strip()[:300]
        project = str(body.get("project") or "").strip()[:200]
        if not (topics or anchor or project):
            return JSONResponse({
                "ok": False, "trace_id": _trace(request, body),
                "error": "topics / anchor / project 至少填一项（便于检索归位与层级路由）",
            }, status_code=400)
        # 自动审核（2027-01-01 pending 治理）：agent 通道默认开——写完即用 review 的三项
        # 检查过滤，干净直接进正式区；不干净留在 pending/。显式传 auto_review=false 可关。
        raw_auto = body.get("auto_review")
        auto_review = True if raw_auto is None else str(raw_auto).strip().lower() in ("1", "true", "yes", "on")
        trace_id = _trace(request, body)
        try:
            res = await asyncio.to_thread(
                lambda: service.remember(
                    DEFAULT_USER, text,
                    kind=kind,
                    title=str(body.get("title") or "").strip()[:200],
                    topics=topics,
                    source=str(body.get("source") or "zhishu-agent").strip()[:80] or "zhishu-agent",
                    anchor=anchor,
                    idem_key=str(body.get("idempotency_key") or body.get("idem_key") or "").strip()[:200],
                    project=project,
                    auto_review=auto_review,
                )
            )
            log.info("memory_internal remember trace_id=%s ok=%s idem=%s auto_review=%s",
                     trace_id, bool(res.get("ok")), res.get("idem") or "", auto_review)
            return JSONResponse({"ok": True, "result": res, "trace_id": trace_id})
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc), "trace_id": trace_id}, status_code=400)
        except Exception as exc:  # noqa: BLE001
            log.exception("memory_internal remember failed trace_id=%s", trace_id)
            return JSONResponse({"ok": False, "error": f"{type(exc).__name__}: {exc}"[:300], "trace_id": trace_id}, status_code=500)

    async def ping(request: Request) -> JSONResponse:
        err = _auth_error(request)
        if err is not None:
            return err
        return JSONResponse({"ok": True, "server": "zhishu-memory", "service": "memory-internal",
                             "trace_id": _trace(request)})

    mcp.custom_route("/internal/memory/context/assemble", methods=["POST"])(assemble)
    mcp.custom_route("/internal/memory/search", methods=["POST"])(search)
    # doc_id 就是 mem.doc.path（cloud/<user>/xxx.md，必含斜杠），必须用 path
    # converter；单段 {doc_id} 对端上来的 %2F 解码后匹配不到，会 404。
    mcp.custom_route("/internal/memory/doc/{doc_id:path}", methods=["GET"])(doc)
    mcp.custom_route("/internal/memory/remember", methods=["POST"])(remember)
    mcp.custom_route("/internal/memory/ping", methods=["GET"])(ping)
