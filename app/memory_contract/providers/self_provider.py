"""self provider：懒加载包装现有 dsh-zhishu-memory 服务函数（不复制业务逻辑）。"""
from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from typing import Any, Callable

from ..contract import MemoryItem, MemoryProvider, ProviderCapabilities, SearchHit, SearchQuery

DEFAULT_HEALTH_URL = "http://127.0.0.1:41012/health"
HEALTH_URL_ENV = "MEM_SELF_HEALTH_URL"
HEALTH_TIMEOUT_ENV = "MEM_SELF_HEALTH_TIMEOUT"
DEFAULT_HEALTH_TIMEOUT = 2.0


class SelfProvider(MemoryProvider):
    """默认 provider：全部委派给 `app.service` / 现有模块，只在契约层做适配。"""

    name = "self"

    def __init__(
        self,
        service_module: Any | None = None,
        trash_module: Any | None = None,
        opener: Callable[..., Any] | None = None,
    ) -> None:
        self._service_module = service_module
        self._trash_module = trash_module
        self._opener = opener

    # ---- 懒加载依赖（import 时不碰 service/config/DB） ----
    @property
    def _svc(self) -> Any:
        if self._service_module is None:
            from app import service as _service
            self._service_module = _service
        return self._service_module

    def _trash(self) -> Any:
        if self._trash_module is None:
            from app import trash_tools as _trash_tools
            self._trash_module = _trash_tools
        return self._trash_module

    def _default_user(self) -> str:
        try:
            from app.config import DEFAULT_USER
            return str(DEFAULT_USER or "owner")
        except Exception:
            return "owner"

    def _user(self, user_id: str = "") -> str:
        return (user_id or "").strip() or self._default_user()

    # ---- MemoryProvider 实现 ----
    def remember(self, item: MemoryItem) -> dict[str, Any]:
        md = item.metadata or {}
        return self._svc.remember(
            self._user(item.user_id),
            item.text,
            kind=item.kind or "event",
            title=item.title,
            topics=",".join(item.topics),
            source=item.source,
            anchor=item.anchor,
            supersedes=item.supersedes,
            force_new=bool(md.get("force_new", False)),
            idem_key=str(md.get("idem_key") or ""),
            conversation_id=str(md.get("conversation_id") or ""),
            priority=item.priority,
            pin=item.pin,
            project=item.project,
            mandatory=item.mandatory,
            review_on=item.review_on,
        )

    def search(self, query: SearchQuery) -> list[SearchHit]:
        raw = self._svc.search(
            query.query,
            self._user(query.user_id),
            limit=query.limit,
            scope=query.scope,
            include_pending=query.include_pending,
            include_conversations=query.include_conversations,
            include_history=query.include_history,
            kind=query.kind,
        )
        results = (raw or {}).get("results") or []
        return [SearchHit.from_dict(r, source="search") for r in results]

    def recall(self, query: SearchQuery) -> list[SearchHit]:
        md = query.metadata or {}
        raw = self._svc.gate(
            query.query,
            self._user(query.user_id),
            limit=query.limit,
            include_pending=query.include_pending,
            mode=str(md.get("mode") or "fast"),
        )
        rules = (raw or {}).get("rules") or []
        results = (raw or {}).get("results") or []
        hits = [SearchHit.from_dict(r, source="rule") for r in rules]
        hits.extend(SearchHit.from_dict(r, source="recall") for r in results)
        return hits

    def forget(self, item_id: str, *, user_id: str = "", reason: str = "",
               actor: str = "") -> dict[str, Any]:
        return self._trash().soft_delete(
            "doc",
            item_id,
            (reason or "").strip() or "memory_contract forget",
            actor=actor or "",
            user_id=self._user(user_id),
        )

    def list(self, *, user_id: str = "", kind: str = "", path_prefix: str = "",
             limit: int = 50, include_pending: bool = False) -> list[MemoryItem]:
        raw = self._svc.doc_list(
            self._user(user_id),
            kind=kind,
            path_prefix=path_prefix,
            limit=limit,
            include_pending=include_pending,
        )
        docs = (raw or {}).get("docs") or []
        out: list[MemoryItem] = []
        for d in docs:
            out.append(MemoryItem(
                text="",
                kind=str(d.get("kind") or ""),
                title=str(d.get("title") or ""),
                path=str(d.get("path") or ""),
                user_id=user_id,
                metadata={
                    "snippet": d.get("snippet") or "",
                    "updated_at": d.get("updated_at"),
                },
            ))
        return out

    def health(self) -> dict[str, Any]:
        url = (os.environ.get(HEALTH_URL_ENV) or DEFAULT_HEALTH_URL).strip()
        try:
            timeout = float(os.environ.get(HEALTH_TIMEOUT_ENV) or DEFAULT_HEALTH_TIMEOUT)
        except (TypeError, ValueError):
            timeout = DEFAULT_HEALTH_TIMEOUT
        opener = self._opener or urllib.request.urlopen
        try:
            with opener(url, timeout=timeout) as resp:
                status = int(getattr(resp, "status", 0) or resp.getcode() or 0)
                raw = resp.read().decode("utf-8", "replace")
            try:
                body = json.loads(raw)
            except Exception:
                body = {"raw": raw[:200]}
            return {
                "ok": 200 <= status < 300 and bool(body.get("ok", True)),
                "provider": self.name,
                "url": url,
                "status": status,
                "detail": body,
            }
        except Exception as exc:  # noqa: BLE001 —— 探活失败必须返回结构化结果而非抛出
            return {
                "ok": False,
                "provider": self.name,
                "url": url,
                "status": int(getattr(exc, "code", 0) or 0),
                "error": f"{type(exc).__name__}: {exc}",
            }

    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(
            name=self.name,
            rules=True,
            graph=True,
            reversible=True,
            pending=True,
            multi_tenant=True,
        )
