"""可插拔 Memory Provider SPI（服务提供者接口）。

契约先行：默认 `self` provider 包现有 dsh-zhishu-memory 服务（懒加载，不复制业务逻辑），
后续可注册外部 provider（如 HyAtlas REST）并通过环境变量 `MEMORY_PROVIDER` 切换。

本包只依赖标准库；导入本包不会触发数据库连接、配置加载或网络请求。
"""
from __future__ import annotations

from .contract import (
    MemoryItem,
    MemoryProvider,
    ProviderCapabilities,
    SearchHit,
    SearchQuery,
)
from .registry import (
    DEFAULT_PROVIDER,
    ENV_VAR,
    available_providers,
    get_provider,
    register_provider,
    reset_provider_cache,
)

__all__ = [
    "DEFAULT_PROVIDER",
    "ENV_VAR",
    "MemoryItem",
    "MemoryProvider",
    "ProviderCapabilities",
    "SearchHit",
    "SearchQuery",
    "available_providers",
    "get_provider",
    "register_provider",
    "reset_provider_cache",
]
