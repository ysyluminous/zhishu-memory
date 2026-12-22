# 04 · HyAtlas REST Memory Provider 适配器

- 代码：`app/memory_contract/providers/hyatlas_provider.py`
- 契约：`app/memory_contract/contract.py`；注册：`app/memory_contract/registry.py`（内置 `hyatlas`，`MEMORY_PROVIDER=hyatlas` 选中）
- API 参考：`D:\temp\ai\dsh-zhishu-memory\hyatlas\readme_api.md`（HyAtlas-Memory v4）
- 单测：`tests/test_hyatlas_provider.py`（标准库 `http.server` 本地 mock；不连真 HyAtlas / 真 key / 真 DB）
- 配置：`HYATLAS_URL`（默认 `http://127.0.0.1:19528`）、`HYATLAS_TIMEOUT` 秒（默认 10）、`MEMORY_PROVIDER=hyatlas`

## 方法映射

| SPI 方法 | HyAtlas 端点 | 请求体/参数 | 响应处理 |
|---|---|---|---|
| `remember(MemoryItem)` | `POST /api/v1/add` | `text`, `user_id`, `agent_id`（metadata 可带；默认 `default`）, `session_id`（有才传）, `metadata`（kind/title/topics/source/anchor/path/project/supersedes） | `{"ok": success, "id": memory_id, "extraction_status", "raw"}` |
| `search(SearchQuery)` | `POST /api/v1/search` | `query`, `limit`, `user_id`+`user_ids:[uid]`, `agent_id`+`agent_ids:[aid]`, 可选 `layer`/`min_score`/`reader`/`session_id` | 按响应 `order` 依次展开 `memories.pages/profile/proactive/experiences/normal`，`now` 置顶；映射为 `SearchHit`（`id=memory_id`, `snippet=content`, `kind=layer`, `score`, metadata 带 channel/gmt_created/owner），截断到 `limit` |
| `recall(SearchQuery)` | 同 `POST /api/v1/search` | 同 search | HyAtlas 无 gate/rules，recall 退化为 search |
| `list(...)` | `POST /api/v1/list` | `limit`, `offset:0`, 可选 `user_id`/`agent_id`；`kind` 透传为 `layer` | `memories[]` → `MemoryItem(text=content, path=memory_id, kind=layer, metadata 带 raw)` |
| `forget(item_id, ...)` | `POST /api/v1/forget` | `text=item_id`, `user_id`, `agent_id`, `reason` | `{"ok": True, "forgotten", "derived", "pages", "edges", "raw"}` |
| `health()` | `GET /healthz` | — | `status=ok` 且 HTTP 2xx → `ok=True`；异常/非 2xx 返回结构化 `ok=False`（不抛异常） |
| `capabilities()` | — | — | `graph=True, rules=False, reversible=True, pending=False, multi_tenant=False` |

传输/HTTP 非 2xx/响应非 JSON 一律抛 `HyAtlasError(message, status=...)`；`health()` 不抛。

## 能力差异与缺口

| 维度 | self（现有服务） | HyAtlas（v4 REST） | 影响 / 兜底 |
|---|---|---|---|
| MCP 服务面 | 67 个 MCP 工具 + REST | **无 MCP**（仅 REST `/api/v1/*` + `/healthz`） | HyAtlas 只能作为 Provider 后端，MCP 工具面仍由 dsh-zhishu-memory 提供 |
| 规则/红线（rules） | 有（rule_set/rule_list/gate 注入） | **无**（`rules=False`） | 切 hyatlas 后 gate 规则/红线不可用，需保留 self core 或上层注入规则 |
| gate / 待审（pending） | 有（gate/gate_fast、pending 审核流） | **无**（`pending=False`） | 无 gate 上下文编排与待审队列；待审只能留在 self core |
| 归属/隔离（multi_tenant） | 多用户 user_id 隔离（API key → user_id） | 只有 `user_id` / `agent_id` 归属字段，无租户/多用户隔离语义（`multi_tenant=False`） | 单 owner 场景可直接用；多用户/多租户需上层做 ID 命名空间隔离 |
| 图谱（graph） | 有（entity/edge/graph） | 有（L5 知识图谱：`/api/v1/graph`、`/edges`、图层） | `graph=True`；但 SPI 暂只暴露 search/list 命中，图谱专用读取未纳入契约 |
| 可逆（reversible） | 有（supersede/tombstone/回收站/restore） | 有（superseded + `/api/v1/admin/restore`；forget 可经 restore 回滚，注：页面条目与边不回滚） | `reversible=True`；SPI `forget` 无独立 restore 方法，需直连 HyAtlas admin/restore（仅 `HYATLAS_ADMIN=on`） |
| 删除寻址 | 按 `doc path` | `/api/v1/forget` **按 text 匹配**（`write_origin=memory_tool` 的 raw 行及其派生行）；按 id 单删走 `/api/v1/delete_all`（非本卡契约） | `forget(item_id)` 语义映射为「旧条正文」；按 path/id 删除需换端点并评估 admin 开关 |
| scope=public | 支持公共语料检索 | 无公共语料 | `scope="public"` 直接返回 `[]`，不发请求 |
| list 过滤 | kind / path_prefix / include_pending | 仅 `layer`/`user_id`/`agent_id`/`limit`/`offset`；无 path 前缀、无待审概念 | `kind` 映射为 `layer`；`path_prefix`/`include_pending` 忽略 |
| 写入元数据 | kind/title/topics/anchor/supersedes 为一级字段 | 无一级字段，统一进 `metadata` | 已把上述字段放入 `metadata`，HyAtlas 提取器是否消费需实测 |
| 认证 | API key + review token | 本机 REST（Host/Origin guard）；`HYATLAS_ADMIN=on` 才允许 scoped delete/admin 端点 | 本卡不依赖真 key；生产接入前确认暴露面与 Host/Origin 口径 |

## 验收与运行

```bash
python -m pytest tests/test_hyatlas_provider.py -q
MEMORY_PROVIDER=hyatlas python -c "from app.memory_contract import get_provider; p=get_provider(); print(p.name, p.capabilities().as_dict())"
```

自测结果：`tests/test_hyatlas_provider.py` 14 passed；`tests/test_memory_contract.py` 17 passed（合计 31 passed）。本卡 commit 见 `docs/split/07-acceptance.md`。
