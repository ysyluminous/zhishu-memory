-- 2026-12-26 设备一次性配对码（手机免手输 owner key 接入，N9）
--
-- 背景：手机 App 没有 owner api key，手输长 key 体验差且容易泄漏。
-- 流程：owner 在已登录/已配好的面板调 start 拿 8 位短码 + pair_token（只存哈希，TTL 300s）
--       → 手机调公开 claim（code+token 双因子，无 key 也能调）原子消费一条配对码
--       → 用现有 app/keys.py 口径新建一把「只存 hash」的 api key（仅本次响应回一次明文）
--         并复用 mem.client_device upsert 登记设备 → 手机后续用这把 key 走既有 /console/api/*。
-- 引擎逻辑在 app/client_pairing.py；不另造第二套鉴权，key 表仍是 mem.api_key。
--
-- 口径：
--   mem.client_pairing  每次 start 一行（短码/令牌均可并存多条）；只存 sha256 哈希，不存明文
--   used_at 非空 = 已消费（CAS: update ... where used_at is null and expires_at > now()）
--   revoked_at 非空 = owner 已撤销；key_id = 该配对签发/关联的 mem.api_key.key_hash
--   device_id  = claim 后登记/命中的 mem.client_device.id
-- 幂等：全部 if not exists / drop ... if exists；不带外键（与 client_device 同风格）。

create table if not exists mem.client_pairing (
    id          text primary key,
    code_hash   text        not null unique,
    token_hash  text        not null unique,
    user_id     text        not null default 'owner',
    device_name text        not null default '',
    platform    text        not null default 'android',
    expires_at  timestamptz not null,
    used_at     timestamptz,
    revoked_at  timestamptz,
    created_at  timestamptz not null default now(),
    key_id      text        not null default '',
    device_id   text        not null default ''
);
create index if not exists idx_client_pairing_expires
    on mem.client_pairing (expires_at);
create index if not exists idx_client_pairing_user
    on mem.client_pairing (user_id, created_at desc);

comment on table mem.client_pairing is '2026-12-26 N9 设备一次性配对码（只存 code/token 哈希，claim 一次消费换 api key）';

commit;

select 'client_pairing' as t, count(*) from information_schema.tables
 where table_schema='mem' and table_name='client_pairing'
union all select 'idx_client_pairing_expires', count(*) from pg_indexes
 where schemaname='mem' and indexname='idx_client_pairing_expires'
union all select 'idx_client_pairing_user', count(*) from pg_indexes
 where schemaname='mem' and indexname='idx_client_pairing_user';
