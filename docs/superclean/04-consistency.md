# 04 · 实体目录一致性校验（脚本 + pytest + 白名单）

> 卡：t-20261223-c8590c（P1，父卡 t-20261223-bbd3c2）｜执行：worker（opencode）｜日期：2026-12-23
> 产出：`scripts/check_registry_consistency.py` + `tests/test_registry_consistency.py` + 本文件
> 约束：只读（`default_transaction_read_only=on`），不自动改数据。

## 0. 结论

1. 校验脚本已落地：从环境变量 `MEM_DSN`（或 `--dsn`）连 mem，查 `information_schema` 表集合、`mem.entity_registry`（entity_key / primary_table）、`mem.doc` kind 分布，输出四类差集；无 DSN 打印用法并退出码 **2**，连不上退出码 **3**，有差集退出码 **1**，干净退出码 **0**。
2. 单测不依赖真库：`python -m pytest tests/test_registry_consistency.py -q` → **12 passed, 1 skipped**（skip = 未设置 `MEM_DSN` 或真库不可达；本机 DB 直连当前 blocked，见 `01-inventory.md` §2）。
3. 白名单 3 张表（理由写进脚本 `EXEMPT_TABLES`，与 `scripts/registry_inventory_offline.py` 共用同一份文案并有测试锁定一致）：`doc_version` / `_snapshot_meta` / `entity_registry`。
4. **线上现跑尚未执行**（DB blocked）。按离线盘点预期，首次对线上跑会报：未登记表 26 张（其中 3 张 `_bak_*` 不应登记）、未登记 doc.kind 1 个（`log`，62 条）；登记但表不存在 0；已登记但线上 0 条 0。等卡 02 把 registry 补齐（或显式豁免备份表）后应变 PASS。

## 1. 四类差集口径

| # | 差集 | 判定 | 数据来源 |
|---|---|---|---|
| 1 | 未登记表 | 线上 `information_schema.tables`（schema=mem, BASE TABLE）有、`entity_registry.primary_table` 去重后无；扣白名单 | `information_schema.tables` vs `mem.entity_registry` |
| 2 | 登记但表不存在 | `entity_registry.primary_table` 有、线上表集合无；扣白名单 | 同上 |
| 3 | 未登记 doc.kind | `mem.doc.kind` distinct 有、`entity_registry` 无对应 `doc.<kind>` 实体行 | `mem.doc` vs `entity_registry.entity_key LIKE 'doc.%'` |
| 4 | 已登记 doc.* 但线上 0 条 | `entity_registry` 有 `doc.<kind>`、`mem.doc.kind` distinct 无 | 同上 |

补充口径：
- `primary_table` 统一规范化（`mem.foo` / `foo` / 引号 / 大小写）后比较；`doc.event` 等 25 个 doc.* 都指向 `mem.doc`，表集合去重后只算一张。
- `doc.kind` 用 `entity_key` 前缀 `doc.` 推断（如 `doc.log` → `log`），与 `backfill.sql` 的 `lifecycle_cols={"kind": ...}` 一致。
- 本脚本**不做**「表有数据但 0 行/失联登记」的行数判断（那需要 `01-live-queries.sql` 的 Q1/Q7）；只看集合一致性。

## 2. 白名单（`EXEMPT_TABLES`）

| 表 | 理由 |
|---|---|
| `doc_version` | 文档版本历史（`mem.doc` 的从表），无独立实体语义，12-04 快照起豁免登记 |
| `_snapshot_meta` | 2026-11-29 baseline 快照元数据表，非业务实体（registry 里另有同名实体行，`l1=证据审计`） |
| `entity_registry` | 注册表自身，不登记自己 |

> 备份表 `_bak_*` **不进白名单**：它们不该作为实体登记，但也不应长期留在 schema 里；脚本先报出来，由卡 02/后续退役流程处理（删除前须备份校验 sha256，见硬边界）。若后续确认保留备份表，可加白名单并写明原因与退役日期。

## 3. 用法

```powershell
# 1) 无 DSN：打印用法，退出码 2
python scripts/check_registry_consistency.py

# 2) 只读校验（环境变量）
$env:MEM_DSN = "postgresql://<readonly_user>:<pass>@pg.k3s.lan:31025/mem"
python scripts/check_registry_consistency.py
echo $LASTEXITCODE   # 0=PASS / 1=有差集 / 2=缺 DSN / 3=连不上

# 3) 机器可读
python scripts/check_registry_consistency.py --dsn "$env:MEM_DSN" --json

# 4) 单测（无库环境 skip 不红）
python -m pytest tests/test_registry_consistency.py -q
```

环境变量：`MEM_DSN`（必填）、`MEM_CONNECT_TIMEOUT`（默认 5 秒）。
只读保护：`psycopg.connect(..., options="-c default_transaction_read_only=on")`。

## 4. 测试覆盖（`tests/test_registry_consistency.py`）

纯函数（不依赖 DB）：
- `normalize_table`：`mem.doc` / 大写 / 带引号 / 空值。
- `classify_tables`：干净、未登记 + 登记缺失 + 白名单剔除、自定义白名单。
- `doc_kinds_from_registry` / `classify_doc_kinds`：`doc.log` 缺口（62 条）、登记但线上 0 条。
- `build_report` + `format_report`：PASS/FAIL 与四类差集文案。
- 白名单一致性：`check_registry_consistency.EXEMPT_TABLES == registry_inventory_offline.EXEMPT_TABLES`。
- CLI：无 `MEM_DSN` → 退出码 2 且 stderr 含 `MEM_DSN`；`--help` → 0。

真库用例（可选）：`test_live_consistency_skips_when_db_unavailable` —— 无 `MEM_DSN` 或连接失败时 `pytest.skip(...)` 带明确原因；有真库时取数并断言报告结构。

本机实测输出（2026-12-23）：

```text
$ python -m pytest tests/test_registry_consistency.py -q
............s                                                            [100%]
12 passed, 1 skipped, 1 warning in 0.38s

$ python scripts/check_registry_consistency.py   # 未设 MEM_DSN
（打印用法到 stderr）
错误: 未设置 MEM_DSN 且未传 --dsn
exit=2
```

## 5. 巡检 / CI 接入建议（本轮未改 CI）

1. 每晚或每次发版后跑一次 `python scripts/check_registry_consistency.py --json`，有差集（退出码 1）写入巡检告警；需要只读 DSN 注入到 k3s CronJob 或本机定时任务。
2. 新迁移评审时：`create table mem.*` 同 PR 必须同时更新 `entity_registry` 回填 SQL（或把表加入白名单并写理由），否则脚本会报「未登记表」。
3. 卡 02 完成后用本脚本验收：期望 `PASS（无差集）`；若仍保留 `_bak_*`，脚本会继续报 3 张未登记表（这是有意保留的提醒，不是误报）。

## 6. 待确认 / 依赖

- 线上真跑结果（需要 `MEM_DSN` 只读账号或 k3s secret `mem-ha`）：见 `01-inventory.md` §2。
- 父卡背景提到的 `approval_audit` / `run_approve_grant` 不在本仓 migrations；若线上存在，首次真跑会出现在「未登记表」里。
