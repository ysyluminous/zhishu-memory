# 实体目录收敛 · 第 2/3 卡落地记录（2026-12-23）

## 卡 02：entity_registry 加 scope=memory|platform

执行（线上 mem 库 `pg.k3s.lan:31025/mem`，已 pg_dump 逻辑备份 + 全表 JSON 备份到 `.secrets/backup-entity_registry-20261223.json`，93 行）：

```sql
alter table mem.entity_registry add column if not exists scope text not null default 'platform';
update mem.entity_registry set scope='memory'
 where entity_key like 'doc.%' or l1_category='知识资产'
    or entity_key in ('workbuddy.project','conv','conv_message');
```

结果：**scope: memory 43 / platform 50**（共 93 行）。
- memory = doc.* 25 + 知识资产 15 + workbuddy.project + conv/conv_message = 43
- platform = 协作(12) + 治理权限(8) + 证据审计(14) + 评测(7) + 运营(6) + 身份其余(ai_roster/app_user/fly_ctx_turn) = 50
- 回滚：`alter table mem.entity_registry drop column scope;`

## 卡 03：doc.kind 尾巴归并方案 + doc.log 补登记

### 已做：补登记 `doc.log`（消除 doc.kind 26 vs registry 25 的缺口）

```sql
insert into mem.entity_registry (... id='doc.log', entity_key='doc.log', name_cn='日志',
  l1_category='内容', l2_category='文档', sort_order=35,
  description='运行/值班/巡检类日志文档（2026-12 新增 kind，线上 62 条）',
  primary_table='mem.doc', primary_key_col='path',
  lifecycle_cols='{"kind":"log"}', relations='["refs"]', is_source_of_truth=false,
  retention='长期', owner_user='owner', status='active', scope='memory', ...);
```

补登记后：doc.* 注册 26 = 线上 doc.kind 26；scope: **memory 44 / platform 50**；entity_registry 94 行。

### 待审（不自动执行 UPDATE）：11 个小 kind 归并建议

| 现 kind | 线上条数 | 建议去向 | 风险 |
|---|---:|---|---|
| handover | 1 | → note | 低（可能是交接说明） |
| data | 1 | → note | 低 |
| lesson | 1 | → note 或保留待观察 | 低（可能有检索按 kind 过滤） |
| ctx-health | 1 | → note | 低 |
| flow | 1 | → note（flow 有专表 flow_process，本 kind 1 条可并） | 低 |
| design | 8 | → note 或 doc | 中（可能有设计文档引用） |
| accept | 2 | → decision 或 review | 低 |
| plan | 5 | → decision | 低 |
| idea | 7 | 保留（实体目录有 idea/idea_step，与专表区分） | 中 |
| fact | 13 | 保留（doc.fact 与 extract.fact 有 relations 映射） | 中 |
| redline | 13 | 保留（红线是治理类，gate/规则会用到） | 高（别动） |
| log（新增） | 62 | 保留（已登记 doc.log） | — |

执行前还要 grep app/ 与 dsh-plugin 里按旧 kind 字面量过滤的代码（如 `kind='accept'`），确认后给 `update mem.doc set kind='<目标>' where kind='<旧>'` + 回滚 SQL。

## 验证

- `select scope,count(*) from mem.entity_registry group by 1` → platform 50 / memory 44
- `select count(*) from mem.entity_registry where entity_key like 'doc.%'` → 26
- 一致性脚本仍会报 33 张「未登记表」（那是另一维度：表没进目录；本卡不动表），doc.kind 缺口已消除。
