"""Provider 注册表：`MEMORY_PROVIDER` 选择 provider，默认 `self`。"""
from __future__ import annotations

import os
import threading
from typing import Callable

from .contract import MemoryProvider

DEFAULT_PROVIDER = "self"
ENV_VAR = "MEMORY_PROVIDER"

_FACTORIES: dict[str, Callable[[], MemoryProvider]] = {}
_INSTANCES: dict[str, MemoryProvider] = {}
_LOCK = threading.Lock()


def _normalize(name: str | None) -> str:
    return (name or "").strip().lower()


def register_provider(name: str, factory: Callable[[], MemoryProvider], *,
                      overwrite: bool = False) -> str:
    """注册 provider 工厂（零参可调用，返回 MemoryProvider 实例）。

    重名默认报错；测试或显式替换时传 overwrite=True。
    """
    key = _normalize(name)
    if not key:
        raise ValueError("provider 名称不能为空")
    if not callable(factory):
        raise TypeError("provider factory 必须可调用（零参返回 MemoryProvider）")
    with _LOCK:
        if key in _FACTORIES and not overwrite:
            raise ValueError(f"provider 已注册：{key}（覆盖请传 overwrite=True）")
        _FACTORIES[key] = factory
        _INSTANCES.pop(key, None)
    return key


def _builtin_factories() -> dict[str, Callable[[], MemoryProvider]]:
    # 延迟导入：导入 registry 时不拉起 service/config 等有副作用的模块
    from .providers.hyatlas_provider import HyAtlasProvider
    from .providers.self_provider import SelfProvider

    return {"self": SelfProvider, "hyatlas": HyAtlasProvider}


def _factory_for(name: str) -> Callable[[], MemoryProvider] | None:
    with _LOCK:
        fac = _FACTORIES.get(name)
    if fac is not None:
        return fac
    return _builtin_factories().get(name)


def available_providers() -> list[str]:
    with _LOCK:
        names = set(_FACTORIES.keys())
    names.update(_builtin_factories().keys())
    return sorted(names)


def get_provider(name: str | None = None) -> MemoryProvider:
    """按显式 name 或环境变量 MEMORY_PROVIDER（缺省 self）取 provider 单例。"""
    resolved = _normalize(name or os.environ.get(ENV_VAR) or DEFAULT_PROVIDER)
    factory = _factory_for(resolved)
    if factory is None:
        raise ValueError(
            f"未知 Memory Provider：{resolved!r}；可选：{', '.join(available_providers())}"
        )
    with _LOCK:
        inst = _INSTANCES.get(resolved)
        if inst is None:
            inst = factory()
            if not isinstance(inst, MemoryProvider):
                raise TypeError(f"provider {resolved!r} 的工厂未返回 MemoryProvider 实例")
            _INSTANCES[resolved] = inst
    return inst


def reset_provider_cache() -> None:
    """清空实例缓存（测试用；不注销已注册工厂）。"""
    with _LOCK:
        _INSTANCES.clear()
