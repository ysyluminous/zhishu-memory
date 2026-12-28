-- 回滚 2026-12-26-client-pairing.sql：只删配对码表，不动 mem.client_device / mem.api_key。
drop table if exists mem.client_pairing;
commit;
