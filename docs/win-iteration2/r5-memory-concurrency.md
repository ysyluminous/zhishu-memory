# r5：zhishu-memory 模型表并发字段对齐（本地代码，线上迁移待授权）

- 日期：2026-12-29 00:40
- 边界：Agent 新表 `llm_vendors` / `llm_models` 是当前主用（winTool「模型供应商」/Flutter AI 对话已切 Agent）；本仓库仅做 **Memory 旧表兼容对齐**，不重启/不改线上四容器。

## 改动

- `app/ai_models.py`
  - `_SCHEMA_DDL` 幂等追加 `alter table mem.llm_model add column if not exists concurrency integer not null default 1`；
  - `_MODEL_COLS` 增加 `coalesce(concurrency,1) as concurrency`；
  - `_model_view` 输出 `concurrency`（默认 1，最小 1）。
- `app/org_supply.py`：`model_save` 支持更新 `concurrency`（int）。
- 新增 `migrations/2026-12-29-llm-model-concurrency.sql`：加列 + 存量统一 1（默认串行，后续按模型单独放开）。

## 验证

- `python -m pytest tests/test_ai_models.py` → **15 passed**。
- 未部署/未执行线上迁移；Memory 旧 `mem.llm_vendor`/`mem.llm_model` 保持原数据（qiniu 旧 vendor vend-c733e9 等），与新 Agent 表（vend-8d65d480 / vend-136611a2）互不相干。

## 后续

- 若需要 Memory 旧 AI 对话/Flutter 回退连接也显示并发数：执行该 migration（无需重启或滚动重启 Memory 容器即可被 `ensure_schema()` 兼容）+ 发布代码；当前不影响 Agent 主链路。
