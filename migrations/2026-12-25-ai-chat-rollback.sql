-- 回滚 2026-12-25-ai-chat.sql（仅删第一目标新增对象；不动既有 llm_vendor 数据）
BEGIN;
DROP TABLE IF EXISTS mem.ai_chat_message;
DROP TABLE IF EXISTS mem.ai_chat_session;
ALTER TABLE mem.llm_vendor DROP COLUMN IF EXISTS protocol;
COMMIT;
