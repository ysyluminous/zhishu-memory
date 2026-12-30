-- 2026-12-30 搜索倒排层（mem.search_doc）回滚
--
-- 用途：撤销 2026-12-30-a-search-doc-index.sql 建立的这层倒排。
--
-- 重要：本脚本会 DROP 掉 mem.search_doc 表（连带 terms 倒排数据）。
--   倒排是 doc 的派生数据，删除 doc 后可由本文件正文的 §5 回填语句完整重建；
--   但若你只想「停用倒排」而不丢数据，请勿执行本脚本，改为：
--     drop trigger if exists search_doc_doc_ai on mem.doc;
--     drop function if exists mem.sync_search_doc();
--     drop function if exists mem.sd_terms(text, text);
--     -- 保留 search_doc 表与数据（GIN 索引仍在，只是不再自动刷新）
--
-- 幂等：可重复执行。

-- ============================================================
-- 1. 停触发器（先停派生，再删表，避免删除过程中的写入报错）
-- ============================================================
drop trigger if exists search_doc_doc_ai on mem.doc;

-- ============================================================
-- 2. 删函数
-- ============================================================
drop function if exists mem.sync_search_doc();
drop function if exists mem.sd_terms(text, text);

-- ============================================================
-- 3. 删表（含 GIN 索引与 FK 约束）
-- ============================================================
drop table if exists mem.search_doc;

-- ============================================================
-- 4. 自检：三层对象都应已不存在
-- ============================================================
-- 期望：0 / 0 / 0
--   select count(*) from pg_class where relname='search_doc' and relnamespace='mem'::regnamespace;
--   select count(*) from pg_proc p join pg_namespace n on n.oid=p.pronamespace
--     where n.nspname='mem' and p.proname in ('sd_terms','sync_search_doc');
--   select count(*) from pg_trigger where tgrelid='mem.doc'::regclass and tgname='search_doc_doc_ai';
