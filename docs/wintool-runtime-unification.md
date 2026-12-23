# winTool runtime 统一：kernel × approval（t-20261218-01d6b2）

> 父卡 t-20261218-b10133 ｜ Q2 ｜ 交付：2026-12-18
> 一句话：把 kernel 与 approval 合成一个可观测 runtime——**每个 step 过同一道门**，
> 状态迁移、审计、触达、恢复走同一套契约。

## 1. 现状问题（改造前）

| # | 问题 | 影响 |
|---|------|------|
| P1 | `step-start` 先于 `/run/approve` | require 时 step 已被标 running；deny 时 step 也被启动过——「未执行」与状态不符 |
| P2 | deny/require 收尾散在三处（kernel 伪造 outcome、API 层 ad-hoc 建卡、agent_run.block） | 契约不集中，幂等/审计口径各说各话 |
| P3 | `mem.approval_audit` 无 run_id/seq | 审计无法按 run 串联，面板看不到「这次拦截属于哪一步」 |
| P4 | require 答 A 后二次 approve 会再次 require | 「放行→再转人工」死循环（既有缺陷，本卡修复） |
| P5 | 运行时间线无聚合入口 | 验收 c「一次 run 全过程可按时间线追到 audit/event」缺数据源 |

## 2. 统一状态机（state × verdict × 副作用）

`agent_run.approve_step(uid, run_id, seq)` 是**唯一裁定入口**；kernel 不再自行判定或伪造结果。

| 入口状态 | verdict | run 迁移 | step 迁移 | 审计 / 事件 | 后续 |
|---|---|---|---|---|---|
| pending | allow | 不动（running） | 保持 pending → kernel step-start → execute → finish | collab_event `approve` | 正常推进 |
| pending | deny | → **failed** | → **failed**（error=`[approval:deny] …`，ended_at） | approval_audit(deny, run_id, seq) + event `approval_deny` | 绝不执行；用户 retry(reset) 才会重判 |
| pending | require_approval | → **blocked**（ask_id） | **保持 pending**（未启动） | approval_audit(require) + event `approval_require` + 五段式问卡 | 答 A 续跑 / 答 B 保持 blocked |
| pending | （无 verdict：旧服务端/网络降级） | 不动 | kernel 按原口径 start→execute→finish | event | 兼容旧底座 |
| failed 且 error 以 `[approval:` 开头 | — | 不动 | 不动 | — | **回放原 verdict**（deduped，不重复审计） |
| blocked 且已有 ask_id | — | 不动 | 不动 | — | **回放最近一次 require 判定**（不重建卡） |
| granted 放行凭据命中 | allow | 不动 | 不动 | event `approve(granted_by)` | 消费凭据（删除），放行本步一次 |

### 放行凭据（P4 修复）：`mem.run_approve_grant`

require 只表示「这一步要拍板」，答 A 才产生**一次性**放行：

```
require ──► run_approve_grant(pending, run_id, seq, ask_id)
答 A ──► _auto_unblock：run 置 queued + grant 置 granted
再跑本步 ──► approve_step 见到 granted：删除凭据、返回 allow（reason=问卡已放行本次执行）
答 B ──► run 保持 blocked，grant 永不 granted；force resolve 也不会凭空放行
```

没有凭据就不会自动执行；凭据消费即失效，绝不重放。force resolve（人工应急）不产生 granted，
未拍板就不会被自动跑——红线优先。

## 3. 契约清单（合并后）

**服务端**（`app/agent_run.py`）
- `approve_step()`：判定（approval.check/enforce）+ 状态迁移 + 审计 + 事件 + 凭据，一处完成。
- `run_timeline()`：只读聚合 step 里程碑 + approval_audit + collab_event + ask，按时间升序。
- `_auto_unblock()`：答 A → queued + grant(granted)；答 B 不动（既有语义保留）。

**API**（`app/wintool_run_api.py`）
- `POST /api/wintool/v1/run/approve {id,seq}` → `{ok, verdict, reason, policy_version, tool, audit_id, ask_id[, deduped|granted]}`（薄封装）。
- `GET /api/wintool/v1/run/timeline?run_id=` → `{ok, run, items[], counts{steps,audits,events,ask}}`。

**kernel**（winTool `src-tauri/src/kernel.rs`）
```
heartbeat → GET /run/steps → POST /run/approve
  ├ require_approval → 清 active + 桌面通知 + event（step 保持 pending）
  ├ deny             → 清 active + 桌面通知 + event（服务端已置 failed）
  └ allow / 降级      → step-start → execute_step → step-finish（原逻辑不变）
```

**UI**（winTool `AgentRuns.tsx`）：运行详情新增「运行时间线」（step/audit/event/ask 混排）。

## 4. 数据模型变更

| migration | 内容 |
|---|---|
| `2026-12-18-approval-audit-run-link.sql` | `mem.approval_audit` 加 `run_id`/`seq` + 索引 `(run_id, id desc)` |
| `2026-12-18-run-approve-grant.sql` | 新表 `mem.run_approve_grant`（一次性放行凭据） |

均幂等、带 rollback；正文/密钥依旧不落库（payload_hash 口径不变）。

## 5. 验收对照

- a) deny 100% 被拦且有审计（payload 只存 sha256[:16]）→ `approve_step` deny 分支 + approval_audit；
- b) require 必建五段式卡并 blocked，答 B 保持 blocked → `block()` + `_auto_unblock` 条件 + grant 不产生；
- c) 一次 run 全过程可在面板按时间线追到 audit/event → `/run/timeline`；
- d) k3s 复跑 W2+R4 全流程回归全绿、测试数据清理干净 → `tools/wintool_runtime_regress.py`
  （2026-12-19 wt6 真机 PASS=35 FAIL=0；测试数据已按 --purge-sql 清零并核验）。

## 6. 实施中修掉的两个既有缺陷（回归驱动）

真机回归（wt4/wt5）暴露了本卡之外的两处旧缺陷，一并修复后 wt6 全绿：

1. **二次 require 静默不建卡**：`block()` 把正文交给 `asks.clean_ask()`，而 clean_ask 白名单不含
   `ask_key`，`create_ask` 便回落默认键 `md5(title)`——force resolve 后的再次 require 撞
   「ask_key 已存在」，问卡建不出来、run 也不 blocked，step 会被直接推过去。
   修法：`_approve_ask_body` 每轮生成唯一键（`wintool-approve-{rid}-{seq}-{ts}`），
   且 `block()` 把调用方的 `ask_key` 显式回贴给 `create_ask`（不再经白名单丢失）。
2. **step_start 状态闸缺失**：原实现只拒绝 done/failed/cancelled，blocked/paused 的 run
   仍可被绕过 `/run/approve` 直接 step-start/finish 推进。修法：blocked 提示「需先拍板」、
   paused 提示「需先 resume」，一律拒绝。

## 7. 已知边界（honest caveats）

- k3s 三节点 etcd quorum 故障期间（master 重启后 .48/.54 离线），部署走 crictl/ctr 应急通道，
  线上容器实为 tag 顶替（deployment spec 仍指 `…wt3`，跑的是最新内容）——漂移需集群恢复后 rollout 消账。
- winTool 前端时间线只做过本地 build，未在真机 UI 点击验证；服务端 `/run/timeline` 已实测。
- retry(reset=false) 对 deny 失败的 run 仍会命中同一危险动作 → 再次 failed，属保守设计；
  彻底重来请 retry(reset=true)。
- allow 不写 approval_audit（低危放行不留痕，R4 原口径），时间线里 allow 节点来自 collab_event。
- 面板（console）未同步改时间线视图，本卡只交付 winTool 侧；数据同源可见。
