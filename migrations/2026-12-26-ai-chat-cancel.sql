-- 2026-12-26 第一目标 N3：停止生成 / 取消标记（serpent-chat cancel）
-- 幂等：create table if not exists，可重复执行。
-- 回滚：migrations/2026-12-26-ai-chat-cancel-rollback.sql
-- 用途：POST /console/api/ai/chat/sessions/{id}/cancel 写入本表（upsert），
--       SSE 流式生成循环周期（≤0.5s 或每 chunk）查询本表，命中即停止读模型、
--       把已累计内容作为 assistant 消息落库（meta.cancelled=true, meta.interrupted=true），
--       发 event: done 并清理本表对应行。

BEGIN;

CREATE TABLE IF NOT EXISTS mem.ai_chat_cancel (
  session_id   text PRIMARY KEY,
  user_id      text NOT NULL DEFAULT 'owner',
  requested_at timestamptz NOT NULL DEFAULT now()
);
COMMENT ON TABLE mem.ai_chat_cancel IS 'AI 对话取消标记（N3；一个会话至多一行，流式循环读完即删；应用侧 ensure_schema 幂等兜底）';

COMMIT;
