-- 回滚：删除账号主授权台账（会丢失已记录授权；执行前备份：create table mem._bak_owner_grant_20261226 as table mem.owner_grant;）
BEGIN;
drop table if exists mem.owner_grant;
COMMIT;
