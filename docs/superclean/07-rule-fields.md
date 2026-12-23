# 07 · 规则字段完善与规则审计（mem.rule 多目标 / 增量覆盖）

> 卡：t-20261223-8e870a（P1，父卡 t-20261223-db8f28）｜执行：worker（opencode）｜日期：2026-12-23
> 前置：`migrations/2026-12-23-mem-rule.sql`（mem.rule 主表）、卡 02 `app/rules.py` 切 PG（commit `5fb8f08`）。
> 本卡 DDL：`migrations/2026-12-23-mem-rule-history.sql`（已在线执行：mem.rule_history，0 行起）。
> 口径：`mem.rule` 是规则层唯一真源；`docs/superclean/05-decisions.md` 等正文不变。

## 1. 字段总表（mem.rule）

| 字段 | 类型 | 默认 | 口径 |
|---|---|---|---|
| `path` | text PK | — | = `mem.doc.path`（规则正文/详情仍在 mem.doc） |
| `user_id` | text | `owner` | 归属用户；旧记录字段名 `uid` 在应用层映射 |
| `kind` | text | `rule` | `rule` / `redline` / `postmortem` / `decision`（规则层主要用前两类） |
| `title` / `summary` | text | `''` | 标题、摘要（gate/search 渲染用） |
| `priority` | int | 50 | 1..100，权重排序 |
| `pinned` | bool | false | 置顶优先（排序在 priority 前） |
| `mandatory` | bool | false | 强制规则：gate 独立占席，不占 `_GATE_RULE_MAX` 名额 |
| `project` | text | `''` | 规则归属项目（`_rule_hit` 命中用） |
| `topics` | jsonb | `[]` | 主题词数组 |
| `approved` | bool | false | 已批准才进 active()；pending 不进 |
| `deleted` | bool | false | 软删/搬家后旧 path 置 true（行保留，可追溯） |
| `scope` | text | `global` | `global \| project \| post \| tool \| agent`：规则**默认作用层**的声明（见 §2） |
| `applies_to` | jsonb | `{}` | 目标白名单 `{tools, posts, projects, agents}`；**空 = 全局**（见 §3） |
| `review_on` | date | null | 到期复审日 `YYYY-MM-DD`；空 = 未设 |
| `version` | int | 1 | 同 path 每次规则字段写入/更新 **+1**（新建=1） |
| `supersedes` | text | `''` | 被本规则取代的旧 path（可空） |
| `agent_id` | text | `''` | 写入者/专属 agent（可空；空=通用） |
| `source` / `anchor` / `by` | text | `''` | 来源、锚点、写者（ai/auto/review） |
| `created_at` / `updated_at` | timestamptz | now() | 创建/最近更新时间（每次写更新） |
| `superseded_by` | text | `''` | 保留列（被谁取代，可空） |

应用层返回记录同时带 `ts`（= `updated_at` ISO 串，兼容旧 JSONL 排序键）与 `uid`（= `user_id`）。

## 2. scope 语义

`scope` 是**声明性默认层**，说明这条规则主要面向哪类上下文；**真正的匹配白名单是 `applies_to`**：

- `global`：全局规则（默认；`applies_to={}` 时对任何上下文生效）。
- `project`：面向某项目（通常配合 `applies_to.projects=["zhishu"]` 或 `project` 字段）。
- `post`：面向岗位（`applies_to.posts=["post:ops"]` 等）。
- `tool`：面向某个 AI 工具/客户端（`applies_to.tools=["opencode"]`）。
- `agent`：面向某个 agent/实例（`applies_to.agents=["wintool"]`）。

约束：一条规则可以同时声明多维（如同时限 tools + posts + projects），此时 `rule_matches` 要求**每个非空维度都必须命中**。
仅设 `scope` 不设 `applies_to` 不会自动过滤（保证旧调用/旧记录兼容）；要真正按上下文投放，请写 `applies_to`。

## 3. applies_to 示例与匹配规则

```json
{
  "tools": ["opencode"],
  "posts": ["post:ops"],
  "projects": ["zhishu"],
  "agents": ["wintool"]
}
```

- 纯函数：`app/rules.py: rule_matches(rec, *, tool="", post="", project="", agent="") -> bool`
  - `applies_to` 为空/未配置 → 全局，返回 `True`；
  - 每个**非空**列表字段都要与对应上下文命中（大小写不敏感；上下文可为单值或 list）；
  - 调用方拿不到某个上下文字段（空串）→ 该维度视为未命中（作用域规则不投放，"拿不到就只给 global"）；
  - `applies_to` 传 JSON 字符串也可解析（MCP `rule_set` 两收：JSON 字符串或 dict）。
- 常用写法：
  - 只给 opencode 用：`{"tools":["opencode"]}`
  - 只给运维岗位：`{"posts":["post:ops"]}`
  - 只给智枢项目：`{"projects":["zhishu"]}`
  - 全局：`{}`（或省略）
- 老规则（回填自 mem.doc 的 191 行）全部是 `scope=global`、`applies_to={}`，行为与切换前一致。

## 4. MCP 工具（`app/mcp_server.py`）

- `rule_list(include_all=False)`：每条返回含 `scope/applies_to/review_on/version/supersedes`；
  `include_all=true` 连未批准（pending）一起列（仍排除已软删与 supersede 隐藏项）。
- `rule_set(doc_id, priority=None, pinned=None, project=None, topics=None, note="",
  scope=None, applies_to=None, review_on=None, supersedes=None)`：
  - 缺省 `None` = **保留旧值**（旧调用完全兼容）；
  - `applies_to` 传 JSON 字符串或 dict；传 `""` 清空为 `{}`（全局）；
  - `review_on` 传 `YYYY-MM-DD`，传 `""` 清空；非法日期/JSON/scope 直接报错不写库；
  - 每次写入 `version = version + 1`（新建 = 1），并写一条 `mem.rule_history`。
- 等价 service 签名：`service.rule_set(user_id, doc_id, priority=None, pinned=None,
  project=None, topics=None, note="", scope=None, applies_to=None, review_on=None, supersedes=None)`。

## 5. 规则审计：mem.rule_history

DDL：`migrations/2026-12-23-mem-rule-history.sql`

| 字段 | 说明 |
|---|---|
| `id` | bigserial 主键 |
| `path` | 被改规则 path（approve 时记旧 path 与新 path 两条） |
| `at` | 写入时间（默认 now()） |
| `by` | 操作者（ai/auto/review/test…） |
| `action` | `set`（新建/首次出现）\| `update`（字段变更）\| `remove`（软删）\| `approve`（review 搬家） |
| `diff` | jsonb：`{changed:[字段...], before:{...}, after:{...}}` 或 `{created:true, after:{...}}`；摘要截断 300 字 |

容错：history 写入独立于主写（主写提交后另起连接）；表缺失或写失败不影响 `mem.rule` 主写（只丢审计行）。

查询示例：

```sql
-- 某条规则的变更时间线
select at, "by", action, diff from mem.rule_history
where path = 'cloud/owner/20261223-1d0948e8.md' order by id;
```

## 6. 验收口径

- 单测：`python -m pytest tests/test_rule_fields.py tests/test_rules_pg.py -q`
  - 归一化/非法参数、`rule_matches`（全局/单维/多维必须全命中/多值/大小写）、
    `service.rule_set` 新字段 + 改 scope 后 version+1 + history 记录、`rule_list` 返回新字段、
    MCP `rule_set/rule_list` 透传。
- 集成（显式 `MEM_DSN` 才跑，写 `zz-test-*` 并清理）：`set_rule → version=1`，
  更新 scope → `version=2`，`update(priority/applies_to)` → `version=3`，
  `mem.rule_history` 依次 `set/update/update` 且 diff 标出 `scope`/`priority`。
- 线上只读样本：`service.rule_list("owner")` 返回 185 条 active，每条含
  `scope=global / applies_to={} / review_on="" / version=1 / supersedes=""`（旧规则默认值）。
- 遗留：生产镜像切换与双副本验收由主智能体 rollout 后完成（本卡只改代码 + DDL）。
