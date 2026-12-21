-- 回滚：客户端设备注册表（2026-12-20-client-device.sql）
drop index if exists mem.idx_client_device_user_revoked;
drop index if exists mem.ux_client_device_user_uuid;
drop table if exists mem.client_device;
