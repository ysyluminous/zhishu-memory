# 02 · Memory Provider 契约、Registry 与 self provider

- 代码目录：`app/memory_contract/`（纯标准库：dataclass + abc，仅 health 用 `urllib`）
- 入口：`from app.memory_contract import get_provider, register_provider, MemoryItem, SearchQuery, SearchHit, ProviderCapabilities, MemoryProvider`
- 单测：`python -m pytest tests/test_memory_contract.py -q`（17 passed，mock，不连库不连网络）

## 文件

| 文件 | 职责 |
|---|---|
| `contract.py` | `MemoryItem`（text/kind/title/topics/source/anchor/path/user_id/supersedes/priority/pin/project/mandatory/review_on/metadata）；`SearchQuery`（query/user_id/scope/limit/kind/include_pending/include_conversations/include_history/metadata）；`SearchHit`（id/path/title/snippet/kind/score/source/metadata + `from_dict` 归一 service 结果行）；`ProviderCapabilities`（name + rules/graph/reversible/pending/multi_tenant 布尔 + `as_dict`）；`MemoryProvider` 抽象方法 `remember/search/recall/forget/list/health/capabilities` |
| `registry.py` | `get_provider(name=None)`：显式 name > 环境变量 `MEMORY_PROVIDER` > 默认 `self`；实例按名缓存单例；`register_provider(name, factory, overwrite=False)`；`available_providers()`；`reset_provider_cache()`（测试用）；内置工厂延迟导入 |
| `providers/self_provider.py` | `SelfProvider`：全部懒加载转发现有 `app.service` / `app.trash_tools`（不复制业务逻辑）：`remember→service.remember`、`search→service.search`（results→SearchHit）、`recall→service.gate(mode=fast)`（rules+results）、`list→service.doc_list`、`forget→trash_tools.soft_delete("doc",…)`、`health→GET MEM_SELF_HEALTH_URL`（默认 `http://127.0.0.1:41012/health`）、能力全 True（rules/graph/reversible/pending/multi_tenant） |
| `providers/hyatlas_provider.py` | 见 `04-hyatlas-provider.md`（由 04 卡注册进内置工厂：`MEMORY_PROVIDER=hyatlas`） |

## 行为约束

- 导入 `app.memory_contract` 不触发 DB 连接、`app.config` 加载、网络请求；不修改任何现有路由/MCP 行为。
- 未新增第三方依赖；未改 DB 表结构。
- `health()` 失败返回结构化 `{"ok": false, "error": ...}` 而不抛异常；其余方法传输/HTTP 失败按 provider 约定（self 透传 service 异常；hyatlas 抛 `HyAtlasError`）。
