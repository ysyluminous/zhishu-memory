-- 回滚 2026-12-26-ai-chat-cancel.sql（N3 取消标记表）
BEGIN;
DROP TABLE IF EXISTS mem.ai_chat_cancel;
COMMIT;
