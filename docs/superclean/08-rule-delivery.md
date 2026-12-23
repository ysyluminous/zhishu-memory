# 08 · 规则投递融合（gate 上下文过滤 / compat 规则摘要 / 只读 API）

> 卡：t-20261223-c88291（P1，父卡 t-20261223-db8f28）｜执行：worker（opencode）｜日期：2026-12-23
> 依赖：卡 02 `app/rules.py` 切 PG（commit `5fb8f08`）、卡 03 字段与 `rule_matches`（commit `15eb317`）。
> 目标：各 AI 工具按场景拿到规则，而不是把 185 条全塞进 prompt；非 MCP 工具也有增量规则。

## 1. gate 规则段（`app/service.py`）

### 入口与上下文

- `gate(query, user_id, source="gate", ..., mode="", tool="", post="", agent_id="")`
  - 新增可选关键字 `tool/post/agent_id`（缺省空串，旧调用与旧响应格式不变）。
  - `tool` 缺省时：若 `source` 不是通用来源（`gate` / `mcp` / 空），则把 `source` 当工具名
    （如 `dsh` / `opencode` / `claude`）；否则为空。
  - `mode="fast"` 时把同样的上下文传给 `gate_fast(...)`。
- `gate_fast(..., *, tool="", post="", agent_id="")` 与 `_gate_rule_items(user_id, query, project, *, tool, post, agent_id)`：
  - 调 `rules.active(user_id, tool=..., post=..., project=..., agent_id=..., filter_context=True)`；
  - `project` 仍来自 `projects.match(query)`（项目命中），同时用于 `_rule_hit` 与 `applies_to.projects`。
- MCP `gate` 工具（`app/mcp_server.py`）：新增可选参数 `tool/post/agent_id`；`tool` 空时用请求头
  `x-client`（`_client_from_headers()`）推断；HTTP `/gate` 路由同理（body `tool/post/agent_id` 优先，
  否则 `x-client`）。DSH 插件 / opencode / 其他 MCP 客户端带上 `x-client` 即可按工具投放。

### 过滤口径

- 复用 `app/rules.py: rule_matches(rec, *, tool, post, project, agent)`：
  - `applies_to` 为空 → 全局规则，任何上下文都命中（**185 条回填老规则全部适用，行为与切换前一致**）；
  - `applies_to` 非空字段（tools/posts/projects/agents）**每个都要命中**；
  - 调用方拿不到的维度传空 → 该维度视为未命中（"拿不到就只按 uid + global"）。
- 所有调用方都没传上下文（`filter_context=True` 且 tool/post/project/agent 全空）→ 只投放
  `applies_to` 为空的全局规则，不把 `post:ops`/`opencode` 专用规则灌给无关场景。

### 预算与条数（未改）

- gate（完整模式）渲染：`_GATE_RULE_MAX = 12`（命中占一半、其余按排序填）；`mandatory` 独立占席不限名额；
  `_render_rule_block` 3600 字预算不变。
- gate_fast 渲染：`_fast_rule_items_for_context` 整块 8000 字预算、mandatory 摘要 80 字 / 非 mandatory 240 字，
  mandatory 全量渲染不变。上下文过滤只发生在选材之前，不改变旧排序/截断逻辑。

## 2. compat 跨工具指令块（`app/compat.py`）

非 MCP 工具（Claude Code / Codex / WorkBuddy / opencode / Cursor / Qoder / Trae…）读的是
`CLAUDE.md` / `AGENTS.md` / `MEMORY.md` 等静态指令文件。本次在 `<!-- zhishu-memory:begin vN --> ...
<!-- zhishu-memory:end -->` 标记块内追加「规则摘要」，让它们不调 gate 也能看到当前生效规则。

- 新增 `compat.rule_digest(tool="", *, max_chars=1500, limit=30)`：
  - 取 `mem.rule` 的 active 规则（`rules.active(DEFAULT_USER)`），过滤 `kind in (rule, redline)`；
  - 按 `rule_matches(rec, tool=tool)` 过滤：`applies_to` 为空或 `tools` 命中当前工具；
    带 `posts/projects/agents` 限制的规则不进静态文件（留给 gate 按上下文投放）；
  - 排序 `mandatory > pinned > priority > ts`；最多前 30 条；整段（含标题行）≤1500 字；
  - 每条一行：`- [rule/<priority> 强制|pin] 标题：摘要前 80 字`；标题/摘要按字段截断；
  - 规则层不可用/DB 异常返回空串（不拖垮文件写入）；`MEM_COMPAT_RULE_DIGEST=0` 可关闭。
- 纯函数 `compat.format_rule_digest(rows, *, tool="", max_chars=1500, limit=30)` 便于单测。
- 渲染：`block(version, text, digest="")` 把摘要接在提示词正文之后（仍在标记块内部，换行分隔）；
  `_render_onto` 自动按 `item["id"]` 作为 tool 计算摘要；Qoder frontmatter 格式同样生效。
- 幂等/备份/只改标记块语义不变：
  - 有块只替换 `begin … end` 之间内容，块外用户内容一字不动；无块追加；
  - 写前仍备份到 `data/compat/backups/<tool>-<时间>.bak`；
  - 内容未变（`after == raw`）不重写（`written=false`）；
  - `preview` 仍只算不写，返回的 `next`/`diff` 现在包含摘要后的新块；
  - 版本号仍由提示词版本决定：`apply_all(only_stale=True)` 只刷版本落后的块；
    已有同版本块想刷新摘要可对该工具调用 `apply(id)`（内容变化即重写并备份）或升提示词版本。

## 3. 只读 API

### `GET /console/api/rules`

- 注册位置：`app/console.py: register_console()` → `mcp.custom_route("/console/api/rules", methods=["GET"])`。
- 查询参数：`tool`、`post`、`project`、`limit`（默认 50，上限 500；非法 limit 用默认值，管理面口径不 400）。
- 返回：`{"ok": true, "count": N, "rules": [...], "stats": {...}}`，每条含
  `path/title/kind/priority/pinned/mandatory/approved/scope/applies_to/review_on/version/supersedes/...`。
- 过滤：传了 `tool/post/project` 任一 → 按 `applies_to` 过滤（没传的维度视为未知，全局规则 + 命中项）；
  都不传 → 返回全部 active 规则（按 mandatory/pinned/priority 排序）。只读，无写端点。
- 鉴权：路径在 `/console/api/*` 下，由 `ConsoleAuthMiddleware`（`app/console_auth.py`）统一拦截：
  浏览器登录 cookie / `x-review-token` / **winTool 桌面端的 owner `x-api-key`**（`api_key_owner`）。
  未配置登录时 fail-closed 503。

### winTool

仓库内没有独立的 `app/wintool_console_api.py`；现有约定是 winTool 桌面端持 owner `x-api-key`
直接复用 `/console/api/*`（见 `app/console_auth.py:18`、`app/mcp_server.py` 的 `api_key_owner` 流程），
因此 winTool 直接调 `GET /console/api/rules?tool=zhishu-tool&limit=...` 即可，无需另造未鉴权路由。

## 4. 各工具消费路径

| 工具 | 拿规则方式 | 实现 |
|---|---|---|
| DSH 插件 | 每轮调 gate（带 `x-client` 推断 tool） | `service.gate` → `_gate_rule_items` 上下文过滤 |
| opencode / MCP 客户端 | MCP `gate`（可选 `tool/post/agent_id`）或 `rule_list` | `app/mcp_server.py` → `service.gate/rule_list` |
| Claude Code / Codex / WorkBuddy / Cursor / Qoder 等 | compat 静态标记块里的「规则摘要」（全局 + 本工具） | `app/compat.py: rule_digest` → `block` |
| winTool 桌面端/面板 | 只读 API `GET /console/api/rules?tool=&post=&project=&limit=` | `app/console.py: rules_api` |
| 其他脚本/内部 | `service.rule_list(uid, tool=, post=, project=, limit=)` | `app/service.py` |

## 5. 验收与测试

- `tests/test_rule_delivery.py`（无库，全部通过）：
  - gate 规则段按 tool/post/project/agent 过滤；无上下文只出全局规则；输出字段/排序/预算未变；
  - `gate`/`gate_fast`/MCP `gate` 上下文透传与 `x-client` 回填；
  - `format_rule_digest` 过滤/排序/条数/字符预算；`rule_digest` 取 active 与异常降级；
  - compat `preview/apply`：块内含摘要、只改标记块、备份、幂等；
  - `/console/api/rules` 参数透传、默认 limit、路由仅 GET 注册。
- 回归：`tests/test_rule_delivery.py tests/test_rule_fields.py tests/test_rules_pg.py
  tests/test_gate_rules.py tests/test_rules.py tests/test_jsonl_cache.py`。
- 遗留：生产镜像重建/rollout 与真实双副本样本由主智能体执行（本次只改代码）。
