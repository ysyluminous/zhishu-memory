"""HyAtlas REST Memory Provider 适配器（MEMORY_PROVIDER=hyatlas）。

API 参考：D:\\temp\\ai\\dsh-zhishu-memory\\hyatlas\\readme_api.md（HyAtlas-Memory v4）。
映射：
    remember -> POST /api/v1/add
    search   -> POST /api/v1/search
    list     -> POST /api/v1/list
    forget   -> POST /api/v1/forget
    health   -> GET  /healthz
能力声明：graph=True, rules=False, reversible=True, pending=False, multi_tenant=False。
只依赖标准库（urllib）；传输/HTTP 错误抛 HyAtlasError，health 永不抛（返回 ok=False）。
"""
from __future__ import annotations

import json
import os
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable

from ..contract import MemoryItem, MemoryProvider, ProviderCapabilities, SearchHit, SearchQuery

DEFAULT_URL = "http://127.0.0.1:19528"
URL_ENV = "HYATLAS_URL"
TIMEOUT_ENV = "HYATLAS_TIMEOUT"
DEFAULT_TIMEOUT = 10.0
DEFAULT_AGENT_ID = "default"

_SEARCH_CHANNELS = ("now", "pages", "profile", "proactive", "experiences", "normal")


class HyAtlasError(RuntimeError):
    """HyAtlas 调用失败（网络/超时/HTTP 非 2xx/响应非 JSON）。"""

    def __init__(self, message: str, *, status: int = 0) -> None:
        super().__init__(message)
        self.status = int(status or 0)


class HyAtlasProvider(MemoryProvider):
    name = "hyatlas"

    def __init__(
        self,
        base_url: str | None = None,
        *,
        timeout: float | None = None,
        opener: Callable[..., Any] | None = None,
    ) -> None:
        raw = base_url if base_url is not None else (os.environ.get(URL_ENV) or DEFAULT_URL)
        self.base_url = str(raw).strip().rstrip("/")
        if timeout is not None:
            self.timeout = float(timeout)
        else:
            try:
                self.timeout = float(os.environ.get(TIMEOUT_ENV) or DEFAULT_TIMEOUT)
            except (TypeError, ValueError):
                self.timeout = DEFAULT_TIMEOUT
        self._opener = opener

    # ---- HTTP 底层 ----
    def _request(self, method: str, path: str, *, payload: dict | None = None,
                 query: dict | None = None, timeout: float | None = None) -> dict:
        url = self.base_url + path
        if query:
            url += "?" + urllib.parse.urlencode({k: v for k, v in query.items() if v is not None})
        data = None
        headers = {"Accept": "application/json"}
        if payload is not None:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        opener = self._opener or urllib.request.urlopen
        try:
            with opener(req, timeout=timeout if timeout is not None else self.timeout) as resp:
                status = int(getattr(resp, "status", 0) or resp.getcode() or 0)
                raw = resp.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read().decode("utf-8", "replace")[:200]
            except Exception:
                pass
            raise HyAtlasError(f"HTTP {exc.code}: {detail}", status=exc.code) from exc
        except Exception as exc:  # 超时 / 连接失败
            raise HyAtlasError(f"{type(exc).__name__}: {exc}") from exc
        if not (200 <= status < 300):
            raise HyAtlasError(f"HTTP {status}: {raw[:200]}", status=status)
        if not raw.strip():
            return {}
        try:
            parsed = json.loads(raw)
        except Exception as exc:
            raise HyAtlasError(f"响应不是合法 JSON: {raw[:120]}", status=status) from exc
        return parsed if isinstance(parsed, dict) else {"data": parsed}

    # ---- 映射 ----
    def remember(self, item: MemoryItem) -> dict[str, Any]:
        md = dict(item.metadata or {})
        user_id = item.user_id or str(md.get("user_id") or "")
        agent_id = str(md.get("agent_id") or DEFAULT_AGENT_ID)
        session_id = str(md.get("session_id") or "")
        meta = {k: v for k, v in md.items() if k not in ("agent_id", "session_id", "user_id")}
        for key in ("kind", "title", "topics", "source", "anchor", "path", "project"):
            val = getattr(item, key, None)
            if val:
                meta[key] = val
        if item.supersedes:
            meta["supersedes"] = item.supersedes
        body: dict[str, Any] = {"text": item.text, "user_id": user_id, "agent_id": agent_id}
        if session_id:
            body["session_id"] = session_id
        if meta:
            body["metadata"] = meta
        resp = self._request("POST", "/api/v1/add", payload=body)
        return {
            "ok": bool(resp.get("success", True)),
            "id": str(resp.get("memory_id") or ""),
            "extraction_status": resp.get("extraction_status", ""),
            "raw": resp,
        }

    def search(self, query: SearchQuery) -> list[SearchHit]:
        if (query.scope or "").lower() == "public":
            # HyAtlas 只有 user_id/agent_id 归属记忆，没有公共语料
            return []
        md = dict(query.metadata or {})
        user_id = query.user_id or str(md.get("user_id") or "")
        agent_id = str(md.get("agent_id") or DEFAULT_AGENT_ID)
        body: dict[str, Any] = {"query": query.query, "limit": query.limit}
        if user_id:
            body["user_id"] = user_id
            body["user_ids"] = [user_id]
        if agent_id:
            body["agent_id"] = agent_id
            body["agent_ids"] = [agent_id]
        for key in ("layer", "min_score", "reader", "session_id"):
            if md.get(key) not in (None, ""):
                body[key] = md[key]
        resp = self._request("POST", "/api/v1/search", payload=body)
        return self._flatten_search(resp, limit=query.limit)

    def recall(self, query: SearchQuery) -> list[SearchHit]:
        # HyAtlas 没有 gate/规则/待审，recall 退化为普通 search（能力声明 rules=False）
        return self.search(query)

    def forget(self, item_id: str, *, user_id: str = "", reason: str = "",
               actor: str = "", agent_id: str = "") -> dict[str, Any]:
        # HyAtlas /api/v1/forget 按 text 匹配（旧条正文/条目），不是按 memory_id 删除
        body = {
            "text": item_id,
            "user_id": user_id,
            "agent_id": agent_id or DEFAULT_AGENT_ID,
            "reason": reason,
        }
        resp = self._request("POST", "/api/v1/forget", payload=body)
        return {
            "ok": True,
            "forgotten": int(resp.get("forgotten") or 0),
            "derived": int(resp.get("derived") or 0),
            "pages": int(resp.get("pages") or 0),
            "edges": int(resp.get("edges") or 0),
            "raw": resp,
        }

    def list(self, *, user_id: str = "", kind: str = "", path_prefix: str = "",
             limit: int = 50, include_pending: bool = False,
             agent_id: str = "") -> list[MemoryItem]:
        body: dict[str, Any] = {"limit": int(limit), "offset": 0}
        if user_id:
            body["user_id"] = user_id
        if agent_id:
            body["agent_id"] = agent_id
        if kind:
            # HyAtlas 的 kind 对应 layer（l1_profile/l3_fact/...）；直接透传作 layer
            body["layer"] = kind
        resp = self._request("POST", "/api/v1/list", payload=body)
        rows = resp.get("memories") or resp.get("rows") or []
        out: list[MemoryItem] = []
        for r in rows if isinstance(rows, list) else []:
            if not isinstance(r, dict):
                continue
            out.append(MemoryItem(
                text=str(r.get("content") or r.get("text") or ""),
                kind=str(r.get("layer") or ""),
                title=str(r.get("title") or ""),
                path=str(r.get("memory_id") or ""),
                user_id=str(r.get("user_id") or user_id or ""),
                metadata={
                    "id": r.get("memory_id"),
                    "agent_id": r.get("agent_id"),
                    "gmt_created": r.get("gmt_created"),
                    "layer": r.get("layer"),
                    "raw": r,
                },
            ))
        return out

    def health(self) -> dict[str, Any]:
        try:
            with (self._opener or urllib.request.urlopen)(
                self.base_url + "/healthz", timeout=min(self.timeout, 5.0)
            ) as resp:
                status = int(getattr(resp, "status", 0) or resp.getcode() or 0)
                raw = resp.read().decode("utf-8", "replace")
            try:
                body = json.loads(raw)
            except Exception:
                body = {"raw": raw[:200]}
            return {
                "ok": 200 <= status < 300 and str(body.get("status", "")).lower() == "ok",
                "provider": self.name,
                "url": self.base_url,
                "status": status,
                "detail": body,
            }
        except Exception as exc:  # noqa: BLE001 —— 探活失败必须返回结构结果
            return {
                "ok": False,
                "provider": self.name,
                "url": self.base_url,
                "status": int(getattr(exc, "code", 0) or 0),
                "error": f"{type(exc).__name__}: {exc}",
            }

    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(
            name=self.name,
            rules=False,
            graph=True,
            reversible=True,
            pending=False,
            multi_tenant=False,
        )

    # ---- 内部 ----
    @staticmethod
    def _flatten_search(resp: dict, *, limit: int = 10) -> list[SearchHit]:
        memories = resp.get("memories")
        hits: list[SearchHit] = []
        if isinstance(memories, dict):
            order = [c for c in (resp.get("order") or []) if isinstance(c, str)]
            channels = order + [c for c in memories.keys() if c not in order]
            for channel in channels:
                rows = memories.get(channel)
                if not isinstance(rows, list):
                    continue
                for r in rows:
                    if not isinstance(r, dict):
                        continue
                    item = r.get("memory")
                    r = item if isinstance(item, dict) else r
                    hits.append(SearchHit(
                        id=str(r.get("memory_id") or r.get("id") or ""),
                        title=str(r.get("title") or ""),
                        snippet=str(r.get("content") or ""),
                        kind=str(r.get("layer") or channel or ""),
                        score=float(r.get("score") or 0.0),
                        source="hyatlas",
                        metadata={
                            "channel": channel,
                            "layer": r.get("layer"),
                            "gmt_created": r.get("gmt_created"),
                            "user_id": r.get("user_id"),
                            "agent_id": r.get("agent_id"),
                        },
                    ))
        elif isinstance(memories, list):
            for r in memories:
                if isinstance(r, dict):
                    hits.append(SearchHit(
                        id=str(r.get("memory_id") or r.get("id") or ""),
                        snippet=str(r.get("content") or ""),
                        kind=str(r.get("layer") or ""),
                        score=float(r.get("score") or 0.0),
                        source="hyatlas",
                    ))
        now = resp.get("now")
        if isinstance(now, dict) and now.get("text"):
            hits.insert(0, SearchHit(
                id="now",
                title="Now",
                snippet=str(now.get("text") or ""),
                kind="now",
                score=0.0,
                source="hyatlas",
                metadata={"channel": "now", "updated": now.get("updated")},
            ))
        cap = max(1, int(limit))
        return hits[:cap]
