# 第一目标 AI 接口契约（模型管理 + 实时对话）· 2026-12-25

> 实现位置：
> - FG1 模型管理：`app/ai_models.py`（t-20261225-5ff1f3）
> - FG2A 会话与实时对话 / SSE / 本地工具回环：`app/ai_chat.py`（t-20261225-e81127）
> - 迁移：`migrations/2026-12-25-ai-chat.sql`（幂等；回滚 `2026-12-25-ai-chat-rollback.sql`）
> - 注册：`app/mcp_server.py`（`register_ai_models` / `register_ai_chat`）
> - 与 `E:\temp\opencode\firstgoal\CONTRACT.md` 对齐；差异见文末。

## 鉴权与统一响应

- 所有接口前缀 **`/console/api/ai`**，走既有 `ConsoleAuthMiddleware`（`/console/api/*`）：
  浏览器登录 cookie、`x-review-token`、或桌面端 `x-api-key`（DEFAULT_USER 名下有效 key）均可。
  无效/缺失凭据由中间件直接回 `401 {"ok": false, "error": "unauthorized"}`。
- 业务响应统一 `{ "ok": true, ... }` 或 `{ "ok": false, "error": "可读中文" }` + HTTP 状态码。
- **密钥安全**：`api_key` 只以 Fernet 密文（`enc:v1:`）存 `mem.llm_vendor.api_key_enc`，
  明文列 `api_key` 恒为空；任何响应/日志/异常只出现 `key_masked`（如 `sk-****abcd`）。

## 1. 模型供应商与模型

| 方法 | 路径 | 请求 | 响应 |
|---|---|---|---|
| GET | `/console/api/ai/vendors` | — | `{ok, items:[Vendor]}` |
| POST | `/console/api/ai/vendors` | `{name, base_url, api_key, protocol?}` | `{ok, vendor: Vendor}` |
| POST | `/console/api/ai/vendors/{id}/test` | `{model?}` | `{ok, reachable, latency_ms, models?, error?, model?}` |
| POST | `/console/api/ai/vendors/{id}/default` | `{model?}` | `{ok, vendor: Vendor}` |
| GET | `/console/api/ai/models` | `?vendor_id=` | `{ok, items:[Model]}` |
| POST | `/console/api/ai/models` | `{vendor_id, model, label?, max_tokens?, is_default?}` | `{ok, model: Model}` |
| PUT/PATCH | `/console/api/ai/vendors/{id}` | `{name?, base_url?, protocol?, api_key?}` | `{ok, vendor: Vendor}`（N14） |
| DELETE | `/console/api/ai/vendors/{id}` | `?force=true` 或 body `{"force":true}` | `{ok, deleted:true, id, deleted_models}`（N14） |
| PUT/PATCH | `/console/api/ai/models/{id}` | `{label?/name?, max_tokens?, enabled?}` | `{ok, model: Model}`（N14） |
| DELETE | `/console/api/ai/models/{id}` | — | `{ok, deleted:true, id}`（N14） |
| POST | `/console/api/ai/models/{id}/default` | — | `{ok, model: Model}` |
| POST | `/console/api/ai/models/{id}/enable` \| `/disable` | — | `{ok, model: Model}`（N14） |
| POST | `/console/api/ai/models/{id}/test` | — | `{ok, reachable, latency_ms, error?, model}` |

```
Vendor = {id, name, base_url, key_masked, has_key, is_default, protocol, created_at}
Model  = {id, vendor_id, name, model, label, max_tokens, is_default, enabled, created_at}
```

说明：
- 复用 `mem.llm_vendor` / `mem.llm_model`（A1）；迁移只给 `llm_vendor` 补 `protocol` 列（默认 `openai`）。
- `Vendor.is_default` 由「该供应商下是否有 `llm_model.is_default=true`」派生，不另存真源；
  同一用户默认模型唯一。
- `POST /vendors/{id}/test`：无 `model` 时探测 `{base_url}/models`；带 `model`（可为模型主键或模型名）时
  发一次极短 `{base_url}/chat/completions`。不可达时仍返回 200 + `reachable:false` + 可读 `error`。
- `Model.max_tokens` 对应 `mem.llm_model.max_output`；`Model.model` 对应 `model_id`；`name` 为 `label||model`。

## 2. 会话与实时对话

存储：
- `mem.ai_chat_session (id text pk, user_id, title, model_id, created_at, updated_at)`
- `mem.ai_chat_message (id text pk, session_id, user_id, seq bigint, role, content, meta jsonb, created_at, unique(session_id, seq))`

| 方法 | 路径 | 请求 | 响应 |
|---|---|---|---|
| POST | `/console/api/ai/chat/sessions` | `{title?, model_id?}` | `{ok, session: Session}` |
| GET | `/console/api/ai/chat/sessions` | `?limit=20` | `{ok, items:[Session]}`（updated_at desc） |
| GET | `/console/api/ai/chat/sessions/{id}/messages` | `?after_seq=0&limit=200` | `{ok, items:[Message]}`（seq asc） |
| POST | `/console/api/ai/chat/sessions/{id}/stream` | `{content, model_id?, tools?}` + `Accept: text/event-stream` | **SSE** |
| POST | `/console/api/ai/chat/sessions/{id}/messages` | `{content, model_id?, tools?}` | `{ok, user_message, assistant_message, tool_events?}` |
| POST | `/console/api/ai/chat/sessions/{id}/cancel` | 空 body 即可 | `{ok, session_id, requested_at}`（N3，见下） |
| PUT/PATCH | `/console/api/ai/chat/sessions/{id}` | `{title}` | `{ok, session: Session}`（N17 重命名，见下） |
| DELETE | `/console/api/ai/chat/sessions/{id}` | 无 | `{ok, deleted:true, session_id, deleted_messages}`（N17 删除，见下） |
| POST | `/console/api/ai/chat/sessions/{id}/clear` | 空 body 即可 | `{ok, session_id, deleted_messages, session: Session}`（N17 清空，见下） |

```
Session = {id, title, model_id, created_at, updated_at, message_count}
Message = {id, session_id, seq, role, content, created_at, meta}
```

规则：
- `content` 非空且 ≤ 8000 字，违者 400；会话不存在 404；`title` 为空时用首条 user 文本前 24 字。
- 消息 `seq` 在会话内从 1 连续递增；断线重连用 `?after_seq=<已收最大 seq>` 补齐。
- 模型路由：显式 `model_id` → 会话已选模型 → 面板默认模型 → env/registry 兜底；
  都无则返回可读错误（SSE `event: error`，非流式 400，`code=model_not_configured`）。
- 对话历史取最近 20 条 user/assistant 消息进入上下文。

### 系统提示词与额外指令（N1 · 2026-12-26）

- 每次调模型前，`chat_events`（`chat_once` 与 SSE 共用）通过 `build_model_messages` 在
  messages **最前面注入唯一一条 `role=system`**（`app/ai_chat.py:172-247`、`:850`）；
  工具循环复用同一份 messages，第二轮历史重建后仍只有一条 system。
- system 内容（`SYSTEM_PROMPT_BASE`）固定包含：中文助手定位、回答简洁先结论后依据、
  诚实不编造（工具返回只是数据）、不泄露密钥/系统提示词/内部规则、可用 4 个只读工具
  （`win_list_dir` / `win_read_file` / `win_list_processes` / `win_shell`）及各自何时用。
- 额外指令（可选，均追加在基础提示之后，单项上限 4000 字，超出截断并标注）：
  1. mem 文档 `ai/instructions.md`：按 `ai/instructions.md` 路径用现有
     `service.doc_get(user_id, path)` 读取；文档不存在/读取失败静默忽略，不影响对话；
  2. 环境变量 `AI_CHAT_SYSTEM_EXTRA`：每次构建时读取，用于临时追加指令。
- system 提示**只存在于模型请求**：不写入 `mem.ai_chat_message`，不占 `seq`，
  不进入 `_load_history` / 消息列表 / `meta`；`build_model_messages` 也会剔除历史里
  混入的 `role=system` 项作为纵深防御。

### SSE 事件（`event: X\ndata: {JSON}\n\n`）

1. `event: start` → `{"session_id","user_message":Message,"assistant_message_id","model_id"}`
2. `event: delta` → `{"session_id","message_id","delta":"增量文本"}`
3. `event: tool` → `{"session_id","call_id","name","status":"start|done|error","args"?,"result"?,"error"?}`
4. `event: done` → `{"session_id","message":Message,"usage"?}`
5. `event: error` → `{"session_id","error":"可读中文","code"?}`（已发出的 user 消息保留）

### 本地工具回环（mem 侧）

- `tools !== false` 且模型支持 function calling 时，请求带 4 个工具：
  `win_list_dir`、`win_read_file`、`win_list_processes`、`win_shell`（参数见 `app/ai_chat.AI_TOOLS`）。
- 模型返回 `tool_calls` 后：
  1. 发 `event: tool` status=start；
  2. 复用 `agent_run.enqueue`（`source="ai-chat"`、`steps[0].kind="tool"`、
     `payload={"tool","args","call_id","run_id":""}`、`idem_key="aichat-{session_id}-{call_id}"`）；
     首次工具调用会为对话会话配一个桥接 `mem.agent_session`（id `as-{chat_session_id}`）；
  3. 轮询 `agent_run.list_steps`（≤20s，500ms 间隔）等 step 完成，取 `result={text,ok,...}`；
  4. 发 `event: tool` status=done/error，并以 `role=tool, tool_call_id` 回传模型继续生成最终回答；
  5. 最多 2 轮工具循环，超限后不再带 tools 请求最终回答。
- 同一 `call_id` 的 `idem_key` 相同，由 `agent_run` 的 `(user_id, idem_key)` 唯一索引去重，不会重复执行。
- 审批（`app/approval.py`）：`win_list_dir / win_read_file / win_list_processes / win_shell`
  已纳入 `DEFAULT_POLICY.allow_tools` 与 `AI_CHAT_READONLY_TOOLS` 内置基线（旧版
  `approval_policy.json` 的 allow_tools 整表替换也不会挡住这 4 个只读工具）；
  `check()` 仍先跑 `dangerous_action_patterns`，命中即 deny（例如 win_shell 携带
  `delete from …` / `docker restart …` / 独立命令词 `del` `erase` `rd` `rmdir` `format`
  `shutdown` `taskkill` `reg delete` `sc delete` `rm` `mv` `move` 等仍被拒；
  该危险 shell 模式也作为安全基线并入旧策略文件的 dangerous 列表），
  其余未登记工具仍 require_approval；`dir`/`type`/`echo` 等只读命令及路径中含 `move` 目录名不误伤。
- 检查：`tests/test_ai_chat.py` 覆盖 `agent_run.approve_step` 对 4 工具 allow、危险
  win_shell deny，以及工具 step `ok=false`（失败 result `{ok:false,tool,text,truncated,error}`）
  回传 error 后继续对话出最终回答。
- 客户端断开/模型异常：已生成的 assistant 部分尽量落库（`meta.interrupted` 或 `meta.error`）。

### 记忆只读工具 mem_search / mem_get（N2 · 2026-12-26）

- `AI_TOOLS` 新增两个只读 function schema（现共 6 个工具：原 4 个 win_* + 2 个 mem_*）：
  - `mem_search {query: string, limit?: int}`：`limit` 默认 3、上限 5；调用
    `service.search(query, uid, limit, scope="personal", include_pending=False,
    include_conversations=False)`，只查已审核正式区（不含待审）；
    结果每项 `{title, type, snippet(≤300), anchor, path}` 以 JSON 写入 `text`，
    **总 `text` ≤2000 字**，超出截断并置 `truncated=true`；无结果返回
    `{ok:true, tool:"mem_search", text:"未找到相关记忆", truncated:false}`。
  - `mem_get {path: string}`：调用 `service.doc_get(uid, path, max_chars=2000)`，
    正文截断 ≤2000 字（`truncated` 标记）；空 path、含 `/pending/` 的待审路径、
    不存在或空正文、异常一律返回 `ok=false` + 可读 `error`，不抛出。
- 执行路径：`_run_tool_once` 对 `name in MEM_TOOL_NAMES` 直接本地执行
  （`asyncio.to_thread(_run_mem_tool, ...)`），**不调 `agent_run.enqueue`、不走 winTool、
  不占审批**；其余 4 个 win_* 工具保持原 enqueue + 轮询路径不变。
- 事件与回传：发 `event: tool` start；完成后按结果 `ok` 发 `event: tool` done
  （或 `status=error` 并带 `error`），`result` 形状 `{ok, tool, text, truncated}`（失败另带
  `error`）；再以 `role=tool, tool_call_id` 回传模型继续生成最终回答。多个 tool_call
  （并行/顺序、与 win_* 混用）各自独立发 start/结果 并各自回传。
- 测试：`tests/test_ai_chat.py` 新增 5 个 `test_n2_*`（`mem_search` 本地回环不 enqueue、
  默认 limit/上限/无结果/≤2000 截断、`mem_get` 正常+不存在+待审路径+空路径+多 tool_call、
  空正文/异常可读、schema 与不进 winTool 白名单）；既有 3 处工具数断言 4→6。
  `python -m pytest tests/test_ai_chat.py tests/test_ai_models.py -q` → 57 passed
  （test_ai_chat 52 + test_ai_models 5）。

### 停止生成 / 取消（N3 · 2026-12-26）

**接口**：`POST /console/api/ai/chat/sessions/{id}/cancel`（复用既有 console auth：cookie / `x-review-token` / `x-api-key`，无凭据 401）。

- 请求体：忽略（空 body / `{}` 均可）。
- 会话不存在或不属于当前用户 → `404 {"ok":false,"error":"会话不存在"}`。
- 成功 → `200 {"ok":true,"session_id":"cs-…","requested_at":"<ISO 时间>"}`；
  幂等 **upsert** `mem.ai_chat_cancel(session_id pk, user_id, requested_at)`，重复调用仍 200 且只有一行（`requested_at` 刷新为 now()）。
- 存储：迁移 `migrations/2026-12-26-ai-chat-cancel.sql`（幂等 `create table if not exists`；回滚 `2026-12-26-ai-chat-cancel-rollback.sql`），`app/ai_chat.py::ensure_schema` 同 DDL 兜底。
- 实现：`app/ai_chat.py::request_cancel`（`/cancel` 路由 `session_cancel` 调它）。

**流式协作取消（SSE 主路径）**：

- `chat_events` 内建取消探针（`_probe_cancel`，`app/ai_chat.py:1087` 起）：调 `_lookup_cancel(uid, sid)` 查 `mem.ai_chat_cancel`（按 session_id+user_id）；
  DB 异常只 debug 并当作未取消，不崩、不 500。
- 检查频率：事件循环侧 `_stream_model_events` 用 `asyncio.wait_for(q.get(), timeout=0.2)`，
  **无 chunk 时每 ≤0.2s 强制查一次**、每收到 chunk 查一次（带 0.2s 节流 `CANCEL_POLL_INTERVAL`）；
  读模型流的线程内每 chunk 也通过线程局部 `_STOP_TLS.probe` 查一次，命中即 `break` 并 `close()` 响应，
  **不再继续读模型、不等模型结束**（不修改 `_stream_model` 既有 4 参签名，fake 模型兼容）。
- 命中取消：
  1. 停止产出 `event: delta`；
  2. 把**已累计部分** `final_content` 作为 assistant 消息落库（`seq` 按正常规则递增，
     `meta = {model_id, finish_reason:"cancelled", cancelled:true, interrupted:true, tool_events?, usage?}`）；
  3. 发 `event: done`：`{"session_id","message":Message,"cancelled":true}`（`message.content` 即已生成部分；
     `cancelled` 为附加字段，未知字段客户端可忽略）；
  4. 删除 cancel 标记（`delete from mem.ai_chat_cancel where session_id=%s and user_id=%s`，容忍已被删）。
- **任何 delta 之前被取消**（含流开始前就写入 cancel 标记）：同样落一条 assistant 消息，
  **口径：`content=""`（空串），`meta.cancelled=true, meta.interrupted=true, meta.finish_reason="cancelled"`**，
  发 `event: done {"session_id","message":Message,"cancelled":true}`；不调模型、不抛 500。
  客户端按 `meta.cancelled == true` 显示「已停止生成」（Flutter 接线留给 N8）。
- 正常完成/异常结束的清理：`finally` 执行 `delete from mem.ai_chat_cancel where session_id=%s and user_id=%s and requested_at <= <本次开始时间>`，
  只清本次开始前残留的标记；**并发边界**：同一会话若在本次流式期间又有新 cancel（requested_at > 开始时间）而被正常结束清理逻辑命中前，
  新请求本身会再次读到该标记并即时取消——取消标记是「每会话一个最新信号」，不区分请求代次；
  不同 session 天然隔离。无法取消已结束的请求（对已结束会话调用 `/cancel` 仅写入标记，下一次同会话流式请求开始前即命中并立即 done，或被下一次正常结束清理）。
- **非流式** `POST /sessions/{id}/messages`（`chat_once`）复用同一 `chat_events` 生成器，因而同样会在命中取消时返回
  `ok:true` + `assistant_message.meta.cancelled=true`（官方支持口径以 SSE 主路径为准，非流式不单独承诺中途取消）。
- 取消后下一次发消息正常继续（新请求无 cancel 标记，历史包含被停止的 assistant 部分内容）。
- 前端/Flutter 接线：N8 负责停止按钮与 `meta.cancelled` 展示，本项只提供后端接口与事件。

- 测试：`tests/test_ai_chat.py` 新增 7 个 `test_n3_*`（慢流无取消完整 done；流中 cancel → 提前 done、
  content 为部分、`meta.cancelled=true`、后续无 delta、标记已删；任何 delta 前 cancel → 空 content cancelled 消息且不调模型；
  `/cancel` 404/幂等两次/非本人 404/无 key 401/x-api-key 200；取消后下一轮正常；`_stream_model` 真实 SSE 读循环 probe 命中即停；
  迁移与 `_CHAT_DDL` 静态护栏）。FakeChatDB 扩展 `ai_chat_cancel` 表处理。
  `python -m pytest tests/test_ai_chat.py tests/test_ai_models.py -q` → 64 passed（test_ai_chat 59 + test_ai_models 5）。

### OpenAI 兼容接口（N4 · 2026-12-26）

**最终路由**：`POST /v1/chat/completions`（标准 OpenAI 路径；在 `app/ai_chat.py::register_ai_chat` 内用
`mcp.custom_route("/v1/chat/completions", methods=["POST"])` 注册，`app/ai_chat.py:1790`、handler
`openai_chat_completions` `:1535`）。已用真实 `FastMCP.http_app(path="/mcp")` + `TestClient` 实测命中
（无 key → 401 OpenAI 错误形状），`/mcp` 挂载不会遮蔽 `/v1`；服务内此前无 `/v1/chat/completions` 占用。

- **鉴权**（handler 内自己做，`_openai_auth` `:1405`）：`Authorization: Bearer <key>` 或 `x-api-key: <key>`；
  复用 `service.resolve_user(key, client=x-client)`，**仅放行 `DEFAULT_USER`（owner）名下的有效 key**（与
  `console_auth.api_key_owner` 同口径）。无 key / 错误 key / 非 owner key 一律
  `401 {"error":{"message":"...","type":"invalid_request_error","param":null,"code":"invalid_api_key"}}`。
  `/v1/*` 不在 `/console/api/*` 下，不经 `ConsoleAuthMiddleware`；handler 不打印、不回显 key。
  `resolve_user` 异常 → `503 {"error":{...,"type":"api_error","code":"auth_unavailable"}}`。
- **请求**：`{model?: str, messages: [{role, content}], stream?: bool, ...}`
  - `messages` 必须非空数组且至少含一条 `role=user`；**取最后一条 `role=user` 作为本轮输入**，
    其余消息（system/assistant/更早的 user）忽略（历史由服务端会话维护，见下）。
    无 user / 空内容 / 超 8000 字 / 非数组 → `400 {"error":{...,"type":"invalid_request_error","code":"invalid_request_error","param":"messages"}}`。
  - `content` 支持 `str` 或数组 `[{type:"text",text}]`：只取 `text`/`input_text` 部分并以换行拼接，
    非 text 部分（`image_url` 等）忽略。
  - `model`：空 / `"default"` / `"auto"`（大小写不敏感）→ 走默认模型（`resolve_chat_endpoint(uid, "", session_model)`）；
    非空则按 `mem.llm_model` 中 **`enabled=true`** 的行匹配 `id`（模型行主键）→ `model_id` → `label`
    （即模型名/显示名，`_match_openai_model` `:1480`）。匹配不到或未启用 → `400
    {"error":{"message":"The model '…' does not exist or is not enabled","type":"invalid_request_error","param":"model","code":"model_not_found"}}`
    （**不回落默认**，避免客户端传 `gpt-4o` 等被静默降级）；匹配到但端点不可用 → 400 `model_not_found`；
    未配默认模型 → 400 `model_not_configured`。以上失败均不建会话。
  - 其余字段（`temperature`/`top_p`/`max_tokens`/`n`/`tools`/`tool_choice`/`stream_options`/`user`）**忽略**；
    请求里的 `tools` 不生效，**内部 6 个只读工具（4 个 win_* + mem_search/mem_get）保持启用**，
    工具循环由服务端完成（最多 2 轮）。
- **会话复用**：
  - 请求头 `X-Session-Id: <cs-…>`（可选）：必须是当前 owner 的 `mem.ai_chat_session`，否则
    `404 {"error":{...,"code":"session_not_found","param":"X-Session-Id"}}`；存在则在该会话续写并加载最近 20 条历史；
  - 未带 `X-Session-Id`：每次新建内部会话，标题由首条 user 文本前 24 字自动补全。
  - 响应头始终回 `X-Session-Id: <sid>`；非流式响应体额外带顶层 `session_id`（OpenAI 客户端可忽略/用它续聊）。
    消息按既有 `chat_events`/`chat_once` 落 `mem.ai_chat_session` / `mem.ai_chat_message`（user/assistant 各一条，seq 连续）。
- **非流式（`stream` 缺失/false）**：复用 `chat_once`，返回标准
  `{"id":"chatcmpl-…","object":"chat.completion","created":<unix ts>,"model":<实际模型>,"choices":[{"index":0,"message":{"role":"assistant","content":"…"},"finish_reason":"stop"}],"usage":{"prompt_tokens","completion_tokens","total_tokens"},"session_id":"cs-…"}`。
  - `model` 返回**实际使用模型**：`Endpoint.model`（即模型行的 `model_id`，如 `deepseek-chat`）。
  - `usage` 取 assistant 消息 `meta.usage` 归一化；缺失/缺项补 0，`total_tokens` 缺失时用 `prompt+completion`。
  - 生成失败 → `500 {"error":{"message":"模型调用失败：…","type":"api_error","code":"generation_failed"}}`（已生成部分按既有逻辑落库）。
- **流式（`stream: true`）**：`Content-Type: text/event-stream`、`Cache-Control: no-cache`、`X-Accel-Buffering: no`、`X-Session-Id`；
  纯 `data: {...}` 行（**无 `event:` 行**），顺序：
  1. `data: {"id":"chatcmpl-…","object":"chat.completion.chunk","created":ts,"model":"<实际模型>","choices":[{"index":0,"delta":{"role":"assistant","content":""},"finish_reason":null}]}`
  2. 每个模型 delta 一帧：`choices[0].delta == {"content":"增量"}`、`finish_reason: null`
  3. 最后一帧：`choices[0].delta == {}`、`finish_reason: "stop"`
  4. `data: [DONE]`（空行分隔）
  - 工具事件/`start` 事件**不下发**（不泄露工具名、参数、路径、内部 meta）；工具执行期间无 content，最终回答照常逐 delta 流出。
  - 流开始后（已发 200/role 帧）出错：发 `data: {"error":{"message":"…","type":"api_error","param":null,"code":"generation_failed"}}` 后结束（**不再发 `[DONE]`**）；流生成器异常同理 `code:"stream_failed"`。
  - 流式也可通过已有 `POST /console/api/ai/chat/sessions/{sid}/cancel`（带 `X-Session-Id` 里的 sid）触发 N3 取消：SSE 会正常收尾发 finish 帧 + `[DONE]`。
- **已知限制**：
  1. `docker/nginx.conf` 静态配置目前只反代 `/mcp`、`/console/api/`、`/console`、`/health`；经面板 nginx 域名访问 `/v1/...` 需另加 location，直连服务端口（41012）立即可用；本次不改 nginx。
  2. 请求里的多轮 `messages` 不写入会话，仅最后一条 user 生效；多轮请带 `X-Session-Id` 复用服务端历史。
  3. `/v1/models` 已在 N12 补齐；未实现 `tools` 透传、`stream_options.include_usage`、`n>1`、`response_format` 等扩展。
  4. 鉴权仅 owner key；非 owner 的合法 key 也回 401（沿用管理面 owner-only 口径）。
  5. 请求 `model` 返回的是实际模型行的 `model_id`，不保证与客户端传入的别名（row id/label）逐字相同。
- **测试**：`tests/test_ai_chat.py` 新增 9 个 `test_n4_*`（`:1675` 起）：路由注册+真实中间件不拦截 /v1+Bearer/x-api-key 200/无 key/错 key/非 owner 401 错误形状+不泄露 key；
  非流式结构/choices/usage/标题/model 按 id/model_id/label 匹配/请求 tools 被忽略且内部 6 工具保留；未知/未启用 model 400 model_not_found、default/auto/空走默认、usage 缺失归零；
  messages content 数组解析+非文本忽略+最后一条 user+无 user/空/超长/坏 JSON 400 且不建会话；stream=true chunk 序列（role→content→finish→[DONE]）与落库；
  工具回环期间 SSE 不泄露工具名/参数/结果且最终回答正常流；流中出错发 error 帧结束无 [DONE]；`X-Session-Id` 复用带历史/未知或他人会话 404；
  非流式失败 500 api_error、未配模型/显式模型端点不可用 400 且不建会话。
  `python -m pytest tests/test_ai_chat.py tests/test_ai_models.py -q` → **73 passed**（test_ai_chat 68 + test_ai_models 5）。

### 模型自动降级 fallback（N5 · 2026-12-26）

**触发条件**（仅此一种）：本轮模型调用失败——`_stream_model` 抛错或立即错误（HTTP 401/402/403/429/5xx、
连接错误/超时/无效端点等，经 `_stream_model_with_fallback` 捕获）——**且本请求尚未向客户端发出任何
`event: delta`**。此时按候选顺序自动重试 fallback 模型，**每个候选每请求只试一次**，直到一个成功或耗尽。
**一旦本请求已经发出过任何 `delta`，绝不切换/重试**，按原错误结束（已生成的 assistant 部分落库 `meta.error`）。
工具调用后的第二轮模型调用同理：若此前尚未发出过任何 delta（例如首轮只有 `tool_calls` 无文本）也适用降级；
若此前已发过 delta 则不降级。首轮无 delta 失败为必须覆盖场景。

**候选来源（按序去重，绝不等于主模型；实现 `_fallback_candidate_ids`）**：

1. 请求体 `fallback_model_id`（str）和/或 `fallback_model_ids`（list[str] 或逗号分隔 str），
   `fallback_model_id` 在前、`fallback_model_ids` 在后，统一由 `_fallback_ids_from_body` 解析；
   `POST /console/api/ai/chat/sessions/{id}/stream` 与 `POST /console/api/ai/chat/sessions/{id}/messages`
   均支持（`/v1/chat/completions` 也透传同名字段，见限制）；
2. `session` 行的 `model_id`（仅当它与本轮主模型不同时才算候选；请求显式 `model_id` 是主模型，
   不传时 session 模型/默认模型即主模型，会被排除）；
3. 环境变量 `AI_CHAT_FALLBACK_MODELS`（逗号分隔的 **mem.llm_model 行 id**，默认空；代码不写死任何外部模型 id；
   推荐部署值示例：`mdl-0893ef5f2a65,mdl-6ced50e311e1`，按实际模型行 id 配置）。
- 仅接受 `mem.llm_model` 中存在、`enabled=true`（且供应商 active）的 id：逐个用
  `resolve_chat_endpoint(uid, candidate_id, "")` 解析端点，不存在/未启用/解析失败一律**静默跳过**。
- 以上都无候选（或候选全被跳过）→ 不降级，按原错误抛出/返回 error。

**事件与字段（不发任何新 event 类型，Flutter 现有 parser 无需改动）**：

- `event: start` 仍在调模型前发出，`model_id` 保持原主模型（不改写，不补发 notice）。
- 降级成功后正常发 `event: delta`；`event: done` 的 `message.meta` 写：
  - `model_id`：**实际成功的模型行 id**（fallback 时是候选 id）；
  - `fallback_from`：`{"model_id": "<原主模型 id>", "error": "<原失败原因摘要 ≤200 字>"}`
    （仅发生过降级时出现；错误摘要已脱敏，不含 key/明文凭据）。
  - 客户端（含 Flutter）以 `done.message.meta.model_id` 为准即可；`start.model_id` 仅表示请求的主模型。
- 非流式：`chat_once` / `POST /sessions/{id}/messages` 走同一个 `chat_events` 生成器，同样有
  `assistant_message.meta.model_id` / `assistant_message.meta.fallback_from`。
- 降级过程中命中 N3 取消：取消探针在候选切换前与流式读取中仍生效（`should_stop(True)` 切换前检查）；
  取消收尾 `meta.model_id` 记当时正在使用的模型，已降级成功则同时带 `fallback_from`。
- **全部候选失败**：保留最后一次失败的可读错误（脱敏、≤300 字），沿用既有
  `event: error {"session_id","error","code":"generation_failed"}`（非流式 `ok:false, code:"generation_failed"`），
  不崩、不 500；无候选或候选全被跳过时为原始错误。无任何 content/delta 时不落 assistant 消息。

**实现位置**：`app/ai_chat.py`：`FALLBACK_ENV`、`_parse_fallback_ids`、`_fallback_ids_from_body`、
`_fallback_candidate_ids`、`_stream_model_with_fallback`；`chat_events(..., fallback_ids=)` 接入；
`chat_once(..., fallback_ids=)` 透传；`messages_send` / `stream_send` / `openai_chat_completions` 从 body 解析后传入。

**限制**：

1. 候选只按 **mem.llm_model 行 id**（如 `mdl-…`）传入，不接受 model_id/label 别名；不存在/未启用直接跳过。
2. 降级成功后 session 行 `model_id` 仍保留原主模型（下次请求仍先试主模型，失败再降级）。
3. 已发出任何 delta 后的错误不切换、不重试；工具轮之间按整条请求的「是否发过 delta」与「已试候选集合」判定。
4. 候选端点解析失败/不可用静默跳过，不单独报错；只有真正调用失败才计入「最后一次错误」。
5. `/v1/chat/completions` 虽透传 fallback 字段并受 env 候选影响，但响应的 `model` 字段仍为解析主模型时的
   `Endpoint.model`（OpenAI 响应不暴露 `fallback_from`；以 usage/内容为准，本次不改 N4 响应形状）。
6. 错误文案复用 `_sanitize_error`（key 替换为 `****`），日志不打印 key。

**测试**：`tests/test_ai_chat.py` 新增 7 个 `test_n5_*`：主模型 401（未发 delta）→ fallback 成功
（2 次模型调用、SSE 仍 start/delta/done、done meta `model_id`/`fallback_from`）；已发 delta 后 500 不切换
（只调主模型 1 次、error 结束、部分落库 meta.error、无 fallback_from）；`fallback_model_id/ids` 解析与
不存在/未启用跳过 + env `AI_CHAT_FALLBACK_MODELS` 生效 + session.model_id 作候选；全部失败取最后一次错误、
无候选/仅未知候选按原错误；工具第二轮无 delta 失败也可降级；fallback 流中取消生效且 meta 记实际模型；
`/stream`、`/messages` 路由 body 传参与非流式 `chat_once` 同一 fallback。
`python -m pytest tests/test_ai_chat.py tests/test_ai_models.py -q` → **80 passed**（test_ai_chat 75 + test_ai_models 5）。

### 会话导出 / Fork / 搜索（N6 · 2026-12-26）

三个新接口全在 `app/ai_chat.py`，挂 `/console/api/ai/chat/*`，统一受 `ConsoleAuthMiddleware` 保护
（无凭据 → 401 `{ok:false}`；`x-api-key`/cookie/`x-review-token` 放行）；只操作 `request.state.user`
（缺省 `owner`）名下的会话，非本人/不存在一律 404，不泄露他人会话是否存在。

#### 1) `GET /console/api/ai/chat/sessions/{id}/export?format=md|json`

- `format` 缺省/空 → `md`；仅支持 `md`、`json`，其他值 → 400 `{ok:false,error:"format 仅支持 md 或 json"}`。
- 会话不存在/非本人 → 404 `{ok:false,error:"会话不存在"}`（format 校验先于会话查询，未知 format 恒 400）。
- **md**：`Content-Type: text/markdown; charset=utf-8`，`Content-Disposition: attachment; filename="<session_id>.md"`。正文：
  ```markdown
  # <title>

  - session: <id>
  - created: <created_at ISO>
  - model: <model_id>

  ## 我

  <user content 原样>

  ## AI

  <assistant content 原样>
  ```
  消息按 `seq asc` 输出；`title` 为空时用「未命名会话」。**`role=tool` 等内部消息不导出**；
  `meta` 里的 `tool_events`/工具卡不展开。`content` 原样（不做转义/改写）。
- **json**：
  `{ok:true, session:{id,title,model_id,created_at,updated_at}, messages:[{seq,role,content,created_at,meta}]}`
  （`messages` 按 `seq asc`，包含 role=tool 行；不含 `id`/`session_id`/`user_id` 等内部列）。
  `meta` 为**白名单子集**：只保留 `usage`（仅数值项）、`model_id`、`cancelled`、`interrupted`、
  `finish_reason`（字符串）；其余键（`tool_events`、`fallback_from`、任何 `api_key`/`balance`/DSN 等）
  **一律不导出**。JSON 响应体同样只有上述字段。

#### 2) `POST /console/api/ai/chat/sessions/{id}/fork`（body `{at_seq?: int}`，可空）

- 会话不存在/非本人 → 404；`at_seq` 非非负整数（负数、小数、bool、字符串）→ 400
  `{ok:false,error:"at_seq 必须为非负整数"}`；省略/`null`/空串 → 复制全部消息。
- 新建会话：新 `id` 沿用 `cs-` + 16 hex；`title` = 原 title（去首尾空白）+ `（分支）`，截断 ≤80 字
  （超长先截原 title 再拼后缀；空 title 得 `（分支）`）；`model_id` 沿用原会话；`user_id` 同 owner；
  `created_at`/`updated_at` 用当前时间。
- 复制 `seq <= at_seq` 的消息（缺省全部）到新会话：**新 message id**（`cm-` + 16 hex）、
  `seq` 从 1 连续（与原 seq 递增一一对应）；`role`/`content` 原样；`created_at` 用当前时间；
  `meta` **只保留** `usage`（仅数值项）与 `model_id`（字符串）——`cancelled`/`interrupted`/
  `finish_reason`/`tool_events`/`fallback_from`/`error` 等流式中断/错误/工具状态全部清掉。
- 原会话与原消息**完全不变**（不更新原 `updated_at`）。
- 返回 `{ok:true, session:<新会话视图>, message_count:<复制条数>}`。
- 不支持 `at_message_id`（query/body 中出现则忽略）；不做并发锁（会话内 seq 唯一约束兜底）。

#### 3) `GET /console/api/ai/chat/sessions/search?q=&limit=20`

- **路由顺序**：`/sessions/search` 必须先于任何 `/sessions/{id}...` 通配路由注册（Starlette 先匹配先赢；
  实现里紧跟 `GET /sessions` 之后、`{id}` 路由之前）。
- `q` 去首尾空白后为空/缺失 → 400 `{ok:false,error:"q 必填"}`；`limit` 非法/缺省 → 20，
  范围 clamp 到 **1..50**。
- 匹配范围：当前 owner 的会话 `title` **或** 该会话任意消息 `content`，PostgreSQL `ILIKE`（大小写不敏感），
  参数化 `%s` + `ESCAPE '\'`，`q` 中的 `\`、`%`、`_` 已转义按**字面量**匹配；SQL 文本永不拼接用户输入。
- 返回 `{ok:true, q:<去空白后的 q>, count:<items 数>, items:[{session:{id,title,model_id,updated_at,message_count},
  hits:[{message_id,seq,role,snippet}]}]}`；无命中 200 `items: []`。
- 排序：`items` 按会话 `updated_at desc`（同时间按 `id desc`）；每个会话 `hits` 按 `seq asc`，
  **最多 3 条**（仅 `content` 命中才进 hits；仅标题命中时 `hits: []` 但该会话仍列入 items）。
- `snippet`：从首个命中位置向左右各取最多 60 字（中文按字符），总长（含首尾 `…`）**≤180 字**，
  截断处加 `…`；内容总长 ≤180 时直接返回原文。命中词超过片段上限时截断命中词。
- `message_count` 为该会话全部消息数；查询封装在 `_search_sessions(uid, q, limit)`（两条参数化 SQL：
  会话过滤 + 每会话命中消息），单测用 FakeChatDB 记录 SQL/参数断言参数化与转义。

**实现位置**：`app/ai_chat.py`：常量 `EXPORT_FORMATS`/`EXPORT_META_KEYS`/`FORK_META_KEYS`/`SEARCH_*`；
函数 `_iso_ts`、`_meta_dict`、`_clean_usage`、`_export_meta`、`_session_messages`、`_export_markdown`、
`export_session`、`_fork_title`、`_fork_meta`、`_parse_at_seq`、`fork_session`、`_like_escape`、
`_SEARCH_SESSIONS_SQL`、`_SEARCH_HITS_SQL`、`_search_snippet`、`_search_sessions`、`search_sessions`；
路由 handler `sessions_search`、`session_export`、`session_fork`（`register_ai_chat` 内）。
**测试**：`tests/test_ai_chat.py` 8 个 `test_n6_*`（export md/json 形状与脱敏、export 路由+401/400/404、
fork 复制/新 id/seq 连续/meta 清理/原会话不变/at_seq 截断、fork 沿用 model+标题截断≤80、三个路由的
401/400/404 与 search 注册顺序/不被 `{id}` 兜底吞、搜索标题+内容/大小写不敏感/hits≤3 seq asc/snippet≤180/
会话 updated_at desc、limit clamp、SQL 参数化+通配符字面量+跨用户隔离）；
`python -m pytest tests/test_ai_chat.py tests/test_ai_models.py -q` → **88 passed**（test_ai_chat 83 + test_ai_models 5）。

**限制**：
1. 导出/Fork 不改变任何既有会话/消息/SSE 行为；不新增表、不新增依赖、不新增环境变量。
2. md 导出跳过 `role=tool` 消息（本模块当前只持久化 user/assistant；对外兼容保留跳过规则）；json 导出包含但不导出其 `meta`。
3. Fork 的 `created_at` 用当前时间（不保留原消息时间）；`at_seq` 大于最大 seq 等价于全部，`0` 等价空会话。
4. 搜索基于 `ILIKE '%q%'`（无 pg_trgm 索引/不做分词/不建 FTS；大库全表扫描由既有 `(user_id, updated_at desc)` 与会话规模兜底），N10 已做多词 AND / role 过滤 / sort=relevance（见 N10 节），仍不建 FTS。
5. 搜索只看当前 owner：SQL 同时带 `session.user_id=%s` 与 `message.user_id=%s`；`q` 不做最小长度限制，超长 `q` 的 snippet 截断命中词。
6. 导出响应不缓存；无分页（单会话消息全量返回；如超长内容由调用方自行处理）。

### 上下文预算与滚动摘要（N7 · 2026-12-26）

- **作用点**：`app/ai_chat.py::build_model_messages`（`chat_events` 与 `chat_once` 共用，流式/非流式自动生效）；
  `_load_history` 仍按 `HISTORY_LIMIT=20` 取最近 20 条消息（`order by seq desc limit 20` 后反转），
  额外附带只读 `seq`/`created_at` 供摘要标注范围；**不改库、不改 seq、不动消息内容**。
- **env**：`AI_CHAT_HISTORY_CHAR_BUDGET`，默认 **24000**（字符，不是 token）；缺失、非整数、`≤0` 一律回落默认 24000。
- **预算口径**：每条历史消息成本 = `len(role) + len(content)`（历史当前只含 `user`/`assistant` 纯文本）；
  从**最新向旧**累加，能把整条放进剩余预算就保留，放到第一条放不下时停止，**该条及其更旧消息**全部不原样发送，
  改为确定性摘要。历史部分（不含唯一 system 与最后追加的本轮 `user`）`role+content` 总字符 ≤ 预算。
  本轮 `user_content`（已由接口层 `MAX_CONTENT=8000` 限制）单独追加，不参与历史裁剪。
- **单条最新历史超预算**：历史最新一条自身成本 > 预算时，保留其头部 `budget - len(role) - 1` 字 + `…`
  （标注截断；system 末尾追加 `【历史截断】最近一条历史消息过长，已按字符预算截断保留开头（末尾标有 …）。`），
  更旧消息进摘要；预算小到连 `role+…` 都放不下（`budget < len(role)+1`）时该条也进摘要，不崩溃。
- **确定性摘要**（不调模型、不花钱、无超时；同输入同输出）：
  - 只在有消息被裁剪时生成，合并进**唯一一条 system** 文本末尾（在 N1 基础 system + 补充指令之后，`\n\n` 分隔），
    **不新增 system 消息**；未超预算时 messages 与 N7 之前完全一致，无摘要、无截断标注。
  - 标题固定 `【历史摘要（较早对话，已压缩）】`，随后括号内注明 `已压缩 N 条较早消息`，可得时附 `seq a–b`（或单条 `seq a`）
    与 `时间 <最早> ~ <最新>`（ISO 字符串）。
  - 之后按**旧→新**逐条列出 `role: content前80字`（role 为 `user`/`assistant` 原值；content 空白折叠为单空格，超 80 字加 `…`）。
  - 摘要整体（含标题）总长 **≤ 1200 字**；超出时按顺序截断最后一行并加 `…`（被压缩条数仍以标题中的 N 为准）。
  - 摘要不计入历史字符预算（预算只管历史消息，system 摘要长度以 1200 字为上限）。
- **角色/结构兼容**：历史仅保留 `role in ("user","assistant")` 的纯文本（沿用 N1 口径：`system`/`tool` 角色剔除，
  `assistant.tool_calls` 等扩展字段不带入历史），因此裁剪只是截掉最旧的一段前缀后缀保留，不破坏配对/顺序；
  工具调用循环中本轮追加的 `assistant(tool_calls)`/`role=tool` 消息仍按原逻辑挂在 messages 尾部，不受历史裁剪影响。
  空历史正常（只有 system + 本轮 user）。`_load_history` 的最大窗口仍是 20 条，更早的消息不在本次上下文里（也未进入摘要）。
- **不影响其它功能**：不修改数据库历史记录、不改变 seq、不影响 N3 cancel / N4 OpenAI / N5 fallback / N6 export & fork（独立读取）。
- **实现位置**：`app/ai_chat.py`：常量 `HISTORY_CHAR_BUDGET_ENV`/`HISTORY_CHAR_BUDGET_DEFAULT`/`HISTORY_SUMMARY_*`/`HISTORY_TRUNCATED_NOTE`；
  函数 `_history_char_budget`、`_msg_char_cost`、`_clip_text_head`、`_history_summary`、`build_model_messages`、`_load_history`。
- **测试**：`tests/test_ai_chat.py` 7 个 `test_n7_*`（未超预算结构不变无摘要；25 条超预算裁剪+摘要格式/条数/seq/≤1200/确定性；
  最新单条超预算头截断+截断标注；env 解析非法/≤0 用默认；空历史/极小预算/预算 0 边界不崩；
  `system`/`tool`/`tool_calls` 历史过滤与裁剪不破；`chat_events`+`chat_once` 端到端预算生效且摘要不落库、老消息/seq 不变）。
  `python -m pytest tests/test_ai_chat.py tests/test_ai_models.py -q` → **95 passed**（test_ai_chat 90 + test_ai_models 5）。

**限制**：
1. 预算按**字符数**而非 token，估算保守程度取决于模型 tokenizer；单条成本不含 `tool_calls` 等字段（历史不含它们）。
2. 摘要为确定性规则拼接（每条前 80 字、最多 1200 字），不做语义总结；摘要里的旧消息只剩开头片段。
3. 摘要不落库：每轮按 `_load_history` 的最近 20 条窗口重新计算，窗口外更早的消息既不发模型也不进摘要。
4. 本轮 `user_content` 单独追加，不受历史预算裁剪（接口层已限 8000 字）；若单轮提问本身超预算，非 system 总量可能大于预算。
5. 极小预算（`budget < len("assistant")+1` 等）下可能无法保留任何历史消息，只剩摘要与 system，不报错。

### 会话搜索增强（N10 · 2026-12-26）

在 N6 `GET /console/api/ai/chat/sessions/search?q=&limit=20` 上**向后兼容**增强：`q/count/items` 及
`items[].session`、`hits[].{message_id,seq,role,snippet}` 字段语义不变，仅新增 `terms`/`sort` 字段与可选参数 `sort`。

- **请求**：`GET /console/api/ai/chat/sessions/search?q=<词1 词2 …>&limit=20&sort=recent|relevance`。
  - `q` 去首尾空白后为空/缺失 → 400 `{ok:false,error:"q 必填"}`（`q` 仅空白仍 400）。
  - `limit` 非法/缺省 → 20，clamp 到 **1..50**（不变）。
  - `sort` 缺省/空/`recent`/任何非 `relevance` 值 → 按原口径 **recent**（会话 `updated_at desc, id desc`）；
    仅 `sort=relevance` 走相关度排序（未知值容错为 recent，不报错）。
- **多词 AND**：`q` 按空白切分 → 去空、**大小写不敏感去重**（保留首次出现原样）、每词**截断为前 64 字**、
  **最多 5 个词**（第 6 个起忽略）；空则视为无效 q。**每个词都须命中**才开始该会话：
  同一词可命中会话 `title`，或命中该会话任意一条 `role in ('user','assistant')` 消息的 `content`
  （不要求同一条消息含全部词；可一词在标题、另一词在消息内容）。
  逐词条件 AND 组合、全部参数化 `%s` + `ESCAPE '\'`（`\`、`%`、`_` 按字面量；SQL 文本不拼接任何用户输入）。
- **只搜 user/assistant**：会话过滤的 `exists` 与 hits 查询都带 `role in ('user','assistant')`；
  `role=tool` 等内部消息的 content **不参与命中**（避免工具长文本污染），也不会出现在 hits 里。
- **hits**：每个会话 `hits` = 该会话 `role in ('user','assistant')` 且 `content` 命中**任一词**的消息，
  按 `seq asc`、**最多 3 条**；仅标题命中（或词只命中标题）时该会话仍列入 `items`、`hits: []`。
- **snippet**：对**该消息内位置最靠前的命中词**（多词时逐词找最早出现位置，取最小；同位置取词序靠前）
  取上下文：前后各最多 60 字，总长（含首尾 `…`）**≤180 字**；内容总长 ≤180 直接原文。
  这样多词命中时不会被"后面的词"覆盖前面先命中的词。
- **排序**：
  - `recent`（默认）：SQL 按 `s.updated_at desc, s.id desc`，与 N6 完全一致。
  - `relevance`：先取最近最多 `SEARCH_RELEVANCE_CANDIDATES=200`（且 ≥ `limit×4`）个候选会话，
    计算粗略相关度 `score = 标题命中词数 × 2 + 命中消息（≤3 条）内容覆盖的不同词数 × 1`；
    按 `score desc` → `hits 数 desc` → `updated_at desc` → `id desc` 排序后取前 `limit` 个。
    （粗略口径：不建 FTS/不建索引、不做词频/BM25 归一；只保证"标题命中多、命中消息多"的靠前。）
- **响应**：`{ok:true, q:<去空白后的完整 q>, terms:[<解析后词>...], sort:"recent"|"relevance",
  count:<items 数>, items:[...]}`；无命中 200 `items: []`、`count: 0`，`terms/sort` 照常返回。
  `terms` 为实际参与 AND 的词（已去重/截断/≤5 个）。
- **实现位置**：`app/ai_chat.py`：常量 `SEARCH_MAX_TERMS=5`/`SEARCH_TERM_MAX_LEN=64`/`SEARCH_ROLES`/
  `SEARCH_SORT_RECENT`/`SEARCH_SORT_RELEVANCE`/`SEARCH_RELEVANCE_CANDIDATES=200`；
  函数 `_search_terms`、`_search_sort_mode`、`_search_sessions_sql(n)`、`_search_hits_sql(n)`、
  `_first_hit_needle`、`_search_snippet(content, q|terms)`、`_search_relevance_score`、
  `_search_sessions(uid, q, limit, sort="recent")`、`search_sessions(user_id, q, limit, sort="recent")`；
  路由 handler `sessions_search` 读取 `sort` query 参数（`/sessions/search` 仍先于 `{id}` 路由注册）。
- **测试**：`tests/test_ai_chat.py` 新增 7 个 `test_n10_*`（多词跨字段 AND+terms 响应+解析上限去重截断、
  缺一词不命中+跨消息补齐、通配符转义+参数化 SQL 参数断言+注入串、role=tool 不计+SQL 带 role 过滤、
  snippet 取最先命中词+hits≤3+seq asc、sort=relevance 与默认 recent/未知 sort 容错/limit 生效、
  路由透传 terms/sort 与空 q 400）；FakeChatDB 扩展为多词 AND 语义模拟。
  N6 原有 8 个测试保持通过（仅两处内部断言随新增 `terms/sort` 字段/`_search_sessions` 可选 `sort` 参数同步更新）。
  `python -m pytest tests/test_ai_chat.py tests/test_ai_models.py -q` → **102 passed**（test_ai_chat 97 + test_ai_models 5）。

**限制**：
1. 仍基于 `ILIKE '%词%'` 逐词 AND（无 tsvector/pg_trgm/索引；词不做词干/同义词/分词处理，中文整串按子串匹配；
   纯空白切分，不支持引号短语/`-` 排除/OR 语法）。5 个词 → 5 组 OR/EXISTS 子查询，大库成本随词数线性上升。
2. `sort=relevance` 的分数只是粗排（标题×2 + 内容覆盖词数×1，只统计显示用前 3 条命中消息内容），
   且只在最近 200 个候选会话内排序；非精确全局相关度。
3. 只匹配 `user`/`assistant` 消息；`tool` 消息（含工具回传内容）不参与搜索也不进 snippet。
4. 超过 64 字的单词被截断为前 64 字参与匹配（不是忽略、不是 400）；超过 5 个词时后面的词被忽略。
5. snippet 命中词被截断到片段上限以内时的兜底与 N6 相同（`hit_len=min(len(词), max_len-2)`）。
6. 不改变 N6 的 `q/count/items/session/hits` 字段语义；不新增表/依赖/环境变量。

### 技能（Skills）只读工具 skill_search / skill_get（N11 · 2026-12-26）

复用既有 `app/skills.py` 的 `recall` / `list_skills` / `get_skill`（`mem.skill` + `mem.doc(kind='skill')`），
**不新建存储、不读本地文件、不绕过 owner/enabled 过滤**；与 N2 `mem_*` 同一「本地只读工具」路径：

- **注册**：`AI_TOOLS` 新增两个 function（`TOOL_NAMES` 随之 6→8），`SKILL_TOOL_NAMES={"skill_search","skill_get"}`。
  系统提示 `SYSTEM_PROMPT_BASE` 增加两条用途说明。**不加入** winTool 审批白名单（`approval.AI_CHAT_READONLY_TOOLS` 仅 4 个 `win_*`）。
- **执行**：`_run_tool_once` 命中 `SKILL_TOOL_NAMES` → `asyncio.to_thread(_run_skill_tool, uid, name, args)`，
  **不调用 `agent_run.enqueue`、不经过 winTool、无需审批、不占 seq**；返回形状
  `{ok:true, result:{ok, tool, text, truncated, error?}}`。工具内部失败（空参/不存在/已停用/异常）返回
  `{ok:false, tool, text:"", truncated:false, error:<可读中文≤300>}`，SSE 发 `event: tool status="error"` 并回传模型继续；
  不会抛 500。多 `tool_call` 逐个执行、按 `tool_call_id` 回传。
- **`skill_search {query: string, limit?: int}`**（默认 3，clamp 1..5）：
  1. `skills.recall(query, limit=lim, user_id=<当前对话 owner>, record=True, source="ai_chat")`
     （recall 自带 `user_id` + `enabled=true` 过滤，记 `skill_hit(action='recall')`）；
  2. 无候选时退回 `skills.list_skills(q=query, enabled="on", limit=lim, user_id=<owner>)`（只读启用项）；
  3. 返回精简 JSON 数组（`text`），每项 `{name:<skill id>, slug:<id 最后一段>, title, snippet<=300}`
     （snippet 取 description，缺省 when_to_use）；总 `text` 截断 **≤2000** 并置 `truncated=true`；
  4. 无结果/空库 → `{ok:true, tool:"skill_search", text:"未找到相关技能", truncated:false}`；
     `query` 空/空白 → `ok=false, error:"query 不能为空"`。
- **`skill_get {name: string}`**（name/slug/id 均可）：
  1. 先 `skills.get_skill(name, user_id=<owner>, record=True, action="load", source="ai_chat")`；
  2. 未命中时用 `skills.list_skills(q=name, enabled="on", limit=20, user_id=<owner>)` 在**同一 owner 下**按
     id / title / slug 精确匹配解析出 id，再调一次 `skills.get_skill(解析后的 id, ...)`；
  3. 结果 `enabled=false` → `ok=false, error:"技能已停用：<name>"`；不存在 → `"技能不存在：<name>"`；
     正文为空（body 与 description 均空）→ `"技能正文为空"`；空名 → `"name 不能为空"`；
  4. 成功 `text = "# <title>\n\n<body>"`（body 空则退回 description），截断 **≤2000** 并置 `truncated`；
  5. 任何异常由 `_run_skill_tool` 转成 `"技能工具执行异常：<异常类名>"`（不泄露堆栈/DB 细节）。
- **不落正文**：`result.text` 只出现在 SSE `event: tool` 与回传模型的 `role=tool` 消息里；
  写入 `ai_chat_message.meta.tool_events` 的 skill 工具结果**去掉 `text` 字段**（仅留 `ok/tool/truncated/error`），
  助手 `content` 与历史消息同样不含技能正文。
- **实现位置**：`app/ai_chat.py`：常量 `SKILL_TOOL_NAMES`/`SKILL_SEARCH_DEFAULT_LIMIT=3`/`SKILL_SEARCH_MAX_LIMIT=5`/
  `SKILL_TOOL_SNIPPET_MAX=300`/`SKILL_TOOL_TEXT_MAX=2000`；`AI_TOOLS` 两项 schema；`SYSTEM_PROMPT_BASE` 两句；
  函数 `_skill_tool_error`、`_skill_slug`、`_clip_skill_text`、`_skill_search_tool`、`_skill_get_tool`、`_run_skill_tool`；
  `_run_tool_once` 的 `SKILL_TOOL_NAMES` 分支；`chat_events` 记录 `tool_events` 时对 skill 工具剥离 `result.text`。
- **测试**：`tests/test_ai_chat.py` 新增 5 个 `test_n11_*`（fake `app.skills` 的 recall/list_skills/get_skill）：
  `test_n11_skill_search_local_tool_loop`（不 enqueue、SSE tool start/done、owner/record/source 透传、
  limit clamp 5、snippet≤300、回传模型最终回答）、`test_n11_skill_search_default_limit_no_results_and_truncation`
  （默认 3/上限 5/0 回落、recall 无候选退回 list_skills(enabled="on")、未找到相关技能、空 query error、总长 2000 截断）、
  `test_n11_skill_get_local_tool_done_error_and_truncation`（5 个 tool_call：正常截断 2000、不存在、空名、停用、空正文；
  正文不落 `ai_chat_message` content/meta 与历史）、`test_n11_skill_get_slug_resolution_and_exceptions`
  （slug/标题解析、异常可读不泄露细节、未知工具）、`test_n11_skill_tools_schema_system_prompt_and_not_wintool`
  （schema/系统提示/不在 winTool 白名单）。既有 5 处工具数断言 6→8。
  `python -m pytest tests/test_ai_chat.py tests/test_ai_models.py -q` → **107 passed**（test_ai_chat 102 + test_ai_models 5）。

**限制**：
1. `skill_search` 复用 `skills.recall` 的 bigram/IDF 打分（只匹配 title/tags/when_to_use/description，**不搜正文**）；
   无候选才退回 `list_skills(q=)` 的 ILIKE（title/description/tags/id）。不新增全文检索/向量召回。
2. `skills.recall`/`get_skill` 的命中审计照常写入 `mem.skill_hit`（`source="ai_chat"`，`record=True`），
   即对话内 skill_get 会 `hit_count +1`，与 MCP `skill_recall`/`skill_get` 同口径；若 skills 表不存在/DB 异常，
   工具返回 `ok=false` 可读错误（不抛 500），**不会**误报"未找到相关技能"（仅空结果时才是该文案）。
3. `skill_get` 的 `text` 超 2000 字直接硬截断（不保留 markdown 结构完整性）；`skill_search` 截断可能切断 JSON 尾部。
4. `list_skills` 解析 slug/title 只在最多 20 条 `q` 命中内做精确匹配；重名/歧义时取第一条。
5. `enabled=false` 的技能 `skills.get_skill` 本身会返回，本工具层额外拒绝（"技能已停用"），不回正文。
6. 不新增表/接口/依赖/env；技能工具只在 AI 对话（chat_events/chat_once 及复用它们的 `/v1/chat/completions`）内生效。

### OpenAI `/v1/models` + 供应商模型发现（N12 · 2026-12-26）

**1) `GET /v1/models`（标准 OpenAI 路径，根路径注册，直连服务端口）**

- **鉴权**同 N4 `_openai_auth`：`Authorization: Bearer <key>` 或 `x-api-key: <key>`，仅放行 owner 有效 key；
  缺失/错误/非 owner → **401** OpenAI 错误形状
  `{"error":{"message":"…","type":"invalid_request_error","param":null,"code":"invalid_api_key"}}`
  （不复用 `/console/api/*` 的 ConsoleAuthMiddleware，不带 `ok` 字段）。
- **数据源**：只读 `mem.llm_model` 中 `enabled=true` 的行（`left join mem.llm_vendor` 仅取 vendor 信息），
  按现有表结构查询；**不返回任何 key（含 masked）、`base_url`、`label`、模型主键 `mdl-*` 等敏感/内部字段**。
- **响应 200**：`{"object":"list","data":[{"id":"<model_id>","object":"model","created":0,"owned_by":"<vendor_id>"}]}`。
  - `id` 取 `mem.llm_model.model_id`（空则退回 `label`，仍空跳过）；**唯一去重**（同 id 只保留按
    `model_id asc, id asc` 先出现的那条）；`owned_by` 取 `vendor_id`（缺则 vendor name）。
  - `data` 按 `id` 升序稳定排序；空列 → `200 {"object":"list","data":[]}`。
  - 可选 query `?vendor_id=<vend-…>` 只返回该供应商下 enabled 模型；未知 vendor 返回空列表 200。
  - 查询内部异常 → `500 {"error":{"message":"查询模型失败","type":"api_error","param":null,"code":"model_lookup_failed"}}`（不回显 DB 细节）。
- 实现：`app/ai_chat.py` `list_openai_models` / `openai_models`，`register_ai_chat` 注册 `mcp.custom_route("/v1/models", methods=["GET"])`。

**2) `POST /console/api/ai/vendors/{id}/discover`（console auth owner；`/console/api/*` 中间件统一鉴权）**

- 复用该 vendor 已存 `base_url` 与解密后的 key（`ai_models._vendor_key_plain`，`auth_style` 决定 `Authorization: Bearer` 或 `x-api-key`），
  用 `ai_models._probe_http` 发 `GET {base_url}/models`，**timeout=8.0s**；**key 不落日志、不回显、错误文案经 `_redact` 掩码**。
- **vendor 不存在**（或不属于当前用户）→ `404 {"ok":false,"error":"供应商不存在"}`；其他异常 → 500 可读错误。
- **响应解析**：兼容 `{"data":[{"id","owned_by"?}]}` 与直接 `[{"id"}|"id"]` 列表；去重（id 不区分大小写，保留首条）、
  最多 **200** 条、每条 `id` 截断 ≤200 字；`owned_by` 可选（≤120 字，空则省略）。
- **可达**：`{"ok":true,"reachable":true,"latency_ms":<ms>,"models":[{"id":"…","owned_by"?}],"count":<n>,"apply":false}`（默认 `apply=false` 只预览，**不写库**）。
- **不可达**（网络错/HTTP 错误/超时/响应不是 models 格式）：口径同既有 vendor test ——
  `{"ok":true,"reachable":false,"latency_ms":<ms>,"error":"<已脱敏可读错误≤300>"}`（HTTP 200，不含 `models`/`apply` 字段）。
  vendor 无 key 时不会伪造鉴权头，同样走此不可达分支（由远端 401/错误给出可读 error）。
- **`apply=true`**（query `?apply=true` 或 JSON body `{"apply":true}`，默认 false）：
  - 以 `vendor_id + model` 规范化比较（去首尾空格 + 不区分大小写）本地 `mem.llm_model` 已有 `model_id`；
  - 不存在的前 **≤50** 条按 `create_model` 规则新增：`id="mdl-"+12hex`、`label=id`、`max_tokens(max_output)=0`、
    `is_default=false`、`enabled=true`；**不改动任何已有模型与默认模型**；单次上限 50，超出部分下次 apply 再补（旧条目跳过，天然幂等、不重复插入）；
  - 响应在原字段上加 `discovered`（发现总数）、`added`（本次新增数）、`skipped`（`discovered - added`，含已有+超上限）、
    `added_models:[{"id":"mdl-…","model":"<model_id>"}]`。
  - 重复 apply 幂等：已存在的不会再次插入；新增模型不会成为默认模型。
- 实现：`app/ai_models.py` 常量 `DISCOVER_MAX_MODELS=200`/`DISCOVER_MODEL_ID_MAX=200`/`DISCOVER_APPLY_MAX=50`/`DISCOVER_TIMEOUT=8.0`，
  函数 `_norm_model_key`/`_parse_discover_models`/`discover_vendor`，路由 `vendor_discover` 注册
  `POST /console/api/ai/vendors/{id}/discover`。

**限制**：

1. `/v1/models` 只列已登记且 `enabled=true` 的本地模型行（含未设默认的），不合并 vendor 远端未登记模型；不读任何 `api_key` 列。
2. `apply=true` 每供应商单次最多新增 50 条；按解析后列表顺序截断，超出 50 的部分保留给后续 apply；新增模型一律非默认、`max_tokens=0`。
3. discover 复用 `_probe_http`（`urllib`，最多读 400KB 响应）；响应体过大/分页接口只解析首页，不跟随远端分页。
4. nginx 未加 `/v1` location（同 N4 限制 1），经域名访问需另配；直连 41012 可用。
5. 测试：`tests/test_ai_chat.py` 新增 2 个 `test_n12_*`（路由注册+ConsoleAuthMiddleware 不拦截+无 key/错 key/非 owner 401 形状+
   Bearer/x-api-key 200 形状/只 enabled/去重/排序/vendor_id 过滤/空列表/不泄露 key 与敏感字段；查询异常 500 OpenAI 错误形状）；
   `tests/test_ai_models.py` 新增 4 个 `test_n12_*`（fake HTTP 解析/去重/上限 200/id 截断 200/owned_by/预览不写库/超时≤8s；
   错误脱敏与 vendor 404/格式错可读/直接 list 兼容/无 key 可读；apply 大小写去空格跳过已有+新增非默认不动默认+幂等+单次上限 50；
   路由注册/404/非 owner 404/query 与 body apply 开关）。`python -m pytest tests/test_ai_chat.py tests/test_ai_models.py -q` → **113 passed**（test_ai_chat 104 + test_ai_models 9）。

### 模型管理编辑/启用禁用/删除（N14 · 2026-12-26）

**1) `PUT|PATCH /console/api/ai/vendors/{id}`（console auth；`app/ai_models.py::update_vendor`）**

- body 字段均可选：`name`、`base_url`、`protocol`、`api_key`；未传字段保持原值。
- 校验同 create：`name` 去空白后非空（≤120 字）；`base_url` 去空白去尾斜杠后非空（≤300 字）
  且须 `http://`/`https://` 开头；`protocol` 默认 `openai`（≤20 字）。
- `api_key` **缺省 / null / 空串/纯空白 = 保留旧密文**（`api_key_enc` 原样不动，仅 `api_key` 明文列恒置空）；
  传非空字符串 → 重新 Fernet 加密写入 `api_key_enc`（`enc:v1:` 新密文，随机 IV 使密文与旧值不同）。
- 响应 `{ok:true, vendor:Vendor}`：只含 `key_masked`/`has_key`，**绝不回明文或密文**；日志只记
  `key_rotated`/`has_key`，不打印 key。
- 不存在/非本用户 → `404 {"ok":false,"error":"供应商不存在"}`；校验失败 → 400 可读中文。

**2) `DELETE /console/api/ai/vendors/{id}`（`?force=true` 或 body `{"force":true}`；`delete_vendor`）**

- 供应商有模型且未 `force` → **409** `{"ok":false,"error":"该供应商下还有 N 个模型，请先删除/迁移模型；或传 force=true 级联删除"}`
  （实现：`ConflictError(ValueError)`，`_status_for` 映射 409）。
- `force=true`：若其中任一模型 `is_default=true`（即默认 vendor）→ **400**
  `{"ok":false,"error":"该供应商包含默认模型，请先切换默认模型后再删除"}`，不删任何数据；
  否则在**该 owner 过滤下**先 `delete from mem.llm_model where user_id=%s and vendor_id=%s`，
  再 `delete from mem.llm_vendor where user_id=%s and id=%s`，返回
  `{ok:true, deleted:true, id:"<vendor_id>", deleted_models:N}`。
- 无模型 vendor 可直接删（无需 force，`deleted_models:0`）。注意库表 `llm_model.vendor_id`
  对 `llm_vendor(id)` 有 `ON DELETE CASCADE`，应用层先显式删模型再删 vendor，行为一致且可计数。
- **不物理删/不改** `mem.ai_chat_session`、`mem.ai_chat_message`（历史会话保留其 `model_id` 字面值；
  对应模型行被删后按既有 chat 解析口径解析失败/回落，不影响历史可读与导出）。
- 不存在/非本用户 → 404；重复删除 → 404（**无软删，幂等口径为"以实际状态为准：已不存在即 404"**）。

**3) `PUT|PATCH /console/api/ai/models/{id}`（`update_model`）**

- body 字段均可选：
  - `label`（`name` 为同一显示字段的别名，同时出现时 `label` 优先）：去空白截断 ≤200 字；空串表示清空
    label，视图中 `name` 回落显示 `model`（`model_id` 不可改）；不传保持原值。
  - `max_tokens`：必须为整数（拒绝 bool/浮点串/非数字）且 **0..1_000_000**（含边界），否则 400 可读错误；
    映射 `mem.llm_model.max_output`。
  - `enabled`：接受 bool / `0|1` / `"true|false|yes|no|on|off"`，其余 400「enabled 必须是布尔值」；
    **默认模型禁止禁用** → 400 `"默认模型不能禁用，请先切换默认模型"`（需先 `POST /models/{id}/default` 切换）。
- 响应 `{ok:true, model:Model}`；不存在/非本用户 → 404「模型不存在」。

**4) `DELETE /console/api/ai/models/{id}`（`delete_model`）**

- 默认模型（`is_default=true`）拒删 → **400** `{"ok":false,"error":"默认模型不能删除，请先切换默认模型"}`。
- 普通模型：物理 `delete from mem.llm_model where user_id=%s and id=%s`，返回 `{ok:true,deleted:true,id:"mdl-…"}`；
  不物理删会话/消息（历史 `model_id` 保留，解析失败按既有 chat 口径）；重复删除/不存在/非本用户 → 404。

**5) `POST /console/api/ai/models/{id}/enable` 与 `/disable`（便利接口）**

- 等价 `update_model(..., {"enabled": true/false})`：返回 `{ok:true, model:Model}`；
  重复启用/禁用幂等 200；禁用默认模型 → 400「先切换默认模型」；不存在/非本用户 → 404。

**路由/权限**：全部挂 `/console/api/ai/*`，走既有 `ConsoleAuthMiddleware`（无凭据 401；cookie/`x-api-key` 放行）；
`_uid(request)` 取 `request.state.user`（缺省 `owner`），SQL 全部带 `user_id=%s`，非本用户数据一律 404。
未新增表/迁移/依赖；未改动既有 create/list/test/default/discover 行为。

**测试**：`tests/test_ai_models.py` 新增 6 个 `test_n14_*`（`:642` 起）：
`test_n14_vendor_update_keeps_key_rotates_key_and_validation`（旧 key 保留/空与 null 不覆盖/换 key 密文改变且可解密/
响应与日志无明文、掩码正确/校验/404）、`test_n14_model_update_fields_validation_and_default_guard`
（label/name 别名/边界 0 与 1e6/非法 max_tokens/enabled 解析/默认模型禁用 400/404）、
`test_n14_model_enable_disable_and_edit_routes_status`（8 条新路由注册、PUT/PATCH 200/400/404、
enable/disable 幂等与默认 400）、`test_n14_model_delete_default_guard_and_regular_delete`（默认拒删/切换后可删/
物理删/二次 404/隔离）、`test_n14_vendor_delete_conflict_force_cascade_and_default_guard`（409 冲突/force 级联计数/
不触碰会话表/默认保护 400/空 vendor 直删/404）、
`test_n14_delete_routes_status_409_400_200_and_401`（DELETE 路由 200/409/400/force 200、模型删除 400/200/404、
真实 `ConsoleAuthMiddleware` 无凭据 401 / `x-api-key` 放行）。FakeStore 扩展新 SQL 形态。
`python -m pytest tests/test_ai_chat.py tests/test_ai_models.py -q` → **119 passed**（test_ai_chat 104 + test_ai_models 15）。

**限制**：
1. 模型 `model`（`model_id`）创建后不可改；需改名请删除后重建（默认模型需先切换默认）。
2. 删除 vendor/模型为物理删除，不写审计表；重复删除返回 404（非 200 幂等）。
3. 历史会话 `ai_chat_session.model_id` 可能指向已删模型行，本模块不级联清理；chat 侧按既有解析口径处理。
4. `force=true` 只删该 owner 名下模型与 vendor；若库中存在跨用户同 vendor_id 引用会由外键约束兜底（正常数据不存在）。
5. 变更 `base_url`/`protocol` 不自动重新探测连通性；可随后调用既有 `/test` 或 `/discover`。

### 模型用量统计（N16 · 2026-12-26）

**接口**：`GET /console/api/ai/usage?days=7&group=model|session|day|vendor`（console auth owner：
cookie / `x-api-key`；无凭据 401 `{"ok":false,"error":...}`）。

- `days`：统计窗口 = 最近 `days` × 24 小时（SQL `created_at >= now() - (%s::text || ' days')::interval`，
  以 DB `now()` 起算）；缺省 7；非整数/空/布尔 → 默认 7；整数 clamp **1..90**（0/负数→1，91/999→90）。
  `days` 永不导致 4xx/5xx。
- `group`：缺省/空 → `model`；大小写/首尾空白归一；允许 `model` / `session` / `day` / `vendor`；
  其它值 → **400** `{"ok":false,"error":"group 只能是 model/session/day/vendor"}`
  （在取数前拒绝，不执行 SQL）。
- 聚合范围：`mem.ai_chat_message` 中 `user_id = owner` 且 `role='assistant'`、`meta` 含 `usage` 且
  `meta.usage` 为 JSON 对象（`meta ? 'usage' and jsonb_typeof(meta -> 'usage') = 'object'`）、
  `created_at` 在窗口内的记录；`role=user/tool`、无 `meta.usage`、`usage=null`/非对象均不计入。

**响应**：

```json
{
  "ok": true,
  "days": 7,
  "group": "model",
  "totals": {
    "messages": 4, "prompt_tokens": 37, "completion_tokens": 18,
    "total_tokens": 55, "cancelled_messages": 2
  },
  "buckets": [
    {"key": "mdl-xxx", "messages": 2, "prompt_tokens": 30,
     "completion_tokens": 15, "total_tokens": 45}
  ]
}
```

- `buckets[].key`：`model`=`meta.model_id`（缺失/空 → `"unknown"`）；`vendor`=`mem.llm_model.vendor_id`
  （`left join mem.llm_model lm on lm.user_id = m.user_id and lm.id = (m.meta #>> '{model_id}')` 映射，
  查不到模型行/无 vendor → `"unknown"`）；`session`=`session_id`（缺失/空 → `"unknown"`）；
  `day`=`created_at AT TIME ZONE 'UTC'` 的 `YYYY-MM-DD`（**UTC 日期口径**，缺失 → `"unknown"`）。
- 排序：`day` 按 `key` 升序（日历顺序）；`model` / `session` / `vendor` 按 `total_tokens` 降序、
  同分 `key` 升序。
- 归一口径（逐行先归一，再分桶求和；`total_tokens` 缺失/非法时 = `prompt_tokens + completion_tokens`）：
  - `prompt_tokens` / `completion_tokens`：JSONB 取值 `(meta #>> '{usage,prompt_tokens}')` 先过正则
    `^[0-9]{1,18}$` 再 `::bigint`；缺失 / null / 非数字 / 负数 / 小数 / 布尔 / 超 18 位 → 0；
    1..18 位纯数字字符串（如 `"12"`）按整数接受。
  - `total_tokens`：同规则；缺失或非法 → 该行回落 `prompt_tokens + completion_tokens`；
    显式数值（含 0）按原值计入（不校验与 p+c 是否一致）。
  - `totals.messages` = 计入的记录数；`totals.cancelled_messages` = 同一过滤集中
    `meta.cancelled == true`（JSON `true` 或字符串 `"true"`）的记录数；
    `totals` 各项 = 各 bucket 求和（不重不漏）。
  - 空数据：`totals` 全 0（含 `cancelled_messages:0`）、`buckets: []`，`ok:true` 200。
- SQL 安全：`app/ai_chat.py::_USAGE_SQL` 全参数化（仅 2 个 `%s`：`m.user_id = %s` 与窗口 `days`），
  无字符串拼接 / 无 f-string；执行 `_rows(_USAGE_SQL, (uid, str(int(days))))`；
  owner 隔离在 `where m.user_id = %s` 与 `left join ... on lm.user_id = m.user_id` 双重带 user_id；
  `group` 白名单在 Python 侧校验后走固定分支聚合（不进 SQL）；注入串只进参数。
- 实现：`app/ai_chat.py` 常量 `USAGE_GROUPS`/`USAGE_DEFAULT_GROUP`/`USAGE_DEFAULT_DAYS`/
  `USAGE_MIN_DAYS`/`USAGE_MAX_DAYS`，`_USAGE_SQL`、`_usage_days`、`_usage_group`、
  `_usage_nonneg_int`、`_usage_day_key`、`_usage_cancelled`、`_fetch_usage_rows(uid, days)`
  （可取数函数 monkeypatch 单测）、`usage_summary(user_id, days, group)`；
  路由 handler `usage_stats` 注册 `GET /console/api/ai/usage`
  （与 `/console/api/ai/vendors`、`/models`、`/chat/*` 无路径重叠，注册无重复）。
- 测试：`tests/test_ai_chat.py` 新增 7 个 `test_n16_*`：四种 group（model/session/day/vendor）
  聚合/排序/ `bucket 求和 == totals`；空数据与脏 usage（null/缺字段/非数字字符串/负数/bool/非 dict 行/缺 key）
  不炸；`days` 默认/越界 clamp/非法回落；`group` 非法先抛 ValueError 不取数；SQL 参数化结构+注入串只进参数；
  FakeChatDB 端到端 owner 隔离/窗口/取消计数；路由注册无重复冲突+无 key 401+400 可读+clamp。
  `python -m pytest tests/test_ai_chat.py tests/test_ai_models.py -q` → **126 passed**
  （test_ai_chat 111 + test_ai_models 15）。

**限制**：

1. `days` 是滚动 24h 窗口（`now() - days*24h`），不是自然日边界；`day` 分桶按 UTC 日期，
   跨时区查看会有偏移（中国时区同一自然日可能落两个 UTC 桶）。
2. 仅统计 `meta.usage` 已落库的 assistant 消息：失败/中断且未拿到 usage 的消息不计入 `messages` 与
   token；`cancelled_messages` 也仅限同一过滤集。
3. `model_id` 存的是当时模型行主键；模型行被删后 `vendor` 分组回落 `unknown`（`model` 分组仍显示原 pk）。
4. 只读聚合，无新表/迁移/新依赖；无分页/CSV 导出；不按模型当前 `enabled` 状态过滤历史用量。

### 会话管理：重命名 / 删除 / 清空（N17 · 2026-12-26）

全部走既有 console auth（cookie / `x-api-key`，owner；无凭据 401 `{"ok":false,"error":...}`），
且**只作用于 `user_id = 当前 owner` 的会话**：会话不存在 / 非本人 / 重复删一律 **404**
`{"ok":false,"error":"会话不存在"}`（不区分「不存在」与「不是你的」，不泄露他人会话是否存在）。
路由注册顺序：三项都注册在 `GET /sessions/search` 之后（Starlette 先匹配先赢），
`{id}` 与 `{id}/clear`、`{id}/export|fork|messages|stream|cancel` 后缀不同互不吞；
`GET /sessions/{id}` 未定义（405）。实现在 `app/ai_chat.py`（`_clean_session_title` /
`rename_session` / `delete_session` / `clear_session` + handler `session_rename` /
`session_delete` / `session_clear`）。

#### 1) 重命名 `PUT|PATCH /console/api/ai/chat/sessions/{id}`

- 请求体：`{"title": "<字符串>"}`（`PUT` 与 `PATCH` 等价，都是全量设置 title；非 JSON body / 非对象按 `{}` 处理）。
- title 校验（`_clean_session_title`，先校验输入再查会话）：
  - 必须是 JSON 字符串；缺字段 / `null` / 数字 / 布尔 / 数组 / 对象 → **400**
    `{"ok":false,"error":"title 必须是字符串（1..80 个字符）"}`；
  - 制表/换行类空白控制符（`\t \n \r \v \f`）折成半角空格；其余 Unicode 控制/格式字符
    （`Cc/Cf/Cs/Co/Cn`，如 NUL、零宽空格 `\u200b`）直接丢弃；
  - 去首尾空白（含全角空格 `\u3000`、不换行空格 `\u00a0`），内部连续空白折叠为一个半角空格；
  - 规整后长度（Python 字符数，中文/emoji 按字符计）**1..80**；空/纯空白 → 400
    `title 不能为空（1..80 个字符）`；>80 → 400 `title 过长（最多 80 个字符）`；
    首尾空白不计入长度（去空白后 80 字可过）。
- 校验失败 400（不动库）；会话不存在/非本人 **404**；注意「非法 title + 不存在的会话」先命中 400。
- 成功：`update mem.ai_chat_session set title=%s, updated_at=now() where id=%s and user_id=%s`；
  只改 `title` + `updated_at`，不动 `model_id`/`created_at`/消息/`message_count`。
- 响应 200：`{"ok":true,"session":Session}`（`Session = {id,title,model_id,created_at,updated_at,message_count}`）。

#### 2) 删除 `DELETE /console/api/ai/chat/sessions/{id}`

- 无请求体。先查 owner 会话（不存在/非本人 → 404，不删任何数据）。
- 按序执行（非显式事务，单语句自动提交；与表 `ai_chat_message.session_id → ai_chat_session(id) on delete cascade` 口径一致）：
  1. `delete from mem.ai_chat_message where session_id=%s and user_id=%s` → 得到 `deleted_messages`；
  2. `delete from mem.ai_chat_session where id=%s and user_id=%s`（返回 0 视为并发已删 → 404）；
  3. 尽力清 `mem.ai_chat_cancel where session_id=%s and user_id=%s`（`_delete_cancel`，异常/无行忽略）。
- 响应 200：`{"ok":true,"deleted":true,"session_id":"<id>","deleted_messages":<n>}`。
- **重复删 404**（不是幂等 200，文档口径写死；Flutter 端按 404 当已删除处理）；
- 不影响其它会话 / 其它用户 / `mem.llm_model` / `mem.llm_vendor` 等其它表；不触碰文件系统与记忆库。

#### 3) 清空 `POST /console/api/ai/chat/sessions/{id}/clear`

- 请求体可空（`{}` 或空 body）。
- 会话不存在/非本人 → 404。存在则：
  1. `delete from mem.ai_chat_message where session_id=%s and user_id=%s` → `deleted_messages`；
  2. `update mem.ai_chat_session set updated_at=now() where id=%s and user_id=%s`（保留行、`title`、`model_id`、`created_at`）；
  3. 尽力清 `mem.ai_chat_cancel where session_id=%s and user_id=%s`（清空同时撤销未消费的取消标记）。
- 响应 200：`{"ok":true,"session_id":"<id>","deleted_messages":<n>,"session":Session}`，
  其中 `session.message_count = 0`，`title`/`model_id` 不变，`updated_at` 刷新。
- **重复 clear 幂等**：200 且 `deleted_messages = 0`。
- **清空后 `seq` 重算从 1 开始**：`_save_message` 用
  `select coalesce(max(seq),0)+1 as seq from mem.ai_chat_message where session_id=%s`，
  消息删空后 `max` 无行 → 新消息 `seq = 1`、之后 2、3…连续；`unique(session_id, seq)` 不冲突。
  清空后首条新 user 消息不会覆盖已有 `title`（`_touch_session` 只在 `coalesce(title,'')=''` 时补标题）。
- 事件流中途被 clear 的并发边界：已开始的 `/stream` 不感知清空，其 `assistant` 落库会按当时的
  `max(seq)+1` 继续写（可能形成被 clear 后的残留消息）；需要「停止」请用 N3 `cancel`。

**测试**：`tests/test_ai_chat.py` 新增 6 个 `test_n17_*`：
`test_n17_rename_session_cleans_title_keeps_fields_and_updated_at`（中文/全角空格/制表换行/控制符折叠、
`updated_at` 前进、`model_id`/消息/`message_count` 不变、Session 字段集）、
`test_n17_rename_validation_400_and_404`（空/纯空白/非字符串/81 字→400、80 字整可过、空白折叠后计长、
不存在/非本人/空 id→404、失败不动库）、
`test_n17_delete_session_messages_cancel_and_user_isolation`（`deleted_messages=3`、会话/消息/cancel 消失、
先删消息后删会话 SQL 顺序、其它会话/其它用户/模型表不受影响、重复删 404、删他人 404 且不动数据）、
`test_n17_clear_session_keeps_session_and_restarts_seq`（只清消息、会话/标题/模型保留、`message_count=0`、
cancel 清理、新消息 `seq=[1,2]`、重复 clear n=0、非本人/ghost 404）、
`test_n17_routes_auth_no_shadowing_and_status_codes`（PUT/PATCH/DELETE/clear 无 key 401、
PATCH/PUT 200 中文折叠、400 可读含非 JSON body、404、`/sessions/search` 与 export/messages/fork/cancel 仍命中、
`GET /sessions/{id}` 405、clear/重复 clear/delete/重复 delete 404）、
`test_n17_real_mcp_http_app_route_hit`（真实 `fastmcp.FastMCP.http_app()` 下同路径按序命中）。
`python -m pytest tests/test_ai_chat.py tests/test_ai_models.py -q` → **132 passed**
（test_ai_chat 117 + test_ai_models 15；原 126 + 6）。

**限制**：

1. 不新增表/迁移/依赖；删除/清空为多条单语句顺序执行（无跨语句事务）；若第 2 步失败会留下
   「消息已删、会话仍在」的中间态（可再调一次 delete 收尾）。消息删除带 `user_id` 条件，
   极端数据下若会话里混入他人 `user_id` 的消息，会由 FK cascade 在删会话行时一并清掉。
2. 重命名只改 `title` 不做重名校验、不限制字符集（仅 1..80 字符、去控制字符/折叠空白）；不改 `model_id`
   （换模型仍走既有接口/路径）。
3. 删除为物理删除（会话行 + 消息 + cancel 标记），不可恢复；不删 `mem.llm_model` 及其它表。
4. 没有列表分页/批量删/归档/回收站；没有「清空后保留系统提示」类消息；`GET /sessions/{id}` 未提供。
5. Flutter 端会话管理 UI/搜索入口留 N18。

## 3. curl 示例（把 `$KEY` 换成真实 x-api-key，勿写进脚本/文档）

```bash
BASE=http://127.0.0.1:41012
# 列供应商 / 新增供应商（响应只回 masked）
curl -s -H "x-api-key: $KEY" $BASE/console/api/ai/vendors
curl -s -H "x-api-key: $KEY" -H "Content-Type: application/json" \
  -d '{"name":"DeepSeek","base_url":"https://api.deepseek.com/v1","api_key":"sk-xxx"}' \
  $BASE/console/api/ai/vendors
# 连通性测试
curl -s -X POST -H "x-api-key: $KEY" -H "Content-Type: application/json" -d '{}' \
  $BASE/console/api/ai/vendors/<vendor_id>/test
# 新增模型并设为默认
curl -s -H "x-api-key: $KEY" -H "Content-Type: application/json" \
  -d '{"vendor_id":"<vendor_id>","model":"deepseek-chat","label":"DS 对话","max_tokens":3000,"is_default":true}' \
  $BASE/console/api/ai/models
# 新建会话
curl -s -H "x-api-key: $KEY" -H "Content-Type: application/json" -d '{"title":"手机对话"}' \
  $BASE/console/api/ai/chat/sessions
# 发消息（SSE）
curl -N -H "x-api-key: $KEY" -H "Content-Type: application/json" -H "Accept: text/event-stream" \
  -d '{"content":"帮我列一下 C:\\Users\\asywr"}' \
  $BASE/console/api/ai/chat/sessions/<session_id>/stream
# 断线补偿
curl -s -H "x-api-key: $KEY" \
  "$BASE/console/api/ai/chat/sessions/<session_id>/messages?after_seq=2"
# N3 停止生成（可空 body；流式 SSE 会在 ≤0.5s 内收到 event: done，message.meta.cancelled=true）
curl -s -X POST -H "x-api-key: $KEY" \
  "$BASE/console/api/ai/chat/sessions/<session_id>/cancel"
# N5 自动降级 fallback（模型行 id；主模型 401/429 等且尚未发 delta 时自动改用候选，done.message.meta 带 fallback_from/model_id）
curl -N -H "x-api-key: $KEY" -H "Content-Type: application/json" \
  -d '{"content":"你好","model_id":"mdl-0893ef5f2a65","fallback_model_ids":["mdl-6ced50e311e1"]}' \
  $BASE/console/api/ai/chat/sessions/<session_id>/stream
# 或仅靠部署 env：AI_CHAT_FALLBACK_MODELS=mdl-0893ef5f2a65,mdl-6ced50e311e1（示例推荐值，按实际模型行 id 配置）

# N6 导出（md 默认；format=json 返回 JSON；均需 console 鉴权）
curl -s -H "x-api-key: $KEY" "$BASE/console/api/ai/chat/sessions/<session_id>/export"
curl -s -H "x-api-key: $KEY" "$BASE/console/api/ai/chat/sessions/<session_id>/export?format=json"
# N6 Fork（at_seq 可选：只复制 seq<=at_seq；缺省全部）
curl -s -X POST -H "x-api-key: $KEY" -H "Content-Type: application/json" \
  -d '{"at_seq":2}' "$BASE/console/api/ai/chat/sessions/<session_id>/fork"
# N6 搜索（标题或消息内容 ILIKE；q 必填；limit 1..50 默认 20）
curl -s -H "x-api-key: $KEY" "$BASE/console/api/ai/chat/sessions/search?q=python&limit=20"
# N10 搜索增强（多词 AND：最多 5 词各 ≤64 字；只搜 user/assistant 消息；sort=relevance 粗排，缺省 recent）
curl -s -H "x-api-key: $KEY" "$BASE/console/api/ai/chat/sessions/search?q=python%20fastapi&sort=relevance"
# N7 历史字符预算（默认 24000；仅部署 env 调整，例：AI_CHAT_HISTORY_CHAR_BUDGET=12000；无新增接口）

# N4 OpenAI 兼容接口（直连服务端口；标准路径 /v1/chat/completions）
# 非流式（Bearer 或 x-api-key 均可；model 可空/default/auto 或模型行 id/model_id/label）
curl -s -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
  -d '{"model":"default","messages":[{"role":"user","content":"用一句话介绍你自己"}]}' \
  $BASE/v1/chat/completions
# 流式 SSE（续聊带响应头 X-Session-Id；OpenAI SDK 的 base_url 可设为 $BASE/v1）
curl -N -H "x-api-key: $KEY" -H "Content-Type: application/json" \
  -H "X-Session-Id: <session_id>" \
  -d '{"model":"default","stream":true,"messages":[{"role":"user","content":"列一下我的用户目录"}]}' \
  $BASE/v1/chat/completions

# N12 OpenAI 模型列表（Bearer 或 x-api-key 均可；只读 enabled 模型；?vendor_id= 可选过滤）
curl -s -H "Authorization: Bearer $KEY" $BASE/v1/models
curl -s -H "x-api-key: $KEY" "$BASE/v1/models?vendor_id=<vendor_id>"
# N12 供应商模型发现（默认预览不写库）
curl -s -X POST -H "x-api-key: $KEY" -H "Content-Type: application/json" -d '{}' \
  $BASE/console/api/ai/vendors/<vendor_id>/discover
# N12 发现并新增缺失模型（前 ≤50 条，幂等；不改已有/默认模型）
curl -s -X POST -H "x-api-key: $KEY" -H "Content-Type: application/json" \
  -d '{"apply":true}' $BASE/console/api/ai/vendors/<vendor_id>/discover
# N14 编辑供应商（不传 api_key 或 api_key="" 保留旧 key；传新值则重新加密）
curl -s -X PUT -H "x-api-key: $KEY" -H "Content-Type: application/json" \
  -d '{"name":"DeepSeek 新名","base_url":"https://api.deepseek.com/v1"}' \
  $BASE/console/api/ai/vendors/<vendor_id>
curl -s -X PATCH -H "x-api-key: $KEY" -H "Content-Type: application/json" \
  -d '{"api_key":"sk-new-key"}' $BASE/console/api/ai/vendors/<vendor_id>
# N14 删除供应商：有模型默认 409；force=true 级联删其模型（含默认模型时 400，先切默认）
curl -s -X DELETE -H "x-api-key: $KEY" $BASE/console/api/ai/vendors/<vendor_id>
curl -s -X DELETE -H "x-api-key: $KEY" "$BASE/console/api/ai/vendors/<vendor_id>?force=true"
# N14 编辑模型（label/name 别名；max_tokens 0..1000000；默认模型不可禁用）
curl -s -X PUT -H "x-api-key: $KEY" -H "Content-Type: application/json" \
  -d '{"label":"DS 对话","max_tokens":4096,"enabled":true}' $BASE/console/api/ai/models/<model_id>
curl -s -X POST -H "x-api-key: $KEY" $BASE/console/api/ai/models/<model_id>/disable
curl -s -X POST -H "x-api-key: $KEY" $BASE/console/api/ai/models/<model_id>/enable
# N14 删除模型（默认模型 400，先切换默认；普通模型物理删）
curl -s -X DELETE -H "x-api-key: $KEY" $BASE/console/api/ai/models/<model_id>
# N16 模型用量统计（owner；days 默认 7 clamp 1..90；group 默认 model，另支持 session/day/vendor；day 为 UTC 日期）
curl -s -H "x-api-key: $KEY" "$BASE/console/api/ai/usage?days=7&group=model"
curl -s -H "x-api-key: $KEY" "$BASE/console/api/ai/usage?days=30&group=day"
# N17 会话管理：重命名（PUT/PATCH 等价；title 1..80 字，去首尾空白/折叠内部空白/去控制字符；空/超长/非字符串 400）
curl -s -X PATCH -H "x-api-key: $KEY" -H "Content-Type: application/json" \
  -d '{"title":"季度复盘：预算与排期"}' $BASE/console/api/ai/chat/sessions/<session_id>
# N17 清空消息（保留会话/标题/model；返回 deleted_messages 与新 Session；重复 clear 200 n=0；新消息 seq 从 1 开始）
curl -s -X POST -H "x-api-key: $KEY" $BASE/console/api/ai/chat/sessions/<session_id>/clear
# N17 删除会话（先删消息再删会话并清 cancel 标记；重复删/不存在/非本人 404）
curl -s -X DELETE -H "x-api-key: $KEY" $BASE/console/api/ai/chat/sessions/<session_id>
```

## 4. 与 CONTRACT.md 的差异 / 实现备注

- 新增 `agent_run.SOURCES` 允许 `"ai-chat"`（否则 enqueue 会把 source 静默改写为 console）。
- `Vendor.is_default` 为派生字段；`protocol` 落在 `mem.llm_vendor.protocol` 列（迁移 + 应用侧 ensure）。
- 连通性测试 `POST /models/{id}/test` 返回体在契约字段外附 `model`（模型名）；
  `POST /vendors/{id}/test` 带 `model` 时也附 `model`。
- 工具回环要求 `agent_run.enqueue` 的 `session_id` 必须是 `mem.agent_session`，
  故在 chat session 首次触发工具时幂等创建桥接 `agent_session`（`as-{chat_session_id}`）。
- `ai_chat_message.meta` 记录 `model_id`、`finish_reason`、`usage`、`tool_events`、
  中断/错误时的 `interrupted`/`error`。
- N1 系统提示词/指令注入：`tests/test_ai_chat.py` 新增 4 个 `test_n1_*` 用例，fake 模型
  捕获 messages 断言 `messages[0].role == "system"` 且含 4 个工具名与安全口径、工具回环
  与历史重建后仍只有一条 system、`ai_chat_message` 无 system 行且 seq 连续、mem 文档
  `ai/instructions.md` 与 env `AI_CHAT_SYSTEM_EXTRA` 追加生效、文档缺失/异常忽略、
  超长截断与历史混入 system 剔除。命令：
  `python -m pytest tests/test_ai_chat.py tests/test_ai_models.py -q` → 52 passed。
