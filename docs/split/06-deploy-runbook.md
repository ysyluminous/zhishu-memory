# 06 · 部署 Runbook（生产 k3s + 本地 compose）

> **授权声明**：本文件只是早上可执行的预案。夜间执行体**没有**部署、改 k3s 资源、改线上表结构或删数据；下列任何生产动作（镜像推送、k3s rollout、切换 `MEMORY_PROVIDER`）都**必须用户明确授权**后再做。每步先备份/留回滚点。

## 0. 现状与前提

- 生产：k3s，`mem.k3s.lan` → `mem-app`，当前镜像 `zhishu-mem-app:20261218wt`（据父卡 `t-20261222-6e83e0` 背景）。
- 本机 Docker 栈（参考 `docker/README.md`）：`zhishu-mem-pg`(41023) / `zhishu-mem-app`(41012) / `zhishu-mem-panel`(41013) / `zhishu-qdrant`(41024)，全部只绑 127.0.0.1。
- 本次改动**不修改** 41012 现有路由/行为、不改 `docker/` 现有 41012/41023 配置、不改 DB schema。
- 新能力是**新增入口** `run_memory_core.py`（默认 41018，仅 core 工具/REST），以及 `app/memory_contract` 包与 `MEMORY_PROVIDER` 开关（默认 `self`，行为等同现状）。

## 1. 本地验证（无生产影响，可直接做）

```powershell
# 1.1 代码与单测（在 worktree/目标分支根目录）
cd D:\code\dsh-zhishu-memory-wt\split
python -m pytest tests/test_memory_contract.py tests/test_hyatlas_provider.py tests/test_core_imports.py tests/test_split_boundaries.py -q
# 期望：43 passed
python scripts/check_core_imports.py
# 期望：新增越界 import = 0；存量豁免 7（见 05/03 文档）
python scripts/scan_boundary_map.py
# 幂等重生成 docs/split/boundary-map.json + 01-boundary-map.md

# 1.2 现有 41012 零回归抽查（不连库用例）
python -m pytest tests/test_gate_rules.py tests/test_keys.py tests/test_jsonl_cache.py tests/test_doc_version.py -q
# 历史基线：26 passed, 4 skipped（test_work_mode 等依赖库/环境的基线失败与本拆分无关）

# 1.3 本地起 core 独立入口（41018）冒烟
$env:MEM_CORE_HOST='127.0.0.1'; $env:MEM_CORE_PORT='41018'
python run_memory_core.py
# 另开窗口：
curl.exe http://127.0.0.1:41018/health
# 期望 HTTP 200 且 {"ok":true,"service":"dsh-zhishu-memory",...}
# 可选：验证 MCP 面只含 core 工具（29 个 + core 动态工具），无 collab_task_*/team_*/asks 等 work 工具
```

冒烟通过标准：`/health` 200 且 `ok=true`；`run_memory_core.py` 日志出现 `tools=29 mcp_path=/mcp`；停止进程后 41012 无任何变化。

## 2. 镜像构建与打 tag（需授权，先备份）

### 2.1 准备（前置补丁，需另行评审/授权）

`docker/app.Dockerfile` 当前只 `COPY run.py ./`，**不含 `run_memory_core.py`**。若要部署 41018 独立入口，需要（单独提交、单独评审，不在本次夜间改动内）：

```dockerfile
COPY run_memory_core.py ./
```

并决定 core 入口的容器/端口编排（建议独立 Deployment/Service 暴露 41018，仅集群内可见；不要改现有 41012 Service 与端口）。

### 2.2 备份（必做）

```powershell
# PG 逻辑备份（沿用 docker/README.md 口径）
$d = "D:\backups\zhishu-mem\$(Get-Date -f yyyyMMdd-HHmmss)"
New-Item -ItemType Directory -Force -Path $d | Out-Null
cmd /c "docker exec zhishu-mem-pg pg_dump -U postgres -d mem --no-owner --no-acl -Fc > `"$d\mem.dump`""
docker exec zhishu-mem-pg pg_restore -l "$d\mem.dump" | Select-Object -First 5   # 校验备份可读
# 记录当前线上镜像 tag（回滚点）
kubectl -n <namespace> get deploy mem-app -o jsonpath="{.spec.template.spec.containers[*].image}"
```

（k3s 的 namespace 与部署清单路径以线上实际为准；夜间未执行、未验证线上 kubeconfig。）

### 2.3 构建/打 tag（需授权）

```powershell
# 在通过 1.x 验证的提交上构建；tag 用日期+后缀，勿覆盖旧 tag
docker build -f docker/app.Dockerfile -t zhishu-mem-app:20261222split .
# 若需推送到集群可拉取的镜像仓库（按现有推送流程）：
# docker tag zhishu-mem-app:20261222split <registry>/zhishu-mem-app:20261222split
# docker push <registry>/zhishu-mem-app:20261222split
```

## 3. k3s 灰度 rollout（需授权；按步停手）

### 阶段 A：零行为变化上线（推荐第一步）

只把 `mem-app` 镜像 tag 换成新镜像，入口仍是 `run.py`（41012 行为不变；新包/新脚本不参与旧入口）：

```bash
kubectl -n <namespace> set image deploy/mem-app mem-app=<registry>/zhishu-mem-app:20261222split
kubectl -n <namespace> rollout status deploy/mem-app --timeout=120s
curl -fsS http://mem.k3s.lan/health | head -c 500   # 或集群内 curl http://mem-app:41012/health
```

验收：`/health.ok=true`、现有插件/MCP 调用无异常、Pod 无 CrashLoop；有异常立即执行第 4 节回滚。

### 阶段 B：新增独立 core 入口（可选，需单独授权 + 清单评审）

1. 新增 Deployment/Service（如 `mem-core`，端口 41018，仅集群内 ClusterIP），镜像同 tag，启动命令 `python run_memory_core.py`，环境沿用 PG DSN、`MEM_DATA_DIR` 等现有配置（不新造密钥；不写进代码/文档）。
2. 冒烟：`kubectl -n <namespace> exec deploy/mem-core -- python -c "import urllib.request;print(urllib.request.urlopen('http://127.0.0.1:41018/health').read())"`，期望 `ok:true` + `tools=29`。
3. 网关/插件路由按端点（core 工具走 41018，work 工具仍走 41012）灰度切换；确认无跨组调用缺失后逐步放量。
4. 观察项：gate/search/remember 延迟与错误率；`/health` 中 `gate_partial_today`；PG 连接池占用。

### 阶段 C：切换外部 provider（仅在 HyAtlas 经过真实例联调 + 明确授权后）

- `MEMORY_PROVIDER=hyatlas` + `HYATLAS_URL`（默认 `http://127.0.0.1:19528`，需网络可达）+ `HYATLAS_TIMEOUT`。
- 已知降级：`rules=False`（无规则/红线注入）、`pending=False`（无待审队列）、`multi_tenant=False`（仅 user_id/agent_id 归属）、`forget` 按 text 匹配。**不要在主站/多用户生产直接全量切**；先单 owner 影子验证（读对比/只写测试 owner）。
- 回滚：去掉 `MEMORY_PROVIDER` 或将值改回 `self` 并重启 Pod。

## 4. 回滚

### 4.1 阶段 A/B（镜像回滚）

```bash
# 方式一：rollout undo
kubectl -n <namespace> rollout undo deploy/mem-app
# 方式二：钉回旧 tag
kubectl -n <namespace> set image deploy/mem-app mem-app=<registry>/zhishu-mem-app:20261218wt
kubectl -n <namespace> rollout status deploy/mem-app --timeout=120s
```

若新增了 `mem-core`：`kubectl -n <namespace> delete deploy/mem-core svc/mem-core`（不影响 41012）。

### 4.2 阶段 C（provider 回滚）

```bash
kubectl -n <namespace> set env deploy/mem-app MEMORY_PROVIDER=self   # 或移除该变量
kubectl -n <namespace> rollout status deploy/mem-app --timeout=120s
```

### 4.3 数据回滚

本次无 schema 改动、无数据删除；如线上因误操作切外部 provider 产生写入，按 HyAtlas `/api/v1/admin/restore` 或 `forget` 逐条可逆处理（见 `04-hyatlas-provider.md`）；极端情况用第 2.2 节 `mem.dump` 恢复到新库比对后再切换。

## 5. 授权清单（缺一不做）

| 动作 | 需要谁批准 | 夜间是否执行 |
|---|---|---|
| 本地单测/起 41018 冒烟 | 无需（本机只读/临时进程） | ✅ 已做 |
| 改 `docker/app.Dockerfile` 加 `run_memory_core.py` | 用户授权 + 复审 | ❌ |
| 构建/推送镜像 | 用户授权 | ❌ |
| k3s set image / rollout | 用户授权 | ❌ |
| 新增 mem-core Deployment/Service | 用户授权 + 清单评审 | ❌ |
| 切 `MEMORY_PROVIDER=hyatlas` | 用户授权 + HyAtlas 真实例联调通过 | ❌ |
| 任何生产表结构/数据删除 | 用户明确授权 + 备份校验 | ❌（本次无） |
