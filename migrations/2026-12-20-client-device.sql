-- 2026-12-20 客户端设备注册表（多端协同：winTool / 手机 App 绑定）
--
-- 背景：手机与桌面共用同一套 /console/api/*，但「哪台设备在用、是否在线、
-- 换机/丢失后怎么停用」没有落点。这里只登记设备本身（uuid + 平台 + 名称 +
-- 配对时间 + 最近心跳），鉴权仍走既有 ConsoleAuthMiddleware（x-api-key 分支）。
-- 引擎逻辑在 app/client_device.py。
--
-- 口径：
--   mem.client_device  一个 user 名下的多台设备；revoked_at 非空 = 已停用
--   唯一 (user_id, device_uuid)：同一设备重复登记走 upsert，不产生第二行
--   在线判定在应用侧（last_seen_at 5 分钟内且未 revoke），不落库冗余字段
-- 幂等：全部 if not exists / drop ... if exists；不带外键（与 team_* 同风格）。

create table if not exists mem.client_device (
    id             text primary key,
    user_id        text        not null default 'owner',
    name           text        not null default '',
    platform       text        not null default '',   -- windows | android | ios | web | other | ''
    api_key_name   text        not null default '',   -- 登记用的 key 名（不含密钥值）
    device_uuid    text        not null default '',
    pair_code_hash text        not null default '',   -- 配对码哈希（不存明文）
    paired_at      timestamptz,
    last_seen_at   timestamptz not null default now(),
    revoked_at     timestamptz,
    note           text        not null default '',
    create_time    timestamptz not null default now(),
    update_time    timestamptz not null default now()
);
alter table mem.client_device drop constraint if exists client_device_platform_ck;
alter table mem.client_device add constraint client_device_platform_ck
    check (platform in ('','windows','android','ios','web','other'));
create unique index if not exists ux_client_device_user_uuid
    on mem.client_device (user_id, device_uuid);
create index if not exists idx_client_device_user_revoked
    on mem.client_device (user_id, revoked_at);

comment on table mem.client_device is '2026-12-20 多端协同：客户端设备登记（在线态按 last_seen_at 计算）';

commit;

select 'client_device' as t, count(*) from information_schema.tables
 where table_schema='mem' and table_name='client_device'
union all select 'ux_client_device_user_uuid', count(*) from pg_indexes
 where schemaname='mem' and indexname='ux_client_device_user_uuid'
union all select 'idx_client_device_user_revoked', count(*) from pg_indexes
 where schemaname='mem' and indexname='idx_client_device_user_revoked';
