-- 2026-12-25 第一目标：手机端⇄Windows 端互联（FG1 模型管理 + FG2A 实时对话）
--
-- 幂等：全部 create table/index if not exists / add column if not exists，可重复执行。
-- 回滚见 migrations/2026-12-25-ai-chat-rollback.sql。
--
-- FG1：复用既有 mem.llm_vendor / mem.llm_model（A1 / t-20261205-f01c48），
--      仅补 protocol 列（默认 openai）；api_key 仍是 api_key_enc（Fernet 密文），
--      明文 api_key 列恒为空；接口/日志只回 masked。
-- FG2A：会话与消息（seq 会话内连续递增，断线 after_seq 补偿）。

BEGIN;

-- ── FG1：供应商协议（openai 兼容为默认）────────────────────────────────────
ALTER TABLE mem.llm_vendor ADD COLUMN IF NOT EXISTS protocol text NOT NULL DEFAULT 'openai';
COMMENT ON COLUMN mem.llm_vendor.protocol IS '接口协议：openai（OpenAI 兼容，默认）等；密钥仍只存 api_key_enc';

-- ── FG2A：对话会话（手机与 winTool 共用）───────────────────────────────────
CREATE TABLE IF NOT EXISTS mem.ai_chat_session (
  id          text PRIMARY KEY,
  user_id     text NOT NULL DEFAULT 'owner',
  title       text NOT NULL DEFAULT '',
  model_id    text NOT NULL DEFAULT '',
  created_at  timestamptz NOT NULL DEFAULT now(),
  updated_at  timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS ai_chat_session_user_idx
  ON mem.ai_chat_session (user_id, updated_at DESC);
COMMENT ON TABLE mem.ai_chat_session IS 'AI 对话会话（第一目标 FG2A；手机与 winTool 共用）';

-- ── FG2A：对话消息（seq 会话内连续；unique(session_id, seq) 防重）─────────
CREATE TABLE IF NOT EXISTS mem.ai_chat_message (
  id          text PRIMARY KEY,
  session_id  text NOT NULL REFERENCES mem.ai_chat_session(id) ON DELETE CASCADE,
  user_id     text NOT NULL DEFAULT 'owner',
  seq         bigint NOT NULL,
  role        text NOT NULL,
  content     text NOT NULL DEFAULT '',
  meta        jsonb NOT NULL DEFAULT '{}'::jsonb,
  created_at  timestamptz NOT NULL DEFAULT now(),
  UNIQUE (session_id, seq)
);
CREATE INDEX IF NOT EXISTS ai_chat_message_session_seq_idx
  ON mem.ai_chat_message (session_id, seq);
COMMENT ON TABLE mem.ai_chat_message IS 'AI 对话消息（seq 会话内连续；after_seq 断线补偿）';

COMMIT;
