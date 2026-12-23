"""Memory Provider 契约（纯标准库 dataclass + 抽象基类，零副作用）。"""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import asdict, dataclass, field
from typing import Any


def _as_str_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [t.strip() for t in value.split(",") if t.strip()]
    if isinstance(value, (list, tuple, set)):
        return [str(t).strip() for t in value if str(t).strip()]
    return [str(value).strip()] if str(value).strip() else []


@dataclass
class MemoryItem:
    """一条待写入/读出的记忆。

    text 是正文；其余字段与现有 `service.remember` / `mem.doc` 口径对齐。
    provider 私有选项放 metadata（例如 self provider 支持 force_new / idem_key /
    conversation_id）。
    """

    text: str = ""
    kind: str = "event"
    title: str = ""
    topics: list[str] = field(default_factory=list)
    source: str = ""
    anchor: str = ""
    path: str = ""
    user_id: str = ""
    scope: str = "personal"
    supersedes: str = ""
    priority: int | None = None
    pin: bool | None = None
    project: str = ""
    mandatory: bool | None = None
    review_on: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.text = str(self.text or "")
        self.kind = str(self.kind or "event")
        self.title = str(self.title or "")
        self.topics = _as_str_list(self.topics)
        self.source = str(self.source or "")
        self.anchor = str(self.anchor or "")
        self.path = str(self.path or "")
        self.user_id = str(self.user_id or "")
        self.scope = str(self.scope or "personal")
        self.supersedes = str(self.supersedes or "")
        self.project = str(self.project or "")
        self.review_on = str(self.review_on or "")
        if not isinstance(self.metadata, dict):
            self.metadata = dict(self.metadata or {})

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "MemoryItem":
        known = {f for f in cls.__dataclass_fields__}
        return cls(**{k: v for k, v in (data or {}).items() if k in known})


@dataclass
class SearchQuery:
    """检索请求；字段与 `service.search` 对齐，provider 私有选项放 metadata。"""

    query: str
    user_id: str = ""
    scope: str = "auto"
    limit: int = 10
    kind: str = ""
    include_pending: bool = False
    include_conversations: bool = True
    include_history: bool = False
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.query = str(self.query or "")
        self.user_id = str(self.user_id or "")
        self.scope = str(self.scope or "auto")
        self.limit = int(self.limit)
        self.kind = str(self.kind or "")
        self.include_pending = bool(self.include_pending)
        self.include_conversations = bool(self.include_conversations)
        self.include_history = bool(self.include_history)
        if not isinstance(self.metadata, dict):
            self.metadata = dict(self.metadata or {})

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class SearchHit:
    """一条检索命中；provider 差异字段放 metadata。"""

    id: str = ""
    path: str = ""
    title: str = ""
    snippet: str = ""
    kind: str = ""
    score: float = 0.0
    source: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any], *, source: str = "") -> "SearchHit":
        """把现有 service 结果行（dict）归一成 SearchHit；多余字段收进 metadata。"""
        d = dict(data or {})
        known = {f for f in cls.__dataclass_fields__}
        extra = {k: v for k, v in d.items() if k not in known}
        hit_id = str(d.get("id") or d.get("path") or d.get("doc_id") or "")
        path = str(d.get("path") or d.get("id") or "")
        title = str(d.get("title") or "")
        snippet = str(d.get("snippet") or d.get("summary") or d.get("body") or "")
        try:
            score = float(d.get("score") or 0.0)
        except (TypeError, ValueError):
            score = 0.0
        return cls(
            id=hit_id,
            path=path,
            title=title,
            snippet=snippet,
            kind=str(d.get("kind") or ""),
            score=score,
            source=source or str(d.get("source") or ""),
            metadata=extra,
        )


@dataclass(frozen=True)
class ProviderCapabilities:
    """provider 能力声明：工作流按能力降级，不假设所有 provider 都有全部特性。"""

    name: str = ""
    rules: bool = False
    graph: bool = False
    reversible: bool = False
    pending: bool = False
    multi_tenant: bool = False

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


class MemoryProvider(ABC):
    """Memory Provider 抽象基类。"""

    name: str = "abstract"

    @abstractmethod
    def remember(self, item: MemoryItem) -> dict[str, Any]:
        """写入一条记忆，返回 provider 结果（至少含 ok 字段）。"""

    @abstractmethod
    def search(self, query: SearchQuery) -> list[SearchHit]:
        """检索相关记忆。"""

    @abstractmethod
    def recall(self, query: SearchQuery) -> list[SearchHit]:
        """上下文召回（含规则/注入块等 provider 特有召回面；无该能力时退化为 search）。"""

    @abstractmethod
    def forget(self, item_id: str, *, user_id: str = "", reason: str = "",
               actor: str = "") -> dict[str, Any]:
        """删除/作废一条记忆（provider 可逆时应为软删）。"""

    @abstractmethod
    def list(self, *, user_id: str = "", kind: str = "", path_prefix: str = "",
             limit: int = 50, include_pending: bool = False) -> list[MemoryItem]:
        """确定性列举记忆（不走向量/全文检索）。"""

    @abstractmethod
    def health(self) -> dict[str, Any]:
        """探活（至少含 ok 字段）。"""

    @abstractmethod
    def capabilities(self) -> ProviderCapabilities:
        """返回能力声明。"""
