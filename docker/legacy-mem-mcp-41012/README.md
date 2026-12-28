# legacy-mem-mcp-41012（旧链路归档）

2026-12-28 三仓拆分（zhishu → zhishu-go / zhishu-flutter / zhishu-web，方案 §4.5）时，
从 `zhishu@b997339` 的 `deploy/docker-compose.yml` 与 `deploy/Dockerfile.mem-mcp` 拆出归档。

## 这是什么

- `mem-mcp-service.snippet.yml`：原全栈 compose 里的 `mem-mcp` service——容器内 8770、宿主 41012，
  连 `pdb-pg` 的 mem + zhishu 库，走 litellm LLM 代理。
- `Dockerfile.mem-mcp`：对应的旧镜像定义。

## 与现行服务的关系

现行服务是本目录上级的 `docker/compose.yml`（`app` 服务：容器内 41012、宿主 41012，
pg16 卷 + qdrant + panel 一栈自带）。旧的 mem-mcp 链路已被它取代（同外部端口 41012 的两个世代）。

**不要把 snippet 并进 `docker/compose.yml`**——端口与库结构都换代了，两份并存会撞车。
留此目录仅作历史对照与回滚参考。
